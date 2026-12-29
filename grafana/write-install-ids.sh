#!/usr/bin/env bash
# Puts the install IDs into the alert rules, in the directory given.
#
# Grafana doesn't expand environment variables in a rule's query, and the IDs
# are private, so they can't be committed. Every name ending in _INSTALL_ID in
# the rules must be set in the environment.
#
# Usage: grafana/write-install-ids.sh grafana/provisioning/alerting

set -euo pipefail

cd "$1"
names="$(grep -ohE '\b[A-Z][A-Z0-9_]*_INSTALL_ID\b' ./*.yml | sort -u || true)"
for name in $names; do
	if ! [[ "${!name:-}" =~ ^[0-9a-f]{32}$ ]]; then
		# Not the value: this ends up in the log of a public repo.
		echo "::error::$name must be 32 lower-case hex digits, the INSTALL_ID of that app"
		exit 1
	fi
done
for name in $names; do
	sed -i "s/\\b$name\\b/${!name}/g" ./*.yml
done
