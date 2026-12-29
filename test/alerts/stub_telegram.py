"""Stands in for api.telegram.org.

Serves HTTPS, because Grafana gets the production contact point unchanged and
so calls the real hostname. Keeps every message it receives and lists them on
GET /messages. Answers in the shape the Bot API documents.
"""

import email
import email.policy
import http.server
import json
import os
import ssl
import urllib.parse

MESSAGES = []


def form(content_type, body):
    if content_type.startswith("multipart/form-data"):
        raw = b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
        parts = email.message_from_bytes(raw, policy=email.policy.HTTP).iter_parts()
        return {
            p.get_param("name", header="content-disposition"): p.get_content().strip()
            for p in parts
        }
    if content_type.startswith("application/json"):
        return json.loads(body)
    return dict(urllib.parse.parse_qsl(body.decode()))


class Handler(http.server.BaseHTTPRequestHandler):
    def _reply(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply(MESSAGES)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        fields = form(self.headers.get("Content-Type", ""), body)
        MESSAGES.append({"path": self.path, "fields": fields})
        self._reply({"ok": True, "result": {"message_id": len(MESSAGES)}})

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    # Grafana sends every message of an evaluation at once. The default of 5
    # waiting connections drops some, and Grafana tries those again only after
    # group_interval, when the test has given up on them.
    request_queue_size = 128


if __name__ == "__main__":
    server = Server(
        ("", int(os.environ.get("PORT", "443"))), Handler
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(os.environ["TLS_CERT"], os.environ["TLS_KEY"])
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
