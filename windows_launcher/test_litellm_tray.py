"""Tests for the launcher. Run with: python -m unittest discover windows_launcher"""

from __future__ import annotations

import http.server
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Final

import litellm_tray as tray


class ModelsHandler(http.server.BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self) -> None:
        ModelsHandler.seen.append(self.headers.get("Authorization", ""))
        payload = json.dumps({"data": [{"id": "qwen3-14b"}, {"id": "gemma-3n-e4b"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        pass


class OpenAICompatibleTest(unittest.TestCase):
    def setUp(self) -> None:
        ModelsHandler.seen = []
        self.server = http.server.HTTPServer(("127.0.0.1", 0), ModelsHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_local_fetch_lists_models_and_sends_a_placeholder_key(self) -> None:
        models = tray.fetch_provider_models(tray.LOCAL_PROVIDER, "", f"http://127.0.0.1:{self.port}/v1")
        self.assertEqual(models, ("openai/qwen3-14b", "openai/gemma-3n-e4b"))
        self.assertEqual(ModelsHandler.seen, [f"Bearer {tray.NO_KEY_PLACEHOLDER}"])


class BaseUrlTest(unittest.TestCase):
    def test_adds_the_v1_suffix_once(self) -> None:
        self.assertEqual(
            tray.normalize_openai_compatible_base("http://127.0.0.1:1234/"),
            "http://127.0.0.1:1234/v1",
        )
        self.assertEqual(
            tray.normalize_openai_compatible_base("http://192.168.1.5:8000/v1"),
            "http://192.168.1.5:8000/v1",
        )
        self.assertEqual(
            tray.normalize_openai_compatible_base("http://localhost:11434/v1/chat/completions"),
            "http://localhost:11434/v1",
        )

    def test_rejects_a_value_that_is_not_a_url(self) -> None:
        for value in ("", "localhost:1234", "127.0.0.1:1234"):
            with self.assertRaises(ValueError):
                tray.normalize_openai_compatible_base(value)


class LocalDeploymentTest(unittest.TestCase):
    def test_builds_an_openai_route_with_the_placeholder_key(self) -> None:
        row = tray.local_deployment("local-qwen", "qwen3-14b", "", "http://127.0.0.1:1234")
        self.assertEqual(
            row,
            tray.Deployment("local-qwen", "openai/qwen3-14b", tray.NO_KEY_PLACEHOLDER, "http://127.0.0.1:1234/v1"),
        )

    def test_keeps_a_real_key_and_an_already_prefixed_model(self) -> None:
        row = tray.local_deployment("vllm", "openai/llama-3.3", "sk-real", "http://192.168.1.9:8000/v1")
        self.assertEqual(
            row,
            tray.Deployment("vllm", "openai/llama-3.3", "sk-real", "http://192.168.1.9:8000/v1"),
        )

    def test_rejects_a_base_url_without_a_scheme(self) -> None:
        with self.assertRaises(ValueError):
            tray.local_deployment("local", "model", "", "127.0.0.1:1234")


class ApiBaseRoundTripTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.path = Path(self._folder.name) / "litellm.config"

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_api_base_survives_a_write_and_read(self) -> None:
        row = tray.Deployment("local", "openai/qwen3-14b", tray.NO_KEY_PLACEHOLDER, "http://127.0.0.1:1234/v1")
        tray.write_deployments(self.path, (row,))
        self.assertEqual(tray.read_deployments(self.path), (row,))

    def test_a_cloud_row_omits_the_api_base_key(self) -> None:
        tray.write_deployments(self.path, (tray.Deployment("flash", "gemini/gemini-3.5-flash-lite", "k"),))
        entry = tray.load_yaml(self.path)["model_list"][0]
        self.assertNotIn("api_base", entry["litellm_params"])


class ConfigFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.base = Path(self._folder.name)

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_creates_config_with_defaults_when_missing(self) -> None:
        created = tray.ensure_config(self.base)
        self.assertEqual(created.name, "litellm.config")
        self.assertTrue(created.is_file())
        settings = tray.Settings.load(created)
        self.assertEqual((settings.host, settings.port, settings.master_key), ("127.0.0.1", 4000, ""))
        self.assertEqual(tray.read_deployments(created), ())

    def test_existing_config_is_left_alone(self) -> None:
        first = tray.ensure_config(self.base)
        tray.Settings(host="0.0.0.0", port=4321, master_key="sk-abc").save(first)
        self.base.joinpath("litellm.config.bak").write_text("unused", encoding="utf-8")

        settings = tray.Settings.load(tray.ensure_config(self.base))
        self.assertEqual((settings.host, settings.port, settings.master_key), ("0.0.0.0", 4321, "sk-abc"))

    def test_saving_settings_keeps_the_model_list(self) -> None:
        path = tray.ensure_config(self.base)
        tray.write_deployments(path, (tray.Deployment("m1", "gemini/gemma-4", "key-1"),))

        tray.Settings(host="127.0.0.1", port=4000, master_key="sk-x").save(path)

        self.assertEqual(tray.read_deployments(path), (tray.Deployment("m1", "gemini/gemma-4", "key-1"),))

    def test_has_unsaved_changes_detection(self) -> None:
        path = tray.ensure_config(self.base)
        tray.Settings(host="127.0.0.1", port=4000, master_key="").save(path)

        class MockLauncher:
            def __init__(self, config_path: Path):
                self.config_path = config_path
                self.host = type("Var", (), {"get": lambda self: "127.0.0.1"})()
                self.port = type("Var", (), {"get": lambda self: "4000"})()
                self.master_key = type("Var", (), {"get": lambda self: ""})()
                self.language = "en"
                self.tree = self

            def get_children(self):
                return ()

            def item(self, item_id, option=None):
                return ()

            def _current_rows_from_tree(self):
                return tray.Launcher._current_rows_from_tree(self)

        launcher = MockLauncher(path)
        self.assertFalse(tray.Launcher._has_unsaved_changes(launcher))

        # Change host
        launcher.host = type("Var", (), {"get": lambda self: "0.0.0.0"})()
        self.assertTrue(tray.Launcher._has_unsaved_changes(launcher))

    def test_migrates_legacy_config_env_and_stored_settings(self) -> None:
        (self.base / "config.yaml").write_text(
            "model_list:\n"
            "  - model_name: flash\n"
            "    litellm_params:\n"
            "      model: gemini/gemini-3.5-flash-lite\n"
            "      api_key: os.environ/GEMINI_API_KEY_1\n"
            "  - model_name: literal\n"
            "    litellm_params:\n"
            "      model: openai/gpt-5.1\n"
            "      api_key: sk-provider-plain\n"
            "      api_base: http://192.168.1.9:8000/v1\n"
            "router_settings:\n"
            "  num_retries: 3\n"
            "litellm_settings:\n"
            "  drop_params: true\n",
            encoding="utf-8",
        )
        (self.base / "litellm-windows.yaml").write_text(
            "host: 0.0.0.0\nport: 4100\nmaster_key: sk-master\n", encoding="utf-8"
        )
        (self.base / ".env").write_text("GEMINI_API_KEY_1=real-key-1\n", encoding="utf-8")

        settings = tray.Settings.load(tray.ensure_config(self.base))

        self.assertEqual((settings.host, settings.port, settings.master_key), ("0.0.0.0", 4100, "sk-master"))
        self.assertEqual(
            tray.read_deployments(self.base / "litellm.config"),
            (
                tray.Deployment("flash", "gemini/gemini-3.5-flash-lite", "real-key-1"),
                tray.Deployment("literal", "openai/gpt-5.1", "sk-provider-plain", "http://192.168.1.9:8000/v1"),
            ),
        )
        migrated = tray.load_yaml(self.base / "litellm.config")
        self.assertEqual(migrated["router_settings"], {"num_retries": 3})
        self.assertEqual(migrated["litellm_settings"], {"drop_params": True})

    def test_missing_env_value_keeps_the_reference(self) -> None:
        self.assertEqual(
            tray.resolve_api_key("os.environ/GEMINI_API_KEY_9", {"GEMINI_API_KEY_1": "used"}),
            "os.environ/GEMINI_API_KEY_9",
        )
        self.assertEqual(tray.resolve_api_key("sk-plain", {}), "sk-plain")

    def test_headless_warning_is_appended_without_losing_the_log(self) -> None:
        log_path = self.base / "litellm.log"
        log_path.write_text("earlier line\n", encoding="utf-8")

        tray.append_log_line(log_path, tray.unauthenticated_warning("0.0.0.0", "ja"))

        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "earlier line")
        self.assertIn("ネットワーク外に公開", lines[1])
        self.assertEqual(len(lines), 2)

    def test_warning_names_the_bind_and_never_blocks_start(self) -> None:
        loopback = tray.unauthenticated_warning("127.0.0.1", "ja")
        wide = tray.unauthenticated_warning("0.0.0.0", "ja")
        for message in (loopback, wide):
            self.assertIn("マスターキー", message)
            self.assertIn("ネットワーク外に公開", message)
        self.assertIn("LAN", wide)
        self.assertNotIn("LAN", loopback)


class FakeVenv:
    """Simulates a venv python with and without pip, driven through subprocess.run."""

    def __init__(self, pip: bool) -> None:
        self.pip = pip
        self.calls: list[str] = []

    def run(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        args: Final = [str(part) for part in command]
        module: Final = args[args.index("-m") + 1]
        self.calls.append(f"{module}:{args[-1]}")
        probe: Final = module == "pip" and args[-1] == "--version"
        if probe:
            return subprocess.CompletedProcess(args, 0 if self.pip else 1, b"", b"No module named pip")
        repair: Final = module == "ensurepip"
        if repair:
            self.pip = True
            return subprocess.CompletedProcess(args, 0)
        return subprocess.CompletedProcess(args, 0)


class EnsureVenvTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.base = Path(self._folder.name)
        self.venv_python = self.base / ".venv" / "Scripts" / "python.exe"
        self.venv_python.parent.mkdir(parents=True)
        self.venv_python.write_bytes(b"")
        original_dir: Final = tray.venv_dir
        original_python: Final = tray.venv_python
        tray.venv_dir = lambda: self.base / ".venv"
        tray.venv_python = lambda: self.venv_python
        self.addCleanup(setattr, tray, "venv_dir", original_dir)
        self.addCleanup(setattr, tray, "venv_python", original_python)

    def _patch_run(self, fake: FakeVenv) -> None:
        real_run: Final = subprocess.run
        subprocess.run = fake.run
        self.addCleanup(setattr, subprocess, "run", real_run)

    def test_recovers_pip_then_installs(self) -> None:
        fake = FakeVenv(pip=False)
        self._patch_run(fake)

        result = tray.ensure_venv()

        self.assertEqual(result, self.venv_python)
        self.assertTrue((self.base / ".venv" / ".litellm-ready").is_file())
        self.assertEqual(
            fake.calls,
            [
                "pip:--version",
                "ensurepip:--upgrade",
                "pip:--version",
                "pip:pip",
                "pip:litellm[proxy]",
                "pip:prometheus_client",
            ],
        )

    def test_pip_present_skips_ensurepip(self) -> None:
        fake = FakeVenv(pip=True)
        self._patch_run(fake)

        tray.ensure_venv()

        self.assertNotIn("ensurepip:--upgrade", fake.calls)
        self.assertEqual(fake.calls, ["pip:--version", "pip:pip", "pip:litellm[proxy]", "pip:prometheus_client"])

    def test_stale_marker_with_missing_pip_is_rebuilt(self) -> None:
        fake = FakeVenv(pip=False)
        self._patch_run(fake)
        (self.base / ".venv" / ".litellm-ready").write_text("ok", encoding="utf-8")

        tray.ensure_venv()

        self.assertIn("ensurepip:--upgrade", fake.calls)
        self.assertTrue((self.base / ".venv" / ".litellm-ready").is_file())

    def test_ensurepip_failure_raises_venv_error_and_clears_marker(self) -> None:
        inner = FakeVenv(pip=False)

        def failing_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            args: Final = [str(part) for part in command]
            if "ensurepip" in args:
                raise subprocess.CalledProcessError(1, args)
            return inner.run(command, **kwargs)

        original_run: Final = subprocess.run
        subprocess.run = failing_run
        self.addCleanup(setattr, subprocess, "run", original_run)
        marker = self.base / ".venv" / ".litellm-ready"
        marker.write_text("ok", encoding="utf-8")

        with self.assertRaises(tray.VenvError):
            tray.ensure_venv()

        self.assertFalse(marker.is_file())

    def test_venv_error_message_keeps_the_failed_stage(self) -> None:
        message = tray.venv_error_message(tray.VenvError("pip: restore failed"), "en")
        self.assertIn("pip", message)


METRICS_FIXTURE: Final = (
    "# HELP litellm_deployment_state Deployment state\n"
    "# TYPE litellm_deployment_state gauge\n"
    'litellm_deployment_state{litellm_model_name="gemini/gemini-3.5-flash-lite",'
    'model_id="abc123",api_base="",api_provider="gemini"} 2.0\n'
    'litellm_deployment_cooled_down_total{litellm_model_name="gemini/gemini-3.5-flash-lite",'
    'model_id="abc123",api_base="",api_provider="gemini",exception_status="429"} 3.0\n'
    'litellm_deployment_success_responses_total{model_group="gemini-3.5-flash-lite",'
    'model_id="abc123",litellm_model_name="gemini/gemini-3.5-flash-lite"} 10.0\n'
    'litellm_deployment_failure_responses_total{model_group="gemini-3.5-flash-lite",'
    'model_id="abc123",exception_status="429"} 2.0\n'
    'litellm_remaining_requests_metric{model_group="gemini-3.5-flash-lite",'
    'model_id="abc123",api_provider="gemini"} 900.0\n'
    'litellm_remaining_tokens_metric{model_group="gemini-3.5-flash-lite",'
    'model_id="abc123",api_provider="gemini"} 220000.0\n'
    'litellm_deployment_state{litellm_model_name="gemini/gemini-3.5-flash-lite",model_id="def456"} 0.0\n'
)


class ParseMetricsTest(unittest.TestCase):
    def test_extracts_deployment_series(self) -> None:
        sample = tray.parse_metrics(METRICS_FIXTURE)
        self.assertEqual(sample.state, {"abc123": 2, "def456": 0})
        self.assertEqual(sample.cooled_429, {"abc123": 3})
        self.assertEqual(sample.success, {"abc123": 10})
        self.assertEqual(sample.failure, {"abc123": 2})
        self.assertEqual(sample.group_remaining, {"gemini-3.5-flash-lite": (900, 220000)})

    def test_tolerates_missing_labels_and_garbage(self) -> None:
        sample = tray.parse_metrics(
            "# HELP x\n"
            "# TYPE x gauge\n"
            "litellm_deployment_state{litellm_model_name=\"gemini/x\"} 2.0\n"
            "litellm_deployment_success_responses_total{model_id=\"abc\"} not-a-number\n"
            "totally broken line {{{\n"
            "litellm_spend_metric{model_id=\"abc\"} 5.0\n"
            "litellm_deployment_success_responses_total{model_id=\"abc\"} 4.0\n"
        )
        self.assertEqual(sample.state, {})
        self.assertEqual(sample.success, {"abc": 4})
        self.assertEqual(sample.cooled_429, {})


class RpmWindowTest(unittest.TestCase):
    def test_estimate_reset_and_clamp(self) -> None:
        window = tray.RpmWindow()
        self.assertEqual(window.record("d1", 5, 1000.0), 0)
        self.assertEqual(window.record("d1", 8, 1030.0), 3)
        self.assertEqual(window.record("d1", 2, 1031.0), 0)
        self.assertEqual(window.record("d1", 6, 1032.0), 4)

        evicting = tray.RpmWindow()
        evicting.record("d2", 5, 1000.0)
        self.assertEqual(evicting.record("d2", 9, 1061.0), 0)

        rows = tray.build_quota_rows(
            (tray.ModelEndpoint("d1", "g", "m", "k", rpm=4, tpm=None, rpd=None),),
            tray.MetricsSample(
                state={"d1": 0},
                cooled_429={},
                success={"d1": 9},
                failure={},
                group_remaining={},
            ),
            window,
            tray.DailyWindow(),
            1032.0,
            "2026-01-01",
        )
        self.assertEqual(rows[0].rpm_left, 0)


class DailyWindowTest(unittest.TestCase):
    def test_resets_on_new_utc_day(self) -> None:
        window = tray.DailyWindow()
        self.assertEqual(window.record("d1", 10, "2026-01-01"), 0)
        self.assertEqual(window.record("d1", 15, "2026-01-01"), 5)
        self.assertEqual(window.record("d1", 4, "2026-01-02"), 0)
        self.assertEqual(window.record("d1", 7, "2026-01-02"), 3)


class RouterSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.path = Path(self._folder.name) / "litellm.config"

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_roundtrip_preserves_handwritten_keys(self) -> None:
        self.path.write_text(
            "host: 127.0.0.1\n"
            "router_settings:\n"
            "  num_retries: 3\n"
            "  some_handwritten_key: keep-me\n"
            "  retry_policy:\n"
            "    RateLimitErrorRetries: 1\n"
            "    TimeoutErrorRetries: 2\n"
            "  fallbacks:\n"
            "    - flash:\n"
            "        - flash-lite\n",
            encoding="utf-8",
        )
        settings = tray.read_router_settings(self.path)
        self.assertEqual(settings, tray.RouterSettings(num_retries=3, fallbacks=(("flash", ("flash-lite",)),)))

        tray.write_router_settings(self.path, settings)
        again = tray.read_router_settings(self.path)
        self.assertEqual(again, settings)

        raw = tray.load_yaml(self.path)
        self.assertEqual(raw["router_settings"]["some_handwritten_key"], "keep-me")
        self.assertEqual(raw["router_settings"]["retry_policy"]["TimeoutErrorRetries"], 2)
        self.assertEqual(raw["host"], "127.0.0.1")

    def test_pre_call_check_toggle(self) -> None:
        tray.write_router_settings(
            self.path, tray.RouterSettings(enforce_model_rate_limits=True, fallbacks=(("a", ("b",)),))
        )
        raw = tray.load_yaml(self.path)
        self.assertEqual(raw["router_settings"]["optional_pre_call_checks"], ["enforce_model_rate_limits"])
        self.assertEqual(tray.read_router_settings(self.path).enforce_model_rate_limits, True)

        tray.write_router_settings(self.path, tray.RouterSettings(enforce_model_rate_limits=False))
        raw = tray.load_yaml(self.path)
        self.assertNotIn("optional_pre_call_checks", raw["router_settings"])
        self.assertEqual(tray.read_router_settings(self.path).enforce_model_rate_limits, False)


class SaveRowsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.path = Path(self._folder.name) / "litellm.config"

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_save_rows_preserves_unmasked_keys_and_caps(self) -> None:
        row = tray.Deployment("flash", "gemini/gemini-3.5-flash-lite", "sk-secret-key", "", 10, 100, 50)
        tray.write_deployments(self.path, (row,))
        
        class MockLauncher:
            def __init__(self, config_path: Path):
                self.config_path = config_path
                self.lang = "en"
                self.status = type("Var", (), {"set": lambda self, v: None})()
                self.tree = self

            def get_children(self):
                return ("item1",)

            def item(self, item_id, option=None):
                return ("flash", "gemini/gemini-3.5-flash-lite", "sk-secret-key", "")

            def _refresh_rows(self):
                pass

            def _current_rows_from_tree(self):
                return tray.Launcher._current_rows_from_tree(self)

        launcher = MockLauncher(self.path)
        tray.Launcher._save_rows(launcher)

        read_back = tray.read_deployments(self.path)
        self.assertEqual(len(read_back), 1)
        self.assertEqual(read_back[0].api_key, "sk-secret-key")
        self.assertEqual(read_back[0].rpm, 10)
        self.assertEqual(read_back[0].tpm, 100)
        self.assertEqual(read_back[0].rpd, 50)


class DeploymentCapsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.path = Path(self._folder.name) / "litellm.config"

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_caps_roundtrip_and_omission(self) -> None:
        capped = tray.Deployment("flash", "gemini/gemini-3.5-flash-lite", "os.environ/K1", "", 13, 225000, 900)
        plain = tray.Deployment("plain", "gemini/gemini-flash-lite", "os.environ/K2")
        tray.write_deployments(self.path, (capped, plain))
        self.assertEqual(tray.read_deployments(self.path), (capped, plain))

        params = tray.load_yaml(self.path)["model_list"][0]["litellm_params"]
        self.assertEqual((params["rpm"], params["tpm"], params["rpd"]), (13, 225000, 900))
        self.assertNotIn("rpm", tray.load_yaml(self.path)["model_list"][1]["litellm_params"])

    def test_positional_construction_keeps_defaults(self) -> None:
        row = tray.Deployment("a", "b", "c")
        self.assertEqual((row.api_base, row.rpm, row.tpm, row.rpd), ("", None, None, None))


class QuotaHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/metrics":
            payload = METRICS_FIXTURE.encode()
        else:
            payload = json.dumps(
                {
                    "data": [
                        {
                            "model_name": "gemini-3.5-flash-lite",
                            "litellm_params": {
                                "model": "gemini/gemini-3.5-flash-lite",
                                "api_key": "os.environ/GEMINI_API_KEY_3",
                                "rpm": 13,
                                "tpm": 225000,
                                "rpd": 900,
                            },
                            "model_info": {"id": "abc123"},
                        }
                    ]
                }
            ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        pass


class QuotaPollerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = http.server.HTTPServer(("127.0.0.1", 0), QuotaHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_poll_produces_expected_rows(self) -> None:
        captured: list[tuple[tray.QuotaRow, ...]] = []
        poller = tray.QuotaPoller(
            self.port,
            "",
            (
                tray.Deployment(
                    "gemini-3.5-flash-lite",
                    "gemini/gemini-3.5-flash-lite",
                    "os.environ/GEMINI_API_KEY_3",
                    "",
                    13,
                    225000,
                    900,
                ),
            ),
            threading.Event(),
            captured.append,
        )
        rows = poller.poll()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.key_label, "GEMINI_API_KEY_3")
        self.assertEqual(row.model_group, "gemini-3.5-flash-lite")
        self.assertEqual(row.state, "state_outage")
        self.assertEqual(row.rpm_cap, 13)
        self.assertEqual(row.cooled_429, 3)
        self.assertEqual(row.ok_fail, (10, 2))
        self.assertEqual(row.group_left, 900)
        self.assertEqual(row.rpd_cap, 900)

    def test_run_loop_delivers_snapshot(self) -> None:
        captured: list[tuple[tray.QuotaRow, ...]] = []
        stop = threading.Event()
        poller = tray.QuotaPoller(self.port, "", (), stop, lambda rows: (captured.append(rows), stop.set()))
        poller.run()
        self.assertEqual(len(captured), 1)


class ProxyProcessStartTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.base = Path(self._folder.name)
        self.config_path = self.base / "litellm.config"
        self.log_path = self.base / "litellm.log"
        tray.dump_yaml(self.config_path, {"host": "127.0.0.1", "port": 4000})

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_proxy_process_start_constructs_correct_command(self) -> None:
        process = tray.ProxyProcess()
        settings = tray.Settings(host="127.0.0.1", port=4000)
        
        original_self_command = tray.self_command
        tray.self_command = lambda: ("python.exe",)
        self.addCleanup(setattr, tray, "self_command", original_self_command)

        class MockPopen:
            called_command = []
            def __init__(self, command, **kwargs):
                MockPopen.called_command = command
                self.args = command
                self.pid = 1234
            def poll(self):
                return None
            def communicate(self, input=None, timeout=None):
                return b"", b""
            def kill(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, exc_type, exc_val, exc_tb):
                pass

        original_popen = subprocess.Popen
        subprocess.Popen = MockPopen
        self.addCleanup(setattr, subprocess, "Popen", original_popen)

        process.start(self.config_path, settings, self.log_path)
        self.assertEqual(
            MockPopen.called_command[:3],
            ["python.exe", "-m", "litellm.proxy.proxy_cli"],
        )
        self.assertIn(str(self.config_path.resolve()), MockPopen.called_command)
        self.assertTrue(process.running())
        process.stop()


if __name__ == "__main__":
    unittest.main()
