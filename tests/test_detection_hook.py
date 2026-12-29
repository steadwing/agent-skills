"""Tests for the error-detection hook and its installer. Run: python3 -m unittest discover tests"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "steadwing", "scripts")
HOOK = os.path.join(SCRIPTS, "steadwing_rca_hook.py")
INSTALLER = os.path.join(SCRIPTS, "install_hook.py")
CRASH = (
    "Traceback (most recent call last):\n"
    '  File "workers/charge.py", line 45, in charge\n'
    "    raise ConnectionPoolExhausted(...)\n"
    "ConnectionPoolExhausted: pool max=10 reached in 3.2s\n"
)
OTHER_CRASH = CRASH.replace("ConnectionPoolExhausted: pool max=10 reached in 3.2s", "KeyError: 'customer'")


class HomeTestCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        self.env = {"HOME": self.home, "USERPROFILE": self.home, "APPDATA": self.home, "PATH": "/usr/bin:/bin"}


class HookTest(HomeTestCase):
    def payload(self, command, output, failed=False, session="s1"):
        event = "PostToolUseFailure" if failed else "PostToolUse"
        result = {"error": f"Exit code 1\n{output}"} if failed else {"tool_response": {"stdout": output, "stderr": ""}}
        return json.dumps(
            {
                "hook_event_name": event,
                "session_id": session,
                "tool_name": "Bash",
                "tool_input": {"command": command},
                **result,
            }
        )

    def run_hook(self, *args, **kwargs):
        done = subprocess.run(
            [sys.executable, HOOK], input=self.payload(*args, **kwargs), capture_output=True, text=True, env=self.env
        )
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout else None

    def wait(self, seconds):
        """Make everything the hook remembers this much older."""
        for folder, _, names in os.walk(self.home):
            for name in names:
                path = os.path.join(folder, name)
                then = os.path.getmtime(path) - seconds
                os.utime(path, (then, then))

    def test_offers_for_a_command_that_crashes(self):
        offer = self.run_hook("python3 workers/charge.py --queue prod", CRASH, failed=True)
        self.assertEqual(offer["hookEventName"], "PostToolUseFailure")
        self.assertIn("ConnectionPoolExhausted: pool max=10", offer["additionalContext"])

    def test_offers_for_a_log_with_an_error(self):
        offer = self.run_hook("tail -n 50 worker.log", f"INFO started\n{CRASH}INFO next job")
        self.assertEqual(offer["hookEventName"], "PostToolUse")
        self.assertIn("matched: 'ConnectionPoolExhausted: pool", offer["additionalContext"])

    def test_offers_for_programs_that_are_not_routine(self):
        for n, command in enumerate(
            [
                "cat pytest.log",
                "docker compose logs api",
                "docker run test-image",
                "cd app && node server.js",
                "npm start",
                "npm run dev",
                "go run ./cmd/test",
                "cargo run",
                "make run",
                "./gradlew bootRun",
                "python3 -m app.worker",
                "FOO=1 timeout 60 uv run python3 latest.py",
                'bash -c "python3 worker.py"',
                "grep -rn build app.log | tail",
            ]
        ):
            for failed in (True, False):
                with self.subTest(command=command, failed=failed):
                    self.assertTrue(self.run_hook(command, CRASH, failed=failed, session=f"{n}{failed}"))

    def test_stays_quiet_for_tests_linters_builds_and_snippets(self):
        for command in [
            "pytest -q",
            "cd api && .venv/bin/pytest tests -x 2>&1 | tail -50",
            "python3 -m pytest",
            "python3.11 -m unittest discover",
            "timeout 60 uv run pytest",
            "FOO=1 python manage.py test billing",
            "python3 tests/test_billing.py",
            "coverage run -m pytest",
            "npm test",
            "npm run test:unit -- --watch=false",
            "yarn jest",
            "npx --yes vitest run",
            "go test ./...",
            "cargo clippy",
            "./gradlew check",
            "make",
            "make -j8",
            "make lint",
            "ruff check .",
            "npm run build",
            "docker build -t api .",
            "docker compose build",
            "pip install -r requirements.txt",
            "python3 -m py_compile app.py",
            'python3 -c "import app; app.run()"',
            "python3 - <<'EOF'\nimport app\nEOF",
            "python3 <<EOF\nimport app\nEOF",
            'node -e "require(\'./app\')"',
        ]:
            for failed in (True, False):
                with self.subTest(command=command, failed=failed):
                    self.assertIsNone(self.run_hook(command, CRASH, failed=failed))

    def test_stays_quiet_for_test_reports_behind_a_script(self):
        for report in ["=== FAILURES ===", "Ran 3 tests in 0.01s", "--- FAIL: TestCharge (0.00s)", "Test Suites: 1 failed"]:
            with self.subTest(report=report):
                self.assertIsNone(self.run_hook("./scripts/ci.sh", f"{CRASH}\n{report}", failed=True))

    def test_stays_quiet_for_ordinary_failures(self):
        self.assertIsNone(self.run_hook('grep -rn "ValueError:" src', "", failed=True))
        self.assertIsNone(self.run_hook("pyhton3 app.py", "bash: pyhton3: command not found", failed=True))

    def test_offers_once_per_error_and_session(self):
        self.assertTrue(self.run_hook("python3 charge.py", CRASH, failed=True))
        self.wait(3600)
        again = CRASH.replace("3.2s", "4.7s").replace("line 45", "line 46")
        self.assertIsNone(self.run_hook("python3 charge.py", again, failed=True))
        self.assertIsNone(self.run_hook("cat worker.log", "".join(f"api-1  | {line}\n" for line in again.splitlines())))
        self.assertTrue(self.run_hook("python3 charge.py", OTHER_CRASH, failed=True))
        self.assertTrue(self.run_hook("python3 charge.py", CRASH, failed=True, session="s2"))

    def test_pauses_between_two_offers(self):
        self.assertTrue(self.run_hook("python3 charge.py", CRASH, failed=True))
        self.assertIsNone(self.run_hook("python3 charge.py", OTHER_CRASH, failed=True))
        self.wait(301)
        self.assertTrue(self.run_hook("python3 charge.py", OTHER_CRASH, failed=True))

    def test_never_disturbs_the_session(self):
        payload = json.loads(self.payload("python3 workers/charge.py", CRASH, failed=True))
        odd = [b"", b"\xff\xfe", b"[" * 100_000, b"[1]", b'"text"', b"7", b"null"]
        for field in payload:
            odd += [json.dumps({**payload, field: value}).encode() for value in (None, 7, [CRASH], {"a": 1}, "\ud800")]
        for stdin in odd:
            with self.subTest(stdin[:80]):
                done = subprocess.run([sys.executable, HOOK], input=stdin, capture_output=True, env=self.env)
                self.assertEqual((done.returncode, done.stderr), (0, b""))

    def test_is_quick_with_large_output(self):
        size = 1_000_000
        for output in (
            "ValueError: " + "a" * size,
            CRASH.splitlines()[0] + "\n" + "a" * size,
            "A" * size,
            "\n" * size + CRASH,
            " \n" * size + CRASH,
            " " * size + CRASH,
        ):
            with self.subTest(output[:20]):
                start = time.monotonic()
                self.run_hook("cat worker.log", output)
                self.assertLess(time.monotonic() - start, 10)

    def test_offers_when_it_cannot_remember(self):
        os.mkdir(os.path.join(self.home, ".steadwing"))
        with open(os.path.join(self.home, ".steadwing", ".rca_hook_seen"), "w"):
            pass  # a file where the hook needs a folder
        self.assertIsNotNone(self.run_hook("python3 workers/charge.py", CRASH, failed=True))

    def test_two_instances_make_one_offer(self):
        for n in range(5):
            payload = self.payload("python3 charge.py", CRASH, failed=True, session=f"both{n}")
            hooks = [
                subprocess.Popen(
                    [sys.executable, HOOK], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=self.env
                )
                for _ in range(2)
            ]
            for hook in hooks:
                hook.stdin.write(payload)
                hook.stdin.flush()
            self.assertEqual(sum(bool(hook.communicate()[0]) for hook in hooks), 1)


class InstallerTest(HomeTestCase):
    EVENTS = ["PostToolUse", "PostToolUseFailure"]
    THEIRS = {
        "model": "opus",
        "hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "say café"}]}],
            "PostToolUse": [
                {"matcher": "Edit", "hooks": [{"type": "command", "command": "ruff format"}]},
                {"matcher": "Write", "hooks": []},
            ],
            "PostToolUseFailure": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "log-failure"}]}],
        },
    }

    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.home, ".claude", "settings.json")
        self.use_claude("2.1.349 (Claude Code)")

    def use_claude(self, version):
        folder = os.path.join(self.home, "bin")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "claude"), "w") as fh:
            fh.write(f"#!/bin/sh\necho '{version}'\n")
        os.chmod(fh.name, 0o755)
        self.env["PATH"] = f"{folder}:/usr/bin:/bin"

    def run_installer(self, *args, code=0):
        done = subprocess.run([sys.executable, INSTALLER, *args], capture_output=True, text=True, env=self.env)
        self.assertEqual(done.returncode, code, done.stderr)
        return done.stdout.strip()

    def write(self, settings):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, ensure_ascii=False)

    def read(self):
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    @staticmethod
    def entry(script=HOOK):
        return {"matcher": "Bash", "hooks": [{"type": "command", "command": f'python3 "{script}"'}]}

    def with_old_hook(self):
        """Other people's hooks, with our old one in a group of its own and next to one of theirs."""
        settings = json.loads(json.dumps(self.THEIRS))
        old = self.entry("/gone/.claude/skills/steadwing/scripts/steadwing_rca_hook.py")
        settings["hooks"]["PostToolUse"].insert(0, old)
        settings["hooks"]["PostToolUse"][1]["hooks"].append(dict(old["hooks"][0]))
        return settings

    def test_installs_for_both_events_and_only_once(self):
        self.assertEqual(self.run_installer("--check"), "not installed")
        self.run_installer()
        self.assertEqual(self.read(), {"hooks": {event: [self.entry()] for event in self.EVENTS}})
        self.assertEqual(self.run_installer("--check"), "up to date")
        self.assertIn("nothing to do", self.run_installer())
        self.assertEqual(self.read(), {"hooks": {event: [self.entry()] for event in self.EVENTS}})

    def test_updates_only_our_old_hook(self):
        self.write(self.with_old_hook())
        self.assertEqual(self.run_installer("--check"), "update available")
        self.assertIn("Updated", self.run_installer())
        expected = json.loads(json.dumps(self.THEIRS))
        for event in self.EVENTS:
            expected["hooks"][event].append(self.entry())
        self.assertEqual(self.read(), expected)
        self.assertEqual(self.run_installer("--check"), "up to date")

    def test_updates_an_old_entry_for_this_script(self):
        self.write({"hooks": {"PostToolUse": [self.entry()]}})
        self.assertEqual(self.run_installer("--check"), "update available")
        self.run_installer()
        self.assertEqual(self.read(), {"hooks": {event: [self.entry()] for event in self.EVENTS}})

    def test_accepts_the_same_hook_from_another_project(self):
        copy = os.path.join(self.home, "steadwing_rca_hook.py")
        shutil.copy(HOOK, copy)
        settings = {"hooks": {event: [self.entry(copy)] for event in self.EVENTS}}
        self.write(settings)
        self.assertEqual(self.run_installer("--check"), "up to date")
        self.run_installer()
        self.assertEqual(self.read(), settings)

    def test_uninstall_removes_only_our_hooks(self):
        self.write(self.THEIRS)
        self.run_installer()
        self.run_installer("--uninstall")
        self.assertEqual(self.read(), self.THEIRS)
        with open(self.path, encoding="utf-8") as fh:
            self.assertIn("café", fh.read())

        self.write(self.with_old_hook())
        self.run_installer("--uninstall")
        self.assertEqual(self.read(), self.THEIRS)

        self.write({"model": "opus"})
        self.run_installer()
        self.run_installer("--uninstall")
        self.assertEqual(self.read(), {"model": "opus"})

    def test_leaves_out_the_failure_event_where_it_is_unknown(self):
        for version in ["2.0.55 (Claude Code)", "v20.11.0"]:
            with self.subTest(version=version):
                self.use_claude(version)
                self.write({"model": "opus"})
                self.assertIn("2.0.56 or later", self.run_installer())
                self.assertEqual(self.read(), {"model": "opus", "hooks": {"PostToolUse": [self.entry()]}})
                self.assertEqual(self.run_installer("--check"), "up to date")
        self.use_claude("2.0.56 (Claude Code)")
        self.assertEqual(self.run_installer("--check"), "update available")

    def test_the_oldest_version_counts(self):
        self.use_claude("2.0.55 (Claude Code)")
        old = os.path.join(self.home, "old-claude")
        shutil.move(os.path.join(self.home, "bin", "claude"), old)
        self.use_claude("2.1.349 (Claude Code)")
        self.env["CLAUDE_CODE_EXECPATH"] = old
        self.run_installer()
        self.assertEqual(self.read(), {"hooks": {"PostToolUse": [self.entry()]}})

    def test_does_not_overwrite_a_file_it_cannot_read(self):
        for content in ["{not json", "[]", '{"hooks": []}', '{"hooks": {"PostToolUse": {}}}']:
            with self.subTest(content=content):
                self.write({})
                with open(self.path, "w") as fh:
                    fh.write(content)
                self.run_installer(code=1)
                with open(self.path) as fh:
                    self.assertEqual(fh.read(), content)


if __name__ == "__main__":
    unittest.main()
