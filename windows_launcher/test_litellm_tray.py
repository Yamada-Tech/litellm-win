"""Tests for the launcher. Run with: python -m unittest discover windows_launcher"""

from __future__ import annotations

import email.message
import http.server
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Callable, Final, Sequence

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


class AutoSelectGroupNamesTest(unittest.TestCase):
    def test_first_model_carries_the_first_used_suffix_and_keeps_list_order(self) -> None:
        for lang in tray.LANGUAGES:
            suffix = tray.t("first_used_model_suffix", lang=lang)
            names = tray.auto_select_group_names(("gemini/a", "gemini/b"), "grp", lang, True)
            self.assertTrue(names[0].startswith("grp-"))
            self.assertTrue(names[0].endswith(suffix))
            self.assertFalse(names[1].endswith(suffix))
            self.assertEqual(names[1], "grp-b")

    def test_strips_the_provider_prefix_from_each_model_name(self) -> None:
        names = tray.auto_select_group_names(("gemini/a", "gemini/b"), "grp", "en", True)
        self.assertTrue(names[0].startswith("grp-a"))
        self.assertEqual(names[1], "grp-b")

    def test_auto_select_off_or_a_single_model_leaves_plain_names(self) -> None:
        suffix = tray.t("first_used_model_suffix", lang="en")
        single = tray.auto_select_group_names(("gemini/a",), "grp", "en", True)
        off = tray.auto_select_group_names(("gemini/a", "gemini/b"), "grp", "en", False)
        self.assertTrue(all(not name.endswith(suffix) for name in (*single, *off)))
        self.assertEqual(single[0], "grp-a")
        self.assertEqual(off, ("grp-a", "grp-b"))


class ModalityLabelTest(unittest.TestCase):
    def test_a_cost_map_model_label_follows_its_mode(self) -> None:
        entry = next(
            (
                name
                for name, data in tray.cost_map().items()
                if "/" in name and str(data.get("mode")) in tray.MODE_MODALITIES
            ),
            "",
        )
        self.assertNotEqual(entry, "")
        mode = str(tray.cost_map()[entry].get("mode"))
        expected = tray.t(f"modality_{tray.MODE_MODALITIES[mode]}", lang="en")
        for lang in tray.LANGUAGES:
            self.assertNotEqual(tray.modality_label(entry, lang=lang), "")
        self.assertEqual(tray.modality_label(entry, lang="en"), expected)

    def test_a_model_missing_from_the_cost_map_yields_no_label(self) -> None:
        for lang in tray.LANGUAGES:
            self.assertEqual(tray.modality_label("litellm-win/no-such-model-xyz", lang=lang), "")

    def test_a_cost_map_entry_without_a_mode_yields_no_label(self) -> None:
        name = next((key for key, data in tray.cost_map().items() if "mode" not in data), "")
        self.assertNotEqual(name, "")
        for lang in tray.LANGUAGES:
            self.assertEqual(tray.modality_label(name, lang=lang), "")

    def test_a_prefixed_provider_name_resolves_like_its_bare_name(self) -> None:
        for lang in tray.LANGUAGES:
            self.assertEqual(
                tray.modality_label("openai/gpt-4o", lang=lang),
                tray.modality_label("gpt-4o", lang=lang),
            )

    def test_the_bare_name_finds_the_entry_without_the_provider_prefix(self) -> None:
        entry = next(
            (name for name in tray.cost_map() if "/" in name and name.split("/", 1)[1] in tray.cost_map()),
            "",
        )
        self.assertNotEqual(entry, "")
        bare = entry.split("/", 1)[1]
        self.assertEqual(tray.modality_label(bare, lang="en"), tray.modality_label(entry, lang="en"))


class CheckRowTextTest(unittest.TestCase):
    def test_the_row_shows_the_mark_the_modality_and_the_bare_model_name(self) -> None:
        on = tray.check_row_text("gemini/gemini-3.5-flash-lite", "en", True)
        off = tray.check_row_text("gemini/gemini-3.5-flash-lite", "en", False)
        self.assertTrue(on.startswith(f"  {tray.CHECKED_MARK} ["))
        self.assertTrue(off.startswith(f"  {tray.UNCHECKED_MARK} ["))
        self.assertTrue(on.endswith("gemini-3.5-flash-lite"))
        self.assertEqual(on, off.replace(tray.UNCHECKED_MARK, tray.CHECKED_MARK))

    def test_a_model_without_a_known_modality_omits_the_bracket(self) -> None:
        row = tray.check_row_text("litellm-win/no-such-model-xyz", "en", True)
        self.assertEqual(row, f"  {tray.CHECKED_MARK} no-such-model-xyz")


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

    def test_newly_generated_config_mounts_the_prometheus_callback(self) -> None:
        created = tray.ensure_config(self.base)
        self.assertIn("prometheus", tray.load_yaml(created)["litellm_settings"]["callbacks"])

    def test_existing_config_without_callbacks_gains_the_prometheus_callback(self) -> None:
        (self.base / "litellm.config").write_text("host: 127.0.0.1\nport: 4000\nmaster_key: sk-abc\n", encoding="utf-8")

        tray.ensure_config(self.base)

        self.assertEqual(tray.load_yaml(self.base / "litellm.config")["litellm_settings"]["callbacks"], ["prometheus"])
        settings = tray.Settings.load(self.base / "litellm.config")
        self.assertEqual((settings.host, settings.port, settings.master_key), ("127.0.0.1", 4000, "sk-abc"))

    def test_existing_callbacks_are_appended_not_replaced(self) -> None:
        (self.base / "litellm.config").write_text(
            "litellm_settings:\n"
            "  drop_params: true\n"
            "  callbacks: [langfuse]\n",
            encoding="utf-8",
        )

        tray.ensure_config(self.base)

        settings = tray.load_yaml(self.base / "litellm.config")["litellm_settings"]
        self.assertEqual(settings["callbacks"], ["langfuse", "prometheus"])
        self.assertEqual(settings["drop_params"], True)

    def test_a_config_that_already_mounts_prometheus_is_left_untouched(self) -> None:
        (self.base / "litellm.config").write_text(
            "litellm_settings:\n  callbacks: [prometheus]\n", encoding="utf-8"
        )
        before = (self.base / "litellm.config").read_text(encoding="utf-8")

        tray.ensure_config(self.base)

        self.assertEqual((self.base / "litellm.config").read_text(encoding="utf-8"), before)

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
        self.assertEqual(migrated["litellm_settings"], {"drop_params": True, "callbacks": ["prometheus"]})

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
        (self.base / ".venv" / ".litellm-ready").unlink(missing_ok=True)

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
        (self.base / ".venv" / ".litellm-ready").unlink(missing_ok=True)

        tray.ensure_venv()

        self.assertNotIn("ensurepip:--upgrade", fake.calls)
        self.assertEqual(fake.calls, ["pip:--version", "pip:pip", "pip:litellm[proxy]", "pip:prometheus_client"])

    def test_fast_path_skips_subprocess_when_marker_and_python_exist(self) -> None:
        fake = FakeVenv(pip=True)
        self._patch_run(fake)
        (self.base / ".venv" / ".litellm-ready").write_text("ok", encoding="utf-8")

        result = tray.ensure_venv()

        self.assertEqual(result, self.venv_python)
        self.assertEqual(fake.calls, [])

    def test_pip_probe_timeout_is_reported_as_missing_pip(self) -> None:
        def timeout_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(command, 60)

        original_run: Final = subprocess.run
        subprocess.run = timeout_run
        self.addCleanup(setattr, subprocess, "run", original_run)
        (self.base / ".venv" / ".litellm-ready").unlink(missing_ok=True)

        with self.assertRaises(tray.VenvError):
            tray.ensure_venv()

    def test_run_quiet_timeout_message_comes_from_the_timeout_key(self) -> None:
        def timeout_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(command, 300)

        original_run: Final = subprocess.run
        subprocess.run = timeout_run
        self.addCleanup(setattr, subprocess, "run", original_run)
        (self.base / ".venv" / ".litellm-ready").unlink(missing_ok=True)

        with self.assertRaises(tray.VenvError) as caught:
            tray.ensure_venv()

        self.assertEqual(str(caught.exception), tray.t("venv_build_timeout", "en"))

    def test_stale_marker_with_missing_pip_is_rebuilt(self) -> None:
        fake = FakeVenv(pip=False)
        self._patch_run(fake)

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

            def _set_status(self, text, *, running=False):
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
    seen_metrics_headers: list[str] = []

    def do_GET(self) -> None:
        if self.path == "/metrics":
            QuotaHandler.seen_metrics_headers.append(self.headers.get("Authorization", ""))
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

    def test_poll_sends_authorization_header_to_metrics(self) -> None:
        QuotaHandler.seen_metrics_headers.clear()
        poller = tray.QuotaPoller(
            self.port,
            "sk-test",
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
            lambda rows: None,
        )
        rows = poller.poll()
        self.assertIn("Bearer sk-test", QuotaHandler.seen_metrics_headers)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].model_group, "gemini-3.5-flash-lite")

    def test_poll_without_master_key_omits_header_and_still_returns_rows(self) -> None:
        QuotaHandler.seen_metrics_headers.clear()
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
            lambda rows: None,
        )
        rows = poller.poll()
        self.assertEqual(QuotaHandler.seen_metrics_headers, [""])
        self.assertEqual(len(rows), 1)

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
            called_kwargs = {}
            def __init__(self, command, **kwargs):
                MockPopen.called_command = command
                MockPopen.called_kwargs = kwargs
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

    def test_start_runs_from_the_venv_directory_so_source_trees_do_not_shadow_it(self) -> None:
        process = tray.ProxyProcess()
        settings = tray.Settings(host="127.0.0.1", port=4000)
        venv_folder = self.base / ".venv"
        venv_folder.mkdir()
        venv_folder.joinpath("Scripts").mkdir()
        venv_folder.joinpath("Scripts", "python.exe").write_text("", encoding="utf-8")

        original_self_command = tray.self_command
        tray.self_command = lambda: ("python.exe",)
        self.addCleanup(setattr, tray, "self_command", original_self_command)

        captured_kwargs: dict[str, object] = {}

        class MockPopen:
            def __init__(self, command, **kwargs):
                captured_kwargs.update(kwargs)
                self.args = command
                self.pid = 1234
            def poll(self):
                return None

        original_popen = subprocess.Popen
        subprocess.Popen = MockPopen
        self.addCleanup(setattr, subprocess, "Popen", original_popen)

        process.start(self.config_path, settings, self.log_path)

        cwd = Path(str(captured_kwargs["cwd"]))
        self.assertEqual(cwd, tray.venv_dir())
        self.assertFalse(
            (cwd / "litellm" / "__init__.py").exists(),
            "venv_dir must not contain a litellm source package that shadows site-packages",
        )
        process.handle = None


class FakeVar:
   def __init__(self, value: object) -> None:
       self._value = value

   def get(self) -> object:
       return self._value

   def set(self, value: object) -> None:
       self._value = value


class FakeRoot:
    def __init__(self) -> None:
        self.scheduled: list[object] = []
        self.seen: list[object] = []

    def after(self, _delay: int, callback: object) -> None:
        self.scheduled.append(callback)

    def update(self) -> None:
        scheduled = self.scheduled
        self.scheduled = []
        self.seen.extend(scheduled)
        for callback in scheduled:
            callback()

    def title(self, _text: str) -> None:
        pass


class FakeQuotaTree:
   def heading(self, _column: str, text: object = None) -> None:
       pass


class FakeLabel:
    def __init__(self) -> None:
        self.foreground = ""

    def configure(self, **kwargs: object) -> None:
        self.foreground = str(kwargs.get("foreground", ""))


class FakeProcess:
   def __init__(self) -> None:
       self.running_flag = False
       self.starts: list[tuple[Path, tray.Settings, Path]] = []

   def running(self) -> bool:
       return self.running_flag

   def start(self, config: Path, settings: tray.Settings, log_path: Path) -> None:
       self.starts.append((config, settings, log_path))

   def stop(self) -> None:
       self.running_flag = False


class FakeMessageBox:
   def __init__(self, answer: bool = True) -> None:
       self.answer = answer
       self.yesno_calls: list[tuple[str, str]] = []
       self.errors: list[tuple[str, str]] = []
       self.warnings: list[tuple[str, str]] = []

   def askyesno(self, title: str, message: str) -> bool:
       self.yesno_calls.append((title, message))
       return self.answer

   def showerror(self, title: str, message: str) -> None:
       self.errors.append((title, message))

   def showwarning(self, title: str, message: str) -> None:
       self.warnings.append((title, message))


def _drain_fake_root(root: FakeRoot, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
        if not root.scheduled:
            break
    root.update()


def _start_and_drain(launcher: tray.Launcher, root: FakeRoot, timeout: float = 10) -> None:
   done = threading.Event()

   def run() -> None:
       try:
           launcher.start()
       finally:
           done.set()

   threading.Thread(target=run, daemon=True).start()
   deadline = time.monotonic() + timeout
   while not done.is_set() and time.monotonic() < deadline:
       root.update()
       time.sleep(0.02)
   root.update()


def _start_real_and_drain(launcher: tray.Launcher, root: object, timeout: float = 10) -> None:
    launcher.start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
        if not root.scheduled:
            break
    root.update()


def _drain_snapshot_root(root: _SnapshotRoot, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if not root._callbacks:
            break
        root.drain()
    root.drain()
    root.update()


class LauncherStartTest(unittest.TestCase):
   def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.base = Path(self._folder.name)
        self.config_path = self.base / "litellm.config"
        self.log_path = self.base / "litellm.log"
        tray.dump_yaml(self.config_path, {"host": "127.0.0.1", "port": 4000})

        self.launcher = object.__new__(tray.Launcher)
        self.launcher.config_path = self.config_path
        self.launcher.log_path = self.log_path
        self.launcher.lang = "en"
        self.launcher.process = FakeProcess()
        self.launcher.root = FakeRoot()
        self.launcher.status = FakeVar("Stopped")
        self.launcher.status_label = FakeLabel()
        self.launcher.host = FakeVar("127.0.0.1")
        self.launcher.port = FakeVar("4000")
        self.launcher.master_key = FakeVar("sk-1")
        self.launcher.language = FakeVar("en")
        self.launcher.autostart = FakeVar(False)
        self.launcher.minimize_on_close = FakeVar(False)
        self.launcher._has_unsaved_changes = lambda: False
        self.launcher._current_rows_from_tree = lambda: ()
        self.launcher._refresh_rows = lambda: None
        self.launcher._save_rows = lambda: None

        self.messagebox = FakeMessageBox()
        original_messagebox = tray.messagebox
        tray.messagebox = self.messagebox
        self.addCleanup(setattr, tray, "messagebox", original_messagebox)

        original_health_ok = tray.health_ok
        tray.health_ok = lambda port: False
        self.addCleanup(setattr, tray, "health_ok", original_health_ok)

        original_set_autostart = tray.set_autostart
        tray.set_autostart = lambda enable: None
        self.addCleanup(setattr, tray, "set_autostart", original_set_autostart)

        original_watch = tray.Launcher._watch_startup
        tray.Launcher._watch_startup = lambda self, settings: None
        self.addCleanup(setattr, tray.Launcher, "_watch_startup", original_watch)

   def tearDown(self) -> None:
       self._folder.cleanup()

   def test_unsaved_yes_saves_and_starts_the_proxy(self) -> None:
       self.launcher._has_unsaved_changes = lambda: True
       self.messagebox.answer = True

       _start_and_drain(self.launcher, self.launcher.root)

       self.assertEqual(len(self.launcher.process.starts), 1)
       _config, settings, _log_path = self.launcher.process.starts[0]
       self.assertEqual(settings.port, 4000)
       self.assertEqual(
           self.launcher.status.get(),
           tray.t("status_starting", "en", host="127.0.0.1", port=4000, log=tray.LOG_NAME),
       )
       self.assertEqual(tray.Settings.load(self.config_path).port, 4000)

   def test_unsaved_no_cancels_the_run(self) -> None:
       self.launcher._has_unsaved_changes = lambda: True
       self.messagebox.answer = False

       _start_and_drain(self.launcher, self.launcher.root)

       self.assertEqual(self.launcher.process.starts, [])
       self.assertEqual(len(self.messagebox.yesno_calls), 1)

   def test_invalid_port_shows_a_single_error_dialog(self) -> None:
       self.launcher._has_unsaved_changes = lambda: True
       self.messagebox.answer = True
       self.launcher.port = FakeVar("abc")

       _start_and_drain(self.launcher, self.launcher.root)

       self.assertEqual(self.launcher.process.starts, [])
       self.assertEqual(len(self.messagebox.errors), 1)
       self.assertEqual(self.launcher.status.get(), "Stopped")

   def test_watch_startup_schedules_the_status_update_via_root_after(self) -> None:
       original_watch = tray.Launcher._watch_startup
       tray.Launcher._watch_startup = lambda self, settings: self.root.after(0, lambda: self.status.set("Running"))
       self.addCleanup(setattr, tray.Launcher, "_watch_startup", original_watch)

       original_health_ok = tray.health_ok
       tray.health_ok = lambda port: True
       self.addCleanup(setattr, tray, "health_ok", original_health_ok)

       original_set_autostart = tray.set_autostart
       tray.set_autostart = lambda enable: None
       self.addCleanup(setattr, tray, "set_autostart", original_set_autostart)

       self.launcher.start()
       _drain_fake_root(self.launcher.root)

       self.assertEqual(
           self.launcher.status.get(),
           "Running",
       )

   def test_language_change_keeps_the_running_status(self) -> None:
       self.launcher.process.running_flag = True
       self.launcher.language = FakeVar("ja")
       self.launcher.quota_tree = FakeQuotaTree()

       self.launcher._on_language_changed()

       self.assertEqual(self.launcher.lang, "ja")
       self.assertEqual(
           self.launcher.status.get(),
           tray.t("status_running", "ja", port=4000),
       )

   def test_language_change_resets_the_status_when_stopped(self) -> None:
       self.launcher.language = FakeVar("ja")
       self.launcher.quota_tree = FakeQuotaTree()

       self.launcher._on_language_changed()

       self.assertEqual(self.launcher.status.get(), tray.t("status_stopped", "ja"))


def _tk_available() -> bool:
    try:
        import tkinter as tk

        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


TK_AVAILABLE: Final = _tk_available()


def _entry_by_variable(window: tk.Toplevel, var: tk.StringVar) -> ttk.Entry:
    found: Final = [
        entry for entry in _widgets_of(window, ttk.Entry) if str(entry.cget("textvariable")) == str(var)
    ]
    if len(found) != 1:
        raise AssertionError(f"expected one Entry for {var}, found {len(found)}")
    return found[0]


class RealTkTest(unittest.TestCase):
    """Base for tests that drive a real tkinter Launcher against a temp dir."""

    def setUp(self) -> None:
        if not TK_AVAILABLE:
            self.skipTest("tk.Tk unavailable")
        self._folder = tempfile.TemporaryDirectory()
        self.base = Path(self._folder.name)
        self.config_path = self.base / "litellm.config"
        self.log_path = self.base / "litellm.log"
        self._launchers: list[tray.Launcher] = []
        self._root = tray.tk.Tk()
        self._root.withdraw()

    def tearDown(self) -> None:
        for launcher in self._launchers:
            root = launcher.root
            if isinstance(root, _SnapshotRoot):
                root = root._inner
            if root is not self._root:
                try:
                    root.destroy()
                except tray.tk.TclError:
                    pass
        try:
            self._root.destroy()
        except tray.tk.TclError:
            pass
        self._folder.cleanup()

    def _make_launcher(self, rows: tuple[tray.Deployment, ...] = ()) -> tray.Launcher:
        tray.Settings(host="127.0.0.1", port=4000, master_key="", language="en").save(self.config_path)
        if rows:
            tray.write_deployments(self.config_path, rows)
        launcher = object.__new__(tray.Launcher)
        launcher.dir = self.base
        launcher.config_path = self.config_path
        launcher.log_path = self.log_path
        settings = tray.Settings.load(self.config_path)
        launcher.lang = settings.language
        launcher.process = FakeProcess()
        launcher.tray = None
        launcher.root = self._root
        launcher.host = tray.tk.StringVar(value=settings.host)
        launcher.port = tray.tk.StringVar(value=str(settings.port))
        launcher.master_key = tray.tk.StringVar(value=settings.master_key)
        launcher.language = tray.tk.StringVar(value=settings.language)
        launcher.autostart = tray.tk.BooleanVar(value=False)
        launcher.minimize_on_close = tray.tk.BooleanVar(value=settings.minimize_on_close)
        launcher.status = tray.tk.StringVar(value="Stopped")
        launcher.status_label = FakeLabel()
        launcher.quota_stop = threading.Event()
        launcher._quota = None
        launcher.quota_updated = tray.tk.StringVar(value="")
        launcher.router_strategy = tray.tk.StringVar(value="simple-shuffle")
        launcher.router_num_retries = tray.tk.StringVar()
        launcher.router_rate_limit_retries = tray.tk.StringVar()
        launcher.router_allowed_fails = tray.tk.StringVar()
        launcher.router_cooldown_time = tray.tk.StringVar()
        launcher.router_pre_call = tray.tk.BooleanVar(value=False)
        launcher.fb_from = tray.tk.StringVar()
        launcher.fb_to = tray.tk.StringVar()
        launcher._log_lines = tray.deque(maxlen=500)
        launcher._failed_models = set()
        launcher._build_form()
        launcher._refresh_rows()
        self._launchers.append(launcher)
        return launcher


class DirtyRoundTripTest(RealTkTest):
    def test_round_trip_clean_dirty_clean_with_masked_keys(self) -> None:
        rows = (
            tray.Deployment(
                "long-name-model",
                "openai/qwen3-14b",
                "sk-super-secret-long-key",
                "http://127.0.0.1:1234/v1",
                10,
                100,
                50,
            ),
            tray.Deployment("env-key-model", "gemini/gemini-3.5-flash-lite", "os.environ/GEMINI_API_KEY_1"),
            tray.Deployment("short-key-model", "openai/gpt-4o-mini", "sk-abc"),
        )
        launcher = self._make_launcher(rows)

        self.assertFalse(launcher._has_unsaved_changes())

        launcher.port.set("4001")
        self.assertTrue(launcher._has_unsaved_changes())

        launcher.port.set("4000")
        self.assertFalse(launcher._has_unsaved_changes())


class _SnapshotRoot:
    def __init__(self, inner: tray.tk.Tk) -> None:
        self._inner = inner
        self._callbacks: list[tuple[int, object]] = []
        self.scheduled: list[object] = []

    def after(self, delay: int, callback: object) -> str:
        self._callbacks.append((delay, callback))
        return f"after#{len(self._callbacks)}"

    def deiconify(self) -> None:
        self._inner.deiconify()

    def update(self) -> None:
        self._inner.update()

    def drain(self) -> None:
        for _round in range(10):
            callbacks = self._callbacks
            self._callbacks = []
            if not callbacks:
                break
            for _delay, callback in callbacks:
                callback()
            self.update()
            scheduled = self.scheduled
            self.scheduled = []
            for callback in scheduled:
                callback()
        self.update()

    def drain_workers(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.drain()
            self.update()
            time.sleep(0.02)
            if not self._callbacks and not self.scheduled:
                return
        self.drain()
        self.update()


class CleanStartTest(RealTkTest):
    def test_clean_start_hides_dialog_and_starts_proxy(self) -> None:
        launcher = self._make_launcher()
        launcher._current_rows_from_tree = lambda: ()
        fake_mb = FakeMessageBox(answer=True)
        fake_settings = tray.Settings(host="127.0.0.1", port=4000, master_key="", language="en")
        launcher.port = FakeVar("4000")
        launcher.host = FakeVar("127.0.0.1")
        launcher.master_key = FakeVar("")
        launcher.language = FakeVar("en")
        launcher.autostart = FakeVar(False)
        launcher._validated_settings = lambda: fake_settings
        original_mb = tray.messagebox
        tray.messagebox = fake_mb
        self.addCleanup(setattr, tray, "messagebox", original_mb)

        original_health_ok = tray.health_ok
        tray.health_ok = lambda port: False
        self.addCleanup(setattr, tray, "health_ok", original_health_ok)

        original_set_autostart = tray.set_autostart
        tray.set_autostart = lambda enable: None
        self.addCleanup(setattr, tray, "set_autostart", original_set_autostart)

        original_watch = tray.Launcher._watch_startup
        tray.Launcher._watch_startup = lambda self, settings: None
        self.addCleanup(setattr, tray.Launcher, "_watch_startup", original_watch)

        snapshot_root = _SnapshotRoot(launcher.root)
        launcher.root = snapshot_root

        _start_real_and_drain(launcher, snapshot_root)
        _drain_snapshot_root(snapshot_root)

        self.assertEqual(len(fake_mb.yesno_calls), 0, "a clean start must not ask the unsaved dialog")
        self.assertEqual(len(launcher.process.starts), 1)
        self.assertEqual(
            launcher.status.get(),
            tray.t("status_starting", "en", host="127.0.0.1", port=4000, log=tray.LOG_NAME),
        )


class BlockingRemovalTest(unittest.TestCase):
    def test_set_autostart_disable_does_not_call_self_command(self) -> None:
        if os.name != "nt":
            self.skipTest("set_autostart is Windows-only")
        import winreg

        calls: list[str] = []
        original_self = tray.self_command

        def spy_self_command() -> tuple[str, ...]:
            calls.append("self_command")
            return ("python.exe",)

        tray.self_command = spy_self_command
        self.addCleanup(setattr, tray, "self_command", original_self)

        def fake_run(command: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            calls.append("subprocess.run")
            return subprocess.CompletedProcess(list(command), 0)

        original_run = subprocess.run
        subprocess.run = fake_run
        self.addCleanup(setattr, subprocess, "run", original_run)

        class FakeKey:
            def __enter__(self) -> "FakeKey":
                return self

            def __exit__(self, *args: object) -> None:
                pass

        def fake_delete(key: object, name: str) -> None:
            calls.append(f"DeleteValue:{name}")

        def fake_open(*args: object, **kwargs: object) -> FakeKey:
            return FakeKey()

        original_open = winreg.OpenKey
        winreg.OpenKey = fake_open
        self.addCleanup(setattr, winreg, "OpenKey", original_open)

        original_delete = winreg.DeleteValue
        winreg.DeleteValue = fake_delete
        self.addCleanup(setattr, winreg, "DeleteValue", original_delete)

        tray.set_autostart(False)

        self.assertEqual(calls, [f"DeleteValue:{tray.STARTUP_VALUE}"])


class WorkerAggregationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.base = Path(self._folder.name)
        self.config_path = self.base / "litellm.config"
        tray.dump_yaml(self.config_path, {"host": "127.0.0.1", "port": 4000})

        self.launcher = object.__new__(tray.Launcher)
        self.launcher.config_path = self.config_path
        self.launcher.log_path = self.base / "litellm.log"
        self.launcher.lang = "en"
        self.launcher.process = FakeProcess()
        self.launcher.root = FakeRoot()
        self.launcher.status = FakeVar("Stopped")
        self.launcher.status_label = FakeLabel()
        self.launcher.host = FakeVar("127.0.0.1")
        self.launcher.port = FakeVar("4000")
        self.launcher.master_key = FakeVar("sk-1")
        self.launcher.language = FakeVar("en")
        self.launcher.autostart = FakeVar(False)
        self.launcher.minimize_on_close = FakeVar(False)
        self.launcher._has_unsaved_changes = lambda: False
        self.launcher._current_rows_from_tree = lambda: ()
        self.launcher._refresh_rows = lambda: None

        self.start_thread_id = threading.get_ident()
        self.process_start_thread_ids: list[int] = []

        original_start = self.launcher.process.start

        def tracked_start(config: Path, settings: tray.Settings, log_path: Path) -> None:
            self.process_start_thread_ids.append(threading.get_ident())
            original_start(config, settings, log_path)

        self.launcher.process.start = tracked_start

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_start_spawns_worker_thread_for_process_start(self) -> None:
        original_set_autostart = tray.set_autostart
        tray.set_autostart = lambda enable: None
        self.addCleanup(setattr, tray, "set_autostart", original_set_autostart)

        original_watch = tray.Launcher._watch_startup
        tray.Launcher._watch_startup = lambda self, settings: None
        self.addCleanup(setattr, tray.Launcher, "_watch_startup", original_watch)

        self.launcher.start()
        deadline = time.monotonic() + 10
        while not self.process_start_thread_ids and time.monotonic() < deadline:
            time.sleep(0.05)

        self.assertEqual(len(self.process_start_thread_ids), 1)
        self.assertNotEqual(
            self.process_start_thread_ids[0],
            self.start_thread_id,
            "process.start must run on a worker thread, not the calling (Tk) thread",
        )


class ShadowAvoidanceTest(unittest.TestCase):
    def test_popen_cwd_is_venv_dir_not_app_dir(self) -> None:
        process = tray.ProxyProcess()
        settings = tray.Settings(host="127.0.0.1", port=4000)

        original_self_command = tray.self_command
        tray.self_command = lambda: ("python.exe",)
        self.addCleanup(setattr, tray, "self_command", original_self_command)

        captured_kwargs: dict[str, object] = {}

        class MockPopen:
            def __init__(self, command: object, **kwargs: object) -> None:
                captured_kwargs.update(kwargs)
                self.args = command
                self.pid = 1234

            def poll(self) -> None:
                return None

        original_popen = subprocess.Popen
        subprocess.Popen = MockPopen
        self.addCleanup(setattr, subprocess, "Popen", original_popen)

        config_path = Path("dummy.config")
        log_path = Path("dummy.log")
        process.start(config_path, settings, log_path)

        cwd = Path(str(captured_kwargs["cwd"]))
        self.assertEqual(cwd, tray.venv_dir())
        process.handle = None


class ProbeStatusVar:
    def __init__(self) -> None:
        self.value = ""
        self.history: list[str] = []

    def set(self, value: str) -> None:
        self.value = value
        self.history.append(value)


class _FakeButton:
    def state(self, _commands: list[str]) -> None:
        pass


class _FakeCheckVar:
    def __init__(self, value: bool) -> None:
        self._value = value

    def get(self) -> bool:
        return self._value


class _FakeRoot:
    def after(self, _delay: int, callback: Callable[[], object]) -> None:
        callback()


class _FakeModelTree:
    def __init__(self, rows: dict[str, str]) -> None:
        self._rows = dict(rows)
        self._tags: dict[str, tuple[str, ...]] = {iid: () for iid in rows}

    def get_children(self) -> tuple[str, ...]:
        return tuple(self._rows)

    def item(self, item_id: str, option: str | None = None, *, tags: tuple[str, ...] | None = None) -> object:
        if tags is not None:
            self._tags[item_id] = tags
            return ()
        if option == "values":
            return ("name", self._rows[item_id], "key", "")
        if option == "tags":
            return self._tags[item_id]
        return ()

    def tags(self) -> dict[str, tuple[str, ...]]:
        return dict(self._tags)


class _FakeResponse:
    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class ProbeModelTest(unittest.TestCase):
    def _probe(self, provider: str, model: str, api_key: str, base_url: str = "") -> tuple[str, dict[str, str], object]:
        captured: list[tuple[str, dict[str, str], object]] = []

        def fake_urlopen(req: object, timeout: float | None = None) -> _FakeResponse:
            request_obj = req
            captured.append((request_obj.full_url, dict(request_obj.headers), request_obj.data))
            return _FakeResponse()

        tray.probe_model(provider, model, api_key, base_url, urlopen=fake_urlopen)
        url, headers, data = captured[-1]
        return url, headers, data

    def _probe_launcher(
        self,
        test: unittest.TestCase,
        outcomes: dict[str, tuple[bool, str]],
        tree: _FakeModelTree | None = None,
        sleep_spy: list[float] | None = None,
    ) -> tuple[object, ProbeStatusVar, list[Sequence[str]]]:
        status: ProbeStatusVar = ProbeStatusVar()
        launcher: object = tray.Launcher.__new__(tray.Launcher)
        launcher.lang = "en"
        launcher.root = _FakeRoot()
        launcher._failed_models = set()
        launcher.tree = tree if tree is not None else _FakeModelTree({})
        original_probe_one: Final = tray.Launcher._probe_one
        tray.Launcher._probe_one = lambda self, model, *_args: outcomes[model]
        test.addCleanup(setattr, tray.Launcher, "_probe_one", original_probe_one)
        original_sleep: Final = tray.time.sleep
        if sleep_spy is not None:
            tray.time.sleep = lambda seconds: sleep_spy.append(seconds)
        else:
            tray.time.sleep = lambda seconds: None
        test.addCleanup(setattr, tray.time, "sleep", original_sleep)
        reported: list[Sequence[str]] = []
        original_show: Final = tray.Launcher._show_probe_results
        tray.Launcher._show_probe_results = lambda self, parent, results: reported.append(results)
        test.addCleanup(setattr, tray.Launcher, "_show_probe_results", original_show)
        return launcher, status, reported

    def _confirm(self, test: unittest.TestCase, confirm: bool) -> None:
        original_askyesno: Final = tray.messagebox.askyesno
        tray.messagebox.askyesno = lambda *_args, **_kwargs: confirm
        test.addCleanup(setattr, tray.messagebox, "askyesno", original_askyesno)

    def _wait_for(self, test: unittest.TestCase, predicate: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 5.0
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        test.assertTrue(predicate(), "timed out waiting for the probe worker to finish")

    def test_openai_probe_hits_the_official_chat_completions_endpoint(self) -> None:
        url, headers, data = self._probe("openai", "openai/gpt-4o-mini", "sk-test")

        body = json.loads(data)
        self.assertEqual(url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer sk-test")
        self.assertEqual(body["model"], "gpt-4o-mini")
        self.assertLessEqual(body["max_tokens"], 16)
        self.assertEqual(len(body["messages"]), 1)

    def test_probe_model_falls_back_to_the_placeholder_key(self) -> None:
        _, headers, _ = self._probe("openai", "m1", "")

        self.assertEqual(headers["Authorization"], f"Bearer {tray.NO_KEY_PLACEHOLDER}")

    def test_gemini_probe_hits_generate_content_with_the_key_header(self) -> None:
        url, headers, data = self._probe("gemini", "gemini/gemini-2.5-flash", "gk-test")

        body = json.loads(data)
        self.assertTrue(url.startswith(tray.GEMINI_MODELS_URL))
        self.assertTrue(url.endswith("/gemini-2.5-flash:generateContent"))
        self.assertEqual(headers["X-goog-api-key"], "gk-test")
        self.assertEqual(body["contents"], [{"parts": [{"text": tray.PROBE_MESSAGE}]}])

    def test_anthropic_probe_hits_the_messages_endpoint_with_the_version_header(self) -> None:
        url, headers, data = self._probe("anthropic", "anthropic/claude-sonnet-4-5", "ak-test")

        body = json.loads(data)
        self.assertEqual(url, tray.ANTHROPIC_MESSAGES_URL)
        self.assertEqual(headers["X-api-key"], "ak-test")
        self.assertEqual(headers["Anthropic-version"], tray.ANTHROPIC_VERSION)
        self.assertEqual(body["model"], "claude-sonnet-4-5")

    def test_local_probe_normalizes_the_base_url(self) -> None:
        url, headers, data = self._probe("local", "llama3", "", "http://127.0.0.1:1234")

        self.assertEqual(url, "http://127.0.0.1:1234/v1/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {tray.NO_KEY_PLACEHOLDER}")
        self.assertLessEqual(json.loads(data)["max_tokens"], 16)

    def test_http_404_and_503_probes_are_reported_as_failures(self) -> None:
        for status in (404, 503):

            class _RaisingResponse:
                def __init__(self, raiser: Callable[[], None]) -> None:
                    self._raiser = raiser

                def __enter__(self) -> "_RaisingResponse":
                    self._raiser()
                    return self

                def __exit__(self, *_args: object) -> bool:
                    return False

            def failing_urlopen(req: object, timeout: float | None = None) -> object:
                def raise_http_error() -> None:
                    import urllib.error

                    fp = io.BytesIO(b'{"error": {"message": "boom"}}')
                    headers = email.message_from_string("Content-Type: application/json\n")
                    raise urllib.error.HTTPError(
                        str(req.full_url), status, f"HTTP Error {status}", headers, fp
                    )

                return _RaisingResponse(raise_http_error)

            def probe_one(self: object, model: str, provider: str, api_key: str, base_url: str, lang: str) -> tuple[bool, str]:
                try:
                    tray.probe_model(provider, model, api_key, base_url, urlopen=failing_urlopen)
                except Exception as error:
                    return False, f"{model}: failed. {error}"
                return True, f"{model}: responded"

            original_probe_one: Final = tray.Launcher._probe_one
            tray.Launcher._probe_one = probe_one
            self.addCleanup(setattr, tray.Launcher, "_probe_one", original_probe_one)

            ok, message = tray.Launcher._probe_one(object(), "bad-model", "gemini", "key", "", "en")

            self.assertFalse(ok, f"status {status} must be a probe failure")
            self.assertIn(str(status), message)

    def test_checked_models_are_probed_and_each_outcome_gets_its_own_line(self) -> None:
        launcher, status, reported = self._probe_launcher(
            self, {"a": (True, "a: responded"), "b": (False, "b: failed. boom")}
        )
        self._confirm(self, confirm=True)

        launcher._probe_models("gemini", "key", "", "", {"a": _FakeCheckVar(True), "b": _FakeCheckVar(True)}, status, _FakeButton(), None)
        self._wait_for(self, lambda: bool(reported))

        self.assertEqual(reported, [("a: responded", "b: failed. boom")])
        self.assertEqual(status.value, tray.t("probe_done", "en", total=2))
        self.assertIn(tray.t("probe_running", "en"), status.history)
        self.assertIn(tray.t("probe_running_detail", "en", index=1, total=2, model="a"), status.history)
        self.assertIn(tray.t("probe_running_detail", "en", index=2, total=2, model="b"), status.history)

    def test_probes_are_delayed_between_models_to_avoid_rate_limits(self) -> None:
        sleeps: list[float] = []
        launcher, status, reported = self._probe_launcher(
            self,
            {"a": (True, "a: responded"), "b": (True, "b: responded"), "c": (True, "c: responded")},
            sleep_spy=sleeps,
        )
        self._confirm(self, confirm=True)

        launcher._probe_models("gemini", "key", "", "", {"a": _FakeCheckVar(True), "b": _FakeCheckVar(True), "c": _FakeCheckVar(True)}, status, _FakeButton(), None)
        self._wait_for(self, lambda: bool(reported))

        self.assertEqual(sleeps, [tray.PROBE_DELAY_SECONDS, tray.PROBE_DELAY_SECONDS])

    def test_a_single_model_probe_sleeps_nothing(self) -> None:
        sleeps: list[float] = []
        launcher, status, reported = self._probe_launcher(
            self, {"a": (True, "a: responded")}, sleep_spy=sleeps
        )
        self._confirm(self, confirm=True)

        launcher._probe_models("gemini", "key", "", "", {"a": _FakeCheckVar(True)}, status, _FakeButton(), None)
        self._wait_for(self, lambda: bool(reported))

        self.assertEqual(sleeps, [])

    def test_failed_models_are_marked_in_the_models_tree(self) -> None:
        tree = _FakeModelTree({"I1": "gemini/a", "I2": "gemini/b"})
        launcher, status, reported = self._probe_launcher(
            self,
            {"a": (True, "a: responded"), "b": (False, "b: failed. boom")},
            tree=tree,
        )
        self._confirm(self, confirm=True)

        launcher._probe_models("gemini", "key", "", "", {"a": _FakeCheckVar(True), "b": _FakeCheckVar(True)}, status, _FakeButton(), None)
        self._wait_for(self, lambda: bool(reported))

        self.assertEqual(tree.tags(), {"I1": (), "I2": (tray.FAILED_TAG,)})

    def test_no_checked_model_and_no_single_model_reports_nothing_to_test(self) -> None:
        launcher, status, _ = self._probe_launcher(self, {})
        self._confirm(self, confirm=True)

        launcher._probe_models("gemini", "key", "", "", {"a": _FakeCheckVar(False)}, status, _FakeButton(), None)

        self.assertEqual(status.value, tray.t("probe_none_selected", "en"))

    def test_declining_the_confirmation_probes_nothing(self) -> None:
        launcher, status, _ = self._probe_launcher(self, {"a": (True, "a: responded")})
        self._confirm(self, confirm=False)

        launcher._probe_models("gemini", "key", "", "", {"a": _FakeCheckVar(True)}, status, _FakeButton(), None)

        self.assertEqual(status.value, "")


def _find_widget(widget: object, kind: type) -> object | None:
    for child in widget.winfo_children():
        if isinstance(child, kind):
            return child
        found = _find_widget(child, kind)
        if found is not None:
            return found
    return None


class ProbeResultsDialogTest(unittest.TestCase):
    def test_dialog_lists_every_result_on_its_own_line_with_a_scrollbar(self) -> None:
        root = tk.Tk()
        root.withdraw()
        try:
            launcher: object = tray.Launcher.__new__(tray.Launcher)
            launcher.lang = "en"
            results = ("gemini/gemini-2.5-flash: responded", "gemini/gemini-pro: failed. HTTP Error 400")
            launcher._show_probe_results(root, results)

            dialog = root.winfo_children()[-1]
            text = _find_widget(dialog, tk.Text)
            assert text is not None
            self.assertEqual(text.get("1.0", "end-1c").splitlines(), list(results))
            self.assertIsNotNone(_find_widget(dialog, ttk.Scrollbar))
        finally:
            root.destroy()


class FailedModelStylingTest(unittest.TestCase):
    def test_failed_rows_get_a_red_strikethrough_tag_and_cannot_be_selected(self) -> None:
        root = tk.Tk()
        root.withdraw()
        try:
            launcher: object = tray.Launcher.__new__(tray.Launcher)
            launcher.lang = "en"
            launcher._failed_models = set()
            launcher.tree = ttk.Treeview(root, columns=("model_name", "model", "api_key", "api_base"))
            launcher._configure_failed_tag()
            launcher.tree.insert("", "end", iid="ok", values=("good", "gemini/good", "key", ""))
            launcher.tree.insert("", "end", iid="bad", values=("bad", "gemini/bad", "key", ""))

            launcher._mark_failed_models(("gemini/bad",))

            self.assertEqual(launcher.tree.item("bad", "tags"), (tray.FAILED_TAG,))
            self.assertEqual(tuple(launcher.tree.item("ok", "tags")), ())
            config = launcher.tree.tag_configure(tray.FAILED_TAG)
            self.assertEqual(config["foreground"], tray.FAILED_FOREGROUND)
            self.assertEqual(int(root.tk.call("font", "actual", str(config["font"]), "-overstrike")), 1)

            launcher.tree.selection_add("bad", "ok")
            launcher._on_model_tree_select(None)
            self.assertEqual(launcher.tree.selection(), ("ok",))
        finally:
            root.destroy()


class DeploymentRowsForTest(unittest.TestCase):
    def test_each_key_gets_its_own_row_per_checked_model(self) -> None:
        rows = tray.deployment_rows_for(
            "gemini", "", "", ("k1", "k2", "k3"), "", ("gemini/a", "gemini/b"), "grp", "en", False
        )
        self.assertEqual(
            [(row.model_name, row.model, row.api_key) for row in rows],
            [
                ("grp-a", "gemini/a", "k1"),
                ("grp-b", "gemini/b", "k1"),
                ("grp-a", "gemini/a", "k2"),
                ("grp-b", "gemini/b", "k2"),
                ("grp-a", "gemini/a", "k3"),
                ("grp-b", "gemini/b", "k3"),
            ],
        )

    def test_single_model_repeats_the_model_name_for_every_key(self) -> None:
        rows = tray.deployment_rows_for(
            "gemini", "main", "gemini-3.5-flash-lite", ("k1", "k2"), "", (), "", "en"
        )
        self.assertEqual(
            [(row.model_name, row.model, row.api_key) for row in rows],
            [
                ("main", "gemini/gemini-3.5-flash-lite", "k1"),
                ("main", "gemini/gemini-3.5-flash-lite", "k2"),
            ],
        )

    def test_blank_keys_collapse_to_a_single_row(self) -> None:
        rows = tray.deployment_rows_for("gemini", "main", "m", ("", "   "), "", (), "", "en")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].api_key, "")

    def test_local_rows_carry_the_normalized_base_url(self) -> None:
        rows = tray.deployment_rows_for(
            tray.LOCAL_PROVIDER, "main", "qwen", ("k1", "k2"), "http://127.0.0.1:1234", (), "", "en"
        )
        self.assertEqual([row.api_base for row in rows], ["http://127.0.0.1:1234/v1"] * 2)
        self.assertTrue(all(row.model.startswith("openai/") for row in rows))

    def test_an_invalid_local_base_url_raises(self) -> None:
        with self.assertRaises(ValueError):
            tray.deployment_rows_for(tray.LOCAL_PROVIDER, "main", "qwen", ("k1",), "not-a-url", (), "", "en")

    def test_first_used_suffix_applies_to_every_key(self) -> None:
        rows = tray.deployment_rows_for(
            "gemini", "", "", ("k1", "k2"), "", ("gemini/a", "gemini/b"), "grp", "en", True
        )
        suffix = tray.t("first_used_model_suffix", "en")
        self.assertEqual(rows[0].model_name, f"grp-a{suffix}")
        self.assertEqual(rows[1].model_name, "grp-b")
        self.assertEqual(rows[2].model_name, f"grp-a{suffix}")
        self.assertEqual(rows[3].model_name, "grp-b")


def _walk_widgets(widget: object):
    yield widget
    for child in widget.winfo_children():  # type: ignore[attr-defined]
        yield from _walk_widgets(child)


def _widgets_of(widget: object, kind: type) -> list[object]:
    return [found for found in _walk_widgets(widget) if type(found) is kind]


def _button_of(window: tk.Toplevel, text: str) -> ttk.Button:
    return next(button for button in _widgets_of(window, ttk.Button) if str(button.cget("text")) == text)


def _tree_of(window: tk.Toplevel) -> ttk.Treeview:
    return next(tree for tree in _widgets_of(window, ttk.Treeview))


def _free_plan_check_of(window: tk.Toplevel) -> ttk.Checkbutton:
    return next(
        check
        for check in _widgets_of(window, ttk.Checkbutton)
        if str(check.cget("text")) == tray.t("free_plan_check", "en")
    )


def _add_dialog_of(launcher: tray.Launcher) -> tk.Toplevel:
    launcher._add_row()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        launcher.root.update()
        found = next(
            (widget for widget in _walk_widgets(launcher.root) if isinstance(widget, tk.Toplevel)),
            None,
        )
        if found is not None:
            return found
        time.sleep(0.01)
    raise AssertionError("add-model dialog never appeared")


class _DialogView:
    """Typed handle onto the add-model dialog's public inputs and outputs."""

    def __init__(self, window: tk.Toplevel) -> None:
        self._window = window
        combos: Final = _widgets_of(window, ttk.Combobox)
        self._base_url_entry = next(
            entry for entry in _widgets_of(window, ttk.Entry) if entry.get().startswith("http://")
        )
        self._name_entry = next(
            entry
            for entry in _widgets_of(window, ttk.Entry)
            if str(entry.cget("width")) == "48"
        )
        self._group_name_entry = next(
            entry
            for entry in _widgets_of(window, ttk.Entry)
            if str(entry.cget("width")) == "30"
        )
        self._key_rows_frame = next(
            frame
            for frame in _widgets_of(window, ttk.Frame)
            if any(str(button.cget("text")) == tray.KEY_REMOVE_LABEL for button in _widgets_of(frame, ttk.Button))
            and any(entry is not frame for entry in _widgets_of(frame, ttk.Entry))
        )
        self._model_box = next(box for box in combos if str(box.cget("state")) != "readonly")
        self.tree = _tree_of(window)
        self.free_plan_check = _free_plan_check_of(window)
        self.provider_box = next(box for box in combos if str(box.cget("state")) == "readonly")

    @property
    def window(self) -> tk.Toplevel:
        return self._window

    @property
    def model_box(self) -> ttk.Combobox:
        return self._model_box

    @property
    def base_url_entry(self) -> ttk.Entry:
        return self._base_url_entry

    @property
    def api_key_entries(self) -> tuple[ttk.Entry, ...]:
        key_entries: Final = [
            entry
            for entry in _widgets_of(self._window, ttk.Entry)
            if str(entry.cget("width")) == "36" and not entry.get().startswith("http://")
        ]
        return tuple(key_entries)

    @property
    def name_entry(self) -> ttk.Entry:
        return self._name_entry

    @property
    def api_key_entry(self) -> ttk.Entry:
        return self.api_key_entries[0]

    def key_row_count(self) -> int:
        return len(self.api_key_entries)

    def fill_name(self, value: str) -> None:
        self.name_entry.insert(0, value)

    def remove_buttons(self) -> tuple[ttk.Button, ...]:
        return tuple(
            button
            for button in _widgets_of(self._window, ttk.Button)
            if str(button.cget("text")) == tray.KEY_REMOVE_LABEL
        )

    def add_key_row(self) -> None:
        plus = next(
            button
            for button in _widgets_of(self._window, ttk.Button)
            if str(button.cget("text")) == tray.KEY_ADD_LABEL
        )
        plus.invoke()
        self._window.update()

    def click_button(self, text: str) -> None:
        _button_of(self._window, text).invoke()

    def toggle_free_plan(self) -> None:
        self.free_plan_check.invoke()

    def click_row(self, item: str) -> None:
        self._window.update()
        self._window.geometry("900x700+100+100")
        self._window.update()
        bbox = self.tree.bbox(item)
        assert bbox is not None, f"row {item} has no bounding box"
        _x, y, _width, height = bbox
        self.tree.event_generate("<Button-1>", x=5, y=y + height // 2)
        self._window.update()


def _api_key_entry(window: tk.Toplevel) -> ttk.Entry:
    entries: Final = [
        entry
        for entry in _widgets_of(window, ttk.Entry)
        if str(entry.cget("width")) == "36" and not entry.get().startswith("http://")
    ]
    if len(entries) != 1:
        raise AssertionError(f"expected one API key entry, found {len(entries)}")
    return entries[0]


def _set_api_key(window: tk.Toplevel, value: str) -> None:
    _api_key_entry(window).delete(0, "end")
    _api_key_entry(window).insert(0, value)


def _set_api_key(window: tk.Toplevel, value: str) -> None:
    _api_key_entry(window).delete(0, "end")
    _api_key_entry(window).insert(0, value)


class AddModelDialogMultiKeyTest(RealTkTest):
    def _fill(self, dialog: _DialogView, key: str = "k1") -> None:
        dialog.api_key_entry.insert(0, key)
        dialog.name_entry.insert(0, "main")
        dialog.model_box.insert(0, "gemini-3.5-flash-lite")

    def test_plus_button_registers_multiple_keys_as_separate_deployments(self) -> None:
        launcher = self._make_launcher()
        dialog = _DialogView(_add_dialog_of(launcher))
        self._fill(dialog)

        dialog.add_key_row()
        self.assertEqual(len(dialog.api_key_entries), 2)
        dialog.api_key_entries[1].insert(0, "k2")
        dialog.add_key_row()
        self.assertEqual(len(dialog.api_key_entries), 3)
        dialog.api_key_entries[2].insert(0, "k3")

        dialog.click_button(tray.t("add", "en"))

        rows = tray.read_deployments(self.config_path)
        self.assertEqual(
            sorted((row.model_name, row.model, row.api_key) for row in rows),
            [
                ("main", "gemini/gemini-3.5-flash-lite", "k1"),
                ("main", "gemini/gemini-3.5-flash-lite", "k2"),
                ("main", "gemini/gemini-3.5-flash-lite", "k3"),
            ],
        )

    def test_minus_button_removes_an_extra_key_row(self) -> None:
        launcher = self._make_launcher()
        dialog = _DialogView(_add_dialog_of(launcher))
        self._fill(dialog)

        minus_buttons = dialog.remove_buttons()
        self.assertEqual(len(minus_buttons), 1)
        self.assertEqual(str(minus_buttons[0].cget("state")), "disabled")

        dialog.add_key_row()
        dialog.api_key_entries[1].insert(0, "k2")
        minus_buttons = dialog.remove_buttons()
        self.assertEqual(len(minus_buttons), 2)
        minus_buttons[1].invoke()
        dialog.window.update()

        self.assertEqual(len(dialog.api_key_entries), 1)
        self.assertEqual(dialog.api_key_entries[0].get(), "k1")

        dialog.click_button(tray.t("add", "en"))

        rows = tray.read_deployments(self.config_path)
        self.assertEqual(
            [(row.model_name, row.model, row.api_key) for row in rows],
            [("main", "gemini/gemini-3.5-flash-lite", "k1")],
        )


class ZeroLimitModelsTest(unittest.TestCase):
    def test_only_endpoints_with_a_zero_rpm_or_tpm_limit_are_marked(self) -> None:
        endpoints = (
            tray.ModelEndpoint("id1", "g1", "gemini/gemini-2.5-flash", "K1", 0, 0, None),
            tray.ModelEndpoint("id2", "g2", "gemini/gemini-2.5-flash-lite", "K1", 10, 1000, None),
            tray.ModelEndpoint("id3", "g3", "gemini/gemini-3-flash", "K1", None, 0, None),
        )
        self.assertEqual(
            tray.zero_limit_models(endpoints),
            frozenset({"gemini-2.5-flash", "gemini-3-flash"}),
        )

    def test_missing_limits_never_freeze_a_model(self) -> None:
        endpoints = (tray.ModelEndpoint("id1", "g1", "gemini/gemini-flash", "K1", None, None, None),)
        self.assertEqual(tray.zero_limit_models(endpoints), frozenset())


class AddModelDialogFreePlanTest(RealTkTest):
    def _open_dialog(self, launcher: tray.Launcher) -> tk.Toplevel:
        launcher._add_row()
        return next(found for found in _walk_widgets(launcher.root) if isinstance(found, tk.Toplevel))

    def _button(self, window: tk.Toplevel, text: str) -> ttk.Button:
        return next(button for button in _widgets_of(window, ttk.Button) if str(button.cget("text")) == text)

    def _tree(self, window: tk.Toplevel) -> ttk.Treeview:
        return next(tree for tree in _widgets_of(window, ttk.Treeview))

    def _free_plan_check(self, window: tk.Toplevel) -> ttk.Checkbutton:
        return next(
            check
            for check in _widgets_of(window, ttk.Checkbutton)
            if str(check.cget("text")) == tray.t("free_plan_check", "en")
        )

    def _queue_root(self, launcher: tray.Launcher) -> _SnapshotRoot:
        snapshot_root = _SnapshotRoot(launcher.root)
        launcher.root = snapshot_root
        return snapshot_root

    def _drain_until(self, snapshot_root: _SnapshotRoot, tree: ttk.Treeview, count: int) -> None:
        deadline: Final = time.monotonic() + 5.0
        while len(tree.get_children()) < count and time.monotonic() < deadline:
            snapshot_root.drain()
            snapshot_root.update()
            time.sleep(0.02)
        self.assertEqual(len(tree.get_children()), count, "timed out waiting for the model tree to fill")

    def _stub_fetch(self) -> None:
        original_fetch = tray.fetch_provider_models
        original_info = tray.fetch_model_info
        tray.fetch_provider_models = lambda provider, api_key, base_url="", lang="en": (
            "gemini/gemini-2.5-flash",
            "gemini/gemini-2.5-flash-lite",
        )
        tray.fetch_model_info = lambda port, master_key: (
            tray.ModelEndpoint("id1", "g", "gemini/gemini-2.5-flash", "K1", 0, 0, None),
            tray.ModelEndpoint("id2", "g", "gemini/gemini-2.5-flash-lite", "K1", 10, 1000, None),
        )
        self.addCleanup(setattr, tray, "fetch_provider_models", original_fetch)
        self.addCleanup(setattr, tray, "fetch_model_info", original_info)

    def _click_row(self, launcher: tray.Launcher, tree: ttk.Treeview, item: str) -> None:
        toplevel = tree.winfo_toplevel()
        launcher.root.deiconify()
        toplevel.deiconify()
        toplevel.update()
        toplevel.geometry("900x700+100+100")
        toplevel.update()
        bbox = tree.bbox(item)
        self.assertTrue(bbox, f"row {item} has no bounding box")
        _x, y, _width, height = bbox
        tree.event_generate("<Button-1>", x=5, y=y + height // 2)
        launcher.root.update()

    def test_free_plan_on_freezes_zero_limit_models(self) -> None:
        launcher = self._make_launcher()
        window = self._open_dialog(launcher)
        tree = self._tree(window)
        snapshot_root = self._queue_root(launcher)
        self._stub_fetch()

        _api_key_entry(window).insert(0, "gkey")
        self._button(window, tray.t("fetch_models", "en")).invoke()
        self._drain_until(snapshot_root, tree, 2)

        self._free_plan_check(window).invoke()
        self.assertEqual(tuple(tree.item("gemini/gemini-2.5-flash", "tags")), (tray.FREE_PLAN_TAG,))
        self.assertEqual(tuple(tree.item("gemini/gemini-2.5-flash-lite", "tags")), ("unchecked",))
        options_map: Final = dict(tree.tag_configure(tray.FREE_PLAN_TAG))
        self.assertEqual(options_map.get("foreground"), tray.FAILED_FOREGROUND)
        overstrike: Final = tree.tk.call(
            "font", "actual", str(options_map.get("font")), "-overstrike"
        )
        self.assertEqual(int(overstrike), 1)

        self._click_row(launcher, tree, "gemini/gemini-2.5-flash")
        self.assertEqual(tuple(tree.item("gemini/gemini-2.5-flash", "tags")), (tray.FREE_PLAN_TAG,))

        self._button(window, "All").invoke()
        self.assertEqual(tuple(tree.item("gemini/gemini-2.5-flash", "tags")), (tray.FREE_PLAN_TAG,))
        self.assertEqual(tuple(tree.item("gemini/gemini-2.5-flash-lite", "tags")), ("checked",))

    def test_free_plan_off_keeps_zero_limit_models_selectable(self) -> None:
        launcher = self._make_launcher()
        window = self._open_dialog(launcher)
        tree = self._tree(window)
        info_calls: list[int] = []
        snapshot_root = self._queue_root(launcher)
        self._stub_fetch()
        original_info = tray.fetch_model_info
        tray.fetch_model_info = lambda port, master_key: info_calls.append(port) or original_info(port, master_key)
        self.addCleanup(setattr, tray, "fetch_model_info", original_info)

        _api_key_entry(window).insert(0, "gkey")
        self._button(window, tray.t("fetch_models", "en")).invoke()
        self._drain_until(snapshot_root, tree, 2)

        self.assertEqual(info_calls, [])
        self.assertEqual(tuple(tree.item("gemini/gemini-2.5-flash", "tags")), ("unchecked",))

        self._click_row(launcher, tree, "gemini/gemini-2.5-flash")
        self.assertEqual(tuple(tree.item("gemini/gemini-2.5-flash", "tags")), ("checked",))


class MinimizeOnCloseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.base = Path(self._folder.name)
        self.config_path = self.base / "litellm.config"

    def tearDown(self) -> None:
        self._folder.cleanup()

    def test_settings_round_trip_preserves_minimize_on_close(self) -> None:
        tray.Settings(host="127.0.0.1", port=4000, master_key="", minimize_on_close=True).save(self.config_path)
        loaded = tray.Settings.load(self.config_path)
        self.assertTrue(loaded.minimize_on_close)

        loaded.minimize_on_close = False
        loaded.save(self.config_path)
        self.assertFalse(tray.Settings.load(self.config_path).minimize_on_close)

    def test_default_is_false(self) -> None:
        settings = tray.Settings()
        self.assertFalse(settings.minimize_on_close)

    def test_close_iconifies_when_checked(self) -> None:
        actions: list[str] = []
        launcher: object = tray.Launcher.__new__(tray.Launcher)
        launcher.minimize_on_close = FakeVar(True)
        launcher.root = type(
            "Root",
            (),
            {"iconify": lambda self: actions.append("iconify"), "withdraw": lambda self: actions.append("withdraw")},
        )()
        launcher._ensure_tray = lambda: True

        tray.Launcher._on_close(launcher)

        self.assertEqual(actions, ["iconify"])

    def test_close_hides_to_tray_when_unchecked(self) -> None:
        actions: list[str] = []
        launcher: object = tray.Launcher.__new__(tray.Launcher)
        launcher.minimize_on_close = FakeVar(False)
        launcher.root = type(
            "Root",
            (),
            {"iconify": lambda self: actions.append("iconify"), "withdraw": lambda self: actions.append("withdraw")},
        )()
        launcher._ensure_tray = lambda: True
        original_hide: Final = tray.Launcher.hide
        tray.Launcher.hide = lambda self: actions.append("hide")
        self.addCleanup(setattr, tray.Launcher, "hide", original_hide)

        tray.Launcher._on_close(launcher)

        self.assertEqual(actions, ["hide"])


if __name__ == "__main__":
   unittest.main()
