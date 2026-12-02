# Deployment

Docker is the only supported way to run DocuTask Agent in production. The image
(`Dockerfile`) has three roles, chosen by the first argument or `ROLE`:

| Role | Runs | Use |
|---|---|---|
| `web` (default) | `alembic upgrade head`, then uvicorn on `$PORT` (7860) | API + UI |
| `worker` | Celery extraction worker | background jobs |
| `all-in-one` | Redis, worker and web in one container | single-container hosts (Hugging Face Spaces) |

Image defaults are production-safe: `ENVIRONMENT=production` (so startup fails unless
`JWT_SECRET` is a real secret of at least 32 bytes) and
`DATABASE_URL=sqlite+aiosqlite:////app/storage/docutask.db` (a directory the non-root app user
owns). The entrypoint creates the SQLite directory and stops with a clear message if it is not
writable. `tooling/docker_smoke.sh` checks all of this in CI.

## Client IPs behind a platform proxy

Rate limits are per client IP. Behind a platform's reverse proxy, every request reaches the
container from the proxy's address. Unless that address is trusted, all users share one rate-limit
bucket, login limits included.

Two settings control this. Set both to the same ranges:

| Variable | Read by | Effect |
|---|---|---|
| `FORWARDED_ALLOW_IPS` | uvicorn (`--proxy-headers`, web and all-in-one roles) | which peers may set the client address via `X-Forwarded-For` |
| `TRUSTED_PROXIES` | the app's rate limiter | which peers' `X-Forwarded-For` is used; the right-most hop that is *not* a trusted proxy becomes the client IP |

The left-most `X-Forwarded-For` values are written by the client and are never used.

### Platform findings

Neither platform publishes the address its proxy connects from, or how it sets `X-Forwarded-For`.
Checked 2026-12-02:

- **Render** ([web services](https://render.com/docs/web-services), [inbound IP rules](https://render.com/docs/inbound-ip-rules)):
  says its load balancer terminates TLS and forwards to the service port, and documents no
  proxy range or forwarded headers.
- **Hugging Face Spaces** ([Docker Spaces](https://huggingface.co/docs/hub/spaces-sdks-docker),
  [config reference](https://huggingface.co/docs/hub/spaces-config-reference)): documents no proxy
  range or forwarded headers.

So use the private ranges this traffic normally arrives from:

```
TRUSTED_PROXIES=10.0.0.0/8,172.16.0.0/12
FORWARDED_ALLOW_IPS=10.0.0.0/8,172.16.0.0/12
```

**Trade-off:** any peer inside those ranges is trusted to set `X-Forwarded-For`. From the public
internet a client cannot connect from a private address, so it cannot forge its rate-limit
identity. Something running inside the platform's private network could. On a single-service
deployment that is only the platform itself. Do not widen the ranges to `*`.

### Confirming the range on a live deployment

1. Set `LOG_CLIENT_ADDRESSES=true` and redeploy.
2. Make a few API requests from two different networks (for example, a laptop and a phone on
   mobile data).
3. In the platform logs, find lines like
   `Client address: peer='10.x.y.z' x_forwarded_for='203.0.113.5' resolved='203.0.113.5'`.
   - `peer` must fall inside `TRUSTED_PROXIES`.
   - `resolved` must differ between the two networks.
4. Set `LOG_CLIENT_ADDRESSES=false` again: the log contains client IPs.

Record what you observe in the table below.

| Platform | Observed peer range | Date | Verified by |
|---|---|---|---|
| Hugging Face Spaces | *not yet observed* | | |
| Render | *not yet observed* | | |

## Free public demo (single container)

The demo runs the image with `ROLE=all-in-one`: Redis, one Celery worker and the web server in
one container. It costs nothing:

- **Where:** a Render free web service, defined in `render.free.yaml`. Create a Blueprint with
  "Blueprint Path" = `render.free.yaml`. It sleeps after 15 minutes idle and has 512 MB RAM.
- **Not Hugging Face:** a free HF Space is not possible. As of 2026-12-03, creating a Docker Space
  on `cpu-basic` returns 402 with "hosting Gradio and Docker Spaces on free cpu-basic requires a
  PRO subscription". This app needs Docker (tesseract, Redis). The same setup works on a PRO Space,
  and `tooling/deploy_hf.sh` handles HF's binary-file rule.

Free hosts wipe the disk on every restart (and HF additionally allows outbound traffic only on
ports 80/443/8080, ruling out a free hosted Postgres). Persistence therefore goes over HTTPS to a
free S3-compatible bucket (Backblaze B2: 10 GB free, keys can be scoped to one bucket):

- **Uploads:** `STORAGE_BACKEND=s3`, under `documents/` in the bucket.
- **Database:** SQLite, continuously replicated by [Litestream](https://litestream.io) to
  `litestream/` in the same bucket (`LITESTREAM_REPLICA_URL`). On boot the entrypoint restores the
  latest replica before migrating. Smoke test E checks the restore.

**Settings** (`render.free.yaml` sets the fixed values; the rest are `sync: false` and entered in
the Render dashboard; on HF they go under Settings → Variables and secrets):

| Name | Kind | Value |
|---|---|---|
| `JWT_SECRET` | secret | fresh `openssl rand -hex 32` |
| `GEMINI_API_KEY` | secret | AI Studio key (free tier) |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | secret | B2 application key scoped to the bucket (keyID / applicationKey) |
| `ROLE` | variable | `all-in-one` |
| `ENVIRONMENT` | variable | `production` |
| `DEMO_MODE` | variable | `true` |
| `WORKER_CONCURRENCY` | variable | `1` |
| `TRUSTED_PROXIES`, `FORWARDED_ALLOW_IPS` | variable | `10.0.0.0/8,172.16.0.0/12` (confirm with `LOG_CLIENT_ADDRESSES`, see above) |
| `STORAGE_BACKEND` | variable | `s3` |
| `S3_BUCKET` | variable | bucket name |
| `S3_ENDPOINT_URL` | variable | `https://s3.<region>.backblazeb2.com` |
| `S3_REGION` | variable | `<region>`, e.g. `us-west-004` |
| `LITESTREAM_REPLICA_URL` | variable | `s3://<bucket>/litestream/docutask.db` |

**Deploying to Render:** Render builds from `main` on every push (auto-deploy).

**Deploying to an HF Space (PRO):** run `tooling/deploy_hf.sh [ref]` (default `main`). HF rejects binary files pushed
without LFS/Xet, so the script exports the ref with `git archive`, drops `evals/dataset/` and
`docs/assets/` (not used at runtime), refuses to continue if any other binary remains, and pushes
the result as one commit on top of the Space's history. That push is a fast-forward, never a force
push. `main` on GitHub stays plain git. It needs git credentials for huggingface.co
(`hf auth login --add-to-git-credential`).

## Render (`render.yaml`)

The Blueprint runs both services from the Docker image: `docutask-api` with `ROLE=web` and
`docutask-worker` with `ROLE=worker`. Alongside them are Postgres, a Key Value instance
(`type: keyvalue`; `redis` is a deprecated alias) and an S3-compatible bucket for uploads. The web
role applies migrations on start, so there is no `preDeployCommand`. Render's `/readyz` health
check passes only when tesseract, the Gemini key, Redis and the bucket are all reachable.

The role is set through `ROLE` rather than `dockerCommand`. Render documents `dockerCommand` as
"the command to run" without saying whether it replaces the image's `ENTRYPOINT`. If it does,
`entrypoint.sh` (migrations and role dispatch) would not run.

**Validation:** on 2026-12-02 the file validated against Render's JSON schema
(`https://render.com/schema/render.yaml.json`, draft 2020-12) with 0 errors. As a check that the
schema is strict, copies with `runtime: dockre` or an unknown service type each produced 2 errors.
The Render CLI (`render blueprints validate render.yaml`) was not installed, so it was not run.

## Gemini model and pricing check

`GEMINI_MODEL` defaults to `gemini-3.8-flash`, and cost estimates come from the dated table
`GEMINI_PRICING_USD_PER_1M` in `app/core/config.py`. Before deploying with a new key, or when
Google changes models, run:

```bash
GEMINI_API_KEY=... python tooling/check_gemini_model.py
```

It lists the models available to the key (`GET /v1beta/models`; no generation request, so no
quota used and no cost). It reports whether the configured model supports `generateContent` and
which models in the pricing table are not available to the key. Exit status: 0 = OK,
1 = configured model missing, 2 = no key or request failed. It is not run in CI.

Checked on 2026-12-02 against Google's published pages:

- [Models](https://aistudio.google.com/docs/models): `gemini-3.8-flash` is listed as Stable.
- [Pricing](https://aistudio.google.com/docs/pricing), paid tier, Standard, per 1M tokens:

  | Model | Input | Output |
  |---|---|---|
  | `gemini-3.8-flash` | $0.75 until 2026-12-31, then $1.50 | $3.75, then $7.50 |
  | `gemini-3.6-flash` | $0.75 until 2026-12-31, then $1.50 | $3.75, then $7.50 |
  | `gemini-3.5-flash-lite` | $0.30 | $2.50 |
  | `gemini-3.1-flash-lite` ([model page](https://aistudio.google.com/docs/models/gemini-3.1-flash-lite)) | $0.25 | $1.50 |

  The free tier is listed for all four. Google publishes the 2027-01-01 step for the 3.8 and 3.6
  Flash models ("$0.75 through December 31, 2026. $1.50 starting January 1, 2027"), so it stays
  in the table. No future change is announced for the two Flash-Lite models.

## Public demo guardrails (`DEMO_MODE=true`)

Turn this on for any public deployment that runs on your own Gemini key.

| Guardrail | Setting (default) | Behaviour |
|---|---|---|
| Per-user cap | `DEMO_DAILY_EXTRACTIONS_PER_USER` (10) | 429 `DEMO_LIMIT_REACHED` with `Retry-After` until midnight UTC |
| Global cap | `DEMO_DAILY_EXTRACTIONS_TOTAL` (200) | same; checked first, so a refused user keeps their own allowance |
| Upload size | `DEMO_MAX_UPLOAD_MB` (5) | lowers `MAX_UPLOAD_SIZE_MB`; never raises it |
| Retention | `DEMO_RETENTION_HOURS` (24) | hourly Celery beat task (inside the worker) deletes files, OCR text, extractions, jobs and review events; accounts are kept |
| UI notice | — | banner with the limits, retention, and "do not upload personal or sensitive documents" |

An extraction is charged when a job is created or retried, or when the synchronous extract endpoint
calls the model. Resubmitting an existing job and cached results are free. Counters live in
Redis, or in process memory if Redis is unreachable. With `DEMO_MODE=false` (the default) none of
this applies.
