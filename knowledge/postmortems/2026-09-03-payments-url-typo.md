# Postmortem: All checkouts failed after an orders deploy (2026-09-03)

## Summary
A routine orders deploy changed PAYMENTS_URL from http://payments:8002 to http://payment-svc:8002 (a host name that does not exist). Every call from orders to payments failed with ConnectError. 100% of checkouts failed for 11 minutes.

## Detection and signals
- GatewayHighErrorRate and DependencyErrors (orders -> payments, ConnectError).
- payments was UP the whole time and logged no errors; it simply received no traffic.
- orders uptime was 2 minutes: it had just been deployed. Its "orders service started" log line showed the wrong payments_url.

## What made it confusing
The alert said "orders is failing to call payments", so the team first investigated payments, which was healthy.

## Resolution
Rolled back the orders deployment. Errors stopped immediately.

## Action items
- Validate service URLs against the service catalog in CI.
- Runbook: when a caller fails to reach a healthy service, check the caller's recent deploys and startup config first.
