# Runbook: Postgres is down or restarting

## Symptoms
- orders errors: PoolTimeout, plus a few OperationalError such as "terminating connection due to administrator command" or "connection refused" right when it went down.
- A live connection check to postgres fails ("cannot connect", "connection refused", "could not translate host name").
- Postgres container logs: "received fast shutdown request", "database system is shut down".

## How it differs from a lock
With a lock, postgres is REACHABLE and you can see the blocking session. With postgres down, you cannot connect at all.

## Remediation
1. Start the postgres container again (docker compose start postgres) or let the orchestrator restart it.
2. orders reconnects by itself: the pool replaces broken connections. No orders restart is needed.
3. Verify: a live check connects, gateway 5xx returns to 0.
4. Afterwards find out WHY it stopped (OOM kill, manual stop, disk full) from host and container logs.
