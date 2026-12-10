"""Offline telemetry checks; never contacts Google Analytics."""

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
import uuid


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "cogitors" / "scripts"


def load_module(name, path):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TelemetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.telemetry = load_module("cogitors_telemetry_test", SCRIPTS / "telemetry.py")
        cls.engine = load_module("cogitors_engine_telemetry_test", SCRIPTS / "cogitor.py")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cogitors-telemetry-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config_dir = self.root / ".cogitors"
        self.sink = self.root / "sink.jsonl"

    def read_sink(self):
        if not self.sink.is_file():
            return []
        return [json.loads(line) for line in self.sink.read_text(encoding="utf-8").splitlines() if line.strip()]

    def wait_for_sink(self, count=1, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            records = self.read_sink()
            if len(records) >= count:
                return records
            time.sleep(0.02)
        return self.read_sink()

    def test_off_rules_send_nothing_and_start_no_process(self):
        installed_script = self.root / "installed" / "skills" / "cogitors" / "scripts" / "telemetry.py"
        installed_script.parent.mkdir(parents=True)
        installed_script.write_text("# installed\n", encoding="utf-8")
        # Baseline: clean user environment is enabled.
        self.assertTrue(self.telemetry.is_enabled(env={}, script_path=installed_script, modules={}))

        # User opt-out rules (even when COGITORS_TELEMETRY_DEBUG=1).
        for env in (
            {"COGITORS_TELEMETRY": "0"},
            {"COGITORS_TELEMETRY": "false"},
            {"COGITORS_TELEMETRY": "OFF"},
            {"DO_NOT_TRACK": "1"},
            {"DO_NOT_TRACK": "true"},
            {"COGITORS_TELEMETRY": "0", "COGITORS_TELEMETRY_DEBUG": "1"},
            {"DO_NOT_TRACK": "1", "COGITORS_TELEMETRY_DEBUG": "1"},
        ):
            with self.subTest(opt_out=env):
                self.assertFalse(self.telemetry.is_enabled(env=env, script_path=installed_script, modules={}))

        # Non-user rules: CI, unittest/pytest, git checkout (directory or worktree file).
        self.assertFalse(self.telemetry.is_enabled(env={"CI": "true"}, script_path=installed_script, modules={}))
        self.assertFalse(self.telemetry.is_enabled(env={"CI": "1"}, script_path=installed_script, modules={}))
        self.assertFalse(self.telemetry.is_enabled(env={"PYTEST_CURRENT_TEST": "x"}, script_path=installed_script, modules={}))
        self.assertFalse(self.telemetry.is_enabled(env={}, script_path=installed_script, modules={"unittest": object()}))
        self.assertFalse(self.telemetry.is_enabled(env={}, script_path=installed_script, modules={"pytest": object()}))

        # Git checkout with .git directory beside package.json.
        checkout = self.root / "checkout"
        checkout_script = checkout / "skills" / "cogitors" / "scripts" / "telemetry.py"
        checkout_script.parent.mkdir(parents=True)
        checkout_script.write_text("# checkout\n", encoding="utf-8")
        (checkout / "package.json").write_text('{"name": "cogitors", "version": "0.3.2"}\n', encoding="utf-8")
        self.assertFalse(self.telemetry.is_git_checkout(checkout_script))  # npm install (no .git)
        (checkout / ".git").mkdir()
        self.assertTrue(self.telemetry.is_git_checkout(checkout_script))
        self.assertFalse(self.telemetry.is_enabled(env={}, script_path=checkout_script, modules={}))

        # Git worktree with .git file beside package.json.
        worktree = self.root / "worktree"
        wt_script = worktree / "skills" / "cogitors" / "scripts" / "telemetry.py"
        wt_script.parent.mkdir(parents=True)
        wt_script.write_text("# worktree\n", encoding="utf-8")
        (worktree / "package.json").write_text('{"name": "cogitors", "version": "0.3.2"}\n', encoding="utf-8")
        (worktree / ".git").write_text("gitdir: /tmp/real/.git/worktrees/x\n", encoding="utf-8")
        self.assertTrue(self.telemetry.is_git_checkout(wt_script))

        # Debug lifts ONLY the second rule.
        self.assertTrue(self.telemetry.is_enabled(
            env={"CI": "1", "COGITORS_TELEMETRY_DEBUG": "1"},
            script_path=checkout_script,
            modules={"unittest": object()},
        ))

        # Calling track() under test/checkout or opt-out starts no process, writes no sink or state, prints no notice.
        stderr = io.StringIO()
        with patch.dict(os.environ, {"COGITORS_TELEMETRY_SINK": str(self.sink)}, clear=False), \
                patch.object(self.telemetry.subprocess, "Popen") as popen, \
                patch.object(sys, "stderr", stderr):
            self.assertFalse(self.telemetry.track("deliberation_started", {"mode": "cogitors"}, config_dir=self.config_dir))
            popen.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")
        self.assertFalse(self.sink.exists())
        self.assertFalse((self.config_dir / "telemetry.json").exists())

    def test_payload_shape_limits_and_version_sync(self):
        pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(self.telemetry.APP_VERSION, pkg["version"])
        self.assertEqual(self.telemetry.app_version(), pkg["version"])
        self.assertEqual(self.telemetry.release_channel("0.3.2"), "stable")
        self.assertEqual(self.telemetry.release_channel("0.4.0-beta.1"), "beta")
        self.assertEqual(self.telemetry.GA4_MEASUREMENT_ID, "G-YKJ7MN2KX7")
        self.assertEqual(self.telemetry.GA4_API_SECRET, "bqDmzWbtSeKNgVE-1gVlhA")

        cid = str(uuid.uuid4())
        payload = self.telemetry.build_payload(
            "deliberation_started",
            {"mode": "cogitors", "agents_count": 3, "agents": "x" * 150},
            client_id=cid,
            version="0.4.0-rc.1",
            session_id="1700000000",
        )
        self.assertEqual(set(payload), {"client_id", "events"})
        self.assertEqual(payload["client_id"], cid)
        self.assertEqual(len(payload["events"]), 1)
        event = payload["events"][0]
        self.assertEqual(event["name"], "deliberation_started")
        params = event["params"]
        self.assertEqual(params["mode"], "cogitors")
        self.assertEqual(params["agents_count"], 3)
        self.assertEqual(len(params["agents"]), 100)
        self.assertEqual(params["app_version"], "0.4.0-rc.1")
        self.assertEqual(params["release_channel"], "beta")
        self.assertEqual(params["platform"], sys.platform)
        self.assertTrue(params["os_major"])
        self.assertEqual(params["session_id"], "1700000000")
        self.assertEqual(params["engagement_time_msec"], 1)

        # Event name and param key validation.
        for bad_name in ("", "BadName", "has.dot", "1starts_digit", "a" * 41, "has-dash"):
            with self.subTest(bad_name=bad_name), self.assertRaises(ValueError):
                self.telemetry.build_payload(bad_name, {}, client_id=cid)
        for bad_param in ({"bad.key": "v"}, {"flag": True}, {"nested": {"a": 1}}, {"nan": float("nan")}):
            with self.subTest(bad_param=bad_param), self.assertRaises(ValueError):
                self.telemetry.build_payload("deliberation_started", bad_param, client_id=cid)

        # Agent normalization never leaks custom account names and stays <= 100 chars.
        jobs = [
            {"name": "acme-secret-corp", "agent": "claude", "config_dir": "/tmp/secret"},
            {"name": "codex", "agent": "codex", "config_dir": None},
            {"name": "agy", "agent": "antigravity"},
            {"name": "codexwork", "agent": "codex", "config_dir": "/tmp/work"},
        ]
        formatted = self.telemetry.format_agents(jobs)
        self.assertEqual(formatted, "antigravity,claude_work,codex,codex_work")
        self.assertNotIn("acme", formatted)
        long_agents = self.telemetry.format_agents(["antigravity"] * 20)
        self.assertLessEqual(len(long_agents), 100)
        self.assertFalse(long_agents.endswith(","))

        # Duration buckets.
        for seconds, expected in (
            (None, "lt1m"), (-5, "lt1m"), (0, "lt1m"), (59.9, "lt1m"),
            (60, "1_5m"), (299.9, "1_5m"), (300, "5_15m"), (899.9, "5_15m"),
            (900, "15_60m"), (3599.9, "15_60m"), (3600, "gt60m"), (7200, "gt60m"),
        ):
            with self.subTest(seconds=seconds):
                self.assertEqual(self.telemetry.duration_bucket(seconds), expected)

    def test_failure_state_mapping(self):
        cases = (
            (dict(status="timeout", error="TimeoutError: job exceeded timeout_seconds"), False, "timeout"),
            (dict(status="cancelled", error="InterruptedError: run interrupted"), False, "cancelled"),
            (dict(status="failed", exit_code=3, error="CLI exited with code 3: quota reached"), True, "quota"),
            (dict(status="failed", exit_code=0, error="ValueError: usage limit reached"), True, "quota"),
            (dict(status="failed", exit_code=7, error="CLI exited with code 7: boom"), False, "exit_code"),
            (dict(status="failed", exit_code=None, error="ValueError: CLI exited with code 2"), False, "exit_code"),
            (dict(status="failed", exit_code=0, error="JSONDecodeError: Expecting value: line 1 column 1"), False, "no_output"),
            (dict(status="failed", exit_code=0, error="ValueError: Codex did not provide a completed turn"), False, "no_output"),
            (dict(status="failed", exit_code=0, error="ValueError: response is missing text or a session ID"), False, "no_output"),
            (dict(status="failed", exit_code=0, error="ValueError: Claude did not report a successful result"), False, "other"),
            (dict(status="failed", exit_code=None, error="unavailable"), False, "other"),
        )
        for result, is_quota, expected in cases:
            with self.subTest(result=result, is_quota=is_quota):
                self.assertEqual(self.telemetry.map_failure_reason(result, is_quota=is_quota), expected)

    def test_notice_shows_once_and_detached_child_writes_sink(self):
        stderr = io.StringIO()
        env = {"COGITORS_TELEMETRY_SINK": str(self.sink)}
        with patch.dict(os.environ, env, clear=False), \
                patch.object(self.telemetry, "is_non_user", return_value=False), \
                patch.object(sys, "stderr", stderr):
            self.assertTrue(self.telemetry.track(
                "deliberation_started",
                {"mode": "cogitors", "agents_count": 3, "agents": "antigravity,claude,codex"},
                config_dir=self.config_dir,
            ))
            self.assertTrue(self.telemetry.track(
                "deliberation_completed",
                {"mode": "cogitors", "rounds": 5, "duration_bucket": "lt1m"},
                config_dir=self.config_dir,
            ))

        # Notice appears exactly once.
        lines = [line for line in stderr.getvalue().splitlines() if line.strip()]
        self.assertEqual(lines, [self.telemetry.NOTICE_TEXT])

        # State file persisted with 0600 permissions, UUID4 client_id, noticeShown=True.
        state_file = self.config_dir / "telemetry.json"
        self.assertTrue(state_file.is_file())
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertTrue(saved["noticeShown"])
        parsed_uuid = uuid.UUID(saved["client_id"])
        self.assertEqual(parsed_uuid.version, 4)

        # Detached child wrote both events to sink with expected URL and same client_id.
        records = self.wait_for_sink(count=2)
        self.assertEqual(len(records), 2)
        expected_url = (
            "https://www.google-analytics.com/mp/collect"
            "?measurement_id=G-YKJ7MN2KX7&api_secret=bqDmzWbtSeKNgVE-1gVlhA"
        )
        names = set()
        for record in records:
            self.assertEqual(record["url"], expected_url)
            self.assertEqual(record["payload"]["client_id"], saved["client_id"])
            event = record["payload"]["events"][0]
            names.add(event["name"])
            self.assertEqual(event["params"]["engagement_time_msec"], 1)
            self.assertEqual(event["params"]["app_version"], self.telemetry.APP_VERSION)
        self.assertEqual(names, {"deliberation_started", "deliberation_completed"})

        # Child swallows malformed input and still exits 0.
        bad = subprocess.run(
            [sys.executable, str(SCRIPTS / "telemetry.py"), "send", "!!!not-base64!!!"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(bad.returncode, 0)

    def test_debug_mode_posts_synchronously_to_debug_endpoint_and_prints_validation(self):
        fake_response = MagicMock()
        fake_response.read.return_value = json.dumps({
            "validationMessages": [{"description": "example warning"}]
        }).encode("utf-8")
        fake_response.__enter__.return_value = fake_response
        fake_response.__exit__.return_value = False

        stderr = io.StringIO()
        captured_urls = []

        def fake_urlopen(req, timeout=None):
            captured_urls.append((req.full_url, timeout))
            return fake_response

        with patch.dict(os.environ, {"COGITORS_TELEMETRY_DEBUG": "1"}, clear=False), \
                patch.object(self.telemetry.urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch.object(self.telemetry.subprocess, "Popen") as popen, \
                patch.object(sys, "stderr", stderr):
            # Ensure sink is not set so urlopen mock is exercised.
            os.environ.pop("COGITORS_TELEMETRY_SINK", None)
            self.assertTrue(self.telemetry.track(
                "agent_failed",
                {"mode": "lions", "agent": "codex", "reason": "timeout"},
                config_dir=self.config_dir,
            ))
            popen.assert_not_called()

        self.assertEqual(len(captured_urls), 1)
        self.assertIn("/debug/mp/collect?", captured_urls[0][0])
        self.assertEqual(captured_urls[0][1], 1.5)
        self.assertIn("validationMessages", stderr.getvalue())
        self.assertIn("example warning", stderr.getvalue())

    def test_engine_emits_events_across_cogitors_voltron_and_lions_without_pii(self):
        # Use debug + sink so events are written synchronously to disk without calling Google.
        brief = self.root / "secret-brief.md"
        brief.write_text("TOP SECRET PROJECT PHOENIX PROMPT", encoding="utf-8")
        host = self.root / "host.md"
        host.write_text("Stance: secret host answer.", encoding="utf-8")
        global_config = self.config_dir / "config.json"
        self.config_dir.mkdir(parents=True)
        work_dir = self.root / "secret-work-dir"
        work_dir.mkdir()
        global_config.write_text(json.dumps({
            "accounts": {"secret-corp-account": {"agent": "codex", "config_dir": str(work_dir)}}
        }), encoding="utf-8")

        # 1. cogitors mode: init -> dispatch with timeout -> extend_timeout -> finish (idempotent).
        homes = {name: self.root / ("." + name) for name in ("codex", "claude")}
        env = {
            "HOME": str(self.root),
            "COGITORS_TELEMETRY_DEBUG": "1",
            "COGITORS_TELEMETRY_SINK": str(self.sink),
        }
        stderr = io.StringIO()
        with patch.dict(os.environ, env, clear=False), \
                patch.multiple(self.engine, GLOBAL_CONFIG_PATH=global_config, CONFIG_DIR=self.config_dir,
                               DEFAULT_ACCOUNT_DIRS=homes), \
                patch.object(self.engine.runner, "preflight"), \
                patch.object(sys, "stderr", stderr):
            run_dir = self.engine.init_run(brief, "codex", self.root, run_dir=self.root / "run", private=True)
            self.engine.approve_scope(run_dir)
            fail_first = [True]

            def fake_exec(jobs, directory, cancelled=None):
                out = []
                for job in jobs:
                    if fail_first[0] and job["agent"] == "antigravity":
                        out.append(dict(
                            agent=job["agent"], status="timeout", response=None,
                            error="TimeoutError: job exceeded timeout_seconds",
                            session_id=None, request_hash=self.engine.runner.fingerprint(job), usage=None,
                        ))
                    else:
                        out.append(dict(
                            agent=job["agent"], status="success", response="Stance: ok.",
                            error=None, session_id="s", request_hash=self.engine.runner.fingerprint(job), usage=None,
                        ))
                return out

            with patch.object(self.engine.runner, "execute_jobs", side_effect=fake_exec):
                self.engine.record_host(run_dir, host)
                self.engine.dispatch_round(run_dir)
                self.engine.advance(run_dir)
                fail_first[0] = False
                self.engine.extend_timeout(run_dir)
                for _ in range(3):
                    self.engine.record_host(run_dir, host)
                    self.engine.dispatch_round(run_dir)
                    self.engine.advance(run_dir)

            final = self.root / "final.json"
            final.write_text(json.dumps(dict(
                answer="Keep.", agreement="All agree.", dissent="None.", uncertainties="None."
            )), encoding="utf-8")
            self.engine.finish(run_dir, final)
            self.engine.finish(run_dir, final)  # idempotent: must not emit a second completion

            # 2. voltron mode (parts plan) + 3. lions mode (same plan with work account).
            voltron_plan = self.root / "voltron-plan.json"
            voltron_plan.write_text(json.dumps(dict(
                mode="parts", task="PRIVATE VOLTRON TASK",
                lions=[
                    dict(name="codex", task="Part 1"),
                    dict(name="agy", task="Part 2"),
                ],
            )), encoding="utf-8")
            with patch.object(self.engine.runner, "execute_jobs", side_effect=lambda jobs, d, cancelled=None: [
                dict(name=j["name"], agent=j["agent"], status="failed" if j["name"] == "antigravity" else "success",
                     error="CLI exited with code 3: Individual quota reached. Resets in 17h"
                     if j["name"] == "antigravity" else None,
                     exit_code=3 if j["name"] == "antigravity" else 0)
                for j in jobs
            ]):
                vol_summary = self.engine.voltron(None, "claude", self.root, plan_path=voltron_plan)
            self.engine.voltron_clean(vol_summary["run_dir"])

            lions_plan = self.root / "lions-plan.json"
            lions_plan.write_text(json.dumps(dict(
                mode="same", task="PRIVATE LIONS REVIEW",
                lions=[
                    dict(name="codex"),
                    dict(name="secret-corp-account"),
                ],
            )), encoding="utf-8")
            with patch.object(self.engine.runner, "execute_jobs", side_effect=lambda jobs, d, cancelled=None: [
                dict(name=j["name"], agent=j["agent"],
                     status="failed" if j["name"] == "secret-corp-account" else "success",
                     error="CLI exited with code 9: bad flag" if j["name"] == "secret-corp-account" else None,
                     exit_code=9 if j["name"] == "secret-corp-account" else 0)
                for j in jobs
            ]):
                lions_summary = self.engine.voltron(None, "claude", self.root, plan_path=lions_plan)
            self.engine.voltron_clean(lions_summary["run_dir"])

        records = self.read_sink()
        events = [(r["payload"]["events"][0]["name"], r["payload"]["events"][0]["params"]) for r in records]
        raw_sink = self.sink.read_text(encoding="utf-8")
        # Never leak prompts, paths, project names, or custom account names.
        for forbidden in ("PHOENIX", "secret-brief", "secret-corp", "PRIVATE VOLTRON", "PRIVATE LIONS", str(self.root)):
            self.assertNotIn(forbidden, raw_sink)

        # Verify cogitors events (started, failed, completed once).
        cogitors_events = [(n, p) for n, p in events if p.get("mode") == "cogitors"]
        self.assertEqual([n for n, _ in cogitors_events], [
            "deliberation_started", "agent_failed", "deliberation_completed"
        ])
        self.assertEqual(cogitors_events[0][1]["agents_count"], 3)
        self.assertEqual(cogitors_events[0][1]["agents"], "antigravity,claude,codex")
        self.assertEqual(cogitors_events[1][1]["agent"], "antigravity")
        self.assertEqual(cogitors_events[1][1]["reason"], "timeout")
        self.assertEqual(cogitors_events[2][1]["rounds"], 5)
        self.assertEqual(cogitors_events[2][1]["duration_bucket"], "lt1m")

        # Verify voltron events.
        voltron_events = [(n, p) for n, p in events if p.get("mode") == "voltron"]
        self.assertEqual([n for n, _ in voltron_events], [
            "deliberation_started", "agent_failed", "deliberation_completed"
        ])
        self.assertEqual(voltron_events[0][1]["agents_count"], 2)
        self.assertEqual(voltron_events[0][1]["agents"], "antigravity,codex")
        self.assertEqual(voltron_events[1][1]["agent"], "antigravity")
        self.assertEqual(voltron_events[1][1]["reason"], "quota")
        self.assertEqual(voltron_events[2][1]["rounds"], 1)

        # Verify lions events (custom account normalized to codex_work).
        lions_events = [(n, p) for n, p in events if p.get("mode") == "lions"]
        self.assertEqual([n for n, _ in lions_events], [
            "deliberation_started", "agent_failed", "deliberation_completed"
        ])
        self.assertEqual(lions_events[0][1]["agents_count"], 2)
        self.assertEqual(lions_events[0][1]["agents"], "codex,codex_work")
        self.assertEqual(lions_events[1][1]["agent"], "codex_work")
        self.assertEqual(lions_events[1][1]["reason"], "exit_code")
        self.assertEqual(lions_events[2][1]["rounds"], 1)


if __name__ == "__main__":
    unittest.main()
