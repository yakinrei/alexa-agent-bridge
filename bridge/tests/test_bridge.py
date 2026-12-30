"""Automated tests for Alexa Agent Bridge (zero external deps)."""

from __future__ import annotations

import base64
import datetime as dt
import json
import queue
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import alexa_security
import sandbox
import server
from task_store import EventBus, TaskScheduler, TaskStore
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


class TestTaskStoreAndSandbox(unittest.TestCase):
    def test_sqlite_task_lifecycle_recovery_and_sse_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tasks.db"
            bus = EventBus()
            sub = bus.subscribe()
            store = TaskStore(db_path, bus)

            t1 = store.create_task(backend="dsh", project="Arena", task_text="run audit", origin="api")
            self.assertEqual(t1["id"], 1)
            self.assertEqual(t1["status"], "queued")

            store.mark_running(t1["id"], backend="dsh")
            store.set_pid(t1["id"], 12345)
            store.heartbeat(t1["id"])
            latest = store.get_latest_for_project("arena")
            self.assertIsNotNone(latest)
            self.assertEqual(latest["id"], 1)
            self.assertEqual(latest["pid"], 12345)

            # Simulate restart: leftover running task marked interrupted
            t2 = store.create_task(backend="claude", project="Sites", task_text="build")
            store.mark_running(t2["id"])
            store2 = TaskStore(db_path, bus)
            count = store2.mark_interrupted_on_boot()
            self.assertEqual(count, 2)
            self.assertEqual(store2.get_task(t2["id"])["errorClass"], "interrupted")

            # Queued task cancelled immediately
            t3 = store2.create_task(backend="codex", project="Docs", task_text="lint")
            cancelled = store2.request_cancel(t3["id"])
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertEqual(store2.stats()["cancelled"], 1)

            # Verify SSE frames were published
            seen_events = []
            while True:
                try:
                    frame = sub.get_nowait()
                    if frame.startswith("event: "):
                        seen_events.append(frame.splitlines()[0].split(": ", 1)[1])
                except queue.Empty:
                    break
            self.assertIn("task.created", seen_events)
            self.assertIn("task.cancelled", seen_events)
            bus.unsubscribe(sub)

    def test_sandbox_cwd_confinement_and_env_scrubbing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "projects"
            proj = base / "arena"
            outside = Path(tmp) / "outside"
            proj.mkdir(parents=True)
            outside.mkdir(parents=True)

            self.assertEqual(sandbox.validate_project_cwd(str(proj), str(base)), str(proj.resolve()))
            with self.assertRaises(sandbox.SandboxViolationError):
                sandbox.validate_project_cwd(str(outside), str(base))
            with self.assertRaises(sandbox.SandboxViolationError):
                sandbox.validate_project_cwd(str(Path.home() / ".ssh"))

        with patch.dict(
            "os.environ",
            {
                "VOICEMONKEY_TOKEN": "super-secret",
                "NOTIFY_SECRET": "top-secret",
                "ANTIGRAVITY_CSRF_TOKEN": "csrf-secret",
                "OPENAI_API_KEY": "provider-key-kept",
            },
            clear=False,
        ):
            clean = sandbox.build_sanitized_env({"ALEXA_BRIDGE_ORIGIN": "1"})
            self.assertNotIn("VOICEMONKEY_TOKEN", clean)
            self.assertNotIn("NOTIFY_SECRET", clean)
            self.assertNotIn("ANTIGRAVITY_CSRF_TOKEN", clean)
            self.assertEqual(clean.get("OPENAI_API_KEY"), "provider-key-kept")
            self.assertEqual(clean.get("ALEXA_BRIDGE_ORIGIN"), "1")

    def test_popen_real_cancellation(self) -> None:
        from backends.base import TaskCancelledError, run_cli_command

        cancel_flag = {"stop": False}
        started_pids = []

        def on_start(pid: int) -> None:
            started_pids.append(pid)
            threading.Timer(0.3, lambda: cancel_flag.__setitem__("stop", True)).start()

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TaskCancelledError):
                run_cli_command(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    cwd=tmp,
                    timeout=10.0,
                    on_start=on_start,
                    should_cancel=lambda: cancel_flag["stop"],
                )
        self.assertTrue(len(started_pids) == 1 and started_pids[0] > 0)

    def test_rest_tasks_and_ui_blocked_through_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", tmp_store), patch.object(server, "NOTIFY_SECRET", ""):
                    # Genuine loopback GET /tasks & GET /ui work
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/tasks", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(b"Alexa Agent Bridge", resp.read())

                    # Proxied requests via Tailscale Funnel MUST return 403
                    for path_ep in ("/tasks", "/ui", "/events"):
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}{path_ep}",
                            headers={"Tailscale-Funnel-Request": "?1"},
                            method="GET",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx:
                            urllib.request.urlopen(req, timeout=5)
                        self.assertEqual(ctx.exception.code, 403, f"Should block proxied {path_ep}")
            finally:
                httpd.shutdown()
                httpd.server_close()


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


class TestAlexaSecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not alexa_security.HAS_CRYPTOGRAPHY:
            raise unittest.SkipTest("cryptography package not installed")
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        now = dt.datetime.now(dt.timezone.utc)
        cls.now = now
        cls.ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Alexa Root CA")])
        cls.ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_name)
            .issuer_name(ca_name)
            .public_key(cls.ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(cls.ca_key, hashes.SHA256())
        )

        cls.leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.leaf_cert = cls._make_leaf(cls.leaf_key, "echo-api.amazon.com", now - dt.timedelta(hours=1), now + dt.timedelta(days=7))
        cls.bad_san_cert = cls._make_leaf(cls.leaf_key, "evil.example.com", now - dt.timedelta(hours=1), now + dt.timedelta(days=7))
        cls.expired_cert = cls._make_leaf(cls.leaf_key, "echo-api.amazon.com", now - dt.timedelta(days=10), now - dt.timedelta(days=1))

        cls.valid_url = "https://s3.amazonaws.com/echo.api/echo-api-cert-test.pem"

    @classmethod
    def _make_leaf(cls, key, san_dns: str, not_before: dt.datetime, not_after: dt.datetime):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.x509.oid import NameOID

        leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, san_dns)])
        return (
            x509.CertificateBuilder()
            .subject_name(leaf_name)
            .issuer_name(cls.ca_cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before)
            .not_valid_after(not_after)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(san_dns)]), critical=False)
            .sign(cls.ca_key, hashes.SHA256())
        )

    def _sign(self, raw: bytes, alg: str = "sha256") -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        hash_alg = hashes.SHA256() if alg == "sha256" else hashes.SHA1()
        sig = self.leaf_key.sign(raw, padding.PKCS1v15(), hash_alg)
        return base64.b64encode(sig).decode("ascii")

    def _make_payload(self, ts: dt.datetime | None = None, app_id: str = "amzn1.ask.skill.test") -> tuple[bytes, dict]:
        t_val = (ts or self.now).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = {
            "session": {"application": {"applicationId": app_id}},
            "request": {"type": "LaunchRequest", "locale": "pt-BR", "timestamp": t_val},
        }
        return json.dumps(data).encode("utf-8"), data

    def test_valid_sha256_and_legacy_sha1_signatures_pass(self) -> None:
        raw, data = self._make_payload()
        fetcher = lambda _url: [self.leaf_cert]
        alexa_security.verify_alexa_request(
            raw,
            {"SignatureCertChainUrl": self.valid_url, "Signature-256": self._sign(raw, "sha256")},
            data,
            now=self.now,
            cert_fetcher=fetcher,
            trusted_roots=[self.ca_cert],
        )
        alexa_security.verify_alexa_request(
            raw,
            {"SignatureCertChainUrl": self.valid_url, "Signature": self._sign(raw, "sha1")},
            data,
            now=self.now,
            cert_fetcher=fetcher,
            trusted_roots=[self.ca_cert],
        )

    def test_tampered_body_rejected(self) -> None:
        raw, data = self._make_payload()
        sig = self._sign(raw, "sha256")
        tampered = raw + b" "
        with self.assertRaises(alexa_security.AlexaVerificationError):
            alexa_security.verify_alexa_request(
                tampered,
                {"SignatureCertChainUrl": self.valid_url, "Signature-256": sig},
                data,
                now=self.now,
                cert_fetcher=lambda _u: [self.leaf_cert],
                trusted_roots=[self.ca_cert],
            )

    def test_invalid_cert_urls_rejected(self) -> None:
        bad_urls = [
            "http://s3.amazonaws.com/echo.api/cert.pem",
            "https://evil.example.com/echo.api/cert.pem",
            "https://s3.amazonaws.com:8443/echo.api/cert.pem",
            "https://s3.amazonaws.com/echo.api/../other/cert.pem",
            "https://s3.amazonaws.com/other/cert.pem",
            "https://user:pass@s3.amazonaws.com/echo.api/cert.pem",
            "",
        ]
        for url in bad_urls:
            with self.assertRaises(alexa_security.AlexaVerificationError, msg=f"Should reject {url}"):
                alexa_security.validate_cert_chain_url(url)

    def test_expired_and_future_timestamps_rejected(self) -> None:
        for delta in (-151, 151):
            raw, data = self._make_payload(ts=self.now + dt.timedelta(seconds=delta))
            with self.assertRaises(alexa_security.AlexaVerificationError):
                alexa_security.verify_alexa_request(
                    raw,
                    {"SignatureCertChainUrl": self.valid_url, "Signature-256": self._sign(raw)},
                    data,
                    now=self.now,
                    cert_fetcher=lambda _u: [self.leaf_cert],
                    trusted_roots=[self.ca_cert],
                )

    def test_bad_san_expired_cert_and_untrusted_root_rejected(self) -> None:
        raw, data = self._make_payload()
        headers = {"SignatureCertChainUrl": self.valid_url, "Signature-256": self._sign(raw)}
        with self.assertRaises(alexa_security.AlexaVerificationError):
            alexa_security.verify_alexa_request(raw, headers, data, now=self.now, cert_fetcher=lambda _u: [self.bad_san_cert], trusted_roots=[self.ca_cert])
        with self.assertRaises(alexa_security.AlexaVerificationError):
            alexa_security.verify_alexa_request(raw, headers, data, now=self.now, cert_fetcher=lambda _u: [self.expired_cert], trusted_roots=[self.ca_cert])
        with self.assertRaises(alexa_security.AlexaVerificationError):
            alexa_security.verify_alexa_request(raw, headers, data, now=self.now, cert_fetcher=lambda _u: [self.leaf_cert], trusted_roots=[])

    def test_http_rejects_unsigned_alexa_and_proxied_loopback_notify(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(server, "VERIFY_ALEXA_SIGNATURE", True), patch.object(server, "NOTIFY_SECRET", ""):
                # 1. Unsigned /alexa request must return 400
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/alexa",
                    data=json.dumps({"request": {"type": "LaunchRequest", "locale": "pt-BR"}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)

                # 2. /notify with Tailscale Funnel / Cloudflare proxy header must return 403 even from 127.0.0.1
                for proxy_hdr in ("X-Forwarded-For", "Tailscale-Funnel-Request", "CF-Connecting-IP"):
                    req_n = urllib.request.Request(
                        f"http://127.0.0.1:{port}/notify",
                        data=json.dumps({"text": "spoofed"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", proxy_hdr: "203.0.113.10"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx2:
                        urllib.request.urlopen(req_n, timeout=5)
                    self.assertEqual(ctx2.exception.code, 403, f"Should reject spoofed loopback with {proxy_hdr}")
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestAllLocalesHttpSmoke(unittest.TestCase):
    def test_launch_request_all_13_locales(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(server, "ALEXA_SKILL_ID", ""), patch.object(
                server, "VERIFY_ALEXA_SIGNATURE", False
            ), patch.object(server, "REQUIRE_ALEXA_SKILL_ID", False):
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


class TestAlexaEndToEndAndConcurrency(unittest.TestCase):
    def test_require_alexa_skill_id_fails_closed(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(server, "ALEXA_SKILL_ID", ""), patch.object(
                server, "VERIFY_ALEXA_SIGNATURE", False
            ), patch.object(server, "REQUIRE_ALEXA_SKILL_ID", True):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/alexa",
                    data=json.dumps({"request": {"type": "LaunchRequest", "locale": "en-US"}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_task_scheduler_global_cap_and_per_project_serialization(self) -> None:
        scheduler = TaskScheduler(max_concurrent=2)
        lock = threading.Lock()
        active_now = 0
        max_active = 0
        active_per_proj: dict[str, int] = {}
        proj_overlap = False
        done_event = threading.Event()
        finished = 0

        def make_job(proj: str):
            def _job():
                nonlocal active_now, max_active, proj_overlap, finished
                with lock:
                    active_now += 1
                    max_active = max(max_active, active_now)
                    active_per_proj[proj] = active_per_proj.get(proj, 0) + 1
                    if active_per_proj[proj] > 1:
                        proj_overlap = True
                time.sleep(0.08)
                with lock:
                    active_now -= 1
                    active_per_proj[proj] -= 1
                    finished += 1
                    if finished == 4:
                        done_event.set()
            return _job

        # 2 tasks on same project + 2 on distinct projects
        self.assertTrue(scheduler.submit(1, "Arena", make_job("arena")))
        self.assertFalse(scheduler.submit(2, "arena", make_job("arena")))
        self.assertTrue(scheduler.submit(3, "Docs", make_job("docs")))
        self.assertFalse(scheduler.submit(4, "Site", make_job("site")))

        self.assertTrue(done_event.wait(timeout=5.0))
        self.assertLessEqual(max_active, 2)
        self.assertFalse(proj_overlap)
        self.assertEqual(scheduler.active_count(), 0)
        self.assertEqual(scheduler.queued_count(), 0)

    def test_output_log_persisted_and_returned_only_on_detail_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            t_item = tmp_store.create_task(backend="dsh", project="Arena", task_text="run tests", origin="api")
            tmp_store.finish_task(t_item["id"], "failed", error_class="agent_exit", error_message="exit 1", output_log="line 1\nboom")

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", tmp_store), patch.object(server, "NOTIFY_SECRET", ""):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/tasks", timeout=5) as resp:
                        list_data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(list_data["tasks"][0]["hasLog"])
                    self.assertNotIn("outputLog", list_data["tasks"][0])

                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/tasks/{t_item['id']}", timeout=5) as resp:
                        detail_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(detail_data["task"]["outputLog"], "line 1\nboom")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_optional_docker_sandbox_wrapping_and_settings_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "arena"
            proj.mkdir()
            with patch("shutil.which", return_value="/usr/bin/docker"):
                wrapped = sandbox.wrap_command_for_docker(
                    ["C:\\Users\\demo\\claude.exe", "-p", "hi"],
                    str(proj),
                    {
                        "OPENAI_API_KEY": "sk-keep",
                        "NOTIFY_SECRET": "drop-me",
                        "VOICEMONKEY_TOKEN": "drop-me-too",
                    },
                    image="python:3.12-slim",
                )
            self.assertEqual(wrapped[0], "/usr/bin/docker")
            self.assertIn("--rm", wrapped)
            self.assertIn(f"{proj}:/workspace", wrapped)
            self.assertIn("OPENAI_API_KEY", wrapped)
            self.assertNotIn("sk-keep", wrapped)
            self.assertNotIn("NOTIFY_SECRET", wrapped)
            self.assertNotIn("VOICEMONKEY_TOKEN", wrapped)
            self.assertEqual(wrapped[-3:], ["claude", "-p", "hi"])

            cfg_path = Path(tmp) / "config.json"
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            orig_cfg = sandbox.get_sandbox_config()
            try:
                with patch.object(server, "BRIDGE_CONFIG_PATH", cfg_path), patch.object(
                    server, "NOTIFY_SECRET", ""
                ), patch.object(
                    server, "get_docker_status", return_value={"installed": True, "running": False, "version": ""}
                ):
                    # Proxied GET /settings MUST return 403
                    req_proxy = urllib.request.Request(
                        f"http://127.0.0.1:{port}/settings",
                        headers={"Tailscale-Funnel-Request": "?1"},
                        method="GET",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_proxy, timeout=5)
                    self.assertEqual(ctx.exception.code, 403)

                    # Switching to docker when daemon is stopped returns 409 and keeps host mode
                    req_on = urllib.request.Request(
                        f"http://127.0.0.1:{port}/settings",
                        data=json.dumps({"sandboxMode": "docker"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx2:
                        urllib.request.urlopen(req_on, timeout=5)
                    self.assertEqual(ctx2.exception.code, 409)
                    self.assertEqual(sandbox.get_sandbox_config()["mode"], "host")

                with patch.object(server, "BRIDGE_CONFIG_PATH", cfg_path), patch.object(
                    server, "NOTIFY_SECRET", ""
                ), patch.object(
                    server, "get_docker_status", return_value={"installed": True, "running": True, "version": "27.0"}
                ):
                    req_ok = urllib.request.Request(
                        f"http://127.0.0.1:{port}/settings",
                        data=json.dumps({"sandboxMode": "docker"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok, timeout=5) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["sandboxMode"], "docker")
                    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved["sandboxMode"], "docker")
            finally:
                sandbox.set_sandbox_config(mode=orig_cfg["mode"], docker_image=orig_cfg["dockerImage"])
                httpd.shutdown()
                httpd.server_close()

    def test_clear_finished_tasks_preserves_active_and_resets_id_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            t_done = tmp_store.create_task(backend="dsh", project="Arena", task_text="old done")
            tmp_store.finish_task(t_done["id"], "done", summary="ok")
            t_fail = tmp_store.create_task(backend="dsh", project="Arena", task_text="old fail")
            tmp_store.finish_task(t_fail["id"], "failed", error_class="agent_exit", error_message="err")
            t_cancel = tmp_store.create_task(backend="dsh", project="Docs", task_text="old cancel")
            tmp_store.request_cancel(t_cancel["id"])
            t_run = tmp_store.create_task(backend="dsh", project="Site", task_text="active run")
            tmp_store.mark_running(t_run["id"])
            t_q = tmp_store.create_task(backend="dsh", project="App", task_text="queued")

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", tmp_store), patch.object(server, "NOTIFY_SECRET", ""):
                    # Proxied clear MUST return 403
                    req_proxy = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/clear",
                        data=b"{}",
                        headers={"Content-Type": "application/json", "Tailscale-Funnel-Request": "?1"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_proxy, timeout=5)
                    self.assertEqual(ctx.exception.code, 403)

                    # Local clear deletes only done/failed/cancelled
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/clear",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["deleted"], 3)
                    self.assertEqual(data["remaining"], 2)
                    self.assertFalse(data["resetSequence"])
                    self.assertIsNotNone(tmp_store.get_task(t_run["id"]))
                    self.assertIsNotNone(tmp_store.get_task(t_q["id"]))

                    # Once active tasks finish and clear runs again, sequence resets to #1
                    tmp_store.finish_task(t_run["id"], "done")
                    tmp_store.request_cancel(t_q["id"])
                    res2 = tmp_store.clear_finished_tasks()
                    self.assertEqual(res2["deleted"], 2)
                    self.assertEqual(res2["remaining"], 0)
                    self.assertTrue(res2["resetSequence"])
                    fresh = tmp_store.create_task(backend="dsh", project="Arena", task_text="fresh")
                    self.assertEqual(fresh["id"], 1)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_alexa_two_step_status_and_cancel_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            tmp_sched = TaskScheduler(max_concurrent=1)
            gate = threading.Event()
            started = threading.Event()

            class SlowBackend:
                name = "dsh"

                def list_projects(self, overrides=None):
                    return {"arena": str(Path(tmp))}

                def resolve_project(self, project_name, overrides=None, default_target=""):
                    return str(Path(tmp))

                def run_task(self, **kwargs):
                    started.set()
                    should_cancel = kwargs.get("should_cancel")
                    deadline = time.time() + 5.0
                    while time.time() < deadline and not gate.is_set():
                        if should_cancel and should_cancel():
                            return TaskResult(ok=False, cancelled=True, error_class="cancelled", error="Cancelled", raw_output="stopped by user")
                        time.sleep(0.02)
                    return TaskResult(ok=True, summary="All checks passed", raw_output="ok output")

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()

            def post_alexa(payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/alexa",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    return json.loads(resp.read().decode("utf-8"))

            try:
                with patch.object(server, "TASK_STORE", tmp_store), patch.object(
                    server, "TASK_SCHEDULER", tmp_sched
                ), patch.object(server, "ALEXA_SKILL_ID", "amzn1.ask.skill.test"), patch.object(
                    server, "VERIFY_ALEXA_SIGNATURE", False
                ), patch.object(server, "REQUIRE_ALEXA_SKILL_ID", True), patch.object(
                    server, "_select_backend_for_project", return_value=SlowBackend()
                ), patch.object(
                    server, "_list_all_projects", return_value={"arena": str(Path(tmp))}
                ), patch.object(
                    server, "speak_via_voicemonkey"
                ):
                    app = {"application": {"applicationId": "amzn1.ask.skill.test"}}
                    # Step 1: LaunchRequest
                    r1 = post_alexa({"session": app, "request": {"type": "LaunchRequest", "locale": "pt-BR"}})
                    self.assertFalse(r1["response"]["shouldEndSession"])

                    # Step 2: SelectProtocolIntent -> Arena
                    r2 = post_alexa({
                        "session": {**app, "attributes": r1["sessionAttributes"]},
                        "request": {
                            "type": "IntentRequest",
                            "locale": "pt-BR",
                            "intent": {"name": "SelectProtocolIntent", "slots": {"project": {"value": "Arena"}}},
                        },
                    })
                    self.assertEqual(r2["sessionAttributes"]["stage"], "awaiting_order")

                    # Step 3: Order -> creates Task #1 and starts running
                    r3 = post_alexa({
                        "session": {**app, "attributes": r2["sessionAttributes"]},
                        "request": {
                            "type": "IntentRequest",
                            "locale": "pt-BR",
                            "intent": {"name": "SelectProtocolIntent", "slots": {"project": {"value": "rodar testes"}}},
                        },
                    })
                    self.assertIn("Tarefa 1.", r3["response"]["outputSpeech"]["text"])
                    self.assertTrue(started.wait(timeout=3.0))

                    # Step 3b: Regression — free-form order misrouted into StatusIntent during awaiting_order
                    # MUST create a task instead of answering "Não encontrei essa tarefa."
                    r3b = post_alexa({
                        "session": {**app, "attributes": r2["sessionAttributes"]},
                        "request": {
                            "type": "IntentRequest",
                            "locale": "pt-BR",
                            "intent": {"name": "StatusIntent", "slots": {"project": {"value": "verifique o deploy agora"}}},
                        },
                    })
                    self.assertIn("Tarefa 2.", r3b["response"]["outputSpeech"]["text"])

                    # Step 4: Bare StatusIntent -> reports running task
                    r4 = post_alexa({
                        "session": app,
                        "request": {"type": "IntentRequest", "locale": "pt-BR", "intent": {"name": "StatusIntent", "slots": {}}},
                    })
                    self.assertIn("1", r4["response"]["outputSpeech"]["text"])

                    # Step 5: StatusIntent by task_id
                    r5 = post_alexa({
                        "session": app,
                        "request": {
                            "type": "IntentRequest",
                            "locale": "pt-BR",
                            "intent": {"name": "StatusIntent", "slots": {"task_id": {"value": "1"}}},
                        },
                    })
                    self.assertIn("Tarefa 1", r5["response"]["outputSpeech"]["text"])
                    self.assertIn("em execução", r5["response"]["outputSpeech"]["text"])

                    # Step 6: CancelTaskIntent by project (cancels latest active task #2, which was queued)
                    r6 = post_alexa({
                        "session": app,
                        "request": {
                            "type": "IntentRequest",
                            "locale": "pt-BR",
                            "intent": {"name": "CancelTaskIntent", "slots": {"project": {"value": "arena"}}},
                        },
                    })
                    self.assertIn("cancelada", r6["response"]["outputSpeech"]["text"].lower())
                    self.assertEqual(tmp_store.get_task(2)["status"], "cancelled")

                    # Step 6b: CancelTaskIntent by task_id=1 (cancels running task #1)
                    r6b = post_alexa({
                        "session": app,
                        "request": {
                            "type": "IntentRequest",
                            "locale": "pt-BR",
                            "intent": {"name": "CancelTaskIntent", "slots": {"task_id": {"value": "1"}}},
                        },
                    })
                    self.assertIn("cancelada", r6b["response"]["outputSpeech"]["text"].lower())

                    # Wait briefly for worker to observe cancellation and persist log
                    deadline = time.time() + 3.0
                    while time.time() < deadline:
                        cur = tmp_store.get_task(1, include_log=True)
                        if cur and cur["status"] == "cancelled":
                            break
                        time.sleep(0.05)
                    final_task = tmp_store.get_task(1, include_log=True)
                    self.assertEqual(final_task["status"], "cancelled")
                    self.assertEqual(final_task["outputLog"], "stopped by user")
            finally:
                gate.set()
                httpd.shutdown()
                httpd.server_close()


class TestV15ContractsAndReplay(unittest.TestCase):
    def test_all_adapters_and_base_accept_server_callbacks(self) -> None:
        import inspect
        from backends import BACKEND_CLASSES
        from backends.base import AgentBackend

        required = ("on_start", "should_cancel", "on_heartbeat")
        base_params = inspect.signature(AgentBackend.run_task).parameters
        for param in required:
            self.assertIn(param, base_params, f"AgentBackend.run_task missing {param}")

        for name, cls in BACKEND_CLASSES.items():
            sig = inspect.signature(cls.run_task).parameters
            for param in required:
                self.assertIn(param, sig, f"Backend '{name}' missing {param}")

            # Call real adapter with the exact kwargs server.py passes (mocked I/O)
            if name == "antigravity":
                be = cls({"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": "tok", "POLL_INTERVAL_SECONDS": "0.01"})
                with patch.object(be, "call_service", side_effect=[
                    {"conversation": {"id": "c1"}},
                    {"state": {"runState": "RUN_STATE_IDLE", "summary": "ok"}},
                ]):
                    res = be.run_task(
                        project_name="demo", target="p1", task="t", prompt="t", tag_id="tag-1",
                        locale_data=load_locale("en-US")[1], is_notified=lambda _: False,
                        on_start=lambda _pid: None, should_cancel=lambda: False, on_heartbeat=lambda: None,
                    )
                self.assertTrue(res.ok)
            else:
                be = cls({"CLI_TIMEOUT_SECONDS": "10"})
                with patch("shutil.which", return_value=f"/usr/bin/{name}"), patch(
                    f"backends.{name}.run_cli_command", return_value=(0, "done", "")
                ) as mock_run:
                    res = be.run_task(
                        project_name="demo", target="", task="t", prompt="t", tag_id="tag-1",
                        locale_data=load_locale("en-US")[1], is_notified=lambda _: False,
                        on_start=lambda _pid: None, should_cancel=lambda: False, on_heartbeat=lambda: None,
                    )
                self.assertTrue(res.ok)
                self.assertIn("on_start", mock_run.call_args.kwargs)
                self.assertIn("should_cancel", mock_run.call_args.kwargs)
                self.assertIn("on_heartbeat", mock_run.call_args.kwargs)

    def test_alexa_request_id_replay_protection_and_hardened_docker_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            self.assertTrue(store.consume_request_id("amzn1.echo-api.request.abc", ttl_seconds=60))
            self.assertFalse(store.consume_request_id("amzn1.echo-api.request.abc", ttl_seconds=60))
            self.assertTrue(store.consume_request_id("amzn1.echo-api.request.xyz", ttl_seconds=60))

            # Verify queued tasks survive mark_interrupted_on_boot while running tasks are marked interrupted
            t_run = store.create_task(backend="dsh", project="Arena", task_text="was running")
            store.mark_running(t_run["id"])
            t_q = store.create_task(backend="dsh", project="Docs", task_text="stay queued")
            self.assertEqual(store.mark_interrupted_on_boot(), 1)
            self.assertEqual(store.get_task(t_run["id"])["errorClass"], "interrupted")
            self.assertEqual(store.get_task(t_q["id"])["status"], "queued")
            self.assertEqual([x["id"] for x in store.get_queued_tasks()], [t_q["id"]])

            # HTTP /alexa rejects duplicate requestId with 400
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", store), patch.object(
                    server, "VERIFY_ALEXA_SIGNATURE", False
                ), patch.object(server, "REQUIRE_ALEXA_SKILL_ID", False), patch.object(
                    server, "ALEXA_SKILL_ID", ""
                ):
                    payload = json.dumps({
                        "request": {"type": "LaunchRequest", "locale": "pt-BR", "requestId": "req-dup-1"}
                    }).encode("utf-8")
                    req1 = urllib.request.Request(
                        f"http://127.0.0.1:{port}/alexa", data=payload,
                        headers={"Content-Type": "application/json"}, method="POST",
                    )
                    with urllib.request.urlopen(req1, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        first_body = json.loads(resp.read().decode("utf-8"))
                    req2 = urllib.request.Request(
                        f"http://127.0.0.1:{port}/alexa", data=payload,
                        headers={"Content-Type": "application/json"}, method="POST",
                    )
                    # Replay after completion returns cached 200 original response
                    with urllib.request.urlopen(req2, timeout=5) as resp2:
                        self.assertEqual(resp2.status, 200)
                        self.assertEqual(json.loads(resp2.read().decode("utf-8")), first_body)
                    # Duplicate in-flight requestId returns in_flight
                    store.claim_request_id("req-inflight-1", ttl_seconds=60)
                    st_inf, _ = store.claim_request_id("req-inflight-1", ttl_seconds=60)
                    self.assertEqual(st_inf, "in_flight")
            finally:
                httpd.shutdown()
                httpd.server_close()

            proj = Path(tmp) / "p"
            proj.mkdir()
            with patch("shutil.which", return_value="/usr/bin/docker"):
                wrapped = sandbox.wrap_command_for_docker(["claude", "-p", "hi"], str(proj), {})
            self.assertIn("--cap-drop=ALL", wrapped)
            self.assertIn("--security-opt=no-new-privileges", wrapped)
            self.assertIn("--read-only", wrapped)
            self.assertIn("--tmpfs", wrapped)


class TestV16Reliability(unittest.TestCase):
    def test_pid_reconciliation_on_boot(self) -> None:
        import os
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            t_alive = store.create_task(backend="dsh", project="Arena", task_text="alive")
            store.mark_running(t_alive["id"])
            store.set_pid(t_alive["id"], os.getpid())

            t_dead = store.create_task(backend="dsh", project="Docs", task_text="dead")
            store.mark_running(t_dead["id"])
            store.set_pid(t_dead["id"], 99999999)

            interrupted, orphaned = store.reconcile_on_boot()
            self.assertEqual(interrupted, 1)
            self.assertEqual(orphaned, 1)
            self.assertEqual(store.get_task(t_alive["id"])["status"], "failed")
            self.assertEqual(store.get_task(t_alive["id"])["errorClass"], "orphaned")
            self.assertEqual(store.get_task(t_dead["id"])["errorClass"], "interrupted")

    def test_single_instance_lock_blocks_second_process(self) -> None:
        from instance_lock import InstanceLock, InstanceLockError
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / ".server.lock"
            l1 = InstanceLock(lock_path)
            l2 = InstanceLock(lock_path)
            l1.acquire()
            try:
                with self.assertRaises(InstanceLockError):
                    l2.acquire()
            finally:
                l1.release()
            l2.acquire()
            l2.release()

    def test_smart_retry_skips_config_errors(self) -> None:
        calls = []

        class ConfigErrorBackend:
            name = "claude"

            def resolve_project(self, project_name, overrides=None, default_target=""):
                return "C:\\tmp\\demo"

            def run_task(self, **kwargs):
                calls.append(kwargs["task"])
                return TaskResult(ok=False, error="claude binary not found", error_class="config")

        with patch.object(server, "AUTO_HEAL_ON_ERROR", True), patch.object(
            server, "_select_backend_for_project", return_value=ConfigErrorBackend()
        ), patch.object(server, "_refresh_env_once") as mock_heal, patch.object(
            server, "speak_via_voicemonkey"
        ):
            server.dispatch_task("demo", "run tests", load_locale("en-US")[1])

        self.assertEqual(len(calls), 1)
        mock_heal.assert_not_called()

    def test_manual_retry_endpoint_and_proxy_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            sched = server.TaskScheduler(max_concurrent=1)
            t_fail = store.create_task(backend="dsh", project="Arena", task_text="build app", origin="api")
            store.finish_task(t_fail["id"], "failed", error_class="agent_exit", error_message="boom")
            t_run = store.create_task(backend="dsh", project="Docs", task_text="still running", origin="api")
            store.mark_running(t_run["id"])

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", store), patch.object(
                    server, "TASK_SCHEDULER", sched
                ), patch.object(server, "NOTIFY_SECRET", ""), patch.object(
                    server, "dispatch_task"
                ):
                    # Proxied retry MUST return 403
                    req_proxy = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/{t_fail['id']}/retry",
                        data=b"{}",
                        headers={"Content-Type": "application/json", "Tailscale-Funnel-Request": "?1"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_proxy, timeout=5)
                    self.assertEqual(ctx.exception.code, 403)

                    # Retrying an active task returns 409
                    req_act = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/{t_run['id']}/retry",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx2:
                        urllib.request.urlopen(req_act, timeout=5)
                    self.assertEqual(ctx2.exception.code, 409)

                    # Retrying a failed task returns 202 and queues a new task
                    req_ok = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/{t_fail['id']}/retry",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok, timeout=5) as resp:
                        self.assertEqual(resp.status, 202)
                        data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["task"]["project"], "Arena")
                    self.assertEqual(data["task"]["task"], "build app")
                    self.assertTrue(data["task"]["origin"].startswith("retry:#"))
            finally:
                httpd.shutdown()
                httpd.server_close()


class TestRound3Hardening(unittest.TestCase):
    def test_version_metadata_in_sync(self) -> None:
        import re
        repo_root = BRIDGE_DIR.parent
        plugin_ver = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(server.BridgeHandler.server_version, f"AlexaAgentBridge/{plugin_ver}")
        changelog_head = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
        top_heading = next(line for line in changelog_head if line.startswith("## "))
        self.assertIn(f"v{plugin_ver}", top_heading)

    def test_dockerfile_sandbox_uses_non_root_user(self) -> None:
        df = (BRIDGE_DIR / "Dockerfile.sandbox").read_text(encoding="utf-8")
        user_lines = [ln.strip() for ln in df.splitlines() if ln.strip().upper().startswith("USER ")]
        self.assertTrue(user_lines, "Dockerfile.sandbox must declare a non-root USER")
        self.assertNotEqual(user_lines[-1].split()[1].lower(), "root")

    def test_tts_provider_interface(self) -> None:
        from tts import DEFAULT_TTS_PROVIDERS, TTSProvider
        for name in ("alexa_remote", "voicemonkey", "windows_tts"):
            self.assertIn(name, DEFAULT_TTS_PROVIDERS)
            self.assertIsInstance(DEFAULT_TTS_PROVIDERS[name], TTSProvider)

    def test_health_minimized_through_proxy_and_manual_approval_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            sched = server.TaskScheduler(max_concurrent=1)
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", store), patch.object(
                    server, "TASK_SCHEDULER", sched
                ), patch.object(server, "NOTIFY_SECRET", ""), patch.object(
                    server, "dispatch_task"
                ):
                    # Public/proxied /health returns ONLY {"ok": true}
                    req_pub = urllib.request.Request(
                        f"http://127.0.0.1:{port}/health",
                        headers={"Tailscale-Funnel-Request": "?1"},
                    )
                    with urllib.request.urlopen(req_pub, timeout=5) as resp:
                        pub_health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(pub_health, {"ok": True})

                    # Local /health includes full diagnostics & matching version
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                        loc_health = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("projects_mapped", loc_health)
                    plugin_ver = json.loads((BRIDGE_DIR.parent / "plugin.json").read_text(encoding="utf-8"))["version"]
                    self.assertEqual(loc_health["version"], plugin_ver)

                    # manual_approval task stays queued and NOT scheduled until approved
                    req_create = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks",
                        data=json.dumps({
                            "project": "Arena",
                            "task": "sensitive op",
                            "permissionProfile": "manual_approval",
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_create, timeout=5) as resp:
                        created = json.loads(resp.read().decode("utf-8"))
                    tid = created["taskId"]
                    self.assertEqual(created["task"]["permissionProfile"], "manual_approval")
                    self.assertEqual(created["task"]["errorClass"], "awaiting_approval")
                    self.assertEqual(store.get_queued_tasks(), [])

                    # Proxied /approve MUST return 403
                    req_app_pub = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/{tid}/approve",
                        data=b"{}",
                        headers={"Content-Type": "application/json", "Tailscale-Funnel-Request": "?1"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_app_pub, timeout=5)
                    self.assertEqual(ctx.exception.code, 403)

                    # Local /approve releases the task
                    req_app = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/{tid}/approve",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_app, timeout=5) as resp:
                        approved = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(approved["task"]["errorClass"], "")
            finally:
                httpd.shutdown()
                httpd.server_close()


class TestV17SecurityAndRaces(unittest.TestCase):
    def test_concurrent_approve_only_submits_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            t_item = store.create_task(
                backend="dsh",
                project="Arena",
                task_text="sensitive",
                origin="api",
                permission_profile="manual_approval",
            )
            tid = t_item["id"]
            submit_calls = 0
            submit_lock = threading.Lock()

            class CountingScheduler:
                def submit(self, task_id, project, runner):
                    nonlocal submit_calls
                    with submit_lock:
                        submit_calls += 1
                    return True

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            codes: list[int] = []
            codes_lock = threading.Lock()
            barrier = threading.Barrier(2)

            def fire_approve():
                barrier.wait()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/tasks/{tid}/approve",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        code = resp.status
                except urllib.error.HTTPError as exc:
                    code = exc.code
                with codes_lock:
                    codes.append(code)

            try:
                with patch.object(server, "TASK_STORE", store), patch.object(
                    server, "TASK_SCHEDULER", CountingScheduler()
                ), patch.object(server, "NOTIFY_SECRET", ""):
                    t1 = threading.Thread(target=fire_approve)
                    t2 = threading.Thread(target=fire_approve)
                    t1.start(); t2.start(); t1.join(); t2.join()
            finally:
                httpd.shutdown()
                httpd.server_close()

            self.assertEqual(sorted(codes), [200, 409])
            self.assertEqual(submit_calls, 1)

    def test_retry_preserves_permission_profile_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            sched = server.TaskScheduler(max_concurrent=1)
            t_ma = store.create_task(
                backend="dsh", project="Arena", task_text="deploy", permission_profile="manual_approval"
            )
            store.approve_task_atomic(t_ma["id"])
            store.finish_task(t_ma["id"], "failed", error_class="agent_exit", error_message="err")

            t_res = store.create_task(
                backend="dsh", project="Docs", task_text="audit", permission_profile="restricted"
            )
            store.finish_task(t_res["id"], "failed", error_class="agent_exit", error_message="err")

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", store), patch.object(
                    server, "TASK_SCHEDULER", sched
                ), patch.object(server, "NOTIFY_SECRET", ""), patch.object(
                    server, "dispatch_task"
                ):
                    req_ma = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/{t_ma['id']}/retry",
                        data=b"{}",
                        headers={"Content-Type": "application/json", "Idempotency-Key": "rk-1"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ma, timeout=5) as resp:
                        retried = json.loads(resp.read().decode("utf-8"))["task"]
                    self.assertEqual(retried["permissionProfile"], "manual_approval")
                    self.assertEqual(retried["errorClass"], "awaiting_approval")

                    # Duplicate Idempotency-Key retry replays cached 200 response with same taskId
                    with urllib.request.urlopen(req_ma, timeout=5) as resp_dup:
                        self.assertEqual(resp_dup.status, 200)
                        dup_data = json.loads(resp_dup.read().decode("utf-8"))
                    self.assertTrue(dup_data["replayed"])
                    self.assertEqual(dup_data["taskId"], retried["id"])

                    # Restricted profile preserved
                    req_res = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/{t_res['id']}/retry",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_res, timeout=5) as resp:
                        retried_r = json.loads(resp.read().decode("utf-8"))["task"]
                    self.assertEqual(retried_r["permissionProfile"], "restricted")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_restricted_mode_docker_network_none_and_uid0_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "p"
            proj.mkdir()
            with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-secret", "NOTIFY_SECRET": "ns-secret"}):
                env_r = sandbox.build_sanitized_env(restricted=True)
                self.assertNotIn("OPENAI_API_KEY", env_r)
                self.assertNotIn("NOTIFY_SECRET", env_r)
            with patch("shutil.which", return_value="/usr/bin/docker"):
                wrapped = sandbox.wrap_command_for_docker(["claude", "-p", "hi"], str(proj), {}, network_mode="none", cpus=4, memory_gb=8, task_id=7)
                self.assertIn("--network=none", wrapped)
                self.assertIn("--cpus=4", wrapped)
                self.assertIn("--memory=8g", wrapped)
                self.assertIn("aab-task-7", wrapped)
                with patch.dict("os.environ", {"SANDBOX_DOCKER_USER": "0:0", "SANDBOX_ALLOW_ROOT": "false"}):
                    with self.assertRaises(sandbox.SandboxViolationError):
                        sandbox.wrap_command_for_docker(["claude", "-p", "hi"], str(proj), {})

        # Scheduler ignores duplicate task_id submissions
        sched = server.TaskScheduler(max_concurrent=2)
        gate = threading.Event()
        self.assertTrue(sched.submit(42, "arena", lambda: gate.wait(2.0)))
        self.assertFalse(sched.submit(42, "arena", lambda: None))
        gate.set()

    def test_pid_reuse_detected_as_interrupted(self) -> None:
        import os
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            t = store.create_task(backend="dsh", project="Arena", task_text="reused")
            store.mark_running(t["id"])
            store.set_pid(t["id"], os.getpid())
            # Force mismatched creation timestamp to simulate OS PID reuse
            with store._lock:
                con = store._connect()
                con.execute("UPDATE tasks SET pid_started_at=? WHERE id=?", (123.0, t["id"]))
                con.commit()
                con.close()
            interrupted, orphaned = store.reconcile_on_boot()
            self.assertEqual(interrupted, 1)
            self.assertEqual(orphaned, 0)
            self.assertEqual(store.get_task(t["id"])["errorClass"], "interrupted")

    def test_missing_alexa_request_id_rejected_when_verifying_signature(self) -> None:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(server, "VERIFY_ALEXA_SIGNATURE", True), patch.object(
                server, "verify_alexa_request"
            ), patch.object(server, "ALEXA_SKILL_ID", "amzn1.ask.skill.ok"), patch.object(
                server, "REQUIRE_ALEXA_SKILL_ID", True
            ):
                payload = json.dumps({
                    "session": {"application": {"applicationId": "amzn1.ask.skill.ok"}},
                    "request": {"type": "LaunchRequest", "locale": "pt-BR"},
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/alexa", data=payload,
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestRound5Adversarial(unittest.TestCase):
    def test_restricted_env_allowlist_and_secret_redaction(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "GITHUB_TOKEN": "ghp_1234567890abcdefghij12345",
                "AWS_SECRET_ACCESS_KEY": "aws-secret",
                "NPM_TOKEN": "npm-secret",
                "SSH_AUTH_SOCK": "/tmp/ssh.sock",
                "OPENAI_API_KEY": "sk-proj1234567890abcdefghij",
            },
        ):
            clean = sandbox.build_sanitized_env({"GH_TOKEN": "sneaky-extra"}, restricted=True)
            for forbidden in ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "NPM_TOKEN", "SSH_AUTH_SOCK", "OPENAI_API_KEY", "GH_TOKEN"):
                self.assertNotIn(forbidden, clean, f"{forbidden} must be stripped in restricted mode")

        raw = "leaked sk-proj1234567890abcdefghij and ghp_1234567890abcdefghij12345 and AKIAIOSFODNN7EXAMPLE and Bearer eyJhbGciOiJIUzI1NiJ9.abcdef"
        redacted = sandbox.redact_secrets(raw)
        self.assertNotIn("sk-proj", redacted)
        self.assertNotIn("ghp_1234", redacted)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", redacted)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_restricted_rejects_host_mode_and_antigravity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            orig_cfg = sandbox.get_sandbox_config()
            try:
                sandbox.set_sandbox_config(mode="host")
                with patch.object(server, "TASK_STORE", store), patch.object(
                    server, "NOTIFY_SECRET", ""
                ), patch.object(server, "REQUIRE_NOTIFY_SECRET", False):
                    req_host = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks",
                        data=json.dumps({"project": "Arena", "task": "audit", "backend": "dsh", "permissionProfile": "restricted"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_host, timeout=5)
                    self.assertEqual(ctx.exception.code, 400)

                    sandbox.set_sandbox_config(mode="docker")
                    req_ag = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks",
                        data=json.dumps({"project": "Arena", "task": "audit", "backend": "antigravity", "permissionProfile": "restricted"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx2:
                        urllib.request.urlopen(req_ag, timeout=5)
                    self.assertEqual(ctx2.exception.code, 400)

                with patch.object(server, "NOTIFY_SECRET", ""), patch.object(
                    server, "REQUIRE_NOTIFY_SECRET", True
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx3:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/settings", timeout=5)
                    self.assertEqual(ctx3.exception.code, 403)
            finally:
                sandbox.set_sandbox_config(mode=orig_cfg["mode"], docker_image=orig_cfg["dockerImage"])
                httpd.shutdown()
                httpd.server_close()

        from backends.antigravity import AntigravityBackend
        be = AntigravityBackend({"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": "tok"})
        res = be.run_task("p", "t", "x", "x", "tag", {}, lambda _: False, permission_profile="restricted")
        self.assertFalse(res.ok)
        self.assertEqual(res.error_class, "sandbox")


class TestRound6Fixes(unittest.TestCase):
    def test_legacy_null_pid_started_at_never_terminated(self) -> None:
        import os
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            t = store.create_task(backend="dsh", project="Arena", task_text="legacy")
            store.mark_running(t["id"])
            # Simulate legacy row with live PID but NULL pid_started_at
            with store._lock:
                con = store._connect()
                con.execute("UPDATE tasks SET pid=?, pid_started_at=NULL WHERE id=?", (os.getpid(), t["id"]))
                con.commit()
                con.close()
            with patch.object(store, "_terminate_orphan_pid") as mock_kill:
                interrupted, orphaned = store.reconcile_on_boot(terminate_orphans=True)
            mock_kill.assert_not_called()
            self.assertEqual(interrupted, 1)
            self.assertEqual(orphaned, 0)
            rec = store.get_task(t["id"])
            self.assertEqual(rec["errorClass"], "interrupted")
            self.assertIn("no creation timestamp", rec["errorMessage"])

    def test_jwt_pem_redaction_and_log_filter(self) -> None:
        import logging
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
        out = sandbox.redact_secrets(f"token={jwt}\nkey={pem}")
        self.assertNotIn("eyJhbGciOi", out)
        self.assertNotIn("BEGIN RSA PRIVATE KEY", out)
        self.assertIn("[REDACTED]", out)

        fmt = server._SecretRedactingFormatter("%(asctime)s [%(levelname)s] %(message)s")
        rec = logging.LogRecord("test", logging.ERROR, "", 1, "failed with %s", (jwt,), None)
        rendered = fmt.format(rec)
        self.assertNotIn("eyJhbGciOi", rendered)
        self.assertIn("[REDACTED]", rendered)

    def test_attach_request_task_link_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            state, _ = store.claim_request_id("req-link-1", ttl_seconds=60)
            self.assertEqual(state, "claimed")
            store.attach_request_task("req-link-1", 42)
            rec = store.get_request_record("req-link-1")
            self.assertIsNotNone(rec)
            self.assertEqual(rec["taskId"], 42)


class TestRound7Fixes(unittest.TestCase):
    def test_traceback_redaction_for_log_exception(self) -> None:
        import logging, sys
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
        fmt = server._SecretRedactingFormatter("%(levelname)s %(message)s")
        try:
            raise RuntimeError(f"boom jwt={jwt} pem={pem}")
        except RuntimeError:
            rec = logging.LogRecord("test", logging.ERROR, "", 1, "Agent op failed", (), sys.exc_info())
        rendered = fmt.format(rec)
        self.assertNotIn("eyJhbGciOi", rendered)
        self.assertNotIn("BEGIN RSA PRIVATE KEY", rendered)
        self.assertIn("[REDACTED]", rendered)

    def test_start_create_applies_default_profile_and_recovers_inflight_alexa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.db", EventBus())
            sched_calls = []

            class SpyScheduler:
                def submit(self, task_id, project, runner):
                    sched_calls.append(task_id)
                    return True

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BridgeHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(server, "TASK_STORE", store), patch.object(
                    server, "TASK_SCHEDULER", SpyScheduler()
                ), patch.object(server, "VERIFY_ALEXA_SIGNATURE", False), patch.object(
                    server, "REQUIRE_ALEXA_SKILL_ID", False
                ), patch.object(server, "ALEXA_SKILL_ID", ""), patch.object(
                    server, "ALEXA_DEFAULT_PERMISSION_PROFILE", "manual_approval"
                ), patch.object(server, "NOTIFY_SECRET", ""):
                    # 1. Alexa CreateProjectIntent with ALEXA_DEFAULT_PERMISSION_PROFILE=manual_approval
                    payload = json.dumps({
                        "request": {
                            "type": "IntentRequest",
                            "locale": "pt-BR",
                            "requestId": "req-create-ma-1",
                            "intent": {"name": "CreateProjectIntent", "slots": {"command": {"value": "novo-app"}}},
                        }
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/alexa", data=payload,
                        headers={"Content-Type": "application/json"}, method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                    t1 = store.get_task(1)
                    self.assertEqual(t1["permissionProfile"], "manual_approval")
                    self.assertEqual(t1["errorClass"], "awaiting_approval")
                    self.assertEqual(sched_calls, [], "manual_approval create task MUST NOT auto-submit")

                    # 2. Simulate crash after attach_request_task() (status stays 'processing' with task_id linked)
                    t_rec = store.create_task(backend="dsh", project="Arena", task_text="in-flight")
                    store.claim_request_id("req-crash-1", ttl_seconds=60)
                    store.attach_request_task("req-crash-1", t_rec["id"])
                    payload_rec = json.dumps({
                        "request": {"type": "LaunchRequest", "locale": "pt-BR", "requestId": "req-crash-1"}
                    }).encode("utf-8")
                    req_rec = urllib.request.Request(
                        f"http://127.0.0.1:{port}/alexa", data=payload_rec,
                        headers={"Content-Type": "application/json"}, method="POST",
                    )
                    with urllib.request.urlopen(req_rec, timeout=5) as resp_rec:
                        self.assertEqual(resp_rec.status, 200)
                        body_rec = json.loads(resp_rec.read().decode("utf-8"))
                    self.assertIn(f"Tarefa {t_rec['id']}", body_rec["response"]["outputSpeech"]["text"])

                    # 3. Retry 404 does NOT trap Idempotency-Key in_flight
                    req_404 = urllib.request.Request(
                        f"http://127.0.0.1:{port}/tasks/999/retry",
                        data=b"{}",
                        headers={"Content-Type": "application/json", "Idempotency-Key": "free-key"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_404, timeout=5)
                    self.assertEqual(ctx.exception.code, 404)
                    self.assertIsNone(store.get_request_record("retry:999:free-key"))
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
