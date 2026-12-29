"""What Intake can and can't get through the Evidence proxy.

Talks to the real proxy, with its production configuration, in front of a
real Loki. Python's standard library only. Every refusal is sent over a raw
socket, because HTTP clients tidy up exactly the requests that matter here.

EVIDENCE_PROXY and LOKI are host:port. Loki must hold no Agregado lines yet.
"""

import json
import os
import socket
import time
import unittest
import urllib.request

PROXY = os.environ.get("EVIDENCE_PROXY", "evidence-proxy:8080")
LOKI = os.environ.get("LOKI", "loki:3100")

SECOND = 10**9
DAY = 24 * 3600 * SECOND
NOW = time.time_ns()
START = NOW - 1800 * SECOND
END = NOW + 60 * SECOND

AGREGADO = {
    "container": "agregado-agregado-1",
    "compose_project": "agregado",
    "compose_service": "agregado",
}
BRIDGE_ADMIN = {
    "container": "agregado-bridge-admin-1",
    "compose_project": "agregado",
    "compose_service": "bridge-admin",
}


def evidence(name, **beside):
    return json.dumps(
        {"level": "ERROR", "msg": name, **beside, "evidence": {"v": 1, "app": "agregado"}}
    )


# Lines that must come back, oldest first.
WANTED = [
    (AGREGADO, evidence("from the app")),
    (BRIDGE_ADMIN, evidence("from the Newsletters app")),
    # Broken records too: the reader reports them.
    (AGREGADO, '{"msg":"cut off","evidence":{"v":1,"app":"agre'),
    (AGREGADO, '{"msg":"no version","evidence" : {"app":"agregado"}}'),
]

# Lines that must not, however much they look like Evidence.
UNWANTED = [
    # Another app that claims to be Agregado in every place it controls.
    (
        {
            "container": "agregado",
            "compose_project": "mycoach",
            "compose_service": "agregado",
        },
        evidence("health data"),
    ),
    ({**AGREGADO, "compose_project": "agregado-other"}, evidence("longer project")),
    ({**AGREGADO, "compose_project": "my-agregado"}, evidence("project with a prefix")),
    ({**AGREGADO, "compose_service": "agregado-other"}, evidence("longer service")),
    ({**AGREGADO, "compose_service": "db"}, evidence("Agregado's database")),
    ({"container": "agregado-agregado-1"}, evidence("no compose labels")),
    # Agregado's own lines that aren't Evidence.
    (AGREGADO, '{"level":"INFO","msg":"ai: usage","neurons":12}'),
    (AGREGADO, "GET /articles 200"),
    (AGREGADO, json.dumps({"msg": 'quotes "evidence":{"v":1}'})),
]


def push(lines, start):
    """Writes lines one millisecond apart. Returns them with their timestamps."""
    stamped = [(labels, str(start + i * 10**6), line) for i, (labels, line) in enumerate(lines)]
    body = {"streams": [{"stream": s, "values": [[ts, line]]} for s, ts, line in stamped]}
    request = urllib.request.Request(
        f"http://{LOKI}/loki/api/v1/push",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        assert response.status == 204, response.status
    return stamped


def send(raw):
    """Sends bytes as they are. Returns the status and body of the first answer."""
    host, port = PROXY.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=30) as connection:
        connection.sendall(raw)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = connection.recv(65536)
            if not chunk:
                break
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        headers = head.decode("latin-1").split("\r\n")
        length = 0
        for header in headers[1:]:
            name, _, value = header.partition(":")
            if name.lower() == "content-length":
                length = int(value)
        chunked = any(h.lower().startswith("transfer-encoding: chunked") for h in headers)
        while len(body) < length or (chunked and not body.endswith(b"0\r\n\r\n")):
            chunk = connection.recv(65536)
            if not chunk:
                break
            body += chunk
    return int(headers[0].split(" ")[1]), headers, body


def query(start=START, end=END, limit=100):
    return f"start={start}&end={end}&limit={limit}"


def request(target=None, method="GET", headers=(), body=b"", version="HTTP/1.1"):
    target = target or f"/evidence/agregado?{query()}"
    lines = [f"{method} {target} {version}", "Host: evidence-proxy", *headers, "", ""]
    return "\r\n".join(lines).encode("latin-1") + body


def read(**kwargs):
    """Reads the way Intake does. Returns (labels, timestamp, line), oldest first."""
    url = f"http://{PROXY}/evidence/agregado?{query(**kwargs)}"
    with urllib.request.urlopen(url, timeout=60) as response:
        answer = json.load(response)
    assert answer["status"] == "success" and answer["data"]["resultType"] == "streams", answer
    found = [
        (stream["stream"], ts, line)
        for stream in answer["data"]["result"]
        for ts, line in stream["values"]
    ]
    return sorted(found, key=lambda entry: int(entry[1]))


class Reading(unittest.TestCase):
    def test_returns_exactly_agregados_evidence(self):
        self.assertEqual([entry[1:] for entry in read()], WANTED_ENTRIES)


    def test_the_range_includes_start_and_leaves_out_end(self):
        second, third = int(WANTED_ENTRIES[1][0]), int(WANTED_ENTRIES[2][0])
        self.assertEqual([e[1:] for e in read(start=second, end=third)], [WANTED_ENTRIES[1]])

    def test_a_range_without_evidence_is_an_empty_list(self):
        self.assertEqual(read(start=START, end=START + 1), [])

    def test_a_page_holds_the_oldest_entries_and_the_next_starts_at_its_last(self):
        first = read(limit=2)
        self.assertEqual([e[1:] for e in first], WANTED_ENTRIES[:2])
        rest = read(start=int(first[-1][1]))
        self.assertEqual([e[1:] for e in rest], WANTED_ENTRIES[1:])

    def test_the_largest_page_of_the_longest_lines_is_answered(self):
        # Loki can't pass on an answer over 4 MiB, and lets the request hang.
        # Quotes and backslashes double in its JSON.
        line = evidence("x", err='"' * 8000)
        self.assertGreater(len(line.encode()), 16000)
        start = NOW - 1000 * SECOND
        push([(AGREGADO, line)] * 110, start)
        time.sleep(1)
        self.assertEqual(len(read(start=start, end=start + SECOND)), 100)


GOOD = query()
S, E = f"start={START}", f"end={END}"

# What a caller might try, and the status that answers it.
REFUSED = {
    # The caller's own query.
    "own query added": (request(f"/evidence/agregado?{GOOD}&query=%7Bcontainer%3D~%22.%2B%22%7D"), 400),
    "own query first": (request(f"/evidence/agregado?query=%7Bcontainer%3D~%22.%2B%22%7D&{GOOD}"), 400),
    "own query inside limit": (request(f"/evidence/agregado?{GOOD}%26query%3Dx"), 400),
    "own query after a semicolon": (request(f"/evidence/agregado?{GOOD};query=x"), 400),
    "own query after a second question mark": (request(f"/evidence/agregado?{GOOD}?query=x"), 400),
    "own query after a fragment": (request(f"/evidence/agregado?{GOOD}#&query=x"), 400),
    "direction": (request(f"/evidence/agregado?{GOOD}&direction=backward"), 400),
    # Parameters that are repeated, encoded, missing or in another order.
    "start twice": (request(f"/evidence/agregado?{S}&{GOOD}"), 400),
    "end twice": (request(f"/evidence/agregado?{S}&{E}&{E}&limit=1"), 400),
    "limit twice": (request(f"/evidence/agregado?{GOOD}&limit=5000"), 400),
    "encoded name": (request(f"/evidence/agregado?%73tart={START}&{E}&limit=1"), 400),
    "encoded digit": (request(f"/evidence/agregado?{S}&{E}&limit=%31"), 400),
    "encoded separator": (request(f"/evidence/agregado?{S}%26{E}&limit=1"), 400),
    "capital name": (request(f"/evidence/agregado?Start={START}&{E}&limit=1"), 400),
    "another order": (request(f"/evidence/agregado?{E}&{S}&limit=1"), 400),
    "no limit": (request(f"/evidence/agregado?{S}&{E}"), 400),
    "no start": (request(f"/evidence/agregado?{E}&limit=1"), 400),
    "no parameters": (request("/evidence/agregado"), 400),
    "empty query": (request("/evidence/agregado?"), 400),
    "trailing ampersand": (request(f"/evidence/agregado?{GOOD}&"), 400),
    # Values.
    "limit 0": (request(f"/evidence/agregado?{query(limit=0)}"), 400),
    "limit 101": (request(f"/evidence/agregado?{query(limit=101)}"), 400),
    "limit 5000": (request(f"/evidence/agregado?{query(limit=5000)}"), 400),
    "limit -1": (request(f"/evidence/agregado?{query(limit=-1)}"), 400),
    "limit with a leading zero": (request(f"/evidence/agregado?{query(limit='01')}"), 400),
    "empty limit": (request(f"/evidence/agregado?{query(limit='')}"), 400),
    "start in seconds": (request(f"/evidence/agregado?{query(start=START // SECOND)}"), 400),
    "start as text": (request(f"/evidence/agregado?{query(start='2026-01-15T08:00:00Z')}"), 400),
    "start as a fraction": (request(f"/evidence/agregado?{query(start=str(START) + '.5')}"), 400),
    "start past 64 bits": (request(f"/evidence/agregado?{query(start='9' * 19)}"), 400),
    "end past 64 bits": (request(f"/evidence/agregado?{query(end='9' * 19)}"), 400),
    "end before start": (request(f"/evidence/agregado?{query(start=END, end=START)}"), 400),
    "end equal to start": (request(f"/evidence/agregado?{query(end=START)}"), 400),
    "more than seven days": (request(f"/evidence/agregado?{query(end=START + 7 * DAY + 1)}"), 400),
    # Paths.
    "root": (request("/"), 404),
    "Loki's query path": (request(f"/loki/api/v1/query_range?query=%7Bcontainer%3D~%22.%2B%22%7D&{GOOD}"), 404),
    "Loki's label values": (request("/loki/api/v1/label/container/values"), 404),
    "Loki's config": (request("/config"), 404),
    "readiness": (request("/ready"), 404),
    "an app that isn't set up": (request(f"/evidence/mycoach?{GOOD}"), 404),
    "trailing slash": (request(f"/evidence/agregado/?{GOOD}"), 404),
    "double slash": (request(f"//evidence/agregado?{GOOD}"), 404),
    "dot segments": (request(f"/evidence/agregado/../../config?{GOOD}"), 404),
    "dot segments that lead back": (request(f"/x/../evidence/agregado?{GOOD}"), 404),
    "encoded path": (request(f"/evidence/%61gregado?{GOOD}"), 404),
    "encoded slash": (request(f"/evidence%2Fagregado?{GOOD}"), 404),
    "capital path": (request(f"/evidence/Agregado?{GOOD}"), 404),
    "path parameter": (request(f"/evidence/agregado;x=1?{GOOD}"), 404),
    "full address of Loki": (request("http://loki:3100/config"), 400),
    "full address with the right path": (request(f"http://loki:3100/evidence/agregado?{GOOD}"), 400),
    "full address of the proxy": (request(f"http://evidence-proxy/evidence/agregado?{GOOD}"), 400),
    # Methods: writes and deletes.
    "push": (request("/loki/api/v1/push", "POST", ["Content-Length: 2"], b"{}"), 405),
    "delete": (request("/loki/api/v1/delete?query=%7Bcontainer%3D~%22.%2B%22%7D&start=1", "POST"), 405),
    "PUT delete": (request("/loki/api/v1/delete?query=%7Bcontainer%3D~%22.%2B%22%7D&start=1", "PUT"), 405),
    **{
        f"{method} on the right path": (request(method=method), 405)
        for method in ["HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "BREW", "get"]
    },
    "CONNECT": (request("loki:3100", "CONNECT"), 400),
    # Headers.
    "tenant": (request(headers=["X-Scope-OrgID: other"]), 400),
    "tenant, other case": (request(headers=["x-scope-orgid: other"]), 400),
    "tenant without a value": (request(headers=["X-Scope-OrgID:"]), 400),
    "tenant with underscores": (request(headers=["X_Scope_OrgID: other"]), 400),
    "method override": (request(headers=["X-HTTP-Method-Override: DELETE"]), 400),
    "encoding flags": (request(headers=["X-Loki-Response-Encoding-Flags: categorize-labels"]), 400),
    "credentials": (request(headers=["Authorization: Basic eDp5"]), 400),
    "upgrade": (request(headers=["Connection: Upgrade", "Upgrade: websocket"]), 400),
    "two hosts": (request(headers=["Host: loki:3100"]), 400),
    # Bodies.
    "body": (request(headers=["Content-Length: 7"], body=b"query=x"), 400),
    "empty body": (request(headers=["Content-Length: 0"]), 400),
    "chunked body": (request(headers=["Transfer-Encoding: chunked"], body=b"0\r\n\r\n"), 400),
    "two lengths": (request(headers=["Content-Length: 0", "Content-Length: 7"], body=b"query=x"), 400),
    "length and chunked": (
        request(headers=["Content-Length: 5", "Transfer-Encoding: chunked"], body=b"0\r\n\r\n"),
        400,
    ),
    # Not HTTP/1.1.
    "HTTP/2 without TLS": (b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\x00\x00\x00\x04\x00\x00\x00\x00\x00", None),
    "HTTP/0.9": (f"GET /evidence/agregado?{GOOD}\r\n\r\n".encode(), None),
    "bare line feeds in a header": (request(headers=["Accept: x\nX-Scope-OrgID: other"]), 400),
}


class Refusing(unittest.TestCase):
    def test_everything_else_is_refused(self):
        for name, (raw, expected) in REFUSED.items():
            with self.subTest(name):
                status, _, body = send(raw)
                if expected is None:
                    self.assertIn(status, (400, 405))
                else:
                    self.assertEqual(status, expected)
                self.assertNotIn(b'"values"', body)

    def test_a_refusal_is_short_json(self):
        for raw, error in [
            (request("/x"), "not_found"),
            (request(method="POST"), "method_not_allowed"),
            (request("/evidence/agregado?x"), "bad_request"),
        ]:
            with self.subTest(error):
                _, headers, body = send(raw)
                self.assertIn("content-type: application/json", [h.lower() for h in headers])
                self.assertEqual(json.loads(body), {"error": error})

    def test_a_request_hidden_behind_a_good_one_is_checked_too(self):
        hidden = request("/config", headers=["Connection: close"])
        host, port = PROXY.rsplit(":", 1)
        with socket.create_connection((host, int(port)), timeout=30) as connection:
            connection.sendall(request() + hidden)
            answer = b""
            while chunk := connection.recv(65536):
                answer += chunk
        self.assertEqual(answer.count(b"HTTP/1.1 200"), 1)
        self.assertEqual(answer.count(b"HTTP/1.1 404"), 1)

    def test_ordinary_client_headers_are_fine(self):
        for headers in [
            ["User-Agent: curl/8", "Accept: */*"],
            [
                "Connection: keep-alive",
                "Accept: */*",
                "Accept-Language: *",
                "Sec-Fetch-Mode: cors",
                "User-Agent: node",
                "Accept-Encoding: gzip, deflate",
            ],
        ]:
            self.assertEqual(send(request(headers=headers))[0], 200)

    def test_accept_cannot_change_the_format(self):
        _, headers, _ = send(request(headers=["Accept: application/vnd.apache.parquet"]))
        self.assertTrue(any("application/json" in h for h in headers), headers)


def setUpModule():
    global WANTED_ENTRIES
    push(UNWANTED, NOW - 120 * SECOND)
    wanted = push(WANTED, NOW - 60 * SECOND)
    WANTED_ENTRIES = [entry[1:] for entry in wanted]
    # Proves that the unwanted lines really are there to be leaked.
    deadline = time.time() + 30
    stored = 0
    while time.time() < deadline and stored != len(WANTED) + len(UNWANTED):
        time.sleep(1)
        with urllib.request.urlopen(
            f"http://{LOKI}/loki/api/v1/query_range?query=%7Bcontainer%3D~%22agregado.*%22%7D"
            f"&start={START}&end={END}&limit=1000",
            timeout=30,
        ) as response:
            stored = sum(len(s["values"]) for s in json.load(response)["data"]["result"])
    assert stored == len(WANTED) + len(UNWANTED), f"Loki holds {stored} lines"


if __name__ == "__main__":
    unittest.main(verbosity=2)
