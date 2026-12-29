"""Checks that the files a deploy depends on agree with each other.

No Docker needed: python3 test/test_config.py   (requires PyYAML)
"""

import os
import pathlib
import re
import subprocess
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
ALERTING = ROOT / "grafana/provisioning/alerting"


def load(path):
    return yaml.safe_load((ROOT / path).read_text())


def step(workflow, job, name):
    steps = load(f".github/workflows/{workflow}.yml")["jobs"][job]["steps"]
    return next(s for s in steps if s.get("name") == name)


def assigned(text):
    """Names on the left of KEY=value lines."""
    return set(re.findall(r"^\s*([A-Z][A-Z0-9_]*)=", text, re.M))


COMPOSE = load("docker-compose.yml")
# `$${...}` would be an escaped dollar sign, not a variable.
REQUIRED = set(
    re.findall(r"(?<!\$)\$\{([A-Z0-9_]+)", (ROOT / "docker-compose.yml").read_text())
)
GUARD = step("deploy", "deploy", "Verify required secrets and variables are present")


def run_guard(**overrides):
    env = {name: "x" for name in GUARD["env"]} | overrides
    return subprocess.run(
        ["bash", "-e", "-c", GUARD["run"]],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
    )


class Secrets(unittest.TestCase):
    def test_guard_passes_when_everything_is_set(self):
        self.assertEqual(run_guard().returncode, 0)

    def test_guard_names_whichever_value_is_blank(self):
        for name in REQUIRED:
            with self.subTest(name):
                result = run_guard(**{name: ""})
                self.assertEqual(result.returncode, 1)
                self.assertRegex(result.stdout, rf"::error::.*\b{name}\b")

    def test_guard_runs_before_anything_touches_docker(self):
        steps = load(".github/workflows/deploy.yml")["jobs"]["deploy"]["steps"]
        first_docker = next(i for i, s in enumerate(steps) if "docker" in s.get("run", ""))
        self.assertLess(steps.index(GUARD), first_docker)

    def test_env_files_cover_every_variable(self):
        writers = {
            "deploy": step("deploy", "deploy", "Write .env from secrets and vars")["run"],
            "validate": step("validate", "config", "Write a placeholder .env")["run"],
            ".env.example": (ROOT / ".env.example").read_text(),
        }
        for name, text in writers.items():
            with self.subTest(name):
                self.assertEqual(REQUIRED - assigned(text), set())

    def test_grafana_gets_every_variable_its_provisioning_reads(self):
        given = set(COMPOSE["services"]["grafana"]["environment"])
        for path in (ROOT / "grafana/provisioning").rglob("*.yml"):
            text = re.sub(r"^\s*#.*$", "", path.read_text(), flags=re.M)
            read = set(re.findall(r"\$(?:__env)?\{?([A-Z][A-Z0-9_]+)", text))
            with self.subTest(path.name):
                self.assertEqual(read - given, set())


class Alerting(unittest.TestCase):
    def setUp(self):
        self.files = [yaml.safe_load(p.read_text()) for p in sorted(ALERTING.glob("*.yml"))]
        self.rules = [
            rule
            for file in self.files
            for group in file.get("groups", [])
            for rule in group["rules"]
        ]

    def test_error_alert_leaves_out_every_container_of_this_stack(self):
        rule = next(r for r in self.rules if r["uid"] == "app-errors")
        expr = rule["data"][0]["model"]["expr"]
        excluded = re.search(r'container!~"([^"]+)"', expr)[1]
        for service in COMPOSE["services"].values():
            with self.subTest(service["container_name"]):
                self.assertRegex(service["container_name"], rf"^(?:{excluded})$")

    def test_rules_give_the_message_what_it_needs(self):
        for rule in self.rules:
            with self.subTest(rule["uid"]):
                self.assertIn("app", rule["labels"])
                self.assertIn(rule["labels"]["kind"], {"error", "outage", "silence"})

    def test_labels_escape_dollar_signs(self):
        # Grafana expands environment variables here: `$labels` becomes "".
        for rule in self.rules:
            for value in rule["labels"].values():
                with self.subTest(rule["uid"], value=value):
                    self.assertNotRegex(value, r"(?<!\$)\$(?!\$)")

    def test_policy_sends_everything_to_a_provisioned_contact_point(self):
        names = {c["name"] for f in self.files for c in f.get("contactPoints", [])}
        policies = [p for f in self.files for p in f.get("policies", [])]
        self.assertEqual(len(policies), 1, "a second policy would replace the first")
        self.assertIn(policies[0]["receiver"], names)
        self.assertEqual(policies[0]["repeat_interval"], "4h")


if __name__ == "__main__":
    unittest.main()
