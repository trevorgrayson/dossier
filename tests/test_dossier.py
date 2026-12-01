import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from dossier.cli import invoke


class DossierTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, {"DOSSIER_HOME": folder.name})
        env.start()
        self.addCleanup(env.stop)

    def command(self, *args, expected=0):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(invoke(["--json", *args]), expected)
        return json.loads(output.getvalue())

    def test_contact_lookup_and_followup(self):
        self.command("org", "add", "--name", "Northstar")
        self.command("person", "add", "--name", "Maya Chen", "--org", "Northstar")
        self.assertEqual(self.command("Maya", "at", "Northstar")["status"], "match")
        self.command("person", "add", "--name", "Maya Adams")
        result = self.command("Maya")
        self.assertEqual(result["status"], "matches")
        self.assertEqual(len(result["contacts"]), 2)
        self.command("log", "Maya Chen", "--note", "Discussed onboarding",
                     "--follow-up", "Send an outline", "--due", "tomorrow")
        self.assertEqual(self.command("today")[0]["title"], "Send an outline")
        result = self.command("person", "show", "Maya Chen")
        self.assertEqual(result["interactions"][0]["note"], "Discussed onboarding")

    def test_import_preview_and_repeat(self):
        roster = "Employee,Email,Company\nNora Lee,nora@example.test,Northstar\n"
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv") as source:
            source.write(roster)
            source.flush()
            args = ("person", "import", source.name, "--map", "name=Employee")
            preview = self.command(*args, "--dry-run")
            self.assertEqual(preview["organizations_to_create"], 1)
            self.assertEqual(self.command("person", "list"), [])
            self.assertEqual(self.command(*args, "--apply")["added"], 1)
            self.assertEqual(self.command(*args, "--apply")["counts"]["duplicate email"], 1)
            self.assertEqual(self.command("Nora")["contacts"]["name"], "Nora Lee")

    def test_agent_recovery_and_audit(self):
        reply = {"mode": "apply", "message": "Added a contact.", "items": [{
            "kind": "person", "verb": "add", "reference": "", "values_json": '{"name":"Maya Chen"}'
        }]}
        with patch("dossier.agent.run_codex", return_value=reply):
            self.command("--assist", "add-contact", "Maya Chen")
        self.assertEqual(self.command("Maya")["status"], "match")
        self.assertIn("applied", {event["outcome"] for event in self.command("audit", "list")})
        self.assertIn("unresolved", {event["outcome"] for event in self.command("misses", "list")})

    def test_fuzzy_write_requires_explicit_selection(self):
        person = self.command("person", "add", "--name", "Mariana Chen")
        self.assertEqual(self.command("Marina Chen")["status"], "match")
        result = self.command("--no-agent", "person", "edit", "Marina Chen",
                              "--role", "Engineer", expected=1)
        self.assertEqual(result["contacts"][0]["id"], person["id"])
        self.assertNotIn("role", self.command("Mariana")["contacts"])
        self.command("person", "edit", person["id"], "--role", "Engineer")
        self.assertEqual(self.command("Mariana")["contacts"]["role"], "Engineer")

    def test_failed_interaction_does_not_leave_partial_write(self):
        self.command("person", "add", "--name", "Maya")
        self.command("--no-agent", "log", "Maya", "--note", "Call",
                     "--follow-up", "Reply", "--due", "someday", expected=1)
        self.assertEqual(self.command("Maya")["contacts"]["interactions"], [])

    def test_agent_status_tracks_delegation(self):
        states = []
        reply = {"mode": "answer", "message": "Ready.", "items": []}

        def respond(_):
            self.assertEqual(states, [True])
            return reply

        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            with patch("dossier.agent.run_codex", side_effect=respond):
                self.assertEqual(invoke(["ask", "Hello"], agent_status=states.append), 0)
            with patch("dossier.agent.run_codex", return_value=reply):
                self.assertEqual(invoke(["ask", "Hello"]), 0)
                self.assertEqual(invoke(["--json", "ask", "Hello"]), 0)
        self.assertEqual(states, [True, False])
        self.assertEqual(stderr.getvalue(), "✦ Thinking…\n")

    def test_display_name_email(self):
        self.command("person", "add", "--email", "Example Person <person@example.test>")
        record = self.command("Different Name <PERSON@example.test>")["contacts"]
        self.assertEqual(record["name"], "Example Person")
        self.assertEqual(record["email"], "person@example.test")
        self.command("person", "edit", "Example Person <person@example.test>",
                     "--role", "Engineer")
        self.assertEqual(self.command("person@example.test")["contacts"]["role"], "Engineer")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv") as source:
            source.write("Email\nOther Name <person@example.test>\nNew Person <new@example.test>\n")
            source.flush()
            result = self.command("person", "import", source.name, "--apply")
        self.assertEqual(result["counts"]["duplicate email"], 1)
        self.assertEqual(self.command("new@example.test")["contacts"]["name"], "New Person")
