# Device broker (Mosquitto)

Self-hosted, one broker node, TLS only on 8883. Anonymous access is off. Each own relay device has
one credential and an ACL that lets it read its own `cmd` topic and write only its own `state`,
`ack`, `hb` and `lwt` topics. Only the platform user (`MQTT_USERNAME`) may publish to `cmd`.

## First run (development)

```sh
sh infra/mosquitto/gen-dev-certs.sh       # throwaway CA and server certificate
export MQTT_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
make mosquitto-config                     # writes infra/mosquitto/generated/{passwd,acl}
docker compose up -d mosquitto
```

Set `MQTT_URL=mqtts://localhost:8883`, `MQTT_PASSWORD` and `MQTT_CA_FILE=infra/mosquitto/certs/ca.crt`
for the API.

## When devices change

Mosquitto reads files, not the API database. The API keeps them current when the API replica that
can write this directory sets:

```sh
MQTT_SYNC_DIR=/path/to/infra/mosquitto/generated
MQTT_RELOAD_COMMAND='["docker","kill","-s","HUP","mosquitto"]'
MQTT_SYNC_RECONCILE_SECONDS=60
```

Claim, rotate and revoke mark the sync dirty; a sweep rewrites `passwd` and `acl` atomically,
checks them against the registry, and runs the reload command (an argument list, no shell). A
failed reload is retried on the next sweep. Without `MQTT_SYNC_DIR`, do it by hand: run
`make mosquitto-config` (writes and verifies the files) and then
`docker compose kill -s HUP mosquitto`. A revoked device has no hash in the database, so it
disappears from both files.

## Client certificates and live disconnect

Optional, behind `feature.device_client_certs`. Run `gen-dev-certs.sh` (also writes a device CA),
set `DEVICE_CA_CERT_FILE` and `DEVICE_CA_KEY_FILE`, run `make mosquitto-config` (writes
`generated/crl.pem`), copy `optional/device-certs.conf` to `conf.d/` and restart the broker.
Devices then connect on 8884 with a certificate whose CN is their id. Revoked serials are
in the CRL. Set `MQTT_DISCONNECT_COMMAND` (see `.env.example`) so revoke also closes the live
connection. None of this was run against a real broker in the sandbox.

## Several API replicas

Set `MQTT_SYNC_DIR` on every replica that can write the same `generated/` volume. A Redis lease
makes one of them sync at a time; see docs/SECURITY.md.

## Limits

`max_connections 5000`, 4 KB packets, 20 in-flight and 50 queued messages per client. Commands
are never queued for offline devices. Mosquitto has no clustering. When connection count or
availability needs outgrow it, move to EMQX with a database authenticator (see
docs/HARDWARE.md); the device protocol does not change.
