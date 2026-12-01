# Postmortem: payments failing because redis froze (2026-08-21)

## Summary
During a host snapshot the redis process was frozen for 6 minutes. The container still showed as "running", so the dashboards looked green, but every redis command timed out. payments returned 500 for most requests.

## Detection and signals
- payments logs "redis error" with error_type TimeoutError (not ConnectionError).
- payments p95 latency jumped to about 1 s (the redis client timeout); failures were slow, not instant.
- A live PING to redis timed out instead of being refused.

## What made it confusing
"Container running" was taken as "redis healthy". The difference between TimeoutError (hung) and ConnectionError (down) was the key clue.

## Resolution
Restarted the redis container. payments recovered immediately.

## Action items
- Health checks must send a real command (PING), not only check that the container is running.
- Runbook updated with the TimeoutError vs ConnectionError table.
