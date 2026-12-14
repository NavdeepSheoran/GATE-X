# GateX — Self-Hosted HTTP API Gateway

GateX is a self-hosted HTTP API gateway implemented in Python (FastAPI + HTTPX + Redis) providing a single controlled entry point to backend services with routing, authentication, rate limiting, load balancing, circuit breaking, and observability.

## Project Structure

```text
GATE-X/
├── GateX_PRD.md                 # Original Product Requirements Document
├── pyproject.toml               # Python package & tool configuration
├── .env.example                 # Environment variable template
├── Dockerfile                   # GateX gateway container image
├── docker-compose.yml           # Full local stack (GateX, Redis, Postgres, 3x Demo, Prometheus, Grafana)
├── src/gatex/                   # Gateway source package
│   ├── main.py                  # FastAPI entrypoint & proxy pipeline
│   ├── config.py                # Pydantic settings & PRD defaults
│   ├── core/                    # Logging, security, exceptions
│   ├── models/                  # Domain models & Pydantic schemas
│   ├── routing/                 # Prefix matcher & load balancers
│   ├── resilience/              # Circuit breaker, health probes, Redis rate limiter
│   ├── proxy/                   # Shared async HTTPX proxy client
│   ├── admin/                   # Control plane API & versioned config store
│   └── observability/           # Prometheus metrics
├── demo_service/                # Demo backend replica with /health, /slow, /fail
├── infra/                       # NGINX & Prometheus configurations
├── tests/                       # Unit & integration test suites
└── docs/                        # Detailed system documentation
```

## Quick Start (Local Python)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest
```

To run the gateway and a demo service locally:

```powershell
uvicorn demo_service.app:app --port 8001
uvicorn gatex.main:app --port 8000 --reload
```

## Quick Start (Docker Compose)

```bash
docker compose up --build
```

Include the optional NGINX edge proxy with:

```bash
docker compose --profile edge up --build
```

## Documentation Index

| Document | Description |
| --- | --- |
| [01-architecture.md](docs/01-architecture.md) | System architecture, data ownership, request lifecycle, and failure policy |
| [02-api-contract.md](docs/02-api-contract.md) | Public proxy routes, Admin Control Plane API, health, metrics, and error codes |
| [03-security-and-auth.md](docs/03-security-and-auth.md) | API key lifecycle, HMAC hashing, scopes, SSRF prevention, and log redaction |
| [04-traffic-and-resilience.md](docs/04-traffic-and-resilience.md) | Prefix routing, load balancing, Redis fixed-window quotas, circuit breakers, and probes |
| [05-configuration-and-deployment.md](docs/05-configuration-and-deployment.md) | Environment variables, defaults, Docker Compose, NGINX, Prometheus, and Grafana |
| [06-testing-and-benchmarks.md](docs/06-testing-and-benchmarks.md) | Unit/integration test guide, concurrency verification, and Locust benchmark plan |
| [07-roadmap-and-decisions.md](docs/07-roadmap-and-decisions.md) | Release scope (P0/P1/P2), 7-week milestones, risks, and open decisions |

