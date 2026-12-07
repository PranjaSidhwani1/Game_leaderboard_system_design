# JioHostar

Local leaderboard stack. DynamoDB, the EventBridge scheduler, and the schedule queue are LocalStack. Redis and the API gateway run in Docker. The score service, query service, projection consumer, and workers run on the host.

## Configure

Put this in `.env` at the project root. The score service, query service, projection consumer, and workers load it on startup.

```
AWS_ACCESS_KEY_ID=test
AWS_SECRET_ACCESS_KEY=test
AWS_DEFAULT_REGION=ap-south-1
AWS_ENDPOINT_URL=http://localhost:4566
UNIFIED_REDIS_PRIMARY_URL=redis://127.0.0.1:6379
UNIFIED_REDIS_READER_URL=redis://127.0.0.1:6380,redis://127.0.0.1:6381
GAME_REDIS_CLUSTER_CONFIG_ENDPOINT=127.0.0.1:7101
SCORE_SERVICE_URL=http://127.0.0.1:8000
QUERY_SERVICE_URL=http://127.0.0.1:8002
API_GATEWAY_URL=http://127.0.0.1:8080
```

`AWS_ENDPOINT_URL` is LocalStack. The Redis URLs are the unified primary, its two replicas, and the game cluster. `SCORE_SERVICE_URL` and `QUERY_SERVICE_URL` are one task of each service; the load balancers also use the second score task on port 8001 and the second query task on port 8003.

## Run

```powershell
pip install -r requirements.txt
docker compose up -d
python scripts\seed_local_dynamodb.py
```

Seed once. Running it again rewrites the sample rows.

Start these in separate terminals from the project root. The load balancers use both score ports and both query ports.

```powershell
$env:PORT = "8000"; python -m score_service
$env:PORT = "8001"; python -m score_service
$env:QUERY_PORT = "8002"; python -m query_service
$env:QUERY_PORT = "8003"; python -m query_service
python -m projection
python -m workers
```

`python -m workers` registers one EventBridge schedule per occurrence at `end_at`, a 15-minute failed-projection retry, and an hourly aggregate repair. It invokes the streak worker and the reconciliation worker when those schedules are due. Redis is updated by the projection consumer, from the aggregate stream.

| Process | Address |
|---|---|
| API gateway | http://127.0.0.1:8080 |
| Score load balancer | http://127.0.0.1:8010 |
| Query load balancer | http://127.0.0.1:8012 |
| Score tasks | http://127.0.0.1:8000 and :8001 |
| Query tasks | http://127.0.0.1:8002 and :8003 |
| LocalStack | http://127.0.0.1:4566 |
| Unified Redis primary | 127.0.0.1:6379 |
| Unified Redis replicas | 127.0.0.1:6380, 127.0.0.1:6381 |
| Game Redis cluster | 127.0.0.1:7101 |

Call the gateway. Player routes need `X-User-Id`. Admin routes also need `X-Role: admin`.

```powershell
curl -H "X-User-Id: user-zia" -H "Content-Type: application/json" -d "{\"score\":150}" -X PUT http://127.0.0.1:8080/v1/calendars/cal-dec-2026/attempts/att-zia-word-3/stages/round2
curl "http://127.0.0.1:8080/v1/calendars/cal-dec-2026/leaderboards/unified?page=1"
curl http://127.0.0.1:8080/v1/calendars/cal-dec-2026/users/user-zia
```

A new attempt is accepted only while that occurrence window is open. The next open window in the sample calendar is Trivia Rush `occ-trivia-000003`, 18:00–23:00 IST on 8 Dec 2026.
