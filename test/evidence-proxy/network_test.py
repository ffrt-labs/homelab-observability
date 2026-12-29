"""What a container can reach that is on evidence-read and on nothing else.

Runs only inside the test rig: this is about Docker's networks.
"""

import socket
import time
import unittest
import urllib.error
import urllib.request


class FromEvidenceRead(unittest.TestCase):
    def test_reads_evidence(self):
        now = time.time_ns()
        url = (
            "http://evidence-proxy:8080/evidence/agregado"
            f"?start={now - 300 * 10**9}&end={now}&limit=100"
        )
        with urllib.request.urlopen(url, timeout=30) as response:
            self.assertIn(b'"success"', response.read())

    def test_does_not_know_the_other_services(self):
        for name in ["loki", "stub"]:
            with self.subTest(name), self.assertRaises(socket.gaierror):
                socket.getaddrinfo(name, None)

    def test_has_no_way_out(self):
        with open("/proc/net/route") as routes:
            destinations = [line.split()[1] for line in routes.readlines()[1:]]
        self.assertTrue(destinations)
        self.assertNotIn("00000000", destinations, "there is a default route")

    def test_cannot_use_the_proxy_as_a_way_to_loki(self):
        for path in ["/loki/api/v1/labels", "/ready"]:
            with self.subTest(path), self.assertRaises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen("http://evidence-proxy:8080" + path, timeout=10)
            self.assertEqual(refused.exception.code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
