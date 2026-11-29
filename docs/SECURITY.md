# Security

Security is a design input, not a late phase. This document lists the threats and the controls. ARCHITECTURE.md section 8 (safety and legal constraints) still applies.

## Assets and threat actors

Assets: camera footage, credentials for cameras, user accounts, device control (physical actuation), billing, and model spend.

Actors: anonymous internet attackers, authenticated users attacking other tenants, compromised or stolen devices, a malicious insider, and automated abuse (credential stuffing, scraping, DoS).

## Authentication and authorization

- Passwords hashed with Argon2id (or bcrypt at minimum cost 12). Minimum length 10, breached-password check.
- Access tokens are short-lived (15 minutes). Refresh tokens rotate on use, and reuse of an old token revokes the family.
- Two-factor (TOTP) with hashed recovery codes. Admin roles require it.
- Roles are checked on the server on every request. The web UI hiding a control is never a control.
- Login, reset and invite endpoints have per-IP and per-account throttling and uniform responses to prevent user enumeration.

## Tenant isolation

- Every table that holds tenant data has `org_id`. Every query is scoped through a single dependency that supplies the org, so a missing filter is a code-review failure and a test failure.
- Cross-tenant tests: for each router, a user from org A requests an object id from org B and must get 404.
- Object storage keys are prefixed by org id. Signed URLs are short-lived and issued only after an authorization check.
- Admin impersonation is the only cross-tenant path and is audited (see ADMIN_AND_FLAGS.md).

## Cookie sessions and CSRF

- Refresh token in an httpOnly, Secure, SameSite=Lax cookie with `__Host-` prefix, path limited to the auth proxy.
- State-changing requests through the proxy require a CSRF token (double-submit with a header) and an Origin check.
- The access token is kept in memory only. No tokens in `localStorage` or `sessionStorage`.
- WebSocket and Socket.IO connections use one-time tickets with a 30 second life.

Implementation notes (phase 5, `feature.cookie_sessions` gates the ticket endpoint):

- Route handlers in `apps/web/src/app/api/session/{login,refresh,logout}` proxy to the API. The refresh token is set as `__Host-vp_rt` (httpOnly, Secure, SameSite=Lax, Path=/, no Domain). A second cookie `__Host-vp_csrf` holds the CSRF value. Both are httpOnly; the CSRF value is also returned in the JSON body of login and refresh so only same-origin script can send it back in `x-csrf-token`. The handlers reject a request whose `Origin` is not the app origin (`WEB_ORIGIN`, default the request origin) or whose `Sec-Fetch-Site` is not `same-origin`. Logout also needs the CSRF header. Refresh and login rely on Origin and SameSite, since a page reload has lost the in-memory CSRF value.
- The browser calls the API directly with `Authorization: Bearer` using an in-memory access token (15 minutes). `apps/web/src/lib/api.ts` holds it in a module variable. There is no `sessionStorage` or `localStorage` use in `apps/web/src`; the one non-secret value that used `localStorage` (the push subscription record id) moved to IndexedDB (`lib/idb-kv.ts`).
- `POST /api/auth/ws-ticket` returns a 30 second JWT (`aud=vp-ws`, so it is not accepted as a bearer token and a bearer token is not accepted as a ticket). The Socket.IO connect handler spends the ticket once, tracked by `jti` in the rate limiter backend (shared across replicas on Redis). The handler still accepts `auth.token` (an access token) for non-browser clients.
- Cookies are `Secure`, so plain `http://` origins other than localhost do not keep the session. Serve the web app over HTTPS.
- Known limit: the API rotates refresh tokens on every use. Two tabs that refresh at the same moment present the same cookie; the second is rejected and that tab is signed out. A short reuse grace window is not built.

## Account security

- Invite, password reset and email verification tokens are random 256 bit values sent by email as a URL fragment (`#token=`), so they reach neither server logs nor `Referer`. Only the SHA-256 is stored (`one_time_tokens`). Spending a token is one conditional `UPDATE ... WHERE used_at IS NULL AND expires_at > now`, so concurrent submissions cannot both win. A token only works for its own purpose. Lifetimes: invite 7 days, reset 30 minutes, verification 24 hours.
- Password reset answers every request the same way. It sends at most 3 mails per address per hour (limiter backend), and a mail failure does not change the response. A new request spends older open reset tokens. A completed reset revokes all refresh tokens, clears failed-login counters and marks the address verified. Response timing differs slightly between a known and an unknown address because only the known one writes a token; mail is sent after the response data is committed. Not measured.
- Passwords must be 12 to 72 bytes (bcrypt reads 72 bytes, so longer input is refused rather than truncated).
- Invites carry the role. Only an owner can invite an owner. Invites never grant a platform role. Accepting creates the user with a verified address. If the address is already registered the accept fails with the same generic message as an invalid token.
- Unverified accounts: with `feature.email_verification` on, creating or enabling an EMAIL, SMS, VOICE or PUSH trigger action returns 403 `email_unverified`. Accounts that existed before the migration have no `email_verified_at` and must verify once the flag is on.
- Two-factor: TOTP (RFC 6238, SHA-1, 6 digits, 30 second step, one step of drift) in `services/totp.py`. The secret is AES-256-GCM encrypted with `CREDENTIAL_ENCRYPTION_KEY`. Enrolment is not active until a confirming code is accepted. The last accepted time step is stored and advanced by a conditional UPDATE, so a code cannot be replayed. Ten 80 bit recovery codes are shown once and stored as SHA-256 hashes, each spendable once. Wrong second factors count toward the same login throttles as wrong passwords. With the flag on, OWNER, ADMIN and platform admin users who have not enrolled get 403 `two_factor_enrolment_required` from every route except `/auth/2fa/*`, `/auth/me`, `/auth/logout` and `/flags`, and they cannot disable it. A lost authenticator and lost recovery codes need an operator to clear the enrolment in the database (no admin UI for this yet).
- Turning `feature.two_factor` off stops asking enrolled users for a code at login; secrets and recovery codes stay stored.

## Rate limiting and abuse controls

- Redis token buckets per IP, per user, per API key and per org, with stricter buckets on auth, SMS and voice.
- Per-org quotas cap spend-bearing operations (VLM calls, SMS, voice) so a stolen account cannot create unbounded cost.
- Request body size limits, upload limits, and timeouts on all outbound calls.
- Reverse proxy or CDN in front for volumetric DoS. Connection limits on the MQTT broker.
- Webhook and push delivery have per-target backoff and a circuit breaker.

Implementation notes:

- The client IP is the socket peer. `X-Forwarded-For` is read only when the peer is inside `TRUSTED_PROXIES` (a JSON list of IPs or CIDRs), and then the rightmost address that is not a trusted proxy is used. Leave it empty when no proxy is in front.
- `RATE_LIMIT_BACKEND=redis` (default) shares limits across replicas through one atomic Lua script. Use `memory` only for single-replica development. A Redis outage denies auth routes (login answers 429 for everyone) and allows other routes. This is deliberate for login: failing open would leave credential stuffing unthrottled during an outage, and the password check alone is not a rate limit. Tested. Counter writes during an outage are dropped, so throttling resumes from a clean slate afterwards.
- Write limits bucket by access token only when it verifies; any other credential is bucketed by IP.
- Login throttling cannot be used by a third party to lock the owner out. Failed attempts are counted on keys built from the submitted email (hashed, whether or not the account exists, so answers never reveal registration): per client IP (`LOGIN_IP_FAIL_LIMIT` in `LOGIN_IP_FAIL_WINDOW_SECONDS`), and per account and IP with progressive waits (after `LOGIN_LOCKOUT_THRESHOLD` failures wait `LOGIN_LOCKOUT_BASE_SECONDS`, after twice as many 15 times that, after three times as many `LOGIN_LOCKOUT_MAX_SECONDS`). Other IPs' failures never touch a pair's key, so the owner on a different IP logs in normally. A throttled client gets 429 with `Retry-After`. `users.locked_until` is no longer enforced (the column is kept; admin unlock still clears it).
- Step-up hook: when failures against one account across all IPs reach `LOGIN_ACCOUNT_STEPUP_THRESHOLD`, login needs a `stepUpToken` checked by `app.state.step_up_verifier` (403 with `detail.code = "step_up_required"` otherwise). `LOGIN_STEPUP_PROVIDER=turnstile` with `LOGIN_STEPUP_SECRET` wires Cloudflare Turnstile (`app/services/stepup.py`). The web login form renders the Turnstile widget when `NEXT_PUBLIC_TURNSTILE_SITE_KEY` is set (it loads `challenges.cloudflare.com/turnstile/v0/api.js`, so allow that origin in any CSP) and sends the token as `stepUpToken`; without the site key it tells the user to contact an administrator. Set the site key whenever `LOGIN_STEPUP_PROVIDER=turnstile`. Not tried in a browser or against Turnstile. With no verifier, a client that has already failed for that account is refused and a client with a clean record can still try. Default posture (`LOGIN_STEPUP_PROVIDER=none`): there is no per-account ceiling across IPs. Each new address gets its own 5 free attempts, bounded only by the per-IP cap (30 per 15 minutes) and password hashing cost, so a botnet gets about one batch of guesses per address. This trades protection for no third-party lockout; use strong passwords and enable the step-up provider for exposed deployments. Counters live in the rate limiter backend, so use Redis in production. Not run against Turnstile or Redis from this repository.
- Device state reports are protected against replay by signature, the 120 second window (judged at the time the report was received: for state relayed by a connector, the connector-attested `receivedAt`, accepted up to 24 hours old and never from the future, so queued state survives an outage; the connector is authenticated and the replay record below still applies), and a per-device record of the newest accepted report (`devices.last_report_ts`, `last_report_sig`, updated by one conditional UPDATE so replicas agree). A report older than the newest accepted one, or an exact copy of it, is dropped. Two genuine reports in the same second are both accepted, so a copy of the earlier of two same-second reports can still pass for that one second. Acks are not tracked this way; a duplicate ack is ignored because the first outcome stands. A firmware sequence number would close the same-second case and is not built.
- Own relays and other physical devices default to `requiresConfirmation = true`. Creating or updating a device with it off needs `acknowledgeConfirmationOptOut: true` and writes a `device.confirmation_opted_out` audit entry. Devices created before this change keep their stored value.

## Input validation

- All request bodies are Pydantic models with explicit bounds. Unknown fields are rejected on write endpoints.
- SQL goes through SQLAlchemy with bound parameters only.
- Uploaded images are decoded and re-encoded, never served with a user-supplied content type.
- Output encoding in the web app relies on React escaping. No `dangerouslySetInnerHTML` with user data.

## SSRF protection

Applies to outbound webhooks, camera URLs entered by users, and connector-reachable URLs.

- Allow only `https` for webhooks (and `rtsp`/`rtsps`/`http` for cameras where the connector, not the cloud, does the connecting).
- Resolve the hostname, then reject loopback, link-local (including 169.254.169.254), private, multicast and reserved ranges, for both IPv4 and IPv6.
- Connect to the resolved IP and pin it, to block DNS rebinding. Re-validate on every redirect, or disable redirects.
- Fixed timeouts and response size caps. No credentials in URLs.
- Cloud-side RTSP fetching of user-supplied URLs is limited to public addresses. LAN cameras are reached only through the connector.

### MJPEG, HLS and browser camera sources

- `HTTP_MJPEG` and `HLS` URLs pass `resolve_public_url` (http and https only, no userinfo, every resolved address public) on create and on URL change. ffmpeg runs with `-protocol_whitelist http,https,tcp,tls,crypto`, so a playlist cannot pull `file:` entries.
- ffmpeg for `HTTP_MJPEG` and `HLS` runs through a loopback egress proxy inside the ingest process (`packages/core/visionpilot_core/egress_proxy.py`, passed as `-http_proxy`, plus the `http_proxy` and `https_proxy` environment of the child). The proxy resolves every target itself, refuses the connection unless every answer is public (private, loopback, link-local including 169.254.169.254, CGNAT, multicast, reserved, IPv4-mapped and 6to4 forms), and connects to the vetted IP, so redirects, HLS variant and segment URLs and DNS rebinding hit the same check at connect time. These kinds fail closed: `input_args` raises when no proxy is given. Tested with a fake resolver and a local origin, including a 302 to a private address and the pinned IP. Not verified: that the pinned ffmpeg build sends HLS segment and redirect fetches through `-http_proxy`.
- Deploy egress policy (required before enabling `feature.http_cameras`, and the control that covers an ffmpeg build that ignores the proxy option): the ingest workers must be unable to reach private, loopback and link-local ranges except Redis, object storage and MediaMTX. Example for a host firewall, applied to the ingest container network: allow the three internal destinations first, then `DROP` `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `100.64.0.0/10`, `127.0.0.0/8` and `fc00::/7`, `fe80::/10`. In Kubernetes use a NetworkPolicy with an `ipBlock` allow of `0.0.0.0/0` and the same ranges under `except`. No rule ships in `docker-compose.yml`, because plain compose cannot express it without host firewall access.
- The MediaMTX hook secret is read from the `X-Hook-Secret` header or the password of HTTP Basic auth. `docker-compose.yml` gives MediaMTX `http://mediamtx:<secret>@api:4000/api/media/auth`, which an HTTP client sends as an `Authorization: Basic` header, so the secret is not in the request line or the access log. The query string form (`?secret=`) is refused unless `MEDIAMTX_HOOK_ALLOW_QUERY_SECRET=true`; if enabled, `RedactionFilter` still redacts it from API logs, but proxies may not. Use a URL-safe secret (hex or base64url). Not verified against a real MediaMTX: that it sends the userinfo as Basic auth. If it does not, the hook answers 404 and browser cameras fail closed. Keep `/api/media/auth` on the internal network (deny it at the public reverse proxy) and rotate `MEDIAMTX_HOOK_SECRET` if logs leak. `MEDIAMTX_HOOK_SECRET`, `MEDIAMTX_READ_PASSWORD` and `MEDIAMTX_API_PASSWORD` must be empty or at least 32 characters, and wrong hook secrets are rate limited per source address.
- `TRUSTED_PROXIES` is empty by default, so `X-Forwarded-For` is ignored and the socket peer is the client address. Entries must be valid addresses or CIDRs, and `0.0.0.0/0` or `::/0` is refused at startup. Behind a TLS proxy, list the proxy address so the hook and heartbeat limiters see real client addresses. Unverified against a real MediaMTX.
- Voice caps are atomic. `voice_refusal` reserves a slot in the `voice_quota_counters` table with one conditional `UPDATE ... WHERE count < cap` per window (UTC hour and UTC month), in one transaction, so concurrent deliveries cannot exceed either cap and a refused monthly cap does not use an hourly slot. The hourly window is a fixed clock hour, not a rolling 60 minutes. A reserved slot is not refunded if the provider call then fails, which errs on the side of the cap. Tested with 12 concurrent callers on separate SQLite connections; row-lock behaviour on PostgreSQL was not run.
- Web Push endpoints must match `PUSH_ENDPOINT_HOST_SUFFIXES` (FCM, Mozilla, Apple, Windows by default).
- Browser camera publish tokens are random, stored as SHA-256, expire after 60 s and are consumed by one conditional UPDATE. The MediaMTX hook is authenticated by a shared secret sent in a header (404 otherwise), exempt from the shared write bucket, and limits failures per client address. Reads are allowed only for the ingest user over RTSP. Keep RTSP (8554) and the control API (9997) off the public network.
- ONVIF discovery returns only addresses whose host equals the datagram's sender, rejects DOCTYPE and ENTITY, and fetches nothing.
- ONVIF profile reads go through `safe_request` (public addresses only, http or https, no redirects, 256 KiB reply cap). The media service address and every stream URI must be on the camera's own host (a stream URI on another host is rewritten to the camera host), stream URIs must be rtsp or rtsps, userinfo is dropped, and DOCTYPE and ENTITY are refused. The password only appears as a WS-Security digest and is not logged, stored or returned. Plain http carries the rest of the exchange in the clear.
- Connection test: the URL passes `resolve_public_url` before any connection (no private, loopback, link-local or metadata addresses, no credentials in the URL itself, rtsp or http scheme for the source kind). Plain RTSP connects to the vetted IP. `http` and `https` kinds (MJPEG, HLS) run ffmpeg through the same loopback egress proxy as ingest (`-http_proxy` plus the `http_proxy` and `https_proxy` environment of the child, started per grab in the API process and closed after it), so redirects, playlist entries, segments and name rebinding hit the connect-time check. The earlier httpx pre-flight is removed because it could not bind what ffmpeg fetches next. Tested with stub ffmpeg and ffprobe programs that confirm the proxy arguments and that the real proxy refuses `169.254.169.254`. Not verified: that the pinned ffmpeg build sends every fetch through `-http_proxy` (the connect-time check does not cover a build that ignores it, and the API container has no egress policy), and credentials in the userinfo of an HTTP camera URL through the proxy. `rtsps` connects by name, so a DNS answer that changes between check and connect is a gap for that scheme. The subprocess gets an argument list and a protocol whitelist, never a shell. The credentials are on the ffmpeg command line for the duration of the grab, visible to other processes on the same host; run the API container without a shared PID namespace. Tool output is mapped to fixed messages because it can echo the URL. At most four grabs run at once per process, 10 per user per minute.
- Notifications: a user reads and writes only their own preferences and held alerts. Stored alert links are same-site paths only. Held alerts, pages and camera alerts carry `org_id` and are queried with it. The delivery gate only matches a target to a user of the same organisation.

### Webhook and push targets

Webhook action URLs and push subscription endpoints are user supplied. Both are sent through `safe_request` (see above): https only, every resolved address must be public, the connection goes to the vetted address, no redirects, capped response size. Push endpoints get a syntax and literal IP check when stored and the full check on each send. Subscription auth secrets are encrypted at rest, and the API never returns an endpoint or key after registration. The service worker caches no API data and accepts only same-origin paths from a push payload.

## Secrets handling

- Secrets come from environment or a secret manager, never from the repository or logs.
- Camera credentials and webhook secrets are encrypted at rest with an application key (`packages/core` crypto), with key rotation support through a key id on each ciphertext.
- API keys, invite tokens, reset tokens and recovery codes are stored hashed. They are displayed once.
- Log filters redact `Authorization`, cookies, and URL userinfo.

## Signed device commands

Commands to devices are never plain MQTT messages that anyone with broker access could forge.

- Envelope: `device_id`, `command_id`, `nonce`, `issued_at`, `expires_at`, `action`, `params`, `signature`.
- Signature: Ed25519 by a per-device platform key whose public key the device receives at claim (`feature.device_ed25519`), or HMAC-SHA256 with the per-device key (the original scheme, still the default and the fallback). The signature covers every field. A command with `alg` and `kid` is Ed25519 (or HMAC named by key id); `alg` and `kid` are inside the signed bytes, so neither can be stripped or swapped, and a legacy command without them keeps its exact bytes and signature.
- Key ids and downgrade: the device holds at most two keys per scheme and picks the key by `kid`. An unknown or retired id is `unknown_key`. Once a device has an Ed25519 public key it refuses HMAC commands (`downgrade`) for good, so a leaked shared key cannot force a downgrade. Mixed mode (both accepted) exists only until the device first receives an Ed25519 key.
- Key rotation over the signed channel (`feature.device_key_push`): the platform sends a `key.rotate` command signed with the key the device already trusts, never with the new one. A new HMAC key is sealed under the current key (HMAC-SHA256 keystream bound to the command nonce and key id, then the envelope signature authenticates it; the broker and a log reader see only the sealed value). An Ed25519 public key is not secret and is sent as is. The device keeps old and new until the first command signed with the new key arrives, and the platform keeps verifying both for the overlap (24 hours for HMAC) and promotes a pushed HMAC key only on a signed report that names it, so a lost command or ack cannot lock a device out. One rotation at a time per device; a rotation that is not confirmed within an hour can be redone. Key ids and states are visible to admins at `GET /api/devices/{id}/keys`; key material is never returned, logged or put in an audit row.
- The sealing is plain XOR with an HMAC keystream, adequate for one 32 byte key per nonce, not a general AEAD. A device that stores keys in plain NVS (current firmware) is no safer than before; use flash encryption on production units.
- The device rejects expired commands, commands with a nonce it has seen (it keeps a bounded recent-nonce window plus a monotonic counter), and any command with a bad signature.
- Commands are idempotent by `command_id`. A repeated command gets the same ack and no second actuation.
- The device sends an ack, then reports state. The cloud marks an action successful only after the reported state matches. A timeout is a failure, retried according to the action reliability rules (ARCHITECTURE.md section 7).
- The device layer enforces safety independently of the cloud: max on-time, auto-revert, manual override and rate limit (HARDWARE.md). A compromised cloud cannot hold a relay on forever.

## On-site connector

- Outbound only. The connector has no listen address, and the container publishes no ports.
- Registration: an admin creates the connector and gets a random token (SHA-256 stored, 24 hour expiry, single use through one conditional UPDATE). `/api/connectors/claim` returns the HMAC signing key once; it is stored AES-GCM encrypted and the API never returns it again. Claim is rate limited per client address and answers 404 for every invalid token.
- Heartbeat: signed with the connector key using the device protocol's canonical JSON and HMAC-SHA256. The timestamp must be within 120 s of the server clock and strictly newer than the last accepted one, so a captured heartbeat cannot be replayed. Bad signature, unknown id, revoked connector, stale and replayed heartbeats all answer one 401. The reply is signed too and carries the camera URLs (LAN addresses, possibly with credentials); the connector refuses an unsigned or foreign reply.
- Revoke wipes the key and is terminal. The signing key is HMAC, so it is a shared secret; the Ed25519 upgrade noted under signed device commands applies here too.
- Commands: the connector forwards a command only after `verify_command` with the device's own key (signature, device id, expiry, nonce). Unknown devices and failures are dropped. Commands are never queued, and the offline queue accepts device state only (topic leaf check plus a refusal of command-shaped payloads), so nothing replays after an outage.
- Relay: a failing mask hook drops the frame instead of uploading it unmasked. When `CONNECTOR_MASKS_FILE` is set, the main loop builds a polygon mask (black fill, normalised coordinates) and the connector refuses to start if OpenCV is missing. A camera with no entry in the file is passed through, so list every camera that needs a mask. The mask runs before motion selection and before anything is queued on disk, so neither the upload nor the offline frame queue holds an unmasked private zone. Masks are site local and never sent to the cloud. Not run against a real camera.
- The credential file on the site box is written with mode 0600. The connector API endpoints are not exercised against a live deployment.
- Command channel: the connector polls `POST /api/connectors/commands/poll` (signed, strictly increasing timestamp per endpoint, signed reply echoing the request timestamp). The cloud never connects to the site. Each queued command is the envelope already signed with the device key and expires after the command TTL. A poll marks commands delivered before returning them, so a command reaches the site at most once and is never replayed. The connector still runs `verify_command` with the device key before publishing locally, so a compromised channel cannot actuate a device. Expired commands are never returned and old rows are deleted on poll.
- State upload: `POST /api/connectors/state` takes a signed batch of at most 100 device messages. The API keeps an item only if its topic is in the connector's org and names a device with `connector_id` equal to that connector, then hands it to the normal device handler, which verifies the device's own signature and replay rules. A connector can relay device state but cannot forge it. Items for other devices are dropped silently.
- Frame upload: `POST /api/connectors/frames/{source_id}` carries the JPEG as the body and a signature header over connector id, camera id, timestamp, motion score and the SHA-256 of the body. The camera must be a `CONNECTOR` source assigned to that connector in the same org. Body size is capped at 2 MB while streaming, the file must parse as a JPEG (marker walk only, no decoder runs on the API), the clock skew limit is 120 s, and each signature is accepted once through a Redis `SET NX` (the request fails closed with 503 if Redis is down). Frames for cameras with no active trigger in schedule are not stored. Accepted frames follow the same path as ingest frames (candidate object key, `vp:candidates`).
- Offline queues: device state and selected frames are held in SQLite files (mode 0600) with a count and byte cap, oldest dropped first. Queued frames are signed when finally sent, so their capture time in the cloud is the send time. Commands are not queued.
- Not exercised: the endpoints against Postgres and Redis, a broker, BLE hardware, ffmpeg, a real camera.

## MQTT security

- TLS 1.2 or higher on every listener, no plaintext port exposed. Server certificate validated by the device against a pinned CA.
- One credential per device. Prefer client certificates, otherwise a long random password.
- Per-device ACLs: a device may subscribe only to `vp/{org}/{device}/cmd` and publish only to `vp/{org}/{device}/state`, `.../ack`, `.../hb`. No wildcards for devices. Only platform services can publish to command topics.
- Last will for presence. Retained messages only for state.
- Revoking a device removes its credential and ACL. Claim, rotate, issue-certificate and revoke mark the broker sync dirty, and a sweep (`broker-sync`, every 10 s) rewrites `passwd`, `acl` and `crl.pem` atomically, reads them back to check they match the registry, then runs `MQTT_RELOAD_COMMAND`. A reconcile pass every `MQTT_SYNC_RECONCILE_SECONDS` covers a missed nudge or a failed reload (which stays dirty and is retried). Chosen over an auth hook because a hook puts the API and database on every device connect, so a deploy or database blip would refuse the fleet. The signature check also means the platform ignores messages from a revoked device even while the broker still accepts its connection.
- Client certificates (`feature.device_client_certs`, off by default): `POST /api/devices/{id}/issue-certificate` signs an ECDSA P-256 certificate (CN = device id, 365 days, client auth) with the device CA (`DEVICE_CA_CERT_FILE`, `DEVICE_CA_KEY_FILE`, separate from the CA of the broker's server certificate). The certificate and private key are returned once. The database keeps only the SHA-256 fingerprint, serial and expiry (`mqtt_cert_*`), and the audit row `device.certificate_issued` records fingerprint and serial. A cert device has no password. The optional Mosquitto listener on 8884 (`infra/mosquitto/optional/device-certs.conf`) requires a client certificate and maps the CN to the username, so the per-device ACL applies. Reissue, rotate and revoke put the old serial into `devices.mqtt_revoked_cert_serials`, and the sync writes those serials to `crl.pem`, signed by the device CA (rebuilt when the set changes or two days before it expires). The API replica that runs the sync therefore needs read access to the device CA key; protect it like the signing key it is.
- Live disconnect (`feature.broker_live_disconnect`, off by default): a reload makes Mosquitto stop accepting the old credential on the next connect but does not drop an authenticated session. Revoke, rotate and certificate reissue set `devices.mqtt_disconnect_pending`. After the files are verified and the reload command succeeded, the sync calls the `BrokerControl` (`MQTT_DISCONNECT_COMMAND`, an argument list with `{client_id}` replaced, no shell, the id is validated first) for each pending device and clears the flag only when it returns success. A failure keeps the flag and the sync dirty, so the next pass, on any replica, retries. Without a command the revoked device stays connected until its next reconnect; its signed messages are still ignored. Choose the command for your broker: `mosquitto_ctrl ... dynsec disableClient {client_id}` needs the dynamic-security plugin and the client known to it, and EMQX has a kick API.
- Several API replicas can run the sync. Each pass takes the Redis lease `vp:lease:broker-sync` (60 s TTL, owner token, so an expired holder cannot release the next one's lease; `feature.broker_sync_lease` turns the lease off) and a Redis counter lets a claim, rotate or revoke on one replica wake the holder on another. The output is a pure function of the registry, files are replaced atomically and the reload runs only when content changed, so a repeated or overlapping pass is harmless. The sync directory must be one volume that every replica with `MQTT_SYNC_DIR` can write, or only replicas that can write it get the variable. If Redis is down, `announce` is skipped and the sync still runs on the next reconcile pass, but without a lease two replicas could write at once; the atomic replace keeps each file whole. Revoked serials carry the certificate expiry and are pruned a day after it, so the CRL does not grow without bound. `mqtt_disconnect_pending` is cleared only if `mqtt_disconnect_version` is unchanged since it was read, so a rotation that lands mid-sync is disconnected on the next pass. Not verified against a real broker: reload, CRL enforcement, the cert listener, and a live disconnect. See docs/VERIFICATION.md.

## Firmware signing and OTA

- Firmware images are signed offline with an Ed25519 key kept off the build server (hardware token or HSM). The device verifies the signature before switching boot partition. In this repository the platform signs the release manifest with `OTA_SIGNING_KEY` (an Ed25519 seed from a secret store, a different key from the command keys) and the device verifies the exact manifest text with the public key built in with `VP_OTA_PUBKEY`. The manifest binds the image hash and size, so the device checks the downloaded image against a signed value. Image signing for secure boot v2 is separate and hardware-side.
- ESP32 secure boot v2 and flash encryption are enabled on production units.
- Anti-rollback by a monotonic version counter. Dual partitions with automatic rollback if the new image does not confirm health.
- OTA manifests are fetched over TLS and also signed, so a compromised CDN cannot push an image.
- Staged rollout by percentage, with a kill switch flag.
- Release rules on the cloud (`feature.ota`, `kill.ota`): `version_code` strictly increases and the anti-rollback counter never decreases. A rollback is a new release that ships the older image under a higher number and halts the releases above it. An admin of an organisation can pin one of its own devices to a release (audited); releases themselves are platform data and are managed by platform staff only. The device decides again on its own (signature, counter, minimum version, rollout bucket, size, idle and safe) and rolls back to the confirmed image if the new one does not confirm health in 5 minutes or resets before confirming.

## Provisioning and factory reset

- BLE or temporary AP provisioning uses a per-device setup code printed on the unit, a short time window, and a pairing exchange that does not expose the Wi-Fi password over an unauthenticated channel.
- Factory reset (physical button hold) wipes credentials and Wi-Fi settings. The cloud side revokes the device record when the owner removes it.

## Audit log

Append-only table (no update or delete in application code, revoked at database level). Records auth events, role changes, flag changes, device commands, impersonation, exports, deletions and admin actions with actor, org, IP and request id. Large tables are partitioned by time (SCALABILITY.md).

## Dependency and supply chain

- Lockfiles committed. Dependabot or Renovate enabled.
- CI runs `pip-audit`, `pnpm audit`, a container scan (Trivy), and secret scanning.
- Pinned base images. Minimal runtime images, non-root user.
- Firmware dependencies are pinned and vendored for reproducible builds.

## HTTP headers and browser hardening

`Content-Security-Policy` (no inline scripts, nonces where required), `Strict-Transport-Security`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, `Permissions-Policy`, `frame-ancestors 'none'`. CORS allow-list of known origins only. The PWA service worker caches no authenticated API responses.

## Billing and quotas

- The processor webhook is a public route. It is behind `feature.billing`, limited by the global body size cap, and verifies `HMAC-SHA256("{t}.{raw body}")` with `BILLING_WEBHOOK_SECRET` using a constant-time compare before parsing anything. Timestamps more than 5 minutes off are refused, so a captured request cannot be replayed later. A bad or missing signature answers 400 with a fixed body and writes nothing.
- Idempotency is a unique `(provider, event_id)` row inserted before any state change. An event older than the newest one already applied is recorded and ignored, so a delayed delivery cannot move a plan backwards. Plan changes come only from webhooks; returning from checkout changes nothing.
- Checkout and portal need an admin role and a rate limit (10 per minute per user). Return URLs come from `BILLING_RETURN_URL`, never from the request.
- Quota errors name the metric, used and limit only. Overrides and plan edits are platform-admin only, need a reason, and write audit rows (`quota.override_set`, `quota.override_removed`, `plan.updated`, `billing.plan_changed`).
- The Redis keys `vp:quota-block:{org}:vlm_calls` let the inference worker skip Stage 3 without database access. Redis failing opens (the call proceeds), because losing detections is worse than a brief overshoot.

## Public API, webhooks and tenant data

- Public API keys are 256-bit random secrets. Only the SHA-256 and an 8 character prefix are stored; the lookup is by prefix and the hash is compared with `hmac.compare_digest` over every candidate. A malformed, unknown or revoked key answers the same 401. Keys carry scopes, are org-scoped on every query, and revocation takes effect on the next request. The full key appears once in the create response; the audit row holds only the prefix.
- Public routes are rate limited per key and per org (sliding window, 429 with `Retry-After`) when `feature.public_api_rate_limits` is on. A Redis failure fails open for these routes, as for other non-auth routes.
- Outbound webhook URLs must be HTTPS and pass `netguard` at creation and at every send (resolved IP pinned, no redirects, 8 second timeout, 64 KiB response cap). A blocked target fails the delivery at once. Signing secrets are AES-GCM sealed (they must be readable to sign), shown once, rotated with a 24 hour overlap. Payloads carry ids and the one-line summary, not media URLs. Receivers must check the timestamp (reject beyond 5 minutes) and compare signatures in constant time.
- Export packages sit under the org prefix, are readable only through a signed URL that lives minutes and is audited on issue, and expire after 7 days by default. Export never includes password hashes, token hashes, TOTP secrets, sealed secrets or encrypted camera URLs (any column with `hash`, `secret`, `encrypted`, `password`, `token` or `totp` in its name is dropped).
- Deletion needs the OWNER, the org slug and the owner's password (plus an authenticator or recovery code when the owner has two-factor enrolled), and is limited to 5 attempts an hour per user. Wrong codes on 2FA confirm, recovery-code regeneration and disable share a per-user throttle: 5 failures wait 5 minutes, 10 in an hour wait one hour. The audit tombstone keeps an opaque org id and the receipt id; every other audit row of the org (which holds IPs and user agents) is deleted. A legal hold blocks deletion and retention deletion.
- `GET /api/compliance/status` stays ungated by design. It requires a signed-in member, states fixed facts (audio and face recognition do not exist) and reports whether `feature.consent_notices` is on, which the UI needs in order to decide whether to show notices. It exposes no tenant data.
- Postgres CHECK constraints (migration `f8b0d2e4a678`) limit the phase 5 status, outcome, kind and purpose columns to the values the code writes. Added `NOT VALID` and then validated outside the migration transaction, so a populated table is not locked during the scan. Not yet run on Postgres.
- Privacy masks fail closed in ingest: a mask error drops the frame rather than passing the unmasked one.

## Monitoring and incident response

- Alerts on spikes in 401/403/429, failed signature verifications from devices, impersonation use, and unusual per-org cost.
- Incident process: detect, contain (revoke keys, disable flag, suspend tenant), eradicate, recover, notify. Breach notification windows are in COMPLIANCE.md (GDPR 72 hours).
- Keep a runbook for key compromise: rotate signing key (devices accept a key set with ids), rotate app encryption key, force reset of sessions.
- Run a post-incident review and add a regression test.
