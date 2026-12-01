# Postmortem: Checkout errors from a locked orders table (2026-10-14)

## Summary
For 23 minutes about 55% of checkouts failed with 502. A finance batch job (application_name=finance_export) opened a transaction, locked the orders table in ACCESS EXCLUSIVE mode and then waited on a slow external upload while holding the lock.

## Detection and signals
- DBPoolExhausted and GatewayHighErrorRate fired within a minute.
- orders logs: "database insert failed" (PoolTimeout). Postgres itself was reachable and healthy.
- pg_stat_activity showed one session with a transaction age of 20+ minutes and many INSERTs waiting on a Lock, blocked by it.

## What made it confusing
The first responder assumed postgres was down because of the PoolTimeout errors and restarted the orders service, which did not help. The live database check showed the real cause in seconds.

## Resolution
Terminated the blocking session with pg_terminate_backend. Errors stopped within 1 minute.

## Action items
- Batch jobs must set lock_timeout and never hold table locks during external calls.
- Runbook updated: always check for blocking sessions before restarting anything.
