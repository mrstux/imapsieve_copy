#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
docker run --rm --network none --platform linux/amd64 \
    --tmpfs /var/vmail:uid=5000,gid=5000,mode=0700 --tmpfs /var/lib/rspamd:mode=0755 \
    -v "$PWD:/repo:ro" -e COMPOSE_PROJECT_NAME=synthetic \
    --entrypoint /usr/bin/python3 ghcr.io/mailcow/dovecot:2.3.21.1-5 \
    -I /repo/tests/worker.py -v
