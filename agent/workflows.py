"""
THE DURABLE INCIDENT WORKFLOW (Temporal).

One workflow per incident. It can run for minutes or hours, and it survives
crashes: Temporal stores every event (activity started/finished, timer fired,
signal received). If the worker dies, a new worker REPLAYS this history and the
code continues exactly where it stopped. Finished LLM calls are not repeated.

    wait 20 s ─► triage: still broken? (if not: a short blip, skip the LLM) ─►
        investigate (each LLM call + tool call = one activity) ─► save diagnosis
        ─► if a safe fix exists: WAIT for human approval (signal, up to 1 h)
        ─► watch until the shop is healthy again (durable timers)
        ─► write the postmortem draft (Step 8) ─► done

RULE: workflow code must be DETERMINISTIC (same history -> same decisions). So:
no datetime.now() (use workflow.now()), no time.sleep (use workflow.sleep),
no random, no network/files (use activities).
"""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    # Normal modules, imported once and shared; the workflow only uses their pure functions.
    from activities import (check_health, llm_step, load_incident, save_result,
                            terminate_blocking_sessions, tool_step, write_postmortem)
    from investigator import run_investigation_loop, window_for

INVESTIGATE_DELAY = timedelta(seconds=20)
APPROVAL_TIMEOUT = timedelta(hours=1)
RECOVERY_CHECK_EVERY = timedelta(seconds=30)
RECOVERY_GIVE_UP_AFTER = timedelta(minutes=20)

# Only SAFE, reversible actions are automated, and only after a human says yes.
REMEDIATIONS = {"lock_contention": "End the database sessions that block other queries for > 30 s"}

# On top of the provider fallback inside llm.py. When ALL providers are rate-limited, llm_step tells
# Temporal exactly how long to wait (next_retry_delay), so 6 attempts can ride out several minutes of 429s.
LLM_RETRY = RetryPolicy(initial_interval=timedelta(seconds=15), backoff_coefficient=2,
                        maximum_interval=timedelta(minutes=2), maximum_attempts=6)
TOOL_RETRY = RetryPolicy(maximum_attempts=2)


@workflow.defn
class IncidentWorkflow:
    def __init__(self) -> None:
        self.stage = "starting"
        self.step = 0
        self.decision: str | None = None     # set by the "approve"/"reject" signal
        self.decided_by: str | None = None
        self.alerts_resolved = False          # set by the "alerts_resolved" signal
        self.timeline: dict[str, str] = {}    # when each stage happened (for the postmortem, Step 8)
        self.live_steps: list[dict] = []      # the agent's steps so far, for the UI (Step 9)

    def _mark(self, event: str) -> None:
        self.timeline[event] = workflow.now().isoformat()  # workflow.now() is replay-safe

    # ---------------------------------------------------------------- signals & queries
    @workflow.signal
    def approve(self, decision: str, by: str = "on-call") -> None:
        """A human answers the approval question ("approve" or "reject")."""
        self.decision, self.decided_by = decision, by
        self._mark("decided")

    @workflow.signal
    def alerts_resolved(self) -> None:
        """Alertmanager says all alerts are resolved."""
        self.alerts_resolved = True

    @workflow.query
    def status(self) -> dict:
        return {"stage": self.stage, "step": self.step, "decision": self.decision}

    @workflow.query
    def progress(self) -> dict:
        """Live view for the UI: what the agent has done so far (while the investigation runs)."""
        return {"stage": self.stage, "step": self.step, "decision": self.decision, "steps": self.live_steps}

    def _on_step(self, step: int, provider: str, tool: str, args: dict, result: str) -> None:
        self.live_steps.append({"step": step, "provider": provider, "tool": tool, "args": args,
                                "result": result[:1500]})

    # ---------------------------------------------------------------- the main flow
    @workflow.run
    async def run(self, incident_id: str) -> dict:
        started = workflow.now()
        self.stage = "waiting_for_related_alerts"
        await workflow.sleep(INVESTIGATE_DELAY)          # a DURABLE timer: survives restarts

        incident = await workflow.execute_activity(load_incident, incident_id,
                                                   start_to_close_timeout=timedelta(seconds=10))
        start, end = window_for(incident, now=workflow.now())

        # 0) TRIAGE. LLM quota is precious (free tiers have daily limits). Many incidents are short blips,
        # e.g. a few errors while a service restarts. If the shop is already healthy again, skip the AI.
        self.stage = "triage"
        health = await workflow.execute_activity(check_health, start_to_close_timeout=timedelta(seconds=30))
        if health["healthy"]:
            self.stage = "skipped_transient"
            self._mark("recovered")
            result = {"incident_id": incident_id, "investigation": None, "remediation": None,
                      "triage": {"investigated": False, "health": health,
                                 "reason": "the shop was healthy again before the investigation started "
                                           "(a short blip such as a restart); no LLM quota spent"},
                      "recovery": {"recovered": True, "checks": 1,
                                   "minutes_from_alert_to_recovered": round((workflow.now() - started).total_seconds() / 60, 1)},
                      "timeline": self.timeline, "postmortem": None}
            await self._save(incident_id, result)
            workflow.logger.info("triage: %s was a short blip, not investigated", incident_id)
            return result
        window = [start.isoformat(), end.isoformat()]

        # 1) INVESTIGATE. Same ReAct loop as Step 5, but every call is a durable activity.
        self.stage = "investigating"
        self._mark("investigation_started")

        async def call_llm(messages, tools):
            self.step += 1
            # If the worker dies DURING this call, Temporal retries it after this timeout.
            return await workflow.execute_activity(llm_step, args=[messages, tools], retry_policy=LLM_RETRY,
                                                   start_to_close_timeout=timedelta(seconds=150))

        async def call_tool(name, args):
            return await workflow.execute_activity(tool_step, args=[name, args, window], retry_policy=TOOL_RETRY,
                                                   start_to_close_timeout=timedelta(seconds=60))

        record = await run_investigation_loop(incident, start, end, call_llm, call_tool, self._on_step)
        record["seconds"] = round((workflow.now() - started).total_seconds(), 1)
        self._mark("diagnosed")
        result = {"incident_id": incident_id, "investigation": record, "remediation": None, "recovery": None,
                  "triage": {"investigated": True, "health": health}, "timeline": self.timeline, "postmortem": None}
        await self._save(incident_id, result)
        workflow.logger.info("diagnosis for %s: %s", incident_id, record.get("diagnosis"))

        # 2) ASK A HUMAN before changing anything (human-in-the-loop).
        category = (record.get("diagnosis") or {}).get("root_cause_category")
        if category in REMEDIATIONS:
            description = REMEDIATIONS[category]
            self.stage = "waiting_for_approval"
            self._mark("approval_requested")
            result["remediation"] = {"proposed": description, "decision": None, "outcome": None}
            await self._save(incident_id, result)
            workflow.logger.info("APPROVAL NEEDED for %s: %s", incident_id, description)
            try:
                # Waits minutes or hours, without using any CPU, and survives restarts.
                await workflow.wait_condition(lambda: self.decision is not None, timeout=APPROVAL_TIMEOUT)
            except asyncio.TimeoutError:
                self.decision = "timeout"
            result["remediation"].update(decision=self.decision, decided_by=self.decided_by)
            if self.decision == "approve":
                self.stage = "remediating"
                result["remediation"]["outcome"] = await workflow.execute_activity(
                    terminate_blocking_sessions, start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3))
                self._mark("remediated")
            await self._save(incident_id, result)

        # 3) WATCH UNTIL RECOVERED (two healthy checks in a row).
        self.stage = "monitoring_recovery"
        healthy_in_a_row, checks = 0, []
        deadline = workflow.now() + RECOVERY_GIVE_UP_AFTER
        while workflow.now() < deadline:
            health = await workflow.execute_activity(check_health, start_to_close_timeout=timedelta(seconds=30))
            checks.append(health)
            healthy_in_a_row = healthy_in_a_row + 1 if health["healthy"] else 0
            if healthy_in_a_row >= 2 or (self.alerts_resolved and health["healthy"]):
                break
            await workflow.sleep(RECOVERY_CHECK_EVERY)
        recovered = healthy_in_a_row >= 1
        if recovered:
            self._mark("recovered")
        result["recovery"] = {"recovered": recovered, "checks": len(checks),
                              "minutes_from_alert_to_recovered": round((workflow.now() - started).total_seconds() / 60, 1)}
        await self._save(incident_id, result)

        # 4) WRITE THE POSTMORTEM DRAFT (Step 8). Nice to have: a failure here must not fail the incident.
        self.stage = "writing_postmortem"
        try:
            result["postmortem"] = await workflow.execute_activity(
                write_postmortem, args=[incident_id, result], retry_policy=LLM_RETRY,
                start_to_close_timeout=timedelta(minutes=4))
        except ActivityError as e:
            workflow.logger.warning("postmortem failed for %s: %s", incident_id, e)
        self.stage = "done" if recovered else "gave_up_waiting_for_recovery"
        await self._save(incident_id, result)
        return result

    async def _save(self, incident_id: str, result: dict) -> None:
        await workflow.execute_activity(save_result, args=[incident_id, result],
                                        start_to_close_timeout=timedelta(seconds=10))
