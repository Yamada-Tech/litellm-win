"""Windows 用の LiteLLM Proxy ランチャー。

設定 GUI とシステムトレイを提供し、`litellm.config` 1 枚に設定を集約して Proxy を起動する。
exe には Proxy 本体を同梱しない。実行フォルダに `.venv` が無ければこれを作り、
PyPI から `litellm[proxy]` をインストールして、そこへ起動する。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox, ttk
from types import MappingProxyType
from typing import Final
from urllib import request
from urllib.parse import urlparse

from i18n import LANGUAGES, DEFAULT_LANGUAGE, t

HOST_CHOICES: Final = ("127.0.0.1", "0.0.0.0")
CONFIG_NAME: Final = "litellm.config"
LEGACY_CONFIG_NAME: Final = "config.yaml"
LEGACY_SETTINGS_NAME: Final = "litellm-windows.yaml"
LOG_NAME: Final = "litellm.log"
MASTER_KEY_ENV_VAR: Final = "LITELLM_MASTER_KEY"
WEAK_MASTER_KEY_ENV_VAR: Final = "LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY"
DEFAULT_SETTINGS: Final = MappingProxyType({"host": "127.0.0.1", "port": 4000, "master_key": "", "language": DEFAULT_LANGUAGE})
STARTUP_KEY: Final = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE: Final = "LiteLLMProxyTray"

LOCAL_PROVIDER: Final = "local"
PROVIDERS: Final = ("gemini", "openai", "anthropic", LOCAL_PROVIDER, "other")
NO_KEY_PLACEHOLDER: Final = "not-needed"

QUOTA_POLL_INTERVAL_SECONDS: Final = 15
MODEL_INFO_REFRESH_SECONDS: Final = 300
RPM_WINDOW_SECONDS: Final = 60.0
ROUTER_STRATEGIES: Final = ("simple-shuffle", "least-busy", "usage-based-routing", "latency-based-routing")
ENFORCE_MODEL_RATE_LIMITS: Final = "enforce_model_rate_limits"

METRIC_LINE: Final = re.compile(r"^(?P<name>[\w:]+)(?:\{(?P<labels>[^}]*)\})?\s+(?P<value>[-+0-9.eEnaN]+)\s*$")
LABEL_PAIR: Final = re.compile(r'(?P<key>[a-zA-Z_][a-zA-Z0-9_]*)="(?P<value>(?:[^"\\]|\\.)*)"')
DEPLOYMENT_METRICS: Final = frozenset(
    {
        "litellm_deployment_state",
        "litellm_deployment_cooled_down",
        "litellm_deployment_success_responses",
        "litellm_deployment_failure_responses",
        "litellm_deployment_rpm_limit",
        "litellm_deployment_tpm_limit",
        "litellm_remaining_requests_metric",
        "litellm_remaining_tokens_metric",
    }
)
STATE_LABELS: Final = MappingProxyType({0: "state_healthy", 1: "state_cooldown", 2: "state_outage"})
UNKNOWN: Final = "—"


class VenvError(RuntimeError):
    pass


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def venv_dir() -> Path:
    return app_dir() / ".venv"


def venv_python() -> Path:
    if os.name == "nt":
        return venv_dir() / "Scripts" / "python.exe"
    return venv_dir() / "bin" / "python"


def _creation_flags() -> int:
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _run_quiet(command: Sequence[str]) -> None:
    subprocess.run(command, check=True, creationflags=_creation_flags(), capture_output=True)


def create_venv() -> None:
    _run_quiet([sys.executable, "-m", "venv", str(venv_dir())])


def _pip_available(python: Path) -> bool:
    try:
        return (
            subprocess.run(
                [str(python), "-m", "pip", "--version"],
                check=False,
                creationflags=_creation_flags(),
                capture_output=True,
            ).returncode
            == 0
        )
    except OSError:
        return False


def ensure_pip(python: Path) -> None:
    if _pip_available(python):
        return
    try:
        _run_quiet([str(python), "-m", "ensurepip", "--upgrade"])
    except subprocess.CalledProcessError as error:
        raise VenvError(t("venv_ensurepip_failed", "en", code=error.returncode)) from error
    except OSError as error:
        raise VenvError(t("venv_ensurepip_failed_generic", "en", error=error)) from error
    if not _pip_available(python):
        raise VenvError(t("venv_ensurepip_missing", "en"))


def install_runtime(python: Path) -> None:
    try:
        _run_quiet([str(python), "-m", "pip", "install", "--upgrade", "pip"])
        _run_quiet([str(python), "-m", "pip", "install", "litellm[proxy]"])
        _run_quiet([str(python), "-m", "pip", "install", "prometheus_client"])
    except subprocess.CalledProcessError as error:
        raise VenvError(t("venv_build_failed", "en", code=error.returncode)) from error
    except OSError as error:
        raise VenvError(t("venv_build_failed_generic", "en", error=error)) from error


def ensure_venv() -> Path:
    python = venv_python()
    marker = venv_dir() / ".litellm-ready"
    if marker.is_file() and python.is_file() and _pip_available(python):
        return python
    try:
        if not python.is_file():
            create_venv()
        ensure_pip(python)
        install_runtime(python)
    except VenvError:
        marker.unlink(missing_ok=True)
        raise
    except (subprocess.CalledProcessError, OSError) as error:
        marker.unlink(missing_ok=True)
        raise VenvError(t("venv_create_failed", "en", error=f"{type(error).__name__}: {error}")) from error
    marker.write_text("ok", encoding="utf-8")
    return python


def self_command() -> tuple[str, ...]:
    return (str(ensure_venv()),)


def venv_error_message(error: BaseException, lang: str) -> str:
    if isinstance(error, VenvError):
        return t("venv_build_failed_generic", lang, error=error)
    if isinstance(error, subprocess.CalledProcessError):
        return t("venv_build_failed", lang, code=error.returncode)
    if isinstance(error, OSError):
        return t("venv_build_failed_generic", lang, error=error)
    return t("venv_build_failed_generic", lang, error=f"{type(error).__name__}: {error}")


def ensure_config(base: Path) -> Path:
    path = base / CONFIG_NAME
    if not path.is_file():
        dump_yaml(path, initial_config(base))
    return path


def initial_config(base: Path) -> dict[str, object]:
    return {**DEFAULT_SETTINGS, **legacy_config(base)}


def legacy_config(base: Path) -> dict[str, object]:
    legacy = base / LEGACY_CONFIG_NAME
    if not legacy.is_file():
        return {}
    raw: Final = load_yaml(legacy)
    stored: Final = load_yaml(base / LEGACY_SETTINGS_NAME)
    env_values: Final = load_dotenv_files((base,))
    sections: Final = {name: raw[name] for name in ("router_settings", "litellm_settings") if name in raw}
    return {
        "host": str(stored.get("host", "127.0.0.1")),
        "port": int(stored.get("port", 4000)),
        "master_key": str(stored.get("master_key", "")),
        "model_list": [
            deployment_entry(resolve_api_key_in(row, env_values)) for row in read_deployments(legacy)
        ],
        **sections,
    }


def resolve_api_key(value: str, env_values: Mapping[str, str]) -> str:
    name: Final = value.removeprefix("os.environ/")
    if name == value:
        return value
    return env_values.get(name, value)


def local_deployment(model_name: str, provider_model: str, api_key: str, base_url: str, lang: str = DEFAULT_LANGUAGE) -> Deployment:
    model = provider_model if provider_model.startswith("openai/") else f"openai/{provider_model}"
    return Deployment(model_name, model, api_key or NO_KEY_PLACEHOLDER, normalize_openai_compatible_base(base_url, lang))


def resolve_api_key_in(row: Deployment, env_values: Mapping[str, str]) -> Deployment:
    return Deployment(
        row.model_name,
        row.model,
        resolve_api_key(row.api_key, env_values),
        row.api_base,
    )


def load_yaml(path: Path) -> dict[str, object]:
    import yaml

    if not path.is_file():
        return {}
    return dict(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def dump_yaml(path: Path, data: dict[str, object]) -> None:
    import yaml

    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


@dataclass(slots=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 4000
    master_key: str = ""
    language: str = DEFAULT_LANGUAGE

    @staticmethod
    def load(config_path: Path) -> "Settings":
        raw: Final = load_yaml(config_path)
        lang: Final = str(raw.get("language", DEFAULT_LANGUAGE))
        if lang not in LANGUAGES:
            lang = DEFAULT_LANGUAGE
        return Settings(
            host=str(raw.get("host", "127.0.0.1")),
            port=int(raw.get("port", 4000)),
            master_key=str(raw.get("master_key", "")),
            language=lang,
        )

    def save(self, config_path: Path) -> None:
        data = load_yaml(config_path)
        data.update({"host": self.host, "port": self.port, "master_key": self.master_key, "language": self.language})
        dump_yaml(config_path, data)


@dataclass(slots=True)
class Deployment:
    model_name: str
    model: str
    api_key: str
    api_base: str = ""
    rpm: int | None = None
    tpm: int | None = None
    rpd: int | None = None


def _cap_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def read_deployments(config_path: Path) -> tuple[Deployment, ...]:
    entries = load_yaml(config_path).get("model_list") or []
    rows: list[Deployment] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        params = entry.get("litellm_params") or {}
        if not isinstance(params, dict):
            params = {}
        rows.append(
            Deployment(
                str(entry.get("model_name", "")),
                str(params.get("model", "")),
                str(params.get("api_key", "")),
                str(params.get("api_base", "")),
                _cap_int(params.get("rpm")),
                _cap_int(params.get("tpm")),
                _cap_int(params.get("rpd")),
            )
        )
    return tuple(rows)


def write_deployments(config_path: Path, rows: tuple[Deployment, ...]) -> None:
    data = load_yaml(config_path)
    data["model_list"] = [deployment_entry(row) for row in rows]
    dump_yaml(config_path, data)


def deployment_entry(row: Deployment) -> dict[str, object]:
    params: dict[str, object] = {"model": row.model, "api_key": row.api_key}
    if row.api_base:
        params["api_base"] = row.api_base
    for name, value in (("rpm", row.rpm), ("tpm", row.tpm), ("rpd", row.rpd)):
        if value is not None:
            params[name] = value
    return {"model_name": row.model_name, "litellm_params": params}


def read_router_settings(config_path: Path) -> "RouterSettings":
    raw = load_yaml(config_path).get("router_settings")
    if not isinstance(raw, dict):
        raw = {}
    retry_policy = raw.get("retry_policy")
    if not isinstance(retry_policy, dict):
        retry_policy = {}
    checks = raw.get("optional_pre_call_checks")
    if not isinstance(checks, list):
        checks = []
    fallback_rows: list[tuple[str, tuple[str, ...]]] = []
    raw_fallbacks = raw.get("fallbacks")
    if isinstance(raw_fallbacks, list):
        for item in raw_fallbacks:
            if not isinstance(item, dict):
                continue
            for group, targets in item.items():
                if isinstance(targets, str):
                    targets = [targets]
                if isinstance(targets, list):
                    fallback_rows.append((str(group), tuple(str(target) for target in targets)))
    return RouterSettings(
        routing_strategy=str(raw.get("routing_strategy", "simple-shuffle")),
        num_retries=int(raw.get("num_retries", 1)),
        rate_limit_retries=int(retry_policy.get("RateLimitErrorRetries", 1)),
        allowed_fails=int(raw.get("allowed_fails", 2)),
        cooldown_time=int(raw.get("cooldown_time", 60)),
        enforce_model_rate_limits=ENFORCE_MODEL_RATE_LIMITS in checks,
        fallbacks=tuple(fallback_rows),
    )


def write_router_settings(config_path: Path, settings: "RouterSettings") -> None:
    data = load_yaml(config_path)
    raw = data.get("router_settings")
    if not isinstance(raw, dict):
        raw = {}
    updated: dict[str, object] = dict(raw)
    updated["routing_strategy"] = settings.routing_strategy
    updated["num_retries"] = settings.num_retries
    retry_policy = updated.get("retry_policy")
    known_retries: Final = retry_policy if isinstance(retry_policy, dict) else {}
    updated["retry_policy"] = {**known_retries, "RateLimitErrorRetries": settings.rate_limit_retries}
    updated["allowed_fails"] = settings.allowed_fails
    updated["cooldown_time"] = settings.cooldown_time
    checks = updated.get("optional_pre_call_checks")
    existing = [str(check) for check in checks] if isinstance(checks, list) else []
    if settings.enforce_model_rate_limits:
        if ENFORCE_MODEL_RATE_LIMITS not in existing:
            updated["optional_pre_call_checks"] = [*existing, ENFORCE_MODEL_RATE_LIMITS]
    elif ENFORCE_MODEL_RATE_LIMITS in existing:
        remaining = [check for check in existing if check != ENFORCE_MODEL_RATE_LIMITS]
        if remaining:
            updated["optional_pre_call_checks"] = remaining
        else:
            updated.pop("optional_pre_call_checks", None)
    updated["fallbacks"] = [{group: list(targets)} for group, targets in settings.fallbacks]
    data["router_settings"] = updated
    dump_yaml(config_path, data)


def autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY) as key:
            winreg.QueryValueEx(key, STARTUP_VALUE)
        return True
    except OSError:
        return False


def set_autostart(enable: bool) -> None:
    if os.name != "nt":
        return
    import winreg

    command = " ".join(f'"{part}"' for part in self_command()) + " --headless"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            winreg.SetValueEx(key, STARTUP_VALUE, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, STARTUP_VALUE)
            except OSError:
                pass


def append_log_line(log_path: Path, message: str) -> None:
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(message + "\n")


def health_ok(port: int) -> bool:
    try:
        with request.urlopen(f"http://127.0.0.1:{port}/health/liveness", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


GEMINI_MODELS_URL: Final = "https://generativelanguage.googleapis.com/v1beta/models"
OPENAI_MODELS_URL: Final = "https://api.openai.com/v1/models"


def normalize_openai_compatible_base(value: str, lang: str = DEFAULT_LANGUAGE) -> str:
    parsed = urlparse(value.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(t("error_url_scheme", lang))
    segments = parsed.path.split("/")
    if "v1" in segments:
        path = "/".join(segments[: segments.index("v1") + 1])
    else:
        path = parsed.path.rstrip("/") + "/v1"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def unauthenticated_warning(host: str, lang: str = DEFAULT_LANGUAGE) -> str:
    reach: Final = "reach_wide" if host == "0.0.0.0" else "reach_loopback"
    return t("unauth_warning", lang, host=host, reach=t(reach, lang))


def load_dotenv_files(search_dirs: tuple[Path, ...]) -> dict[str, str]:
    values: dict[str, str] = {}
    for directory in search_dirs:
        env_file = directory / ".env"
        if not env_file.is_file():
            continue
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            values.setdefault(name.strip(), value.strip().strip("'\""))
    return values


def fetch_provider_models(provider: str, api_key: str, base_url: str = "", lang: str = DEFAULT_LANGUAGE) -> tuple[str, ...]:
    if provider == "gemini":
        url = f"{GEMINI_MODELS_URL}?key={api_key}&pageSize=200"
        with request.urlopen(url, timeout=30) as response:
            data = json.loads(response.read())
        return tuple(
            f"gemini/{m['name'].removeprefix('models/')}"
            for m in data.get("models", [])
            if "generateContent" in " ".join(m.get("supportedGenerationMethods", []))
        )
    if provider in ("openai", LOCAL_PROVIDER):
        base = normalize_openai_compatible_base(base_url, lang) if provider == LOCAL_PROVIDER else OPENAI_MODELS_URL
        models_url = base if base.endswith("/models") else f"{base}/models"
        req = request.Request(models_url, headers={"Authorization": f"Bearer {api_key or NO_KEY_PLACEHOLDER}"})
        with request.urlopen(req, timeout=30) as response:
            data = json.loads(response.read())
        return tuple(f"openai/{m['id']}" for m in data.get("data", []))
    if provider == "anthropic":
        raise ValueError(t("anthropic_unsupported", lang))
    raise ValueError(t("fetch_unsupported", lang))


def provider_display_name(provider: str, lang: str) -> str:
    if provider == LOCAL_PROVIDER:
        return "OpenAI-compatible local" if lang == "en" else "openai 互換ローカル"
    if provider == "other":
        return "Other" if lang == "en" else "その他"
    return provider


def prefix_model(provider: str, model: str) -> str:
    if provider in ("gemini", "openai", "anthropic") and not model.startswith(f"{provider}/"):
        return f"{provider}/{model}"
    return model


@dataclass(frozen=True, slots=True)
class RouterSettings:
    routing_strategy: str = "simple-shuffle"
    num_retries: int = 1
    rate_limit_retries: int = 1
    allowed_fails: int = 2
    cooldown_time: int = 60
    enforce_model_rate_limits: bool = False
    fallbacks: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True, slots=True)
class MetricsSample:
    state: Mapping[str, int]
    cooled_429: Mapping[str, int]
    success: Mapping[str, int]
    failure: Mapping[str, int]
    group_remaining: Mapping[str, tuple[int | None, int | None]]


@dataclass(frozen=True, slots=True)
class QuotaRow:
    key_label: str
    model_group: str
    state: str
    rpm_cap: int | None
    rpm_left: int | None
    group_left: int | None
    cooled_429: int
    ok_fail: tuple[int, int]
    rpd_cap: int | None
    rpd_left: int | None


@dataclass(frozen=True, slots=True)
class ModelEndpoint:
    model_id: str
    model_group: str
    model: str
    key_label: str
    rpm: int | None
    tpm: int | None
    rpd: int | None


def _unescape_label(value: str) -> str:
    return value.replace(r"\\", "\\").replace(r'\"', '"')


def _label_value(labels: str, name: str) -> str:
    for match in LABEL_PAIR.finditer(labels):
        if match.group("key") == name:
            return _unescape_label(match.group("value"))
    return ""


def parse_metrics(text: str) -> MetricsSample:
    state: dict[str, int] = {}
    cooled: dict[str, int] = {}
    success: dict[str, int] = {}
    failure: dict[str, int] = {}
    group_remaining: dict[str, list[int | None]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = METRIC_LINE.match(line)
        if match is None:
            continue
        name: Final = match.group("name").removesuffix("_total")
        if name not in DEPLOYMENT_METRICS:
            continue
        labels: Final = match.group("labels") or ""
        model_id: Final = _label_value(labels, "model_id")
        try:
            value: Final = float(match.group("value"))
        except ValueError:
            continue
        if name in ("litellm_remaining_requests_metric", "litellm_remaining_tokens_metric"):
            group: Final = _label_value(labels, "model_group")
            if group:
                slot = group_remaining.setdefault(group, [None, None])
                slot[0 if name == "litellm_remaining_requests_metric" else 1] = int(value)
            continue
        if not model_id:
            continue
        if name == "litellm_deployment_state":
            state[model_id] = int(value)
        elif name == "litellm_deployment_cooled_down":
            if _label_value(labels, "exception_status") == "429":
                cooled[model_id] = int(value)
        elif name == "litellm_deployment_success_responses":
            success[model_id] = int(value)
        elif name == "litellm_deployment_failure_responses":
            failure[model_id] = int(value)
    return MetricsSample(
        state=MappingProxyType(state),
        cooled_429=MappingProxyType(cooled),
        success=MappingProxyType(success),
        failure=MappingProxyType(failure),
        group_remaining=MappingProxyType({group: (slot[0], slot[1]) for group, slot in group_remaining.items()}),
    )


def key_label(api_key: str) -> str:
    if api_key.startswith("os.environ/"):
        return api_key.removeprefix("os.environ/")
    if len(api_key) > 12:
        return f"{api_key[:6]}..."
    return api_key


def fetch_model_info(port: int, master_key: str) -> tuple[ModelEndpoint, ...]:
    headers: dict[str, str] = {"Authorization": f"Bearer {master_key}"} if master_key else {}
    req = request.Request(f"http://127.0.0.1:{port}/model/info", headers=headers)
    with request.urlopen(req, timeout=10) as response:
        data = json.loads(response.read())
    endpoints: list[ModelEndpoint] = []
    for entry in data.get("data") or []:
        if not isinstance(entry, dict):
            continue
        info = entry.get("model_info") or {}
        params = entry.get("litellm_params") or {}
        model_id = str(info.get("id", "")) if isinstance(info, dict) else ""
        if not model_id:
            continue
        params = params if isinstance(params, dict) else {}
        endpoints.append(
            ModelEndpoint(
                model_id,
                str(entry.get("model_name", "")),
                str(params.get("model", "")),
                key_label(str(params.get("api_key", ""))),
                _cap_int(params.get("rpm")),
                _cap_int(params.get("tpm")),
                _cap_int(params.get("rpd")),
            )
        )
    return tuple(endpoints)


def _scrape_metrics(port: int) -> str | None:
    try:
        with request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10) as response:
            return response.read().decode("utf-8", errors="replace")
    except Exception:
        return None


class RpmWindow:
    def __init__(self) -> None:
        self._samples: dict[str, deque[tuple[float, int]]] = {}

    def record(self, model_id: str, count: int, now: float) -> int:
        samples: Final = self._samples.setdefault(model_id, deque())
        if samples and count < samples[0][1]:
            samples.clear()
        samples.append((now, count))
        cutoff: Final = now - RPM_WINDOW_SECONDS
        while samples and samples[0][0] < cutoff:
            samples.popleft()
        return samples[-1][1] - samples[0][1] if len(samples) > 1 else 0


class DailyWindow:
    def __init__(self) -> None:
        self._day: str = ""
        self._baseline: dict[str, int] = {}

    def record(self, model_id: str, count: int, day: str) -> int:
        if day != self._day:
            self._day = day
            self._baseline.clear()
        baseline: Final = self._baseline.setdefault(model_id, count)
        return max(0, count - baseline)


def build_quota_rows(
    endpoints: Sequence[ModelEndpoint],
    sample: MetricsSample,
    rpm_window: RpmWindow,
    daily_window: DailyWindow,
    now: float,
    day: str,
) -> tuple[QuotaRow, ...]:
    rows: list[QuotaRow] = []
    for endpoint in endpoints:
        has_id: Final = bool(endpoint.model_id)
        ok: Final = sample.success.get(endpoint.model_id) if has_id else None
        bad: Final = sample.failure.get(endpoint.model_id) if has_id else None
        state_code: Final = sample.state.get(endpoint.model_id) if has_id else None
        rpm_delta: Final = rpm_window.record(endpoint.model_id, ok, now) if ok is not None else 0
        rpd_delta: Final = daily_window.record(endpoint.model_id, ok, day) if ok is not None else 0
        rows.append(
            QuotaRow(
                key_label=endpoint.key_label,
                model_group=endpoint.model_group,
                state=STATE_LABELS.get(state_code, "state_unknown") if state_code is not None else "state_unknown",
                rpm_cap=endpoint.rpm,
                rpm_left=None if endpoint.rpm is None else max(0, endpoint.rpm - rpm_delta),
                group_left=sample.group_remaining.get(endpoint.model_group, (None, None))[0],
                cooled_429=sample.cooled_429.get(endpoint.model_id, 0) if has_id else 0,
                ok_fail=(ok or 0, bad or 0),
                rpd_cap=endpoint.rpd,
                rpd_left=None if endpoint.rpd is None else max(0, endpoint.rpd - rpd_delta),
            )
        )
    return tuple(rows)


class QuotaPoller:
    def __init__(
        self,
        port: int,
        master_key: str,
        deployments: tuple[Deployment, ...],
        stop_event: threading.Event,
        on_snapshot: Callable[[tuple[QuotaRow, ...]], None],
    ) -> None:
        self.port: Final = port
        self.master_key: Final = master_key
        self.deployments: Final = deployments
        self.stop_event: Final = stop_event
        self.on_snapshot: Final = on_snapshot
        self._rpm_window = RpmWindow()
        self._daily_window = DailyWindow()
        self._model_info: tuple[ModelEndpoint, ...] = ()
        self._model_info_at: float = 0.0

    def _refresh_model_info(self) -> None:
        if time.monotonic() - self._model_info_at < MODEL_INFO_REFRESH_SECONDS:
            return
        self._model_info_at = time.monotonic()
        try:
            fetched = fetch_model_info(self.port, self.master_key)
        except Exception:
            return
        if fetched:
            self._model_info = fetched

    def _endpoints(self) -> tuple[ModelEndpoint, ...]:
        group_ids: Final = {endpoint.model_group: endpoint.model_id for endpoint in self._model_info}
        return tuple(
            ModelEndpoint(
                group_ids.get(row.model_name, ""),
                row.model_name,
                row.model,
                key_label(row.api_key),
                row.rpm,
                row.tpm,
                row.rpd,
            )
            for row in self.deployments
        )

    def poll(self) -> tuple[QuotaRow, ...]:
        self._refresh_model_info()
        text = _scrape_metrics(self.port)
        if text is None:
            return ()
        sample = parse_metrics(text)
        now = time.monotonic()
        day: Final = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return build_quota_rows(self._endpoints(), sample, self._rpm_window, self._daily_window, now, day)

    def run(self) -> None:
        while not self.stop_event.is_set():
            if self.stop_event.wait(QUOTA_POLL_INTERVAL_SECONDS):
                break
            try:
                self.on_snapshot(self.poll())
            except Exception:
                pass


class ProxyProcess:
    def __init__(self) -> None:
        self.handle: subprocess.Popen[bytes] | None = None

    def running(self) -> bool:
        return self.handle is not None and self.handle.poll() is None

    def pid(self) -> int | None:
        return self.handle.pid if self.handle is not None else None

    def start(self, config: Path, settings: Settings, log_path: Path) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["LITELLM_LOCAL_MODEL_COST_MAP"] = env.get("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        if settings.master_key:
            env[MASTER_KEY_ENV_VAR] = settings.master_key
        else:
            env[WEAK_MASTER_KEY_ENV_VAR] = "true"
        env.update(load_dotenv_files((app_dir(),)))
        try:
            python = self_command()
        except (subprocess.CalledProcessError, OSError, VenvError) as error:
            raise RuntimeError(venv_error_message(error, settings.language)) from error
        command = [
            *python,
            "-m", "litellm.proxy.proxy_cli",
            "--config",
            str(config.resolve()),
            "--host",
            settings.host,
            "--port",
            str(settings.port),
        ]
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        with log_path.open("ab") as log_file:
            self.handle = subprocess.Popen(
                command,
                cwd=str(app_dir()),
                env=env,
                stdout=log_file,
                stderr=log_file,
                creationflags=creation,
            )

    def stop(self) -> None:
        if self.handle is None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(self.handle.pid), "/T", "/F"],
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            self.handle.terminate()
        self.handle = None


class Launcher:
    def __init__(self) -> None:
        self.dir: Final = app_dir()
        self.config_path: Final = ensure_config(self.dir)
        self.log_path: Final = self.config_path.parent / LOG_NAME
        settings: Final = Settings.load(self.config_path)
        self.lang: Final = settings.language
        self.process = ProxyProcess()
        self.tray = None
        self.root = tk.Tk()
        self.root.title(t("app_title", self.lang))
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.host = tk.StringVar(value=settings.host)
        self.port = tk.StringVar(value=str(settings.port))
        self.master_key = tk.StringVar(value=settings.master_key)
        self.language = tk.StringVar(value=settings.language)
        self.autostart = tk.BooleanVar(value=autostart_enabled())
        self.status = tk.StringVar(value=t("status_stopped", self.lang))
        self.quota_stop = threading.Event()
        self._quota: QuotaPoller | None = None
        self.quota_updated = tk.StringVar(value=t("quota_stopped", self.lang))
        self.router_strategy = tk.StringVar(value="simple-shuffle")
        self.router_num_retries = tk.StringVar()
        self.router_rate_limit_retries = tk.StringVar()
        self.router_allowed_fails = tk.StringVar()
        self.router_cooldown_time = tk.StringVar()
        self.router_pre_call = tk.BooleanVar(value=False)
        self.fb_from = tk.StringVar()
        self.fb_to = tk.StringVar()
        self._log_lines: deque[str] = deque(maxlen=500)
        self._build_form()
        self._refresh_rows()
        self._start_log_tail()

    def _build_form(self) -> None:
        lang = self.lang
        outer = ttk.Frame(self.root, padding=12)
        outer.grid(row=0, column=0, sticky="nsew")
        outer.grid_columnconfigure(0, weight=3)
        outer.grid_columnconfigure(1, weight=2)
        outer.grid_rowconfigure(0, weight=1)
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        left = ttk.Frame(outer)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        grid = ttk.Frame(left)
        grid.grid(row=0, column=0, sticky="w")
        ttk.Label(grid, text=t("label_host", lang)).grid(row=0, column=0, sticky="w")
        ttk.Combobox(grid, textvariable=self.host, values=HOST_CHOICES, width=14).grid(row=0, column=1, sticky="w")
        ttk.Label(grid, text=t("label_port", lang)).grid(row=1, column=0, sticky="w")
        ttk.Entry(grid, textvariable=self.port, width=16).grid(row=1, column=1, sticky="w")
        ttk.Label(grid, text=t("label_master_key", lang)).grid(row=2, column=0, sticky="w")
        ttk.Entry(grid, textvariable=self.master_key, width=34, show="*").grid(row=2, column=1, sticky="w")
        ttk.Label(grid, text=t("language_label", lang)).grid(row=3, column=0, sticky="w")
        lang_box = ttk.Combobox(grid, textvariable=self.language, values=LANGUAGES, width=14, state="readonly")
        lang_box.grid(row=3, column=1, sticky="w")
        lang_box.bind("<<ComboboxSelected>>", lambda _event: self._on_language_changed())
        ttk.Checkbutton(grid, text=t("autostart_check", lang), variable=self.autostart).grid(
            row=4, column=0, columnspan=2, sticky="w"
        )

        self.config_label = ttk.Label(left, text=t("config_label", lang, path=self.config_path))
        self.config_label.grid(row=1, column=0, sticky="w", pady=(8, 0))
        picker = ttk.Frame(left)
        picker.grid(row=2, column=0, sticky="w")
        ttk.Button(picker, text=t("open_config", lang), command=self._open_config).pack(side="left", padx=6)

        self.notebook = ttk.Notebook(left)
        self.notebook.grid(row=3, column=0, sticky="nsew", pady=(8, 0))
        self._build_models_tab()
        self._build_quota_tab()
        self._build_router_tab()

        ttk.Label(left, textvariable=self.status).grid(row=4, column=0, sticky="w", pady=(8, 0))

        buttons = ttk.Frame(left)
        buttons.grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text=t("save_and_start", lang), command=self.start).pack(side="left")
        ttk.Button(buttons, text=t("stop", lang), command=self.stop).pack(side="left", padx=6)
        ttk.Button(buttons, text=t("open_log", lang), command=self._open_log).pack(side="left")

        right = ttk.Frame(outer)
        right.grid(row=0, column=1, sticky="nsew", padx=(12, 0))
        right.grid_rowconfigure(1, weight=1)
        right.grid_columnconfigure(0, weight=1)
        ttk.Label(right, text=t("log_title", lang)).grid(row=0, column=0, sticky="w")
        ttk.Button(right, text=t("log_clear", lang), command=self._clear_log).grid(row=0, column=1, sticky="e")
        log_frame = ttk.Frame(right)
        log_frame.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(4, 0))
        log_frame.grid_rowconfigure(0, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_frame,
            height=20,
            width=50,
            wrap="none",
            state="disabled",
            font=("Consolas", 9),
        )
        scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.insert("1.0", t("log_empty", lang))
        self.log_text.configure(state="disabled")

    def _build_models_tab(self) -> None:
        lang = self.lang
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text=t("tab_models", lang))
        self.tree = ttk.Treeview(
            tab, columns=("model_name", "model", "api_key", "api_base"), show="headings", height=7
        )
        for column, title_key, width in (
            ("model_name", "col_model_name", 160),
            ("model", "col_model", 220),
            ("api_key", "col_api_key", 200),
            ("api_base", "col_api_base", 220),
        ):
            self.tree.heading(column, text=t(title_key, lang))
            self.tree.column(column, width=width)
        self.tree.grid(row=0, column=0, sticky="nsew")

        rows = ttk.Frame(tab)
        rows.grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Button(rows, text=t("add_model", lang), command=self._add_row).pack(side="left")
        ttk.Button(rows, text=t("delete_selected", lang), command=self._delete_row).pack(side="left", padx=6)
        ttk.Button(rows, text=t("save", lang), command=self._save_rows).pack(side="left")
        tab.grid_columnconfigure(0, weight=1)

    def _build_quota_tab(self) -> None:
        lang = self.lang
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text=t("tab_quota", lang))
        self.quota_tree = ttk.Treeview(
            tab,
            columns=("key", "model", "state", "rpm_cap", "rpm_left", "grp_left", "cooled", "ok_fail", "rpd_left"),
            show="headings",
            height=12,
        )
        for column, title_key, width in (
            ("key", "col_key", 170),
            ("model", "col_model", 180),
            ("state", "col_state", 90),
            ("rpm_cap", "col_rpm_cap", 80),
            ("rpm_left", "col_rpm_left", 110),
            ("grp_left", "col_grp_left", 100),
            ("cooled", "col_cooled", 110),
            ("ok_fail", "col_ok_fail", 90),
            ("rpd_left", "col_rpd_left", 110),
        ):
            self.quota_tree.heading(column, text=t(title_key, lang))
            self.quota_tree.column(column, width=width)
        self.quota_tree.grid(row=0, column=0, sticky="nsew")

        bar = ttk.Frame(tab)
        bar.grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Button(bar, text=t("quota_refresh", lang), command=self._quota_refresh).pack(side="left")
        ttk.Label(bar, textvariable=self.quota_updated).pack(side="left", padx=8)
        tab.grid_columnconfigure(0, weight=1)

    def _build_router_tab(self) -> None:
        lang = self.lang
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text=t("tab_router", lang))
        settings = read_router_settings(self.config_path)
        self.router_strategy.set(settings.routing_strategy)
        self.router_num_retries.set(str(settings.num_retries))
        self.router_rate_limit_retries.set(str(settings.rate_limit_retries))
        self.router_allowed_fails.set(str(settings.allowed_fails))
        self.router_cooldown_time.set(str(settings.cooldown_time))
        self.router_pre_call.set(settings.enforce_model_rate_limits)

        grid = ttk.Frame(tab)
        grid.grid(row=0, column=0, sticky="w")
        ttk.Label(grid, text=t("router_strategy", lang)).grid(row=0, column=0, sticky="w")
        strategy_box = ttk.Combobox(
            grid, textvariable=self.router_strategy, values=ROUTER_STRATEGIES, width=22, state="readonly"
        )
        strategy_box.grid(row=0, column=1, sticky="w", padx=8)
        for row, (title_key, var) in enumerate(
            (
                ("router_num_retries", self.router_num_retries),
                ("router_rate_limit_retries", self.router_rate_limit_retries),
                ("router_allowed_fails", self.router_allowed_fails),
                ("router_cooldown_time", self.router_cooldown_time),
            ),
            start=1,
        ):
            ttk.Label(grid, text=t(title_key, lang)).grid(row=row, column=0, sticky="w")
            ttk.Entry(grid, textvariable=var, width=10).grid(row=row, column=1, sticky="w", padx=8)
        ttk.Checkbutton(grid, text=t("router_pre_call_checks", lang), variable=self.router_pre_call).grid(
            row=5, column=0, columnspan=2, sticky="w"
        )
        ttk.Label(grid, text=t("cap_hint", lang)).grid(row=6, column=0, columnspan=2, sticky="w")

        ttk.Label(tab, text=t("router_fallbacks", lang)).grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.fallback_tree = ttk.Treeview(tab, columns=("fb_from", "fb_to"), show="headings", height=4)
        self.fallback_tree.heading("fb_from", text=t("router_fb_from", lang))
        self.fallback_tree.heading("fb_to", text=t("router_fb_to", lang))
        self.fallback_tree.column("fb_from", width=220)
        self.fallback_tree.column("fb_to", width=280)
        self.fallback_tree.grid(row=2, column=0, sticky="w", pady=(2, 0))
        for group, targets in settings.fallbacks:
            self.fallback_tree.insert("", "end", values=(group, ", ".join(targets)))

        fb_row = ttk.Frame(tab)
        fb_row.grid(row=3, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(fb_row, textvariable=self.fb_from, width=24).pack(side="left")
        ttk.Entry(fb_row, textvariable=self.fb_to, width=32).pack(side="left", padx=6)
        ttk.Button(fb_row, text=t("router_add_row", lang), command=self._add_fallback).pack(side="left")
        ttk.Button(fb_row, text=t("router_del_row", lang), command=self._delete_fallback).pack(side="left", padx=6)
        save_button = ttk.Button(tab, text=t("router_save", lang), command=self._save_router)
        save_button.grid(row=4, column=0, sticky="w", pady=(8, 0))

    def _add_fallback(self) -> None:
        group = self.fb_from.get().strip()
        targets = tuple(target.strip() for target in self.fb_to.get().split(",") if target.strip())
        if not group or not targets:
            return
        self.fallback_tree.insert("", "end", values=(group, ", ".join(targets)))
        self.fb_from.set("")
        self.fb_to.set("")

    def _delete_fallback(self) -> None:
        selected = self.fallback_tree.selection()
        if not selected:
            messagebox.showinfo(t("delete_title", self.lang), t("error_delete_select", self.lang))
            return
        for item in selected:
            self.fallback_tree.delete(item)

    def _save_router(self) -> None:
        lang = self.lang
        numbers: list[int] = []
        for var in (
            self.router_num_retries,
            self.router_rate_limit_retries,
            self.router_allowed_fails,
            self.router_cooldown_time,
        ):
            try:
                numbers.append(int(var.get().strip()))
            except ValueError:
                messagebox.showerror(t("key_input_title", lang), t("error_router_number", lang))
                return
        fallbacks = tuple(
            (
                str(item["values"][0]),
                tuple(target.strip() for target in str(item["values"][1]).split(",") if target.strip()),
            )
            for item in self.fallback_tree.get_children()
        )
        write_router_settings(
            self.config_path,
            RouterSettings(
                routing_strategy=self.router_strategy.get(),
                num_retries=numbers[0],
                rate_limit_retries=numbers[1],
                allowed_fails=numbers[2],
                cooldown_time=numbers[3],
                enforce_model_rate_limits=self.router_pre_call.get(),
                fallbacks=fallbacks,
            ),
        )
        self.status.set(t("status_router_saved", lang))

    def _start_quota_poller(self, settings: Settings) -> None:
        self.quota_stop.clear()
        poller = QuotaPoller(
            settings.port,
            settings.master_key,
            read_deployments(self.config_path),
            self.quota_stop,
            self._quota_snapshot,
        )
        self._quota = poller
        threading.Thread(target=poller.run, daemon=True).start()

    def _quota_snapshot(self, rows: tuple[QuotaRow, ...]) -> None:
        self.root.after(0, lambda: self._render_quota(rows))

    def _render_quota(self, rows: tuple[QuotaRow, ...]) -> None:
        lang = self.lang
        self.quota_tree.delete(*self.quota_tree.get_children())
        for row in rows:
            self.quota_tree.insert(
                "",
                "end",
                values=(
                    row.key_label,
                    row.model_group,
                    t(row.state, lang),
                    row.rpm_cap if row.rpm_cap is not None else UNKNOWN,
                    row.rpm_left if row.rpm_left is not None else UNKNOWN,
                    row.group_left if row.group_left is not None else UNKNOWN,
                    row.cooled_429,
                    f"{row.ok_fail[0]} / {row.ok_fail[1]}",
                    row.rpd_cap if row.rpd_cap is not None else UNKNOWN,
                    row.rpd_left if row.rpd_left is not None else UNKNOWN,
                ),
            )
        self.quota_updated.set(t("quota_updated", lang, time=datetime.now().strftime("%H:%M:%S")))

    def _quota_refresh(self) -> None:
        try:
            port = int(self.port.get())
        except ValueError:
            return
        poller = self._quota
        if poller is None:
            poller = QuotaPoller(
                port,
                self.master_key.get().strip(),
                read_deployments(self.config_path),
                self.quota_stop,
                self._quota_snapshot,
            )
        threading.Thread(target=self._quota_once, args=(poller,), daemon=True).start()

    @staticmethod
    def _quota_once(poller: QuotaPoller) -> None:
        try:
            poller.on_snapshot(poller.poll())
        except Exception:
            poller.on_snapshot(())

    def _clear_log(self) -> None:
        self._log_lines.clear()
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _append_log(self, message: str) -> None:
        self._log_lines.append(message)
        self.root.after(0, lambda: self._render_log())

    def _render_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("1.0", "\n".join(self._log_lines))
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _start_log_tail(self) -> None:
        threading.Thread(target=self._log_tail_worker, daemon=True).start()

    def _log_tail_worker(self) -> None:
        pos = 0
        if self.log_path.is_file():
            pos = self.log_path.stat().st_size
        while True:
            if not self.log_path.is_file():
                time.sleep(1)
                continue
            stat = self.log_path.stat()
            if stat.st_size < pos:
                pos = 0
            if stat.st_size == pos:
                time.sleep(1)
                continue
            with self.log_path.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
            for line in chunk.splitlines():
                stripped = line.strip()
                if stripped:
                    self._append_log(stripped)

    def _on_language_changed(self) -> None:
        lang = self.language.get()
        if lang not in LANGUAGES:
            return
        self.lang = lang
        self.root.title(t("app_title", lang))
        self._refresh_rows()
        for column, title_key in (
            ("key", "col_key"),
            ("model", "col_model"),
            ("state", "col_state"),
            ("rpm_cap", "col_rpm_cap"),
            ("rpm_left", "col_rpm_left"),
            ("grp_left", "col_grp_left"),
            ("cooled", "col_cooled"),
            ("ok_fail", "col_ok_fail"),
            ("rpd_left", "col_rpd_left"),
        ):
            self.quota_tree.heading(column, text=t(title_key, lang))
        self.status.set(t("status_stopped", lang))

    def _refresh_rows(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for row in read_deployments(self.config_path):
            masked = row.api_key
            if masked.startswith("os.environ/"):
                display = masked
            elif len(masked) > 12:
                display = f"{masked[:6]}...{masked[-4:]}"
            else:
                display = masked
            self.tree.insert("", "end", values=(row.model_name, row.model, display, row.api_base))

    def _add_row(self) -> None:
        lang = self.lang
        window = tk.Toplevel(self.root)
        window.title(t("add_window_title", lang))
        window.transient(self.root)
        window.grid_columnconfigure(0, weight=1)
        window.grid_columnconfigure(1, weight=1)

        provider = tk.StringVar(value="gemini")
        name = tk.StringVar()
        provider_model = tk.StringVar()
        api_key = tk.StringVar()
        base_url = tk.StringVar(value="http://127.0.0.1:1234/v1")
        hint = tk.StringVar(value=t("hint_fetch", lang))

        ttk.Label(window, text=t("label_provider", lang)).grid(row=0, column=0, sticky="w", padx=8, pady=4)
        provider_box = ttk.Combobox(window, textvariable=provider, values=[provider_display_name(p, lang) for p in PROVIDERS], width=20, state="readonly")
        provider_box.grid(row=0, column=1, sticky="w", padx=8, pady=4)

        key_row = ttk.Frame(window)
        key_row.grid(row=2, column=1, sticky="w")
        url_row = ttk.Frame(window)
        url_row.grid(row=1, column=1, sticky="w")
        url_entry = ttk.Entry(url_row, textvariable=base_url, width=36)
        ttk.Label(window, text=t("label_base_url", lang)).grid(row=1, column=0, sticky="w", padx=8, pady=4)

        def provider_key(label: str) -> str:
            for p in PROVIDERS:
                if provider_display_name(p, lang) == label:
                    return p
            return label

        def show_provider_fields() -> None:
            key = provider_key(provider.get())
            if key == LOCAL_PROVIDER:
                url_entry.grid(row=0, column=0)
                hint.set(t("hint_local", lang))
            else:
                url_entry.grid_forget()
                hint.set(t("hint_fetch", lang))

        provider_box.bind("<<ComboboxSelected>>", lambda _event: show_provider_fields())

        ttk.Entry(key_row, textvariable=api_key, width=36).pack(side="left")
        check_vars: dict[str, tk.BooleanVar] = {}
        fetched_models: list[str] = []

        def toggle_all() -> None:
            new_state = not all(var.get() for var in check_vars.values()) if check_vars else True
            for var in check_vars.values():
                var.set(new_state)
            _bind_check_tags()

        ttk.Button(key_row, text="All", width=4, command=toggle_all).pack(side="left", padx=(2, 0))

        fetch_button = ttk.Button(
            key_row,
            text=t("fetch_models", lang),
            command=lambda: self._fill_models(
                provider_key(provider.get()),
                api_key.get().strip(),
                base_url.get().strip(),
                fetch_button,
                hint,
                model_box,
                check_tree,
                check_vars,
                fetched_models,
            ),
        )
        fetch_button.pack(side="left", padx=4)
        ttk.Label(window, text=t("label_api_key", lang)).grid(row=2, column=0, sticky="w", padx=8, pady=4)

        ttk.Label(window, text=t("label_name", lang)).grid(row=3, column=0, sticky="w", padx=8, pady=4)
        ttk.Entry(window, textvariable=name, width=48).grid(row=3, column=1, sticky="w", padx=8, pady=4)

        ttk.Label(window, text=t("label_provider_model", lang)).grid(row=4, column=0, sticky="w", padx=8, pady=4)
        model_box = ttk.Combobox(window, textvariable=provider_model, width=48)
        model_box.grid(row=4, column=1, sticky="w", padx=8, pady=4)

        status = ttk.Label(window, textvariable=hint)
        status.grid(row=5, column=1, sticky="w", padx=8)

        rotate_frame = ttk.Frame(window)
        rotate_frame.grid(row=6, column=0, columnspan=2, sticky="nsew", padx=8, pady=(8, 0))
        ttk.Label(rotate_frame, text=t("rotate_models", lang)).pack(anchor="w")
        ttk.Label(rotate_frame, text=t("rotate_hint", lang), foreground="gray").pack(anchor="w", pady=(0, 4))

        check_container = ttk.Frame(rotate_frame)
        check_container.pack(fill="both", expand=True)
        check_tree = ttk.Treeview(check_container, columns=("model",), show="tree", height=8)
        check_scroll = ttk.Scrollbar(check_container, orient="vertical", command=check_tree.yview)
        check_tree.configure(yscrollcommand=check_scroll.set)
        check_tree.pack(side="left", fill="both", expand=True)
        check_scroll.pack(side="right", fill="y")

        group_frame = ttk.Frame(rotate_frame)
        group_frame.pack(fill="x", pady=(4, 0))
        ttk.Label(group_frame, text=t("rotate_group_name", lang)).pack(side="left")
        group_name = tk.StringVar()
        ttk.Entry(group_frame, textvariable=group_name, width=30).pack(side="left", padx=6)

        provider.set(provider_display_name("gemini", lang))
        show_provider_fields()

        def _bind_check_tags() -> None:
            for model, var in check_vars.items():
                check_tree.item(model, tags=("checked",) if var.get() else ("unchecked",))

        check_tree.tag_configure("checked", foreground="green")
        check_tree.tag_configure("unchecked", foreground="gray")

        def _on_tree_click(event: tk.Event) -> None:
            item = check_tree.identify_row(event.y)
            if not item or item not in check_vars:
                return
            check_vars[item].set(not check_vars[item].get())
            _bind_check_tags()

        check_tree.bind("<Button-1>", _on_tree_click)

        def commit() -> None:
            model_name: Final = name.get().strip()
            provider_model_name: Final = provider_model.get().strip()
            key: Final = api_key.get().strip()
            local: Final = provider_key(provider.get()) == LOCAL_PROVIDER
            prov_key: Final = provider_key(provider.get())

            checked = [m for m, var in check_vars.items() if var.get()]

            if checked:
                group: Final = group_name.get().strip() or model_name or f"{prov_key}-group"
                new_rows: list[Deployment] = []
                for model in checked:
                    bare = model.split("/", 1)[1] if "/" in model else model
                    row_model = prefix_model(prov_key, bare)
                    row_name = f"{group}-{bare}"
                    if local:
                        try:
                            row = local_deployment(row_name, row_model, key, base_url.get(), lang)
                        except ValueError as error:
                            messagebox.showerror(t("label_base_url", lang), str(error), parent=window)
                            return
                    else:
                        row = Deployment(row_name, row_model, key)
                    new_rows.append(row)
                existing = read_deployments(self.config_path)
                write_deployments(self.config_path, existing + tuple(new_rows))
                window.destroy()
                self._refresh_rows()
                return

            if not model_name or not provider_model_name:
                messagebox.showerror(t("key_input_title", lang), t("error_required", lang), parent=window)
                return
            try:
                row = (
                    local_deployment(model_name, provider_model_name, key, base_url.get(), lang)
                    if local
                    else Deployment(model_name, provider_model_name, key)
                )
            except ValueError as error:
                messagebox.showerror(t("label_base_url", lang), str(error), parent=window)
                return
            row = Deployment(row.model_name, prefix_model(prov_key, row.model), row.api_key, row.api_base)
            rows = read_deployments(self.config_path)
            write_deployments(self.config_path, rows + (row,))
            window.destroy()
            self._refresh_rows()

        ttk.Button(window, text=t("add", lang), command=commit).grid(row=7, column=1, sticky="e", padx=8, pady=8)

    def _fill_models(
        self,
        provider: str,
        api_key: str,
        base_url: str,
        button: ttk.Button,
        hint: tk.StringVar,
        model_box: ttk.Combobox,
        check_tree: ttk.Treeview,
        check_vars: dict[str, tk.BooleanVar],
        fetched_models: list[str],
    ) -> None:
        lang = self.lang
        if not api_key and provider != LOCAL_PROVIDER:
            hint.set(t("error_key_required", lang))
            return
        if provider == LOCAL_PROVIDER and not base_url:
            hint.set(t("error_url_required", lang))
            return
        button.state(["disabled"])
        hint.set(t("hint_fetching", lang))

        def done() -> None:
            button.state(["!disabled"])

        def worker() -> None:
            try:
                models = fetch_provider_models(provider, api_key, base_url, lang)
            except Exception as error:
                message = t("fetch_fail", lang, message=f"{type(error).__name__}: {error}")
                self.root.after(0, lambda: hint.set(message))
                self.root.after(0, done)
                return
            names = tuple(m.split("/", 1)[1] for m in models)
            self.root.after(0, done)
            self.root.after(0, lambda: hint.set(t("fetch_success", lang, count=len(names))))
            self.root.after(0, lambda: model_box.configure(values=names))
            self.root.after(0, lambda: _populate_check_tree(models))

        def _populate_check_tree(models: tuple[str, ...]) -> None:
            for item in check_tree.get_children():
                check_tree.delete(item)
            check_vars.clear()
            fetched_models.clear()
            for model in models:
                var = tk.BooleanVar(value=False)
                check_vars[model] = var
                fetched_models.append(model)
                short = model.split("/", 1)[1] if "/" in model else model
                check_tree.insert("", "end", iid=model, text=f"  {short}")

        threading.Thread(target=worker, daemon=True).start()

    def _delete_row(self) -> None:
        lang = self.lang
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo(t("delete_title", lang), t("error_delete_select", lang))
            return
        all_rows = read_deployments(self.config_path)
        positions = {self.tree.index(item) for item in selected}
        write_deployments(self.config_path, tuple(row for i, row in enumerate(all_rows) if i not in positions))
        self._refresh_rows()

    def _current_rows_from_tree(self) -> tuple[Deployment, ...]:
        rows: list[Deployment] = []
        all_rows = read_deployments(self.config_path)
        for index, item_id in enumerate(self.tree.get_children()):
            values = self.tree.item(item_id, "values")
            if not values or len(values) < 4:
                continue
            model_name = str(values[0]).strip()
            model = str(values[1]).strip()
            display_key = str(values[2]).strip()
            api_base = str(values[3]).strip()

            matching_row: Deployment | None = None
            if index < len(all_rows) and all_rows[index].model_name == model_name and all_rows[index].model == model:
                matching_row = all_rows[index]
            else:
                for candidate in all_rows:
                    if candidate.model_name == model_name and candidate.model == model:
                        matching_row = candidate
                        break

            if matching_row is not None:
                if "..." in display_key or display_key == matching_row.api_key:
                    original_key = matching_row.api_key
                else:
                    original_key = display_key
                rpm = matching_row.rpm
                tpm = matching_row.tpm
                rpd = matching_row.rpd
            else:
                original_key = display_key
                rpm = None
                tpm = None
                rpd = None

            rows.append(Deployment(model_name, model, original_key, api_base, rpm, tpm, rpd))
        return tuple(rows)

    def _has_unsaved_changes(self) -> bool:
        saved_settings = Settings.load(self.config_path)
        current_host = self.host.get().strip() or "127.0.0.1"
        try:
            current_port = int(self.port.get())
        except ValueError:
            current_port = saved_settings.port
        current_key = self.master_key.get().strip()
        if (
            saved_settings.host != current_host
            or saved_settings.port != current_port
            or saved_settings.master_key != current_key
            or saved_settings.language != (self.language.get() if hasattr(self.language, "get") else self.language)
        ):
            return True
        saved_deployments = read_deployments(self.config_path)
        current_deployments = self._current_rows_from_tree()
        if saved_deployments != current_deployments:
            return True
        return False

    def _save_rows(self) -> None:
        lang = self.lang
        rows = self._current_rows_from_tree()
        write_deployments(self.config_path, rows)
        self.status.set(t("status_saved", lang))
        self._refresh_rows()

    def _open_config(self) -> None:
        if self.config_path and self.config_path.is_file():
            os.startfile(str(self.config_path))

    def _open_log(self) -> None:
        if self.log_path.is_file():
            os.startfile(str(self.log_path))

    def _validated_settings(self) -> Settings | None:
        lang = self.lang
        try:
            port = int(self.port.get())
        except ValueError:
            messagebox.showerror(t("port_title", lang), t("error_port_number", lang))
            return None
        if not 1 <= port <= 65535:
            messagebox.showerror(t("port_title", lang), t("error_port_range", lang))
            return None
        return Settings(
            host=self.host.get().strip() or "127.0.0.1",
            port=port,
            master_key=self.master_key.get().strip(),
            language=lang,
        )

    def start(self) -> None:
        lang = self.lang
        if self._has_unsaved_changes():
            if messagebox.askyesno(t("unsaved_title", lang), t("unsaved_message", lang)):
                self._save_rows()
                settings = self._validated_settings()
                if settings is not None:
                    settings.save(self.config_path)
            else:
                return

        if self.process.running():
            if messagebox.askyesno(t("app_title", lang), t("restart_prompt", lang)):
                self.stop()
            else:
                self.status.set(t("status_already_running", lang))
                return

        settings = self._validated_settings()
        if settings is None:
            return
        if not settings.master_key:
            messagebox.showwarning(t("master_key_title", lang), unauthenticated_warning(settings.host, lang))
        settings.save(self.config_path)
        set_autostart(self.autostart.get())
        try:
            self.process.start(self.config_path, settings, self.log_path)
        except (OSError, RuntimeError) as error:
            messagebox.showerror(t("error_start_failed", lang), str(error))
            return
        self.status.set(t("status_starting", lang, host=settings.host, port=settings.port, log=LOG_NAME))
        threading.Thread(target=self._watch_startup, args=(settings,), daemon=True).start()

    def _watch_startup(self, settings: Settings) -> None:
        lang = self.lang
        for _ in range(90):
            if health_ok(settings.port):
                self.status.set(t("status_running", lang, port=settings.port))
                self.root.after(0, lambda: self._start_quota_poller(settings))
                return
            if not self.process.running():
                self.status.set(t("status_failed", lang, log=LOG_NAME))
                return
            threading.Event().wait(2)
        self.status.set(t("status_failed_check", lang))

    def stop(self) -> None:
        self.process.stop()
        self.quota_stop.set()
        self.quota_updated.set(t("quota_stopped", self.lang))
        self.status.set(t("status_stopped", self.lang))

    def hide(self) -> None:
        if not self._ensure_tray():
            self.root.iconify()
            return
        self.root.withdraw()

    def show(self) -> None:
        self.root.after(0, self.root.deiconify)

    def _ensure_tray(self) -> bool:
        if self.tray is not None:
            return True
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError:
            return False
        image = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        ImageDraw.Draw(image).ellipse((6, 6, 26, 26), fill=(37, 99, 235, 255))
        lang = self.lang
        menu = pystray.Menu(
            pystray.MenuItem(t("tray_show", lang), lambda: self.show(), default=True),
            pystray.MenuItem(t("tray_start", lang), lambda: self.root.after(0, self.start)),
            pystray.MenuItem(t("tray_stop", lang), lambda: self.root.after(0, self.stop)),
            pystray.MenuItem(t("tray_quit", lang), lambda: self.quit()),
        )
        self.tray = pystray.Icon(t("tray_title", lang), image, t("tray_title", lang), menu)
        threading.Thread(target=self.tray.run, daemon=True).start()
        return True

    def quit(self) -> None:
        settings = self._validated_settings()
        if settings is not None:
            settings.save(self.config_path)
        self.process.stop()
        self.quota_stop.set()
        if self.tray is not None:
            self.tray.stop()
        self.root.after(0, self.root.destroy)

    def run(self) -> None:
        self.root.mainloop()


def run_headless() -> int:
    base = app_dir()
    config = ensure_config(base)
    settings: Final = Settings.load(config)
    log_path: Final = base / LOG_NAME
    if not settings.master_key:
        append_log_line(log_path, unauthenticated_warning(settings.host, settings.language))
    process = ProxyProcess()
    process.start(config, settings, log_path)
    try:
        while process.running():
            threading.Event().wait(5)
    except KeyboardInterrupt:
        process.stop()
    return 0


def main() -> int:
    import multiprocessing

    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser(description=t("headless_description", DEFAULT_LANGUAGE))
    parser.add_argument("--headless", action="store_true", help=t("headless_help", DEFAULT_LANGUAGE))
    args: Final = parser.parse_args()
    if args.headless:
        return run_headless()
    Launcher().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
