#!/usr/bin/env bash
# Behaviour tests for the canary and the Evidence proxy. See
# docker-compose.test.yml for the rig.
#
# Most canary cases assert that NO ping is sent. That inversion is the
# whole point: a canary that pings when it should not is strictly worse than
# no canary, because it converts an outage into a reassurance.
#
# Usage: test/run-tests.sh     (requires a running Docker daemon)

set -euo pipefail

cd "$(dirname "$0")"
COMPOSE=(docker compose -f docker-compose.test.yml)

if ! docker version >/dev/null 2>&1; then
	echo "FATAL: Docker daemon is not reachable. Start Docker and retry." >&2
	exit 2
fi

passed=0
failed=0

cleanup() {
	"${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

reset_stub() {
	"${COMPOSE[@]}" exec -T stub sh -c ': > /requests/log'
}

stub_log() {
	"${COMPOSE[@]}" exec -T stub cat /requests/log 2>/dev/null || true
}

# Runs one canary iteration with per-case environment overrides.
run_canary_once() {
	local env_args=()
	while [[ $# -gt 0 && "$1" == *=* ]]; do
		env_args+=(-e "$1")
		shift
	done
	# ${x[@]+"${x[@]}"} rather than "${x[@]}": under `set -u`, bash 3.2 (which
	# is what macOS ships) treats an empty array expansion as unbound.
	"${COMPOSE[@]}" run --rm --no-deps ${env_args[@]+"${env_args[@]}"} canary >/dev/null 2>&1 || true
}

push_lines() {
	local ts payload
	ts="$(($(date +%s) * 1000000000))"
	payload="{\"streams\":[{\"stream\":{\"container\":\"canary-test\"},\"values\":[[\"${ts}\",\"synthetic line from the canary test suite\"]]}]}"
	"${COMPOSE[@]}" run --rm --no-deps --entrypoint sh canary -c \
		"curl -sS -o /dev/null -X POST -H 'Content-Type: application/json' --data '${payload}' http://loki:3100/loki/api/v1/push" \
		>/dev/null 2>&1
	# Give Loki a moment to make the line queryable.
	sleep 3
}

pass() {
	echo "  PASS  $1"
	passed=$((passed + 1))
}

fail() {
	echo "  FAIL  $1"
	failed=$((failed + 1))
}

expect_ping() {
	local path="$1" desc="$2"
	if stub_log | grep -qF "$path"; then
		echo "  PASS  $desc"
		passed=$((passed + 1))
	else
		echo "  FAIL  $desc (expected a ping to $path, none arrived)"
		failed=$((failed + 1))
	fi
}

expect_no_ping() {
	local path="$1" desc="$2"
	if stub_log | grep -qF "$path"; then
		echo "  FAIL  $desc (a ping to $path arrived and should NOT have)"
		failed=$((failed + 1))
	else
		echo "  PASS  $desc"
		passed=$((passed + 1))
	fi
}

echo "Starting test rig (fresh Loki, empty stub)..."
"${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true

# Rebuild the canary image explicitly. `docker compose run` reuses whatever
# image already exists, so without this the suite silently tests a stale
# build and passes no matter what canary.sh says.
"${COMPOSE[@]}" build canary >/dev/null

"${COMPOSE[@]}" up -d loki stub evidence-proxy >/dev/null

# The Loki image is distroless, so it cannot carry a Docker healthcheck.
# Poll /ready from the canary image, which has curl.
echo "Waiting for Loki to become ready..."
# Single-quoted on purpose: this loop is evaluated inside the container, not here.
# shellcheck disable=SC2016
if ! "${COMPOSE[@]}" run --rm --no-deps --entrypoint sh canary -c \
	'for i in $(seq 1 90); do curl -sf http://loki:3100/ready >/dev/null 2>&1 && exit 0; sleep 2; done; exit 1' \
	>/dev/null 2>&1; then
	echo "FATAL: Loki did not become ready in time." >&2
	"${COMPOSE[@]}" logs loki >&2
	exit 2
fi
echo

# This case must run first, against a Loki that has never received anything.
echo "1. no log lines in the window"
reset_stub
run_canary_once
expect_no_ping "/ping/pipeline" "does not ping when the pipeline is silent"

echo "2. Loki unreachable"
reset_stub
run_canary_once "LOKI_URL=http://127.0.0.1:9999"
expect_no_ping "/ping/pipeline" "fails closed when Loki cannot be reached"

echo "3. disk usage above threshold"
reset_stub
run_canary_once "DISK_THRESHOLD_PCT=0"
expect_no_ping "/ping/disk" "does not ping when the disk is over threshold"

echo "4. disk usage below threshold"
reset_stub
run_canary_once "DISK_THRESHOLD_PCT=100"
expect_ping "/ping/disk" "pings when the disk is under threshold"

echo "5. disk mount smaller than the sanity floor"
reset_stub
run_canary_once "DISK_THRESHOLD_PCT=100" "DISK_MIN_TOTAL_KB=999999999999"
expect_no_ping "/ping/disk" "fails closed when measuring an implausibly small filesystem"

# MemAvailable is always < MemTotal, so avail% is always < 100 and always
# >= 0 — which makes these two thresholds deterministic without a fixture,
# the same trick the disk cases use.
echo "6. available memory above the floor"
reset_stub
run_canary_once "MEM_MIN_AVAIL_PCT=0"
expect_ping "/ping/memory" "pings when available memory is at or above the floor"

echo "7. available memory below the floor"
reset_stub
run_canary_once "MEM_MIN_AVAIL_PCT=100"
expect_no_ping "/ping/memory" "does not ping when available memory is below the floor"

echo "8. meminfo unreadable"
reset_stub
run_canary_once "MEMINFO_PATH=/nonexistent/meminfo"
expect_no_ping "/ping/memory" "fails closed when meminfo cannot be read"

echo "9. log lines present in the window"
reset_stub
push_lines
run_canary_once
expect_ping "/ping/pipeline" "pings when Loki reports recent lines"

echo "10. Evidence proxy in front of a working Loki"
reset_stub
run_canary_once
expect_ping "/ping/evidence" "pings when the Evidence proxy answers and refuses"

echo "11. Evidence proxy unreachable"
reset_stub
run_canary_once "EVIDENCE_PROXY_URL=http://127.0.0.1:9999"
expect_no_ping "/ping/evidence" "fails closed when the Evidence proxy cannot be reached"

echo "12. Evidence proxy that accepts a caller's own query"
reset_stub
run_canary_once "EVIDENCE_PROXY_URL=http://stub:8080/open"
expect_no_ping "/ping/evidence" "does not ping when the Evidence proxy refuses nothing"

# Two containers on purpose: the suite needs Loki to write its lines, and
# Intake must not be able to reach Loki at all.
echo "13. what gets through the Evidence proxy"
if "${COMPOSE[@]}" run --rm --no-deps proxy-test; then
	pass "answers only the fixed query"
else
	fail "answers only the fixed query (see above)"
fi

echo "14. what a container on evidence-read alone can reach"
if "${COMPOSE[@]}" run --rm --no-deps intake; then
	pass "reaches the Evidence proxy and not Loki, the stub or the internet"
else
	fail "reaches the Evidence proxy and not Loki, the stub or the internet (see above)"
fi

# Last, because it stops Loki.
echo "15. Evidence proxy with Loki down"
reset_stub
"${COMPOSE[@]}" stop loki >/dev/null 2>&1
run_canary_once
expect_no_ping "/ping/evidence" "does not ping when the Evidence proxy cannot reach Loki"

echo
echo "passed: $passed   failed: $failed"
[ "$failed" -eq 0 ]
