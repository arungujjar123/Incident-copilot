# Runbook: orders fails with PoolTimeout / DBPoolExhausted

## Symptoms
- orders logs "database insert failed" with error_type PoolTimeout ("couldn't get a connection after 2.00 sec").
- db_pool_available_connections = 0 and db_pool_requests_waiting > 0.
- gateway returns 502 (orders answers 500) and p95 latency rises to about 2-2.5 s (the pool wait timeout).

## Possible causes
PoolTimeout only says "no free connection in 2 s". It does NOT say why. Usual causes:
1. Postgres is down or restarting: new connections fail, old ones break.
2. Queries are blocked by a LOCK held by another session (for example a batch job), so every pooled connection waits forever.
3. Queries got slow (missing index, heavy report), so connections are busy for longer.
4. The pool is too small for the traffic (rare at 5 req/s with a pool of 5).

## Checks
1. Is postgres reachable at all? Run a live check. "cannot connect" points to cause 1.
2. If postgres is reachable, list open transactions: look for a long-running transaction (xact_age of minutes) that other sessions are blocked by (blocked_by > 0, wait = Lock). That is cause 2.
3. Note the application_name of the blocking session. It tells you which job or team owns it.
4. Check postgres logs for "shutting down", "terminating connection due to administrator command" (cause 1) or "lock not available" (cause 2).

## Remediation
- Cause 2 (lock): with on-call approval, terminate the blocking session (pg_terminate_backend). Then ask the job owner to add a lock_timeout and to avoid ACCESS EXCLUSIVE locks on hot tables during the day.
- Cause 1 (postgres down): see runbook postgres-down.
- Verify: free connections go back to 5 and gateway 5xx drops to 0 within 1-2 minutes.
