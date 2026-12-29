"""Checks what the Evidence rules count, at moments of our choosing.

Pushes lines with old timestamps into a real Loki and runs the provisioned
queries for set times, which a running Grafana can't do. Only `now` in the
queries is replaced. Run by run.sh.

    check_queries.py <evidence/v1/examples directory>

Needs a Loki that accepts old lines, and Grafana with its first password.
"""

import base64
import itertools
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

LOKI = os.environ["LOKI_URL"]
INSTALL = os.environ["AGREGADO_INSTALL_ID"]
GRAFANA = os.environ["GRAFANA_URL"]
DELETE = "# DELETE THIS LINE when Intake is live"

failures = []
streams = itertools.count()
unflushed = {}  # time -> containers


def check(ok, description, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {description}" + ("" if ok else f"  {detail}"))
    if not ok:
        failures.append(description)


def expr(find):
    """The query of the one rule that fits, as Grafana holds it."""
    request = urllib.request.Request(
        f"{GRAFANA}/api/v1/provisioning/alert-rules",
        headers={"Authorization": "Basic " + base64.b64encode(b"admin:admin").decode()},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        (rule,) = [r for r in json.load(response) if find(r)]
    return rule["data"][0]["model"]["expr"]


def nanoseconds(at):
    return int(datetime.fromisoformat(at).timestamp()) * 10**9


def push(line, at, **labels):
    # A container of its own, because Loki refuses lines much older than the
    # newest one of the same stream.
    stream = {
        "compose_project": "agregado",
        "compose_service": "agregado",
        "container": f"case-{next(streams)}",
    } | labels
    body = {"streams": [{"stream": stream, "values": [[str(nanoseconds(at)), line]]}]}
    request = urllib.request.Request(
        f"{LOKI}/loki/api/v1/push", json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    urllib.request.urlopen(request, timeout=30).close()
    unflushed.setdefault(at, []).append(stream["container"])
    return stream["container"]


def flush():
    """Waits until every pushed line can be found.

    Loki answers for older times from its store only, not from memory.
    """
    request = urllib.request.Request(f"{LOKI}/flush", b"", method="POST")
    urllib.request.urlopen(request, timeout=30).close()
    deadline = time.time() + 60
    for at, containers in unflushed.items():
        query = f'count(count_over_time({{container=~"{"|".join(containers)}"}}[1m]))'
        while run(query, nanoseconds(at) + 10**9) != {None: len(containers)}:
            if time.time() > deadline:
                sys.exit(f"Loki doesn't find the lines of {at}")
            time.sleep(0.2)
    unflushed.clear()


def run(query, at):
    """The query's result at that moment: {container or None: value}."""
    url = f"{LOKI}/loki/api/v1/query?" + urllib.parse.urlencode({"query": query, "time": at})
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            result = json.load(response)["data"]["result"]
    except urllib.error.HTTPError as error:
        sys.exit(f"{error.read().decode()}\n{query}")
    return {r["metric"].get("container"): float(r["value"][1]) for r in result}


def ask(query, at):
    """The same for a provisioned query, which may look at the clock."""
    if unflushed:
        flush()
    # `now` is a function of the template: replace it as a word, nowhere else.
    moment = f'(toDate "2006-01-02T15:04:05Z07:00" "{at}")'
    return run(re.sub(r"\bnow\.In\b", f"{moment}.In", query), nanoseconds(at))


def example(name, **group):
    line = json.loads((EXAMPLES / "record" / name).read_text())
    line["evidence"] |= {"app": "agregado", "install": INSTALL} | group
    return line


def heartbeat(op, at, **group):
    return example("valid/heartbeat.json", op=op, **group) | {"time": at}


# ---------------------------------------------------------------------------
# When a heartbeat is missing. Each case is far enough from the others that
# their lines don't count for each other.


def silences():
    def missing(op, at):
        value = ask(expr(lambda r: r["labels"].get("op") == op), at)
        assert list(value) == [None], value  # one number, whatever was logged
        return value[None] < 1

    def case(description, op, beats, moments):
        for at in beats:
            push(json.dumps(heartbeat(op, at)), at)
        for at, expected in moments.items():
            state = "missing" if expected else "not missing"
            check(missing(op, at) == expected, f"{description}: {state} at {at}")

    case(
        "no heartbeat was ever written, as before the first deploy",
        "digest.build",
        [],
        {"2026-01-05T08:30:00+01:00": True, "2026-01-05T09:00:01+01:00": True},
    )
    case(
        "one good day, then none",
        "digest.build",
        ["2026-01-13T08:00:03.120456789+01:00"],
        {
            "2026-01-13T08:59:00+01:00": False,
            "2026-01-13T09:00:01+01:00": False,
            "2026-01-14T07:59:00+01:00": False,
            "2026-01-14T08:59:59+01:00": False,
            "2026-01-14T09:00:00+01:00": False,
            "2026-01-14T09:00:01+01:00": True,
            "2026-01-15T08:59:00+01:00": True,
            "2026-01-15T09:00:01+01:00": True,
        },
    )
    case(
        "the last second allowed",
        "digest.build",
        ["2026-01-19T09:00:00+01:00"],
        {"2026-01-19T09:00:01+01:00": False},
    )
    case(
        "a run before the window",
        "digest.build",
        ["2026-01-23T07:59:59+01:00"],
        {"2026-01-23T09:00:01+01:00": True},
    )
    case(
        "a late run ends it, and doesn't count for the next day",
        "digest.build",
        ["2026-01-27T10:30:00+01:00"],
        {
            "2026-01-27T10:29:00+01:00": True,
            "2026-01-27T10:31:00+01:00": False,
            "2026-01-28T08:59:00+01:00": False,
            "2026-01-28T09:00:01+01:00": True,
        },
    )
    case(
        "an app that logs its time in UTC",
        "digest.build",
        ["2026-02-03T07:00:03Z"],
        {"2026-02-03T09:00:01+01:00": False},
    )
    # The clocks went forward on 29 March: 09:00 came 23 hours after 09:00.
    case(
        "the clocks go forward",
        "digest.build",
        ["2026-03-28T08:00:03+01:00"],
        {
            "2026-03-28T09:00:01+01:00": False,
            "2026-03-29T09:00:00+02:00": False,
            "2026-03-29T09:00:01+02:00": True,
        },
    )
    case(
        "the day after they went forward",
        "digest.build",
        ["2026-04-05T08:00:03+02:00"],
        {"2026-04-05T09:00:01+02:00": False, "2026-04-06T09:00:01+02:00": True},
    )
    # They went back on 25 October: 09:00 came 25 hours after 09:00.
    case(
        "the clocks go back",
        "digest.build",
        ["2026-10-24T08:00:03+02:00"],
        {
            "2026-10-25T08:00:00+01:00": False,
            "2026-10-25T09:00:00+01:00": False,
            "2026-10-25T09:00:01+01:00": True,
        },
    )
    case(
        "every 12 hours",
        "article.enrich",
        ["2026-05-10T03:00:00+02:00"],
        {
            "2026-05-10T14:59:00+02:00": False,
            "2026-05-10T15:00:01+02:00": True,
        },
    )

    at, later = "2026-06-10T08:00:03+02:00", "2026-06-10T09:00:01+02:00"
    without_id = heartbeat("digest.build", at)
    del without_id["evidence"]["id"]
    for description, line in {
        "an unset install": heartbeat("digest.build", at, install="unset"),
        "someone else's install": heartbeat("digest.build", at, install="f" * 32),
        "another operation": heartbeat("article.enrich", at),
        "another app": heartbeat("digest.build", at, app="bookshelf"),
        "an unknown version of the format": heartbeat("digest.build", at, v=2),
        "a code, which a heartbeat can't have": heartbeat("digest.build", at, code="digest.build_failed"),
        "no id": without_id,
        "a time that isn't one": heartbeat("digest.build", at) | {"time": "this morning"},
    }.items():
        push(json.dumps(line), at)
        check(missing("digest.build", later), f"a heartbeat with {description} doesn't count")
    push(json.dumps(heartbeat("digest.build", at))[:-3], at)
    # The record is whole and only the end of the line is gone, so it may count
    # or not. What matters is that the query survives it.
    missing("digest.build", later)
    push(json.dumps(heartbeat("digest.build", at)), at, compose_service="bridge-admin")
    check(not missing("digest.build", later), "a good one from any container of the app counts")


# ---------------------------------------------------------------------------
# Which alert an error line belongs to.


def errors():
    at, later = "2026-07-10T12:00:00+02:00", "2026-07-10T12:01:00+02:00"
    # line -> alerts while Faults still alert, and once Intake is live
    OUTAGE, ERROR, NONE = "outage", "error", None
    valid = "valid/error-dependency.json"
    cases = {
        "an Outage": (example(valid), OUTAGE, OUTAGE),
        "an Outage of the web page": (
            example("valid/error-from-web-page.json", cause="dependency"), OUTAGE, OUTAGE),
        "an Outage from an uncommitted build": (example(valid, version="unset"), OUTAGE, OUTAGE),
        "a Fault": (example("valid/error-own.json"), ERROR, NONE),
        "a crash": (example("valid/error-panic.json"), ERROR, NONE),
        "an unknown cause": (example(valid, cause="unknown"), ERROR, NONE),
        "an unset install": (example(valid, install="unset"), ERROR, ERROR),
        "someone else's install": (example(valid, install="f" * 32), ERROR, ERROR),
        "another app's record": (example(valid, app="bookshelf"), ERROR, ERROR),
        "an ERROR line without a record": ({"level": "ERROR", "msg": "x"}, ERROR, ERROR),
        "names beside the group": (
            {"level": "ERROR", "msg": "x", "evidence_kind": "error", "evidence_cause": "dependency"},
            ERROR, ERROR),
        "a heartbeat": (heartbeat("digest.build", at), NONE, NONE),
    }
    pushed = {name: push(json.dumps(line), at) for name, (line, *_) in cases.items()}

    # None of the format's own invalid examples may go unnoticed or alert twice.
    invalid = {}
    for path in sorted((EXAMPLES / "record/invalid").glob("*.json")):
        line = json.loads(path.read_text())
        if line.get("level") != "ERROR":
            continue
        group = line.get("evidence", {})
        for name, value in {"app": "agregado", "install": INSTALL, "cause": "dependency"}.items():
            # Leave alone whatever the example breaks.
            if name in group and path.stem not in (f"{name}-is-capitalized", "install-is-a-name", "unknown-cause"):
                group[name] = value
        invalid[path.stem] = push(json.dumps(line), at)
    assert len(invalid) > 20
    invalid["cut off"] = push(json.dumps(example(valid))[:-120], at)

    # The same line in a container of an app that doesn't write Evidence.
    stranger = push(json.dumps(example(valid)), at, compose_project="bookshelf")

    outage = expr(lambda r: r["labels"]["kind"] == "outage")
    generic = expr(lambda r: r["uid"] == "app-errors")
    queries = [("once Intake is live", generic, 2)]
    if DELETE in generic:
        # The comment and the line it is about.
        after_intake, removed = re.subn(rf"\n[^\n]*{DELETE}[^\n]*\n[^\n]*", "", generic)
        check(removed == 1, "one line stops the Fault alerts")
        queries = [("now", generic, 1), ("once Intake is live", after_intake, 2)]
    # Outages have one number for the app, so ask for them by container.
    by_container = outage.replace("sum(", "sum by (container) (", 1).replace(" or vector(0)", "")

    for when, query, column in queries:
        outages, others = ask(by_container, later), ask(query, later)

        def alerts(container):
            return [OUTAGE] * (container in outages) + [ERROR] * (container in others)

        for name, case in cases.items():
            expected = [case[column]] if case[column] else []
            check(alerts(pushed[name]) == expected, f"{when}, {name}: {expected}", alerts(pushed[name]))
        for name, container in invalid.items():
            check(len(alerts(container)) == 1, f"{when}, invalid record, {name}: one alert", alerts(container))
        check(alerts(stranger) == [ERROR], f"{when}, an app without Evidence: every error alerts")

    count = ask(outage, later)
    check(list(count) == [None] and count[None] >= 3, "the app's Outages are one problem", count)
    check(ask(outage, "2026-07-10T13:00:01+02:00") == {None: 0}, "an Outage is over an hour after its last error")


if __name__ == "__main__":
    EXAMPLES = pathlib.Path(sys.argv[1])
    silences()
    errors()
    print(f"\n{len(failures)} failed")
    sys.exit(1 if failures else 0)
