#!/bin/sh
# Development certificates only: a throwaway CA and a server certificate for localhost.
# Production uses a real CA. The device firmware embeds the CA certificate, not the server's.
set -eu
dir="$(dirname "$0")/certs"
mkdir -p "$dir"
cd "$dir"
if [ -f ca.crt ]; then
  echo "certs already exist in $dir"
  exit 0
fi
openssl req -x509 -newkey rsa:4096 -sha256 -days 365 -nodes \
  -keyout ca.key -out ca.crt -subj "/CN=VisionPilot Dev CA"
openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr \
  -subj "/CN=localhost"
printf "subjectAltName=DNS:localhost,DNS:mosquitto,IP:127.0.0.1\n" > san.cnf
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out server.crt -days 365 -sha256 -extfile san.cnf
rm -f server.csr san.cnf
# The broker container runs as an unprivileged user and must read the key.
chmod 644 server.key
echo "wrote development certificates to $dir"
