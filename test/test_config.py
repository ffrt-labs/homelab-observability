"""Checks that the files a deploy depends on agree with each other.

No Docker needed: python3 test/test_config.py   (requires PyYAML)
"""

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
ALERTING = ROOT / "grafana/provisioning/alerting"

sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "grafana"))
import evidence_alerts  # noqa: E402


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

    def test_silence_messages_name_the_operation(self):
        for rule in self.rules:
            if rule["labels"]["kind"] == "silence":
                with self.subTest(rule["uid"]):
                    self.assertIn("op", rule["labels"])


class Evidence(unittest.TestCase):
    def test_rules_follow_heartbeats_json_and_apps_map(self):
        self.assertEqual(
            evidence_alerts.OUTPUT.read_text(),
            evidence_alerts.generate(evidence_alerts.OUTPUT.read_text()),
            "run python3 grafana/evidence_alerts.py",
        )

    def test_a_rule_no_longer_wanted_is_deleted(self):
        # Grafana keeps a rule that is merely gone from the file, and a
        # leftover silence would alert forever.
        gone = "silence-0123456789abcdef"
        before = evidence_alerts.OUTPUT.read_text() + f"      - uid: {gone}\n"
        after = evidence_alerts.generate(before)
        self.assertEqual(yaml.safe_load(after)["deleteRules"], [{"orgId": 1, "uid": gone}])
        self.assertEqual(evidence_alerts.generate(after), after)

    def test_every_expected_heartbeat_has_a_rule(self):
        beats = load("evidence/heartbeats.json")["heartbeats"]
        rules = yaml.safe_load(evidence_alerts.OUTPUT.read_text())["groups"][0]["rules"]
        silences = [r["labels"] for r in rules if r["labels"]["kind"] == "silence"]
        self.assertEqual(
            sorted((b["app"], b["op"]) for b in beats),
            sorted((r["app"], r["op"]) for r in silences),
        )

    def test_error_alert_leaves_out_what_the_outage_alert_counts(self):
        rules = load("grafana/provisioning/alerting/errors.yml")["groups"][0]["rules"]
        expr = "\n".join(l.strip() for l in rules[0]["data"][0]["model"]["expr"].splitlines())
        for app, project in evidence_alerts.apps().items():
            with self.subTest(app):
                clause = evidence_alerts.none_of(evidence_alerts.error_record(app, project))
                wanted = "\n".join(l.strip() for l in clause.splitlines())
                self.assertIn(wanted, expr, "each app needs this block in errors.yml:\n" + clause)

    def test_install_ids_stay_out_of_the_messages(self):
        for path in ALERTING.glob("*.yml"):
            for group in yaml.safe_load(path.read_text()).get("groups", []):
                for rule in group["rules"]:
                    with self.subTest(rule["uid"]):
                        shown = str([rule["title"], rule["labels"], rule["annotations"]])
                        self.assertNotRegex(shown, r"INSTALL_ID|evidence_install")


class InstallIds(unittest.TestCase):
    NAMES = {evidence_alerts.placeholder(app) for app in evidence_alerts.apps()}
    STEP = step("deploy", "deploy", "Write the install IDs into the alert rules")

    def write(self, value):
        with tempfile.TemporaryDirectory() as directory:
            shutil.copytree(ALERTING, directory, dirs_exist_ok=True)
            result = subprocess.run(
                [ROOT / "grafana/write-install-ids.sh", directory],
                env={"PATH": os.environ["PATH"]} | {name: value for name in self.NAMES},
                capture_output=True,
                text=True,
            )
            rules = "".join(p.read_text() for p in sorted(pathlib.Path(directory).glob("*.yml")))
        return result, rules

    def test_every_name_is_replaced(self):
        result, rules = self.write("0123456789abcdef" * 2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotRegex(rules, r"\w_INSTALL_ID")
        self.assertIn('ev_install="0123456789abcdef0123456789abcdef"', rules)
        self.assertIn('ev_install!="0123456789abcdef0123456789abcdef"', rules)

    def test_anything_but_an_id_stops_the_deploy_without_being_shown(self):
        for value in ["", "unset", "ABCDEF" * 6, "someone@example.com"]:
            with self.subTest(value):
                result, rules = self.write(value)
                self.assertEqual(result.returncode, 1)
                self.assertRegex(result.stdout, r"::error::\w+_INSTALL_ID")
                if value:
                    self.assertNotIn(value, result.stdout + result.stderr)

    def test_the_deploy_has_them_all(self):
        self.assertLessEqual(self.NAMES, set(self.STEP["env"]))
        self.assertLessEqual(self.NAMES, set(GUARD["env"]))
        for name in self.NAMES:
            self.assertRegex(run_guard(**{name: ""}).stdout, rf"::error::.*\b{name}\b")

    def test_they_are_written_before_grafana_starts(self):
        steps = load(".github/workflows/deploy.yml")["jobs"]["deploy"]["steps"]
        start = next(i for i, s in enumerate(steps) if s.get("name") == "Start services")
        self.assertLess(steps.index(self.STEP), start)


if __name__ == "__main__":
    unittest.main()
