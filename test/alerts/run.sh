#!/usr/bin/env bash
# Behaviour tests for the alert path. See docker-compose.yml for the rig and
# check_queries.py and
# check_alerts.py for the cases. Takes about half an
# hour, because it waits for real pending periods and intervals.
#
# Usage: test/alerts/run.sh     (requires a running Docker daemon and openssl)

set -euo pipefail

cd "$(dirname "$0")"
COMPOSE=(docker compose -f docker-compose.yml)

if ! docker version >/dev/null 2>&1; then
	echo "FATAL: Docker daemon is not reachable. Start Docker and retry." >&2
	exit 2
fi

TLS_DIR="$(mktemp -d)"
ALERTING_DIR="$(mktemp -d)"
# Invented. Any 32 hex digits do.
AGREGADO_INSTALL_ID=0123456789abcdef0123456789abcdef
export TLS_DIR ALERTING_DIR AGREGADO_INSTALL_ID

cleanup() {
	"${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
	rm -rf "$TLS_DIR" "$ALERTING_DIR"
}
trap cleanup EXIT

# Why a message wasn't sent is in Grafana's log and nowhere else.
trap '"${COMPOSE[@]}" logs --no-log-prefix grafana 2>/dev/null | grep -iE "level=(warn|error)|notif" | tail -n 60 >&2' ERR

checks() {
	"${COMPOSE[@]}" run --rm --no-deps checks "$@"
}

openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
	-subj "/CN=api.telegram.org" -addext "subjectAltName=DNS:api.telegram.org" \
	-keyout "$TLS_DIR/key.pem" -out "$TLS_DIR/cert.pem" 2>/dev/null
# Grafana doesn't run as root. The key protects nothing.
chmod 755 "$TLS_DIR"
chmod 644 "$TLS_DIR"/*

# As the deploy does it.
cp ../../grafana/provisioning/alerting/*.yml "$ALERTING_DIR"
../../grafana/write-install-ids.sh "$ALERTING_DIR"
chmod 755 "$ALERTING_DIR"
chmod 644 "$ALERTING_DIR"/*

"${COMPOSE[@]}" up -d loki grafana telegram

echo "Waiting for Loki and Grafana..."
if ! checks /check_alerts.py ready; then
	"${COMPOSE[@]}" logs loki grafana >&2
	exit 2
fi

echo "1. what the Evidence rules count, and when a heartbeat is missing"
checks /check_queries.py /examples

echo "2. one line per app, in each log format, and an app that writes Evidence"
checks /check_alerts.py fire

echo "3. heartbeats that are missing"
checks /check_alerts.py silence

echo "4. a burst, then Loki and Grafana restart, as in a deploy"
checks /check_alerts.py burst
sleep 90 # let a rule evaluation see the burst
"${COMPOSE[@]}" restart loki grafana >/dev/null
checks /check_alerts.py ready
checks /check_alerts.py quiet

echo "5. problems that end"
checks /check_alerts.py end
