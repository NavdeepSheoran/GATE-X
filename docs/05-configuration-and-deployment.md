# 05 / Configuration & Deployment

## Environment Variables & PRD Defaults

All settings are loaded via `pydantic-settings` with the `GATEX_` prefix (see `.env.example`):

| Variable | Default | Description |
| --- | --- | --- |
| `GATEX_ENV` | `development` | Environment name |
| `GATEX_HOST` | `0.0.0.0` | Bind host |
| `GATEX_PORT` | `8000` | Bind port |
| `GATEX_LOG_LEVEL` | `INFO` | Logging level (`INFO`, `DEBUG`, `WARNING`) |
| `GATEX_KEY_PEPPER` | `dev-only-...` | HMAC secret pepper for API key hashing (change in prod) |
| `GATEX_ADMIN_TOKEN` | `dev-admin-...` | Token required in `X-Admin-Token` for `/admin/*` |
| `GATEX_KEY_CACHE_TTL_SECONDS` | `5` | In-memory API key cache TTL |
| `GATEX_DEFAULT_RATE_LIMIT_PER_MINUTE` | `100` | Default per-key, per-route quota |
| `GATEX_UPSTREAM_TIMEOUT_SECONDS` | `5.0` | Default upstream request timeout |
| `GATEX_HEALTH_PROBE_INTERVAL_SECONDS` | `10.0` | Interval between upstream health probes |
| `GATEX_CIRCUIT_FAILURE_THRESHOLD` | `5` | Consecutive failures before opening circuit |
| `GATEX_CIRCUIT_COOLDOWN_SECONDS` | `30.0` | Cooldown before `HALF_OPEN` probe |
| `GATEX_MAX_REQUEST_BODY_BYTES` | `10485760` | Max request payload size (10 MiB) |
| `GATEX_MAX_CONCURRENT_UPSTREAM_CONNECTIONS` | `200` | Shared HTTPX connection pool limit |
| `GATEX_REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL |
| `GATEX_DATABASE_URL` | `postgresql://gatex:gatex@localhost:5432/gatex` | PostgreSQL connection URL |
| `GATEX_ALLOWED_UPSTREAM_HOSTS` | `localhost,127.0.0.1,demo-service-1,demo-service-2,demo-service-3` | SSRF host allowlist |

## Docker Compose Stack

`docker-compose.yml` provisions:
- `gatex`: GateX API Gateway on port `8000`
- `redis`: Redis 7 Alpine on port `6379`
- `postgres`: PostgreSQL 16 Alpine on port `5432`
- `demo-service-1`, `demo-service-2`, `demo-service-3`: 3 demo backend replicas
- `prometheus`: Scraping `gatex:8000/metrics` every 10s (port `9090`)
- `grafana`: Visualization UI on port `3000` (default login `admin`/`admin`)
- `nginx` (optional `edge` profile): Reverse proxy on port `80`

Start the stack:

```bash
docker compose up --build -d
```

## Local Development (Without Docker)

1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -e ".[dev]"
   ```
2. Run the unit & integration tests (uses in-process ASGI transports and `FakeAsyncRedis`):
   ```powershell
   pytest -v
   ```

