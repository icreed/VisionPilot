# Device broker (Mosquitto)

Self-hosted, single node, TLS only on 8883. Anonymous access is off. Each own relay device has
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

Mosquitto reads files, not the API database. After a device is claimed, rotated or revoked, run
`make mosquitto-config` and then `docker compose kill -s HUP mosquitto`. A revoked device has no
hash in the database, so it disappears from both files.

## Limits

`max_connections 5000`, 4 KB packets, 20 in-flight and 50 queued messages per client. Commands
are never queued for offline devices. Mosquitto has no clustering. When connection count or
availability needs outgrow it, move to EMQX with a database authenticator (see
docs/HARDWARE.md); the device protocol does not change.
