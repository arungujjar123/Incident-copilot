# Runbook: errors start right after a deploy or restart

## Symptoms
- Errors begin within a minute of a service restarting (its uptime is only a few minutes).
- The restarted service itself is "up", but its calls to other services fail, or it gives up too early.

## Checks
1. Find services with low uptime (time since process start).
2. Read their "service started" log line: every service logs its configuration at startup.
3. Compare each value with the "Known configuration" table in the triage checklist runbook. Typical mistakes: a typo in a URL (host name that does not exist), a timeout in milliseconds instead of seconds, a pool size of 0 or 1.
4. Confirm the effect: a wrong URL gives ConnectError for every call; a tiny timeout gives timeouts for every call while the callee is healthy and fast.

## Remediation
- Roll back to the previous configuration/version and redeploy the service.
- Verify the new "service started" line shows the correct values and errors stop.
- Follow-up: validate configuration in CI before deploying.
