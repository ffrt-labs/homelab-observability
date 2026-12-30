# homelab-observability

The observability stack for this home server. Five containers, one compose file, and
alerts that arrive without anyone having to go looking.

`SPEC.md` is the design of record, including its **Amendments** section. This README covers
running the thing.

## Scope

This repo owns exactly one thing: the observability stack. It does **not** own application
containers, the edge proxy, or backups — those live in their own repos and deploy
independently.

The governing constraint, shared with `homelab-edge`: **it must be possible to onboard an
application without touching that application's repository.** An app is onboarded by
existing. It emits structured JSON to stdout and knows nothing else exists — no push, no
agent, no SDK. That constraint is the design's best property, because it means this entire
collector can be replaced later without any application changing.

## What ships today

Tasks 1 and 2 of the [roadmap](SPEC.md#roadmap). Collection, search, the out-of-band alerts,
and a Telegram message when any container logs an error. For apps that write Evidence, also one
when something they depend on fails and one when a job doesn't run.

| Service | Role |
|---|---|
| **Alloy** | Reads container logs via Docker service discovery, ships them to Loki |
| **Loki** | Log store. Filesystem backend, 90-day retention, per-stream rate limits |
| **Grafana** | Query UI, at `grafana.<EDGE_BASE_DOMAIN>` behind Caddy, and alerts to Telegram |
| **evidence-proxy** | Gives Intake one app's [Evidence](#the-evidence-proxy), and nothing else, from Loki |
| **canary** | The dead-man's switch, and the disk, host-memory and Evidence proxy checks |

Not yet: Prometheus, container metrics, Docker events, and the alerts that need them. Those
are task 3.

## What an app writes

Every app writes structured JSON to stdout. An app that wants its failures and missing jobs
noticed also writes [Evidence](evidence/v1/README.md): log lines in a fixed, versioned
format, with a schema and examples to copy. [`evidence/heartbeats.json`](evidence/heartbeats.json)
says how often each job is expected to report.

## How it works

- **Collection is automatic and repo-free.** Alloy uses `discovery.docker`, so every
  container on the box is collected the moment it exists — no compose edits anywhere, and
  `docker logs` keeps working as the debugging tool of last resort. Pi-hole is excluded
  because it logs every DNS query on the network and would dwarf everything else combined;
  deleting one rule in `alloy/config.alloy` reverses that.
- **Three labels, and only three:** `container`, `compose_service`, `compose_project`.
  Labels are baked into chunks at write time, so the schema cannot be revised retroactively
  — the risk is deliberately taken toward under-labelling. Everything else is a line field,
  queried with `| json` at query time.
- **Retention is on.** Loki deletes nothing by default, so an unconfigured stack grows until
  the root filesystem is full — on a disk shared with Postgres, RabbitMQ and every app here.
  The compactor runs with `retention_enabled: true` at 90 days, and per-stream rate limits
  keep one crash-looping container from being absorbed.
- **Only Grafana is reachable,** and the Evidence proxy for Intake. Loki, Alloy and the canary sit on a private `observability`
  network. Single-binary Loki runs `auth_enabled: false`, so putting it on the shared `edge`
  network would give every application container an unauthenticated read API over every log
  line on the server.
- **Four inverted heartbeats.** The canary pings Healthchecks.io only while it can prove
  things are healthy; the *absence* of a ping is the alarm. All notify by **email**, not
  Telegram — if the failure is "the box lost internet", a Telegram alert that never arrives
  is worthless.

| Check | Pings only if | Proves |
|---|---|---|
| Pipeline | Loki reports > 0 lines in the last 5 minutes | containers → Docker socket → Alloy → Loki → query API |
| Disk | host disk usage is below 80% | the box is not about to take every app down at once |
| Memory | host `MemAvailable` is ≥ 10% of total | the box is not about to OOM-kill and thrash |
| Evidence | the Evidence proxy answers its fixed query and refuses another | Intake can read, and only what it should |

The disk and memory checks are both out-of-band for the same reason: a full disk or an
exhausted box degrades Loki, Prometheus and Grafana themselves, so neither condition can be
alerted on *through* the stack — the reporter is what breaks.

The pipeline check is deliberately not a naive heartbeat. A sidecar that curls a URL every
five minutes proves only that the box has power and the internet works — Alloy could be
silently crash-looping and it would ping happily forever.

The disk check applies the same suspicion to itself. It refuses to report on a filesystem
implausibly smaller than the host root it is supposed to be watching (`DISK_MIN_TOTAL_KB`,
default 10 GB) — because a lost or misdirected host mount otherwise yields a perfectly
valid, permanently healthy number. It fails closed and emails you instead.

The memory check reads `MemAvailable` from `/proc/meminfo` (not "used" — Linux fills free
RAM with reclaimable disk cache, so "used" reads ~90% on a healthy box). It is a *sustained
exhaustion* signal: a momentary spike during a deploy won't page you, because the 5-minute
interval against a 15-minute grace means memory must sit below the floor for roughly three
consecutive checks before Healthchecks.io alarms. The exact instant of an OOM kill is
caught instead by the container-down alert in task 3 — the two are complementary. Tune the
floor with `MEM_MIN_AVAIL_PCT` (default 10).

## The Evidence proxy

Intake reads [Evidence](evidence/v1/README.md) here, without access to Loki
([decision 18](SPEC.md#18-the-evidence-proxy)):

```
GET http://evidence-proxy:8080/evidence/agregado?start=<ns>&end=<ns>&limit=<n>
```

- All three parameters are required, once, in this order and with nothing else.
- `start` and `end` are Unix times in nanoseconds, 19 digits. `start` is included and `end`
  isn't. `end` is later than `start`, by 7 days at most.
- `limit` is 1 to 100.
- HTTP/1.1, no body, and only these request headers: `Host`, `Connection`, `User-Agent`,
  `Accept`, `Accept-Encoding`, `Accept-Language`, `Sec-Fetch-Mode`. `curl` and Node's `fetch`
  send no others by default.

The answer is Loki's JSON. `data.result` is a list of streams, each with its labels in
`stream` and its lines in `values` as `[timestamp, line]`, oldest first. No Evidence is a 200
with an empty list.

**To read a longer range,** merge the streams and sort by timestamp. If there are as many
lines as `limit`, ask again with `start` set to the last timestamp, and drop the lines you
already have. If a full page holds a single timestamp, that would repeat forever: raise
`limit`, and at 100 report it and go on from the next nanosecond.

| Status | Body | Meaning |
|---|---|---|
| 400 | `{"error":"bad_request"}` | Parameters, headers, body or HTTP version. If the request isn't valid HTTP, the body is HTML |
| 404 | `{"error":"not_found"}` | Any other path |
| 405 | `{"error":"method_not_allowed"}` | Anything but `GET` |
| 408 | `{"error":"request_timeout"}` | The request took over 5 seconds to arrive |
| 502 | `{"error":"loki_error"}` | Loki answered with an error |
| 503 | `{"error":"loki_unavailable"}` | Loki is down, or too many requests are waiting |
| 504 | `{"error":"loki_timeout"}` | No answer within 30 seconds. Lines far over 16 KiB can cause it: halve `limit` and try again |

### Joining from another compose project

```yaml
services:
  intake:
    networks: [evidence-read, outbound]   # outbound: a network of its own, not `edge`
networks:
  evidence-read:
    external: true
  outbound:
```

This repo creates `evidence-read`, so deploy it first. Don't create the network by hand or in
the other repo's workflow: it would lack the settings that close it. While Intake is attached,
`docker compose down` here can't remove the network. Stop Intake before a change to the
network's settings, and recreate it afterwards.

### Adding an app

1. The app writes Evidence. Find its `compose_project` and the `compose_service` of each
   container that does.
2. Add a line to `evidence-proxy/apps.map`: the path `/evidence/<app>`, a space, and the
   query. Name the services one by one, so that a database or a new container isn't included
   by accident, and copy the line filter as it is.
3. In `test/evidence-proxy/proxy_test.py`, add lines of the app and check that its path
   returns them, that `/evidence/agregado` doesn't, and the other way round.
4. Whoever is on `evidence-read` can then read that app's Evidence. Review the change with
   that in mind.
5. For its alerts, run `python3 grafana/evidence_alerts.py`. Then `python3 test/test_config.py`
   prints the block that `errors.yml` needs for the app, so that an Outage doesn't alert twice.
   Add the app's install ID as a secret, `<APP>_INSTALL_ID`, in both places of `deploy.yml` that
   name `AGREGADO_INSTALL_ID`.
6. Deploy the app first. Add its jobs to `evidence/heartbeats.json` only once each has
   reported, because a job that has never reported counts as missing at once.

## Telegram alerts

A container that logs an error sends one message, however many lines it logs:

```
agregado-agregado-1: error
Since 29 Dec 14:41 CET
Open in Grafana
```

It is sent again every 4 hours while errors continue. An hour after the last one, a final
message says it is over. Messages never hold log text
([decision 17](SPEC.md#17-the-error-alert-and-its-message)).

An app that writes [Evidence](evidence/v1/README.md) has two more
([decision 19](SPEC.md#19-outage-and-silence-alerts)):

| First line | Meaning | Ends |
|---|---|---|
| `agregado: outage` | Something the app depends on failed, or a setting is wrong (`cause` is `dependency`) | An hour after the last such error |
| `agregado: silence (digest.build)` | That job didn't report when `evidence/heartbeats.json` expects it | When it reports again |

An Outage is left out of the error alert, so it isn't reported twice.

### Faults of apps with Evidence

Intake has been live since 30 December 2026. It files their Faults and errors of unknown cause
as issues, so those don't alert here. Outages, Silences, invalid records, records from an
unknown install and the errors of apps without Evidence do.

If Intake is switched off for longer, put this line back as the last condition of the filter in
`grafana/provisioning/alerting/errors.yml`, after `or ev_cause!~"own|dependency|unknown"`:

```
or ev_cause!="dependency"
```

| File in `grafana/provisioning/alerting/` | Holds |
|---|---|
| `telegram.yml` | Contact point, message template, notification policy |
| `errors.yml` | The error alert, and how it decides that a line is an error |
| `evidence.yml` | The Outage and Silence alerts. Generated: run `python3 grafana/evidence_alerts.py` after changing `evidence/heartbeats.json` or `evidence-proxy/apps.map` |

The committed rules hold a name, `AGREGADO_INSTALL_ID`, where the deploy puts the app's
private install ID. After a `git pull` by hand, `docker compose up` alone would start rules
that match no install, and every Silence would alert. Run the deploy workflow instead, or
`AGREGADO_INSTALL_ID=... grafana/write-install-ids.sh grafana/provisioning/alerting` first.

- **To add an alert,** add a file with its rule. Give the rule the labels `app` and `kind`
  (`error`, `outage` or `silence`), and a `logs` annotation with the query the link should
  open. The policy and the message need no change. In labels, write `$$labels`, not `$labels`.
- **To mute an app for a while,** add a silence in Grafana with `app=<container>`. Silences
  live in the Grafana volume, so `down -v` ends them.
- **An app that alerts on something no one needs to look at** should log it at `WARN`
  ([decision 10](SPEC.md#10-the-v1-alert-set)).

## One-time setup

1. **Healthchecks.io** (free tier) — create **four** checks:
   - All: **Period 5 minutes, Grace 15 minutes**, notify by **email**.
   - Name them something like `homelab-log-pipeline`, `homelab-disk`, `homelab-memory` and
     `homelab-evidence-proxy`.
   - Copy each ping URL.
2. **A DNS record for Grafana.** Unlike the TLS cert (a wildcard), the DNS records on this
   box are per-app. Add an `A` record `grafana` → your server's LAN IP, **DNS only (grey
   cloud)** — the same record every other app already has.
3. **GitHub repo settings** → Settings → Secrets and variables → Actions:
   - **Variables**: `EDGE_BASE_DOMAIN` = your bare domain (must match `homelab-edge`).
   - **Secrets**: `GF_SECURITY_ADMIN_PASSWORD`, `HC_PING_URL_PIPELINE`, `HC_PING_URL_DISK`,
     `HC_PING_URL_MEMORY`, `HC_PING_URL_EVIDENCE`,
     `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (step 4), and `AGREGADO_INSTALL_ID`, the same
     value as Agregado's variable `INSTALL_ID`.

   > **Set `GF_SECURITY_ADMIN_PASSWORD` before the first deploy.** Grafana honours it only
   > when it initialises its database. Deploy once without it and the volume holds
   > `admin/admin` forever, while the compose file continues to show a strong password.
   > The deploy workflow refuses to start when it is blank, but the guard only helps if it
   > is in place before the first run. Recovery is `docker compose down -v`, which is safe
   > here — the Grafana volume is a disposable cache and Git is the source of truth.
4. **A Telegram bot.**
   - In Telegram, send `/newbot` to [@BotFather](https://t.me/BotFather) and answer its two
     questions. It replies with the bot token.
   - Open the new bot's chat and press **Start**. A bot can't write to you first.
   - Get the chat ID. This asks for the token without showing it or keeping it in the shell
     history, and prints the ID of each chat that has written to the bot:

     ```bash
     read -rs TOKEN && curl -s "https://api.telegram.org/bot$TOKEN/getUpdates" \
       | jq '.result[].message.chat | {id, type}'; unset TOKEN
     ```

     No output means the bot has received nothing in the last 24 hours: send it a message and
     run it again.
   - Save the two values as the secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
5. **Merge the `@grafana` route in `homelab-edge`.** Grafana publishes no host port; Caddy
   is the only way to reach it. That PR restarts Caddy for every app on the box, so do it
   once, deliberately.
6. Push to `main`.

## Verification

The Loki and Grafana images are distroless — no shell, no `curl` — so these run from the
canary container, which has both and sits on the same private network.

```bash
# Everything is up, and Loki reports ready
docker compose ps
docker compose exec canary curl -sf http://loki:3100/ready

# Retention is actually running — not merely spelled correctly in the config
docker compose logs loki | grep -i compactor
docker compose exec canary curl -s http://loki:3100/config | grep -E 'retention_enabled|retention_period'

# Lines are arriving, and every label is populated
docker compose exec canary sh -c \
  "curl -sG --data-urlencode 'query=sum by (container, compose_service, compose_project) (count_over_time({container=~\".+\"}[5m]))' \
   http://loki:3100/loki/api/v1/query"

# The Evidence proxy answers, and refuses a query of your own (expect 400)
docker compose exec canary sh -c 'n=$(date +%s); u="http://evidence-proxy:8080/evidence/agregado?start=$((n-3600))000000000&end=${n}000000000&limit=5"; \
  curl -s "$u"; echo; curl -s "$u&query=x"'

# The canary's own reasoning, including every NOT pinging path
docker compose logs canary

# Grafana is healthy and rejects the default credentials
docker compose exec canary curl -s http://grafana:3000/api/health
docker compose exec canary curl -s -o /dev/null -w '%{http_code}\n' \
  -u admin:admin http://grafana:3000/api/datasources     # expect 401

# From any LAN machine
curl -sk -o /dev/null -w '%{http_code}\n' https://grafana.<EDGE_BASE_DOMAIN>
```

### Exercising the alarm

The checks above confirm things work. Only this confirms that something *breaking* reaches
you — which is the only claim this repo actually makes. An unexercised dead-man's switch is
a comfortable green checkmark certifying nothing.

```bash
docker compose stop canary
# wait out the 15-minute grace period; the Healthchecks.io checks should
# go red and email you
docker compose start canary
```

### Exercising the Telegram alert

Run this on the server after a deploy. The container logs 200 errors and stays up long enough
to be collected:

```bash
docker run --rm --name telegram-test alpine sh -c \
  'for i in $(seq 200); do echo "{\"level\":\"ERROR\",\"msg\":\"alert test $i\"}"; done; sleep 60'
```

Expect exactly **one** message, `telegram-test: error`, within about three minutes, and a
second one saying it is over about an hour later. The link should open Explore on the test
lines. If nothing arrives, Grafana says why:

```bash
docker compose logs grafana | grep -E 'ngalert|telegram' | grep -E 'level=(warn|error)'
```

To see the 4-hour repeat, keep the container logging for over four hours: replace the command
with `while :; do echo "{\"level\":\"ERROR\",\"msg\":\"alert test\"}"; sleep 600; done`.

## Tests

The canary is the only bespoke code in the stack. Its test runs against a **real Loki**, with the ping URLs pointed at a stub that records

`test/test_config.py` checks that the deploy guard, the `.env` files, compose and the alerting
files agree with each other. It needs only Python and PyYAML.

`test/alerts/run.sh` runs the production alerting files in a real Grafana against a real Loki,
with a stub in place of Telegram. It checks which log lines alert, what the messages say, and
that a burst or a restart doesn't send a second one. For Evidence it also checks when a
heartbeat is missing, on the days the clocks change too, and that every error record, invalid
ones included, belongs to exactly one alert. It needs Docker and takes about half an hour.

The canary's test runs against a **real Loki**, with the ping URLs pointed at a stub that records
what it receives:

```bash
test/run-tests.sh      # requires a running Docker daemon
```

The same script tests the Evidence proxy, with its production configuration: what it returns,
about 80 requests it must refuse, and what a container on `evidence-read` can reach.
`python3 test/check-topology.py` checks the networks in the compose file. It needs a `.env`,
but no daemon.

Most canary cases assert that **no** ping is sent — on a silent pipeline, on an
unreachable Loki, and on a disk over threshold. That inversion is the point: a canary that
pings when it should not is strictly worse than no canary, because it converts an outage
into a reassurance.

All of these run on every pull request, alongside `docker compose config`, Alloy config
validation and shellcheck. Those PR jobs run on GitHub's runners, never on the self-hosted
one — that runner executes inside the LAN, and pull-request code has no business there.

The [Evidence format](evidence/v1/README.md) has a check of its own, which needs only Node:

```bash
cd test/evidence && npm ci --ignore-scripts && npm test
```

## Backups

None, deliberately. Telemetry is regenerable and time-decaying; the thing that must survive
a rebuild is the configuration, and that is in Git. **`docker compose down -v` on this repo
is a supported, non-destructive operation** — which cannot be said of any application's
Postgres. It also deletes the heartbeats, so each expected job alerts as silent until it next
reports.

## Known accepted risks

- **Whoever is on `evidence-read` can read Agregado's Evidence,** raw error text included. See
  [what a compromised Intake can still do](SPEC.md#18-the-evidence-proxy).
- **Alloy holds the Docker socket.** Mounted `:ro`, but socket access is root-equivalent on
  the host regardless: anything that can talk to the Docker API can start a privileged
  container. Mitigated by the read-only mount, an image pinned by digest, and never
  exposing Alloy's HTTP port. A `docker-socket-proxy` sidecar is the stricter option and a
  drop-in upgrade — deferred.
- **The canary holds a read-only host root mount**, so `df` measures the disk that matters.
  Accepted on the same grounds, and strictly less dangerous than the socket.
- **Loki runs `auth_enabled: false`**, acceptable only because of the network split above.
- **Rate limits can drop lines during a genuine incident** — exactly when logs matter most.
  A real cost, accepted because an unthrottled ingest path during that same incident is
  precisely how the disk fills.

## Why this exists

Four features across the homelab shipped and then silently never worked, each discovered by
accident weeks later. The tempting fix is "put all the logs in one searchable place", but
**search only helps someone who is already looking**, and the defining property of these
failures was that nobody was looking. So the goal is:

> Tell me when something broke, without my having to ask.

Search is the supporting capability that makes an alert actionable. It is not the
deliverable — and this repo alone is not yet the fix. A generic pipeline would not have
caught any of the four original failures: an RSS fetch returning zero articles emits no
error at all, it emits *silence*. Until at least one application is onboarded with a
business-level absence rule, this stack is a precondition for the fix. See
[Open Risk 2](SPEC.md#2-the-per-app-work-is-where-the-value-actually-lands).
