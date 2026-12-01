# Runbook: gateway returns 504 (timeouts to orders)

## Symptoms
- gateway logs "orders service timed out" and returns 504.
- DependencyErrors alert: gateway -> orders, error_type timeout.

## Two very different causes
1. orders is genuinely slow (its own p95 latency is above the gateway timeout of 3 s), usually because of something deeper (database, payments).
2. orders is fast and healthy, but the gateway's timeout is set far too low (misconfiguration after a deploy).

## Checks
1. Compare latencies: orders p95 well under 3 s while the gateway still times out = the gateway's timeout is wrong.
2. Does orders show errors at all? If orders has 0% errors and normal traffic, the problem is in the gateway.
3. Did the gateway restart recently? Read its "gateway service started" log line and check downstream_timeout_s (correct value: 3.0).

## Remediation
- Misconfigured timeout: roll back the gateway deployment / set DOWNSTREAM_TIMEOUT_S back to 3.
- orders slow: follow the deeper cause (see the PoolTimeout, payments and redis runbooks).
