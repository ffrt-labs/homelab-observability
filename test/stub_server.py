"""Stands in for Healthchecks.io.

Records the path of every request it receives to a file the test suite reads.
The tests assert on what arrived here — and, more importantly, on what did
not.

Also stands in for an Evidence proxy that answers whatever it is asked,
under /open/.
"""

import http.server

LOG_PATH = "/requests/log"


class Handler(http.server.BaseHTTPRequestHandler):
    def _record(self):
        with open(LOG_PATH, "a") as f:
            f.write(self.path + "\n")
            f.flush()
        body = b"OK"
        if self.path.startswith("/open/"):
            body = b'{"status":"success","data":{"resultType":"streams","result":[]}}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _record
    do_POST = _record

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    open(LOG_PATH, "a").close()
    http.server.ThreadingHTTPServer(("", 8080), Handler).serve_forever()
