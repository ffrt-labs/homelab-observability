#!/usr/bin/env python3
"""Checks what the Evidence proxy's safety takes from the compose files.

Reads what `docker compose config` makes of them. Needs a .env, whose values
don't matter, but no Docker daemon.
"""

import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load(path):
    output = subprocess.run(
        ["docker", "compose", "-f", str(ROOT / path), "config", "--format", "json"],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout
    return json.loads(output)


production = load("docker-compose.yml")
rig = load("test/docker-compose.test.yml")
services = production["services"]
problems = []


def expect(what, actual, expected):
    if actual != expected:
        problems.append(f"{what}: expected {expected!r}, found {actual!r}")


def on(network):
    return sorted(n for n, s in services.items() if network in s.get("networks", {}))


expect("services with host ports", sorted(n for n, s in services.items() if s.get("ports")), [])
expect("services on evidence-read", on("evidence-read"), ["evidence-proxy"])
expect("Loki's networks", sorted(services["loki"]["networks"]), ["observability"])

proxy = services["evidence-proxy"]
expect("the proxy's networks", sorted(proxy["networks"]), ["evidence-read", "observability"])
for key in ["environment", "secrets", "configs", "devices", "privileged", "network_mode"]:
    expect(f"the proxy's {key}", proxy.get(key) or None, None)
expect(
    "the proxy's mounts",
    [(v["type"], v["target"], v.get("read_only")) for v in proxy["volumes"]],
    [("bind", "/usr/local/etc/haproxy", True)],
)

ISOLATED = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
network = production["networks"]["evidence-read"]
expect("the name Intake joins", network.get("name"), "evidence-read")
for where, config in [("production", network), ("the test rig", rig["networks"]["evidence-read"])]:
    expect(f"evidence-read is internal in {where}", config.get("internal"), True)
    expect(f"evidence-read's gateway in {where}", config.get("driver_opts"), ISOLATED)

# The tests are about the production service only if the rig runs the same.
HERE = {"networks", "container_name", "restart", "logging", "depends_on"}
expect(
    "the proxy in the test rig",
    {k: v for k, v in rig["services"]["evidence-proxy"].items() if k not in HERE},
    {k: v for k, v in proxy.items() if k not in HERE},
)
expect("Loki in the test rig", rig["services"]["loki"]["image"], services["loki"]["image"])

for problem in problems:
    print("FAIL ", problem)
print("topology:", "wrong" if problems else "ok")
sys.exit(bool(problems))
