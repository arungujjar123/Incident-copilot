# Runbook: First 5 minutes of any ShopLite incident

## When to use
Any alert that pages on-call: GatewayHighErrorRate, GatewayHighLatency, ServiceDown, DependencyErrors, DBPoolExhausted.

## Checks
1. Look at all services together (up, request rate, 5xx %, p95 latency, uptime). One table is faster than five dashboards.
2. Follow the request path: gateway -> orders -> (postgres, payments -> redis). Errors propagate UPSTREAM, so the service that shows errors is often a victim. Find the DEEPEST failing component.
3. Check uptime: a service that restarted in the last few minutes may have been deployed with bad config. Read its "service started" log line.
4. Check the infrastructure directly (postgres, redis). They have no Prometheus `up` metric.
5. Write down the time the errors started (UTC). Compare it with deploys and restarts.

## Known configuration (correct values)
| Service | Setting | Correct value |
|---|---|---|
| gateway | orders_url | http://orders:8001 |
| gateway | downstream_timeout_s | 3.0 |
| orders | payments_url | http://payments:8002 |
| orders | db_pool_size | 5 |
| payments | redis | redis://redis:6379/0 (1 s timeout) |

Any startup log line that differs from this table is a strong root-cause candidate.
