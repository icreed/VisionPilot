# Deployment

Two shapes, same images. Neither has been run in this repository's sandbox (no Docker or cluster);
see docs/VERIFICATION.md for the steps to try them.

## PostgreSQL requires pgvector

Migration `e5a7c9d1f246` runs `CREATE EXTENSION IF NOT EXISTS vector`. Any Postgres you point
`DATABASE_URL` at (managed, Kubernetes or bundled) must have the pgvector extension available, and
the migration role must be allowed to create it. The bundled compose files use
`pgvector/pgvector:pg16`. Without the extension `alembic upgrade head` fails and rolls back.

## Compose (one host)

```
cp deploy/env.production.example .env.production   # fill in every value
docker compose -f docker-compose.prod.yml --env-file .env.production up -d --build
```

`migrate` runs `alembic upgrade head` once and `api`, `ingest` and `inference` wait for it.
Put a TLS proxy in front of `127.0.0.1:4000`, and use `/api/health/ready` as its health check.

## Kubernetes

```
kubectl apply -f deploy/k8s/namespace.yaml
kubectl -n visionpilot create secret generic visionpilot-secrets \
  --from-literal=DATABASE_URL=... --from-literal=REDIS_URL=... \
  --from-literal=JWT_SECRET=$(openssl rand -hex 32) \
  --from-literal=CREDENTIAL_ENCRYPTION_KEY=$(openssl rand -hex 32) \
  --from-literal=S3_ACCESS_KEY_ID=... --from-literal=S3_SECRET_ACCESS_KEY=... \
  --from-literal=METRICS_TOKEN=$(openssl rand -hex 24)
kubectl apply -f deploy/k8s/migrate-job.yaml   # wait for completion
kubectl apply -k deploy/k8s
```

Secrets are never in these manifests. Edit `configmap.yaml` for your domain, origins and proxy
networks, and pin image tags. The web app (Next.js) has no image here yet; deploy it separately.

## Probes

- API liveness `/api/health` has no dependencies, so a Redis or database blip does not restart pods.
- API readiness `/api/health/ready` checks the database and Redis and reports stream backlog.
- Workers have no HTTP port; a crash exits the process and the platform restarts it.
