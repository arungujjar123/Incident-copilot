# Runbook: orders cannot reach payments

## Symptoms
- orders logs "payments call failed" with ConnectError (or "payments service timed out" on some Docker setups, where a stopped container makes connections hang instead of failing fast).
- DependencyErrors alert: orders -> payments. gateway returns 502.

## Two very different causes
1. payments is DOWN (crashed or stopped).
2. payments is fine, but orders is calling the WRONG ADDRESS (typo in PAYMENTS_URL after a deploy).

## Checks
1. Is payments up? Check `up{job="payments"}` and the ServiceDown alert. Does payments still receive any requests and write logs?
2. Did orders restart recently (low uptime)? If yes, read orders' "orders service started" log line and compare payments_url with the correct value http://payments:8002.
3. A ConnectError while payments is up and healthy means the caller is misconfigured.

## Remediation
- payments down: start payments again, then find out why it stopped.
- Wrong URL: roll back the orders deployment / fix the PAYMENTS_URL setting and redeploy orders.
- Verify: orders -> payments errors stop and gateway 5xx returns to 0.
