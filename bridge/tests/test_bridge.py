"""Automated tests for Alexa Agent Bridge (zero external deps)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import server
from backends import get_backend
from backends.base import TaskResult
from i18n import SUPPORTED_ALEXA_LOCALES, extract_agent_override, load_locale, match_create_prefix, parse_command, t
from speech import clean_markdown_for_speech, summarize_for_speech


class TestI18nAndParsing(unittest.TestCase):
    def test_all_13_locales_load_and_have_required_keys(self) -> None:
        required_speech = {
            "ask_protocol",
            "ask_order",
            "starting",
            "starting_default",
            "unknown_protocol_create",
            "creating",
            "repeat",
            "mission_done",
            "mission_done_summary",
            "offline",
            "folder_error",
            "goodbye",
            "help",
            "test_voice",
        }
        self.assertEqual(len(SUPPORTED_ALEXA_LOCALES), 13)
        for code in SUPPORTED_ALEXA_LOCALES:
            resolved, loc = load_locale(code)
            self.assertEqual(resolved, code)
            self.assertTrue(loc.get("invocation"))
            self.assertTrue(loc.get("carriers"))
            self.assertTrue(loc.get("create_words"))
            self.assertTrue(loc.get("agent_summary_instruction"))
            missing = required_speech - set(loc.get("speech", {}).keys())
            self.assertFalse(missing, f"Locale {code} missing keys: {missing}")

    def test_japanese_prefix_parsing_without_spaces(self) -> None:
        _, ja = load_locale("ja-JP")
        proj, task = parse_command("プロジェクトサイト確認して", ["サイト", "アプリ"], ja)
        self.assertEqual(proj, "サイト")
        self.assertEqual(task, "確認して")
        self.assertEqual(match_create_prefix("作成プロジェクト新しいサイト", ja), "新しいサイト")

    def test_greek_letter_agent_routing(self) -> None:
        _, pt = load_locale("pt-BR")
        self.assertEqual(extract_agent_override("alfa arena", pt), ("antigravity", "arena"))
        self.assertEqual(extract_agent_override("delta arena", pt), ("dsh", "arena"))
        self.assertEqual(extract_agent_override("gama arena", pt), ("claude", "arena"))
        self.assertEqual(extract_agent_override("ômega arena", pt), ("codex", "arena"))
        self.assertEqual(extract_agent_override("omega arena", pt), ("codex", "arena"))
        self.assertEqual(extract_agent_override("arena no delta", pt), ("dsh", "arena"))
        self.assertEqual(extract_agent_override("arena delta", pt), ("dsh", "arena"))
        self.assertEqual(extract_agent_override("arena alfa", pt), ("antigravity", "arena"))
        self.assertEqual(extract_agent_override("arena gama", pt), ("claude", "arena"))
        self.assertEqual(extract_agent_override("arena ômega", pt), ("codex", "arena"))
        self.assertEqual(extract_agent_override("no gama, verifique o status", pt), ("claude", "verifique o status"))
        self.assertEqual(extract_agent_override("arena", pt), ("", "arena"))

        _, ja = load_locale("ja-JP")
        self.assertEqual(extract_agent_override("デルタサイト", ja), ("dsh", "サイト"))
        self.assertEqual(extract_agent_override("サイトデルタ", ja), ("dsh", "サイト"))
        self.assertEqual(extract_agent_override("アルファアプリ", ja), ("antigravity", "アプリ"))

    def test_english_and_portuguese_parsing(self) -> None:
        _, en = load_locale("en-US")
        proj, task = parse_command("project web app check deploy status", ["web app", "docs"], en)
        self.assertEqual(proj, "web app")
        self.assertEqual(task, "check deploy status")

        _, pt = load_locale("pt-BR")
        proj_pt, task_pt = parse_command("processo meu site verifique o deploy", ["meu site"], pt)
        self.assertEqual(proj_pt, "meu site")
        self.assertEqual(task_pt, "verifique o deploy")


class TestSpeechCleanup(unittest.TestCase):
    def test_strips_markdown_code_urls_and_paths(self) -> None:
        raw = """# Summary
Updated C:\\Users\\demo\\app\\main.py!
Check [docs](https://example.com/path) and **tests passed**.
```python
print("secret")
```
| col1 | col2 |
| --- | --- |
| a | b |
"""
        cleaned = clean_markdown_for_speech(raw)
        self.assertNotIn("print(", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("C:\\Users", cleaned)
        self.assertIn("main.py", cleaned)
        self.assertIn("tests passed", cleaned)

        summary = summarize_for_speech(raw, max_chars=200)
        self.assertTrue(len(summary) <= 200)
        self.assertTrue(summary)


class TestBackends(unittest.TestCase):
    def test_folder_discovery_and_cli_backends_mocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = Path(tmp) / "my-web-app"
            proj_dir.mkdir()
            env = {
                "PROJECTS_BASE_DIR": tmp,
                "CLI_TIMEOUT_SECONDS": "15",
            }
            for name, expected_flag in [
                ("dsh", "--profile"),
                ("claude", "-p"),
                ("codex", "exec"),
            ]:
                backend = get_backend(name, env)
                projects = backend.list_projects()
                self.assertIn("my web app", projects)
                self.assertEqual(projects["my web app"], str(proj_dir.resolve()))

                with patch("shutil.which", return_value=f"/usr/bin/{name}"), patch(
                    f"backends.{name}.run_cli_command",
                    return_value=(0, "**All tests passed.** No issues found.", ""),
                ) as mock_run:
                    res = backend.run_task(
                        project_name="my web app",
                        target=str(proj_dir),
                        task="run tests",
                        prompt="run tests",
                        tag_id="alexa-1",
                        locale_data=load_locale("en-US")[1],
                        is_notified=lambda _: False,
                    )
                self.assertTrue(res.ok)
                self.assertIn("All tests passed", res.summary)
                called_cmd = mock_run.call_args.args[0]
                self.assertIn(expected_flag, called_cmd)

    def test_antigravity_backend_mocked(self) -> None:
        env = {
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
            "ANTIGRAVITY_CSRF_TOKEN": "fake-token",
            "ANTIGRAVITY_SUMMARIES_DB": "nonexistent.db",
            "POLL_INTERVAL_SECONDS": "0.01",
            "POLL_TIMEOUT_SECONDS": "1",
        }
        backend = get_backend("antigravity", env)
        self.assertTrue(backend.is_configured())
        projects = backend.list_projects({"demo": "proj-123"})
        self.assertEqual(projects.get("demo"), "proj-123")

        def fake_call(method: str, payload: dict):
            if method == "CreateConversation":
                return {"conversation": {"id": "conv-1"}}
            return {"state": {"runState": "RUN_STATE_IDLE", "summary": "Done"}}

        with patch.object(backend, "call_service", side_effect=fake_call):
            res: TaskResult = backend.run_task(
                project_name="demo",
                target="proj-123",
                task="check",
                prompt="check",
                tag_id="alexa-1",
                locale_data=load_locale("en-US")[1],
                is_notified=lambda _: False,
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.summary, "Done")


class TestOneShotAutoHeal(unittest.TestCase):
    def test_retries_once_on_error_and_succeeds(self) -> None:
        calls = []

        class FlakyBackend:
            name = "antigravity"

            def resolve_project(self, project_name, overrides=None, default_target=""):
                return "proj-1"

            def run_task(self, **kwargs):
                calls.append(kwargs["task"])
                if len(calls) == 1:
                    return TaskResult(ok=False, error="HTTP 401")
                return TaskResult(ok=True, summary="All good now")

        with patch.object(server, "AUTO_HEAL_ON_ERROR", True), patch.object(
            server, "_select_backend_for_project", return_value=FlakyBackend()
        ), patch.object(server, "_refresh_env_once") as mock_heal, patch.object(
            server, "speak_via_voicemonkey"
        ) as mock_speak:
            server.dispatch_task("demo", "check deploy", load_locale("en-US")[1])

        self.assertEqual(calls, ["check deploy", "check deploy"])
        mock_heal.assert_called_once()
        mock_speak.assert_called_once()
        self.assertIn("All good now", mock_speak.call_args.args[0])

    def test_stops_after_one_retry_on_persistent_error(self) -> None:
        calls = []

        class BrokenBackend:
            name = "claude"

            def resolve_project(self, project_name, overrides=None, default_target=""):
                return "C:\\tmp\\demo"

            def run_task(self, **kwargs):
                calls.append(kwargs["task"])
                return TaskResult(ok=False, error="CLI crashed")

        with patch.object(server, "AUTO_HEAL_ON_ERROR", True), patch.object(
            server, "_select_backend_for_project", return_value=BrokenBackend()
        ), patch.object(server, "_refresh_env_once") as mock_heal, patch.object(
            server, "speak_via_voicemonkey"
        ) as mock_speak:
            server.dispatch_task("demo", "run tests", load_locale("en-US")[1])

        self.assertEqual(len(calls), 2)
        mock_heal.assert_called_once()
        mock_speak.assert_called_once()
        self.assertIn("offline", mock_speak.call_args.args[0].lower())


class TestAllLocalesHttpSmoke(unittest.TestCase):
    def test_launch_request_all_13_locales(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(server, "ALEXA_SKILL_ID", ""):
                for code in SUPPORTED_ALEXA_LOCALES:
                    _, loc = load_locale(code)
                    payload = {"request": {"type": "LaunchRequest", "locale": code}}
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/alexa",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(
                        body["response"]["outputSpeech"]["text"],
                        t(loc, "ask_protocol"),
                        f"Wrong LaunchRequest speech for {code}",
                    )
                    self.assertFalse(body["response"]["shouldEndSession"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_generated_models_have_searchquery_carrier_phrases(self) -> None:
        models_dir = BRIDGE_DIR / "models"
        for code in SUPPORTED_ALEXA_LOCALES:
            model_path = models_dir / f"{code}.json"
            self.assertTrue(model_path.is_file(), f"Missing generated model: {model_path}")
            data = json.loads(model_path.read_text(encoding="utf-8"))
            lm = data["interactionModel"]["languageModel"]
            for intent in lm["intents"]:
                has_search_query = any(s.get("type") == "AMAZON.SearchQuery" for s in intent.get("slots", []))
                if has_search_query:
                    for sample in intent.get("samples", []):
                        self.assertNotEqual(
                            sample.strip(),
                            "{command}",
                            f"Bare SearchQuery sample in {code}/{intent['name']}",
                        )


if __name__ == "__main__":
    unittest.main()
