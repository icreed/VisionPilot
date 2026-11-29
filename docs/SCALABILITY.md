# Scalability

Target: 500k registered users, 300k active users. "Active" here means at least one login or device or camera interaction in 30 days. The numbers below are planning estimates built on stated assumptions. Replace them with measurements from the load tests.

## Assumptions

| Quantity | Value | Note |
|---|---|---|
| Registered users | 500,000 | |
| Active users (30 days) | 300,000 | |
| Peak concurrent web sessions | 10% of active = 30,000 | evening peak |
| Cameras per active user | 2 | 600,000 cameras |
| Own or third-party devices per active user | 0.5 | 150,000 devices |
| Uploaded motion-gated frames per camera per day | 180 | about 30 minutes of motion at 1 frame per 10 s |
| Share of frames reaching the VLM | 1% | the rest stop at the cheap cascade stages |
| Events per camera per day | 2 | |
| Device heartbeat | every 60 s | |
| Audit rows per active user per day | 10 | |
| Peak to average ratio | 5 | |

## Capacity math

- **Frame ingest.** 600k cameras x 180 = 108M frames/day, 1,250/s average, about 6,250/s at peak. At 100 KB per frame that is about 625 MB/s peak into object storage. Ingest workers are stateless and scale horizontally. Edge inference and privacy masking on the connector reduce this by cutting uploaded frames before they leave the site.
- **VLM calls.** 1% of 108M = 1.08M/day, about 12.5/s average, 62/s at peak. This is the main cost driver and is bounded per tenant by quotas.
- **Events.** 600k x 2 = 1.2M/day, 36M/month. At about 1 KB per row, 1.2 GB/day, 430 GB/year before indexes. Partitioning (below) keeps hot data small.
- **Audit log.** 3M rows/day, about 1.1B/year. Must be partitioned and archived.
- **Device state.** 150k devices at one heartbeat per minute = 2,500 messages/s. State rows are updated in place (one row per device), and history goes to a partitioned table only on change.
- **MQTT connections.** 150k persistent connections plus connectors. One tuned Mosquitto instance is single-threaded and is realistically good for tens of thousands of connections, so the 150k target needs the EMQX path below.
- **Web and Socket.IO.** 30k concurrent connections. Each API or Socket.IO node handles about 5k to 10k, so 6 to 8 nodes with headroom, behind a load balancer with sticky sessions or a Redis adapter.
- **Object storage.** 1.2M events x 3 frames x 100 KB = 360 GB/day promoted. With 14 day default retention that is about 5 TB steady state. Video clips are extra and plan limited.
- **Notifications.** If 1.2M events/day trigger on average 1.5 messages, 1.8M/day, 21/s average. SMS and voice are cost-gated. Voice caps use one counter row per org and window, claimed with a conditional UPDATE, so cost is one indexed write per call and old hourly rows are pruned on the way.
- **Camera health and alerts.** One health report per camera per 30 seconds: 10k cameras is about 330 messages/s and as many single-row `last_frame_at` updates, which is the first thing to move to a Redis liveness key if cameras grow past that (the stream is trimmed to 50k entries). The offline sweep runs every minute over `ix_camera_sources_liveness`, bounded to 200 rows per batch and 10 batches per tick, and records state even for organisations with the flag off so they cannot fill a batch. Escalation reads `ix_oncall_pages_due` (30 s, 100 per batch, claimed by conditional UPDATE), held alerts `ix_held_notifications_due` (1 min, 200 per batch). Preferences are one primary-key read per notified user; at 300k active users with a quiet-hours release at the same local time, the held sweep drains 200 per batch, so a large single time zone can take minutes to flush. Not load tested.
- **Ingest egress.** The egress proxy runs once per ingest process and serves HTTP_MJPEG and HLS sources only (512 concurrent connections, 60 s idle timeout). It relays bytes without parsing them, so it adds no decode cost, but it does add one hop for those sources.

## Pagination

Offset pagination is banned for lists that can grow. All list endpoints use keyset (cursor) pagination:

- Sort key is a stable, indexed tuple, for example `(created_at DESC, id DESC)`.
- Query: `WHERE (created_at, id) < (:c, :i) ORDER BY created_at DESC, id DESC LIMIT :n+1`.
- The response returns `items`, `next_cursor` (opaque, base64 of the last tuple plus a filter hash) and no total count by default. Counts, where needed, come from cached estimates.
- Default page size 50, maximum 200.
- Applies to events, audit log, devices, cameras, notifications, admin user lists, API keys, webhook deliveries, and search results.
- A shared helper in the API owns encoding, validation and the query clause so no router reinvents it.

## Indexes

- Composite indexes starting with `org_id` for every tenant table, matching the keyset sort, for example `(org_id, created_at DESC, id DESC)` on events.
- Partial indexes for hot states (devices online, actions pending).
- Unique indexes for idempotency keys (`command_id`, API key prefix).
- Review with `EXPLAIN` in the Postgres CI run. A slow-query log threshold of 200 ms feeds a weekly review.

## Database topology

- PostgreSQL primary with synchronous or near-synchronous standby for failover.
- **Read replicas** serve list and search endpoints, dashboards and admin views. Writes and read-your-own-write paths use the primary. Replica lag is exported as a metric and routes fall back to the primary above a threshold.
- **Connection pooling** with PgBouncer in transaction mode, sized so the total connections stay under the server limit.
- **Partitioning**, by time (monthly range) on `events`, `audit_log`, `device_state_history`, `usage_meter` and `webhook_deliveries`. Old partitions detach and archive to object storage as Parquet or compressed dumps. Retention is a partition drop, which avoids slow bulk deletes.
- Hash partitioning by `org_id` is a later option if a single partition becomes too hot.
- Vector search starts with pgvector on a replica. Move to a dedicated vector store if the index no longer fits memory.

## Redis and caching

- Known planning risks, unmeasured: relay dispatch holds a database session during a third-party HTTP call (up to 5 seconds), which can exhaust the pool under bursts, and the presence sweep (500 devices per 30 seconds) is too slow for a mass outage at 150k devices. Run a load test before raising the device target.
- Redis for rate-limit buckets, Socket.IO adapter, session tickets, trigger cache, feature-flag cache and job queues.
- Feature flags are cached per process for 30 seconds with Redis pub/sub invalidation.
- Cache keys include org id. Every cache entry has a TTL.
- Redis is deployed with replicas and Sentinel or a managed cluster. The system must degrade safely if Redis is down: rate limits fail closed on auth routes and open on reads, with an alert.

## Queue workers

- Heavy and slow work runs off the request path: VLM calls, notifications, webhook delivery, exports, deletions, embeddings, OTA rollout, evaluation runs.
- Separate queues and worker pools per class so a SMS provider outage cannot starve VLM work.
- At-least-once delivery with idempotency keys. Dead-letter queue and admin view.
- Autoscale on queue depth and age.

## Realtime and MQTT sizing

- **Socket.IO:** stateless nodes, Redis adapter (`REALTIME_REDIS_ADAPTER=true`, off by default, so a single node keeps in-memory rooms), room per org. Send small notifications and let clients fetch details by API.
- **Mosquitto first.** It is free, small and fine for the first thousands of devices. It is single-threaded and has no native clustering, so it caps out before the target.
- **Migration to EMQX** when connections pass roughly 20k to 30k or when HA is required. EMQX open source supports clustering to millions of connections, ACL by database or HTTP, and the same MQTT protocol, so device firmware does not change. Migration steps: run EMQX in parallel on a new hostname, point new devices at it, move auth and ACL logic to its HTTP or database authenticator, shift existing devices through a config update over the old broker, then retire Mosquitto.
- **Broker credential sync scales out on the API side.** Any number of API replicas can run the sync: a Redis lease (`vp:lease:broker-sync`) serialises passes, a change counter wakes the holder, and every pass is idempotent. Mosquitto itself is still one node, so the broker, not the sync, is what caps at tens of thousands of connections. The sync directory must be a volume all participating replicas can write.
- Topic design is already per device, which shards cleanly. Shared subscriptions let several backend consumers split the state topics.
- A backend bridge service consumes `state`, `ack` and `hb` and writes batched updates to Postgres. It never writes row by row at 2,500/s.

## Object storage lifecycle

- Prefix per org. `_candidates/` has a 1 day lifecycle rule. Promoted event media gets `expires_at` from the retention setting and a bucket rule as a backstop.
- Tiering: hot for 7 days, infrequent access for the rest of retention, delete at expiry.
- Thumbnails are generated at write time so lists never load full frames.
- Signed URLs through a CDN for playback.

## Per-tenant quotas

Quotas protect the platform and the margin. Limits on cameras, frame rate, VLM calls per day, SMS and voice per month, storage, API requests per minute and webhook deliveries. A noisy tenant is throttled, not allowed to degrade others. Fair-share scheduling on worker queues uses a per-org concurrency cap.

## Load test plan

Tooling: k6 for HTTP and WebSocket, a custom MQTT load generator (or `emqtt-bench`) for devices, a frame replay tool for ingest. Run against a production-like staging environment with Postgres, never SQLite.

Scripts live in `tools/loadtest/` (`run.py` for every scenario, `sessions.k6.js` for the HTTP one). The pass criteria below were fixed before any run and live in `tools/loadtest/criteria.json`, which the runner reads. A test checks that this table and the file agree. Change a number only with a written reason added here.

| Scenario (`run.py` name) | Pass criteria |
|---|---|
| `sessions`: login and list events with cursor paging | `concurrent_sessions` >= 30000, `list_events_p95_ms` <= 300, `error_rate` <= 0.001 |
| `ingest`: frames into `vp:candidates` | `frames_per_second` >= 6250 for `duration_seconds` >= 1800, `lost_frames` <= 0 |
| `mqtt`: heartbeats through the broker | `connections` >= 150000, `messages_per_second` >= 2500, `broker_latency_p99_ms` <= 200 |
| `command`: command, ack, state | `round_trip_p95_ms` <= 2000, `failed_commands` <= 0 |
| `burst`: event storm and regional recovery | `drain_seconds` <= 600, `lost_events` <= 0 |
| `webhooks`: receiver failing at least 10% of requests | `deliveries_per_second` >= 100, `delivered_eventually_ratio` >= 0.99, no duplicates beyond the retry policy |
| `soak`: 24 hours | `memory_growth_ratio` <= 1.1, `connection_growth_ratio` <= 1.05 (end versus start) |
| `failover`: kill one component at a time | database <= 120 s, Redis <= 60 s, API node <= 30 s, broker node <= 60 s to `/api/health/ready` ok; `lost_acknowledged_writes` <= 0 |

Tooling: k6 for HTTP, `run.py` for Redis, MQTT, webhooks, soak and failover (the MQTT scenario measures broker latency with synthetic `vp/loadtest/...` topics, so the broker ACL must allow them). One process cannot hold 150k connections, so run many load generators and sum their results. `run.py` exits non-zero when a criterion is missed or not measured. Metrics from `/metrics` (`feature.metrics`) show the bottleneck during a run. See `tools/loadtest/README.md`.

Each run records the result, bottleneck and the capacity numbers that replace the assumptions above. Pass criteria are set before the run.

## Rollout path

1. Single region, one primary, one replica, Mosquitto, up to 20k users.
2. Add replicas, partitions, worker autoscaling and EMQX cluster as measured load approaches the limits above.
3. Multi-region and enterprise isolation later.

## Implementation notes (FEAT-004)

- `app/pagination.py` signs cursors with HMAC (keyed from `JWT_SECRET`) and binds a filter hash. Admin lists return `{items, nextCursor}`.
- **Breaking API change:** `GET /api/sources`, `/api/triggers` and `/api/deliveries` now return `{items, nextCursor}` like every other list. They used to return a bare array with the cursor in the `X-Next-Cursor` header. The header is gone and no longer exposed through CORS. Clients must read `items` and pass `nextCursor` back as `cursor`. Pages default to 50 rows and cap at 200. The bundled web app was updated. `GET /api/deliveries/awaiting-confirmation` is still a bare array (a bounded queue).

## Metering and cost (phase 5)

- Few-shot examples add at most about 2,000 characters (roughly 500 tokens) to each Stage 3 prompt for a camera, metered as `fewshot_tokens`. The block is built by the API when it publishes the bundle, so workers do no extra queries per frame. The threshold offset costs one primary-key read per matched event when `feature.feedback_thresholds` is on; not load tested.

- Counting is batched. Each increment is a dict update (or `HINCRBY` with `METER_BUFFER=redis`); one flush per `METER_FLUSH_SECONDS` writes 500-row multi-row upserts. Database writes scale with distinct (org, metric, dimension) counters touched per interval, not with frames. At 300k active orgs, expect at most a few counters per active org per interval.
- `usage_meter` primary key is `(period, org_id, metric, dimension)`, so a quota check is a primary-key range read. On Postgres it is partitioned by month; a monthly job creates the next 14 partitions and a default partition catches stragglers. If the default partition already holds rows for a month being created, the job moves them (lock, copy to a temp table, delete, create partition, insert back) in one transaction; not yet run on Postgres. Drop or archive old partitions instead of deleting rows.
- Camera and storage gauges come from two grouped scans every 15 minutes. At 300k orgs that is a full scan of `camera_sources` and a join over `event_media`. Move it to a replica or a per-org incremental count if it shows up in load tests.
- `model_costs` gets one row per model call entry per published result. Index `(org_id, created_at)` serves the margin report. Raw rows are pruned daily past `COST_RETENTION_DAYS` in batches of 5000 until none are left or a 300 second budget is spent (the remainder goes on the next run). Not measured at production row rates. Monthly partitions would be the next step if deletes show in database load.
- Quota checks read one plan row, one override row and one usage range per metered operation. Add a short per-org cache before turning quotas on for the whole fleet if these show in profiles.

## Public API, export, deletion (phase 5)

- Webhook delivery is a table (`webhook_deliveries`) with `(status, next_attempt_at)` indexed. A 15 second sweep reads up to 100 due rows, at most 5 per endpoint by default (`WEBHOOK_ROWS_PER_ENDPOINT`, overridable per plan with `webhook_rows_per_sweep`, hard maximum 50, so a busy receiver on a larger plan drains at up to 200 per minute), and stops sending to an endpoint after its first failure in that sweep (the rest stay pending), so a dead receiver costs one timeout per sweep and cannot hold up other tenants. Auto-disable counts one failure per sweep for a dead endpoint, so it takes `WEBHOOK_DISABLE_AFTER_FAILURES` sweeps (15 s apart) to trip. A backlog for one healthy endpoint drains at 5 per sweep (20 per minute) per endpoint, which is a ceiling for a very busy single receiver. The sweep claims each due row with a conditional UPDATE that pushes `next_attempt_at` 2 minutes out (so replicas never double-send, and a crashed sender is retried), then sends. At 500k users the sweep stays small unless many orgs use webhooks; raise the batch or run more replicas then. The log is pruned daily in batches of 1000 after 30 days. Enqueue is one INSERT per matching endpoint per event, inside a separate short transaction after the event commits.
- API key lookup reads by `key_prefix` (indexed); `last_used_at` is written at most once a minute per key.
- Public API rate limits use the shared Redis sliding window, two keys per request (key and org). Lists use keyset pagination on indexed `(created_at, id)` or `(detected_at, id)`.
- Export streams events 1000 at a time into a spooled temp file (memory capped at 64 MiB, then disk) and reads media one object at a time. One export runs per org; the sweep takes five per tick. Media copying is capped by `EXPORT_MAX_MEDIA_BYTES`; the finished zip is uploaded with `put_file` (boto3 `upload_fileobj`, multipart) so it is never read into one bytes object. Exports run from the `run_exports` sweep inside whichever process runs sweeps. The existing split is `RUN_BACKGROUND_WORKERS`: run HTTP replicas with it `false` and a separate replica with it `true` so a large export (CPU for compression, disk for the spool) cannot starve request handling. No new deployment was added for this and the split has not been run here.
- Deletion walks every table with `org_id` in batches of 1000 primary keys and deletes event media objects in batches of 1000 (S3 limit). A large tenant takes many short transactions rather than one long one. The reaper query for expired media now joins `events` to skip held orgs; it is still bounded by `LIMIT 1000` and the `expires_at` index.
- Lowering retention rewrites `expires_at` for the org's media in batches of 1000 inside the request (at most 200 batches). A tenant with more than 200k media rows needs this moved to a background job.
- Masks add one small query to each trigger bundle publish and a polygon fill (and a Gaussian blur for blur masks) per sampled frame in ingest; measure on the target CPU.
- Ed25519 command signing (`feature.device_ed25519`) costs one signature per command on the API, tens of microseconds in the `cryptography` library, and nothing per report because devices still sign reports with HMAC. A report that names a key id (`kid`) is checked against one key; a report without one tries at most three. OTA offers read one indexed `firmware_releases` row and are not audited unless they offer something. Not load tested.

## Connector clips, discovery, tracing and egress (phase 6 gap closure)

- `connector_clips` has `(org_id, created_at, id)`, `event_id` and `expires_at` indexes. The retention sweep reads at most 1000 due clips per hourly run (the same bound as event media), so a very large backlog drains over several runs. Export pages clips by id in batches of 1000 and stops copying files at the media budget. At 500k users clips are the largest object class; keep the bucket lifecycle rule on `connector-clips/` as a backstop.
- `connector_discoveries` rows hold at most 256 addresses (a few tens of KB of JSON) and are pruned after a day. Each connector polls every 10 s by default (`CONNECTOR_DISCOVERY_POLL_INTERVAL_S`) only when discovery is enabled on it, behind a per-IP limit of 120 per minute; raise the interval for fleets of thousands of connectors.
- Tracing adds one `traceparent` field (about 55 bytes) to each Redis stream message while a span is active, and nothing when `OTEL_EXPORTER_OTLP_ENDPOINT` is unset. Spans are created per consumed message and per candidate frame; use the OpenTelemetry sampler (`OTEL_TRACES_SAMPLER=parentbased_traceidratio`) to cap volume at frame rates.
- The shared egress proxy is a stateless Deployment (2 replicas, 512 connections each). Connection tests are limited to 4 concurrent per API process and 10 per user per minute, so it is sized for bursts of onboarding, not steady load.

## Semantic search sizing (phase 6)

- A `hash` embedding is 256 floats, about 5 KB as JSON per event. 1 million events is roughly 5 GB, so on Postgres use the pgvector column (1 KB at 4 bytes per float plus overhead) and an HNSW or IVFFlat index per the real provider's dimension. Not built or load tested.
- Search scans at most the newest 5,000 (`MAX_SCAN`) embeddings of one organisation in Python. That is fine for small tenants and is the first thing to replace with an index scan at scale.
- Indexing runs every 5 minutes in bounded batches per organisation, only for organisations with the flag on, and is capped by the `embeddings` quota. A hosted provider adds per-token cost, which should be recorded in model usage before turning it on broadly.
- NL drafts are rate limited (20 per hour per organisation) and quota metered.

- The admin AI view reads one page of organizations, then three grouped queries limited to that page (`model_costs` and `event_embeddings` by `org_id` and month, feedback by user org, detectors by org). Each guarded AI request adds one org row read and, when a cap is set, two small sums. Cache the month total if request rates grow. Embedding cost per vector is the `EMBEDDING_COST_MICROS` setting and is only an estimate until a real provider reports usage.

## Evaluation harness sizing (phase 6)

- A set holds at most 200 items and a run judges them one by one inside the request. With the offline keyword judge that is milliseconds. A model-backed judge makes up to 200 calls per run, so move runs to a background job before enabling one broadly. Runs are limited to 30 per hour per organisation and counted as `eval_runs`.
- A stored run is one row with a small JSON metrics object (a few hundred bytes). Runs older than `EVAL_RUN_RETENTION_DAYS` are deleted by the daily prune. Sets, items and detectors are bounded per organisation (20 sets, 200 items per set, 20 detectors, 20 examples per label).

## Incidents and alarm forwarding sizing (phase 6)

- A timeline is built in memory from at most 50 events and the rows that hang off them (media, deliveries, commands, feedback, forwards), each fetched with an indexed `event_id IN (...)` query, then sorted and cut to one page. That is a handful of small queries per page and is fine at this bound. Raising the cap means moving to a database union with a keyset cursor.
- Summaries are one provider call each, rate limited (20 per hour per organisation) and quota metered (`incident_summaries`). The offline template provider is instant. A model provider adds one network call inside the request.
- The forward sweep runs every 15 seconds, takes at most 50 due rows, claims each with a conditional update (so two replicas never send the same row) and sends at most 5 at once. Forwards are human triggered, rate limited (30 per hour per organisation) and quota metered (`alarm_forwards`), so volume is low. Records and closed incidents are pruned daily (`ALARM_FORWARD_RETENTION_DAYS` 365, `INCIDENT_RETENTION_DAYS` 730).
