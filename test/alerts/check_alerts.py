"""End-to-end checks of the alert path. Run by run.sh.

Log lines go into a real Loki, and the assertions are about what arrives at
the Telegram stub. Everything between is the production provisioning.

    check_alerts.py ready   wait until Loki, Grafana and the stub answer
    check_alerts.py fire    push lines, expect one message per failing app
    check_alerts.py burst   push 200 more lines for each failing app
    check_alerts.py quiet   expect nothing new until after group_interval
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

LOKI = os.environ["LOKI_URL"]
GRAFANA = os.environ["GRAFANA_URL"]
STUB = os.environ["STUB_URL"]
READY_TIMEOUT = 180
# Longer than one evaluation (1m) plus group_wait (30s).
FIRE_TIMEOUT = 240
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

failures = []


def check(ok, description, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {description}" + ("" if ok else f"  {detail}"))
    if not ok:
        failures.append(description)


def push(apps, copies):
    now = time.time_ns()
    streams = [
        {
            "stream": {"container": app, "compose_service": app, "compose_project": "test"},
            "values": [
                [str(now - i * 1_000_000), CASES[app][1].replace("%s", f"{MARKER} {i}")]
                for i in range(copies)
            ],
        }
        for app in apps
    ]
    request = urllib.request.Request(
        f"{LOKI}/loki/api/v1/push",
        json.dumps({"streams": streams}).encode(),
        {"Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=30).close()


def messages():
    context = ssl._create_unverified_context()  # the rig's own throwaway cert
    with urllib.request.urlopen(f"{STUB}/messages", context=context, timeout=10) as r:
        return json.load(r)


def app_of(message):
    return html.unescape(re.sub("<.*?>", "", message["fields"]["text"])).split(":")[0]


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


def fire():
    push(CASES, copies=1)
    deadline = time.time() + FIRE_TIMEOUT
    while time.time() < deadline and {app_of(m) for m in messages()} < EXPECTED:
        time.sleep(5)
    time.sleep(20)  # room for anything unexpected in the same evaluation
    got = messages()
    apps = [app_of(m) for m in got]

    for app, (alerts, _) in CASES.items():
        check(
            apps.count(app) == int(alerts),
            f"{app}: {'one message' if alerts else 'no message'}",
            f"got {apps.count(app)}",
        )
    check(set(apps) <= set(CASES), "nothing else is sent", sorted(set(apps) - set(CASES)))
    if not got:
        return

    check(
        all(m["path"] == "/bottest-token/sendMessage" for m in got)
        and all(m["fields"]["chat_id"] == "-1001234567890" for m in got),
        "the token and chat ID come from the environment",
    )
    check(MARKER not in json.dumps(got), "no log text is sent")

    sample = next((m["fields"]["text"] for m in got if app_of(m) == "json-upper"), "")
    print("\n" + sample + "\n")
    check("json-upper: error" in sample, "a message names the app and the kind")
    check(re.search(r"Since \d+ \w+ \d\d:\d\d CES?T", sample), "a message says since when")
    link = re.search(r'<a href="(https://grafana\.example\.com/explore\?[^"]+)"', sample)
    check(link, "a message links to Grafana")
    if link:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(html.unescape(link[1])).query)
        pane = json.loads(query["panes"][0])["logs"]
        check(
            pane["datasource"] == "loki"
            and '{container="json-upper"}' in pane["queries"][0]["expr"]
            and 0 < time.time() - int(pane["range"]["from"]) / 1000 < 7200,
            "the link opens that app's logs around the start",
            pane,
        )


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
    elif command == "burst":
        push(EXPECTED, copies=200)
    elif command == "quiet":
        quiet()
    sys.exit(1 if failures else 0)
