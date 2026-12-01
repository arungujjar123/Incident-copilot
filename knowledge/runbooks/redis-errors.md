# Runbook: payments reports "redis error"

## Symptoms
- payments logs "redis error" and answers 500 ("payment store unavailable").
- orders logs "payments call failed" (HTTPStatusError); gateway returns 502.

## Read the error_type first
| error_type in payments logs | Meaning | Latency |
|---|---|---|
| ConnectionError | Nothing is listening: redis is stopped or crashed | fast failures (milliseconds) |
| TimeoutError | redis accepts the TCP connection but never answers: the process is frozen, paused or overloaded | slow failures (about 1 s, the client timeout) |

## Checks
1. Live check: send PING to redis. "cannot connect" = down. "timed out" = hung/frozen. "+PONG" = healthy now.
2. Compare payments p95 latency: about 1 s or more points to a hang, near zero points to a stopped redis.
3. Redis container logs: a stopped redis logs a shutdown; a paused/frozen one logs nothing at all.

## Remediation
- Down: start the redis container.
- Frozen/paused: unpause or restart the redis container. If it is overloaded, check memory and slow commands.
- Verify: PING returns +PONG and payments 5xx drops to 0.
