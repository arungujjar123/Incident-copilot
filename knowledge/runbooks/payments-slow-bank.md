# Runbook: payments is slow (external bank API latency)

## Symptoms
- orders logs "payments service timed out" (orders waits at most 2 s for payments).
- payments itself shows NO errors, but its p95 latency is high (seconds instead of 20-80 ms).
- Traces: the payments span is long, while its redis spans (GET/SET) are fast.

## Checks
1. payments p95 latency vs normal (normal is under 0.1 s).
2. Is redis healthy and fast? If yes, the time is spent inside payments' call to the external bank.
3. Is payments up with normal uptime (no deploy)? Then it is not our configuration.

## Remediation
- This is a dependency outside our control: open a ticket with the bank / payment provider and check their status page.
- Short-term options: enable a fallback provider, queue payments for later, or (carefully) raise the orders -> payments timeout.
- Follow-up: add a circuit breaker so slow payments fail fast instead of tying up orders.
