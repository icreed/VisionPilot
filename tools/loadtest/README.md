# Load tests

Pass criteria are in `criteria.json` and the plan is in docs/SCALABILITY.md. Run against a staging
environment with Postgres and a load test tenant, never production.

```
make loadtest-check                                   # syntax check only, needs no environment
python tools/loadtest/run.py sessions --base-url https://staging.example.com --users users.csv \
    --sessions 30000 --duration 1800 --out results/sessions.json
REDIS_URL=redis://... python tools/loadtest/run.py burst --org-id ... --source-id ... \
    --trigger-id ... --frame-key ... --count 100000
python tools/loadtest/run.py failover --base-url ... --component database --duration 600
k6 run -e BASE_URL=https://staging.example.com -e USERS_FILE=users.json tools/loadtest/sessions.k6.js
```

Each run prints a JSON record (measured values, failures, notes) and exits 1 on a miss. Keep the
records with the capacity numbers you derive from them. Nothing here has been run against real
infrastructure yet.
