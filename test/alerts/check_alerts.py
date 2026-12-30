"""End-to-end checks of the alert path. Run by run.sh.

Log lines go into a real Loki, and the assertions are about what arrives at
the Telegram stub. Everything between is the production provisioning.

    check_alerts.py ready   wait until Loki, Grafana and the stub answer
    check_alerts.py fire    push lines, expect one message per failing app
    check_alerts.py silence expect one message per missing heartbeat
    check_alerts.py burst   push 200 more lines for each failing app
    check_alerts.py quiet   expect nothing new until after group_interval
    check_alerts.py end     end some of the problems, expect one message for each
"""

import html
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

from check_queries import DELETE, expr

LOKI = os.environ["LOKI_URL"]
GRAFANA = os.environ["GRAFANA_URL"]
STUB = os.environ["STUB_URL"]
INSTALL = os.environ["AGREGADO_INSTALL_ID"]
READY_TIMEOUT = 180
# Longer than one evaluation (1m) plus group_wait (30s).
FIRE_TIMEOUT = 240
# Longer than the 3 minutes until article.enrich is missing, 5 minutes pending,
# one evaluation and group_wait.
SILENCE_TIMEOUT = 660
# Longer than what is left of the Outage's hour, plus group_interval.
END_TIMEOUT = 1500
# Longer than group_interval (5m): the first moment a duplicate could be sent.
QUIET_SECONDS = 360

# In every line, so that log text leaking into a message is caught.
MARKER = "do-not-forward-this"
ESC = "\x1b"

# app -> (alerts?, line). The formats are ones seen on the server or, where
# noted, the documented default of a common image.
CASES = {
    # The app logs a level.
    "json-upper": (True, '{"time":"2026-01-01T00:00:00Z","level":"ERROR","msg":"%s"}'),
    "json-lower": (True, '{"level":"error","ts":1.5,"msg":"%s"}'),
    "json-spaced": (True, '{"message": "%s", "level": "fatal"}'),
    "json-number": (True, '{"level":50,"msg":"%s"}'),
    "logfmt": (True, 'ts=2026-01-01T00:00:00Z level=error msg="%s"'),
    "logfmt-late": (True, 'msg="it said \\"level=info\\" %s" level=error'),
    # The app logs a lower level and only mentions errors.
    "json-info": (False, '{"level":"INFO","msg":"ERROR error %s"}'),
    "json-warn": (False, '{"level":"WARN","msg":"retry","err":"fatal error: %s"}'),
    "json-quoted": (False, '{"level":"INFO","msg":"got {\\"level\\":\\"error\\"} %s"}'),
    "json-number-info": (False, '{"level":30,"msg":"error %s"}'),
    "logfmt-info": (False, 'level=info query="{app=\\"x\\"} | level=error" msg="%s"'),
    "logfmt-warn": (False, 'level=WARN msg="error: %s"'),
    # The app has no level field, but puts a severity where one belongs.
    "postgres": (True, "2026-01-01 00:00:00.000 UTC [123] ERROR:  %s"),
    "postgres-fatal": (True, "2026-01-01 00:00:00.000 UTC [123] FATAL:  %s"),
    "rabbitmq": (True, "2026-01-01 00:00:00.000000+00:00 [error] <0.1.0> %s"),
    "winston": (True, "2026-01-01T00:00:00.000Z error \t[Connection] %s"),
    "tracing": (True, f"{ESC}[2m2026-01-01T00:00:00.000000Z{ESC}[0m {ESC}[31mERROR{ESC}[0m %s"),
    "nginx": (True, "2026/01/01 00:00:00 [error] 1#1: *1 %s"),
    "zerolog": (True, "2026-01-01T00:00:00Z ERR %s"),
    "python": (True, "2026-01-01 00:00:00,123 - app.jobs - ERROR - %s"),
    "python-basic": (True, "ERROR:app.jobs:%s"),
    "shell-tagged": (True, "[backup] ERROR: %s"),
    "pg-dump": (True, "pg_dump: error: %s"),
    "go-panic": (True, "panic: runtime error: %s"),
    # No level anywhere: the word alone is not enough.
    "text-prose": (False, "2026-01-01T00:00:00Z finished with 0 errors, last error %s"),
    "text-prose-start": (False, "Error handling enabled %s"),
    "text-access": (False, '192.0.2.1 "GET /error HTTP/1.1" 200 %s'),
    "text-access-404": (False, '2026/01/01 00:00:00 "GET /ERROR/level=error HTTP/1.1" 404 %s'),
    "postgres-log": (False, "2026-01-01 00:00:00.000 UTC [123] LOG:  statement: select 'ERROR: %s'"),
    # This stack's own containers, whatever they log.
    "alloy": (False, 'level=error msg="%s"'),
    "canary": (False, "2026-01-01T00:00:00Z ERROR %s"),
    "grafana": (False, 'logger=x level=error msg="%s"'),
    "loki": (False, 'level=error query="ERROR" msg="%s"'),
}
EXPECTED = {app for app, (alerts, _) in CASES.items() if alerts}



def record(msg, **group):
    return {
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - group.pop("ago", 0))),
        "level": "INFO" if group["kind"] == "heartbeat" else "ERROR",
        "msg": msg,
        "evidence": {
            "v": 1,
            "id": "5d1c0a4e8b7f42d69e03c1a7b25f8d64",
            "app": "agregado",
            "version": "3f9a1c07be52d48e6a0b9c13d7f5e82460ab1c9d",
            "install": INSTALL,
            "surface": "server",
        }
        | group,
    }


def error(**group):
    return record(MARKER, kind="error", code="shelf.load_failed", **group)


# What an app that writes Evidence logs. How each line is sorted is
# check_queries.py's to test. Here: what arrives in Telegram.
OUTAGE_AGO = 35 * 60  # so that it ends while the test runs
EVIDENCE = [
    # (container, compose project, seconds ago, line)
    *[("agregado-agregado-1", "agregado", OUTAGE_AGO, error(cause="dependency"))] * 50,
    ("agregado-bridge-admin-1", "agregado", OUTAGE_AGO, error(cause="dependency")),
    ("agregado-bridge-admin-1", "agregado", OUTAGE_AGO, error(cause="own")),
    ("agregado-dev-1", "agregado-dev", 0, error(cause="dependency", install="unset")),
    # The last enriched Article: 12 hours are over 3 minutes into the test.
    ("agregado-old-1", "agregado", 12 * 3600 - 180,
     record("enriched", kind="heartbeat", op="article.enrich", ago=12 * 3600 - 180)),
]
EXPECTED_ERRORS = {f"{app}: error" for app in EXPECTED} | {
    "agregado: outage",
    "agregado-dev-1: error",
}
FAULT = "agregado-bridge-admin-1: error"
# Digest and preferences never had a heartbeat, as before the first deploy.
EXPECTED_SILENCES = {
    "agregado: silence (article.enrich)",
    "agregado: silence (digest.build)",
    "agregado: silence (preferences.regenerate)",
}

failures = []


def check(ok, description, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {description}" + ("" if ok else f"  {detail}"))
    if not ok:
        failures.append(description)


def push(apps, copies):
    now = time.time_ns()
    push_streams(
        {
            "stream": {"container": app, "compose_service": app, "compose_project": "test"},
            "values": [
                [str(now - i * 1_000_000), CASES[app][1].replace("%s", f"{MARKER} {i}")]
                for i in range(copies)
            ],
        }
        for app in apps
    )


def push_evidence(lines):
    now = time.time_ns()
    push_streams(
        {
            "stream": {"container": container, "compose_service": "x", "compose_project": project},
            "values": [[str(now - ago * 10**9 + i), json.dumps(line)]],
        }
        for i, (container, project, ago, line) in enumerate(lines)
    )


def push_streams(streams):
    request = urllib.request.Request(
        f"{LOKI}/loki/api/v1/push",
        json.dumps({"streams": list(streams)}).encode(),
        {"Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=30).close()


def messages():
    context = ssl._create_unverified_context()  # the rig's own throwaway cert
    with urllib.request.urlopen(f"{STUB}/messages", context=context, timeout=10) as r:
        return json.load(r)


def headline(message):
    return html.unescape(re.sub("<.*?>", "", message["fields"]["text"])).strip().splitlines()[0]


def wait_for(headlines, timeout, after=0):
    """The messages after the first `after`, once these headlines have arrived."""
    deadline = time.time() + timeout
    while time.time() < deadline and not headlines <= {headline(m) for m in messages()[after:]}:
        time.sleep(5)
    time.sleep(20)  # room for anything unexpected in the same evaluation
    return messages()[after:]


def check_each_once(got, expected):
    headlines = [headline(m) for m in got]
    for line in sorted(expected):
        check(headlines.count(line) == 1, f"one message: {line}", f"got {headlines.count(line)}")


def query_of(message):
    """The query and start time its link opens in Explore, or None."""
    link = re.search(r'<a href="(https://grafana\.example\.com/explore\?[^"]+)"', message)
    if not link:
        return None
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(html.unescape(link[1])).query)
    pane = json.loads(query["panes"][0])["logs"]
    assert pane["datasource"] == "loki", pane
    return pane["queries"][0]["expr"], int(pane["range"]["from"]) / 1000


def check_private(got):
    text = json.dumps(got)
    check(MARKER not in text, "no log text is sent")
    check(INSTALL not in text, "no install ID is sent")


def ready():
    urls = [f"{LOKI}/ready", f"{GRAFANA}/api/health", f"{STUB}/messages"]
    context = ssl._create_unverified_context()
    deadline = time.time() + READY_TIMEOUT
    while urls and time.time() < deadline:
        try:
            urllib.request.urlopen(urls[0], context=context, timeout=5).close()
            urls.pop(0)
        except OSError:
            time.sleep(2)
    check(not urls, "the rig is up", urls)


def faults_alert():
    """Whether Intake isn't live yet (README "Faults of apps with Evidence")."""
    return DELETE in expr(lambda rule: rule["uid"] == "app-errors")


def fire():
    push(CASES, copies=1)
    push_evidence(EVIDENCE)
    expected = EXPECTED_ERRORS | ({FAULT} if faults_alert() else set())
    got = wait_for(expected, FIRE_TIMEOUT)
    check_each_once(got, expected)
    unexpected = {headline(m) for m in got} - expected
    check(not unexpected, "nothing else is sent", sorted(unexpected))
    if not got:
        return

    check(
        all(m["path"] == "/bottest-token/sendMessage" for m in got)
        and all(m["fields"]["chat_id"] == "-1001234567890" for m in got),
        "the token and chat ID come from the environment",
    )
    check_private(got)

    for title, query in [
        ("json-upper: error", '{container="json-upper"}'),
        ("agregado: outage", 'evidence_cause="dependency"'),
    ]:
        sample = next((m["fields"]["text"] for m in got if headline(m) == title), "")
        print(f"\n{sample}\n")
        check(re.search(r"Since \d+ \w+ \d\d:\d\d CES?T", sample), f"{title}: says since when")
        opens = query_of(sample)
        check(
            opens and query in opens[0] and 0 < time.time() - opens[1] < 7200,
            f"{title}: links to the logs around the start",
            opens,
        )


def silence():
    # Anything else in the stub was checked by fire(), or is wrong.
    got = [m for m in wait_for(EXPECTED_SILENCES, SILENCE_TIMEOUT) if headline(m) not in EXPECTED_ERRORS | {FAULT}]
    check_each_once(got, EXPECTED_SILENCES)
    unexpected = {headline(m) for m in got} - EXPECTED_SILENCES
    check(not unexpected, "nothing else is sent", sorted(unexpected))
    check_private(got)
    sample = next((m["fields"]["text"] for m in got if "digest.build" in headline(m)), "")
    print(f"\n{sample}\n")
    opens = query_of(sample)
    check(
        opens and 'evidence_op="digest.build"' in opens[0] and 80000 < time.time() - opens[1] < 90000,
        "the link opens the last day of that operation",
        opens,
    )


def end():
    before = len(messages())
    push_evidence(
        ("agregado-agregado-1", "agregado", 0, record("done", kind="heartbeat", op=op))
        for op in ["article.enrich", "digest.build"]
    )
    # The preferences stay silent, and the generic errors go on for an hour.
    over = {
        "agregado: outage, over",
        "agregado: silence (article.enrich), over",
        "agregado: silence (digest.build), over",
    } | ({f"{FAULT}, over"} if faults_alert() else set())
    got = wait_for(over, END_TIMEOUT, after=before)
    check_each_once(got, over)
    unexpected = {headline(m) for m in got} - over
    check(not unexpected, "nothing else is sent", sorted(unexpected))
    check_private(got)
    if got:
        print(f"\n{got[0]['fields']['text']}\n")


def quiet():
    before = len(messages())
    time.sleep(QUIET_SECONDS)
    after = messages()[before:]
    check(not after, "still one message per problem after group_interval", after)


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "ready":
        ready()
    elif command == "fire":
        fire()
    elif command == "silence":
        silence()
    elif command == "end":
        end()
    elif command == "burst":
        push(EXPECTED, copies=200)
    elif command == "quiet":
        quiet()
    sys.exit(1 if failures else 0)
