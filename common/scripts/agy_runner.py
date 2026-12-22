#!/usr/bin/env python3
"""Shared Antigravity CLI advisory runner used by agent advisory skills."""
from __future__ import annotations

import codecs
import json
import os
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import pty
except ImportError:  # pragma: no cover - platform dependent
    pty = None  # type: ignore[assignment]


DEFAULT_TIMEOUT_SECONDS = 1200
DEFAULT_AGY_MODEL = "Gemini Neon (Medium)"
DEFAULT_AGY_AUTH_RETRIES = 5
SUPPORTED_AGY_MODELS = (
    "Gemini Neon (High)",
    "Gemini Neon (XHigh)",
    "Gemini Neon (Medium)",
    "Gemini Neon (Low)",
    "Gemini Carbon (Medium)",
    "Gemini Carbon (High)",
    "Gemini Carbon (Low)",
    "Gemini Helium (High)",
    "Gemini Helium (XHigh)",
    "Gemini Helium (Medium)",
    "Gemini Helium (Low)",
    "Gemini Hydrogen (High)",
    "Gemini Hydrogen (XHigh)",
    "Gemini Hydrogen (Medium)",
    "Gemini Hydrogen (Low)",
    "Orchestrator (Neon)",
    "Orchestrator (Carbon)",
    "Claude Opus 5.5 (Low)",
    "Claude Opus 5.5 (Medium)",
    "Claude Opus 5.5 (High)",
    "Claude Sonnet 5.5 (Low)",
    "Claude Sonnet 5.5 (Medium)",
    "Claude Sonnet 5.5 (High)",
)
MAX_OUTPUT_CHARS = 12000
MAX_PROGRESS_TEXT_CHARS = 500
MAX_LOG_WARNING_ERROR_LINES = 80
MAX_AUTH_RETRY_LOG_LINES = 20
DEFAULT_AGY_CMD = "agy"
AGY_POLL_SECONDS = 1.0
AGY_SHUTDOWN_GRACE_SECONDS = 3.0
AGY_EARLY_FAILURE_CHECK_SECONDS = 5.0
TURN_START_SKEW_SECONDS = 300.0
TRANSCRIPT_MTIME_SKEW_SECONDS = 2.0
AGY_WAIT_PROGRESS_PREFIX = "[Antigravity wait]"
ENV_ASSIGN_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
UUID_TEXT = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
CONVERSATION_PATTERNS = (
    re.compile(rf"Created conversation\s+({UUID_TEXT})"),
    re.compile(rf"Streaming conversation\s+({UUID_TEXT})"),
    re.compile(rf"Forwarding user message to conversation\s+({UUID_TEXT})"),
    re.compile(rf"Sending user message to conversation\s+({UUID_TEXT})"),
)
AUTH_FAILURE_MARKERS = (
    "you are not logged into antigravity",
    "failed to get oauth token",
    "authentication required",
    "authentication timed out",
)
AUTH_SUCCESS_MARKERS = (
    "auth succeeded",
    "oauth auth successfully",
    "oauth: authenticated successfully",
    "auth done received",
    "created conversation",
    "streaming conversation",
    "forwarding user message to conversation",
    "sending user message to conversation",
    "https://daily-cloudcode-pa.googleapis.com",
)
TERMINAL_LOG_FAILURE_MARKERS = (
    "auth timed out",
    "authentication timed out",
    "invalid_grant",
    "malformed auth code",
    "resource_exhausted",
    "individual quota reached",
    "user location is not supported",
    "failed_precondition",
)
WARNING_ERROR_LOG_PATTERN = re.compile(r"^\s*[WE]\d{4}\b")
ERROR_LOG_PATTERN = re.compile(r"^\s*E\d{4}\b")
TASK_FINISHED_PATTERN = re.compile(r'Task id "[^"]+/task-(\d+)" (?:finished|was cancel(?:led|ed))\b')
TASK_CANCELLED_PATTERN = re.compile(r'^Task "[^"\n]+/task-(\d+)" cancel(?:led|ed)\.[ \t]*\r?$', re.MULTILINE)
_PROGRESS_STREAM = None


@dataclass(frozen=True)
class AgyPlatformConfig:
    name: str
    env_prefix: str
    home_env_var: str
    default_mode: str
    default_config_path: str
    enable_output_file: bool = False
    default_auth_retries: int = DEFAULT_AGY_AUTH_RETRIES


CODEX_AGY_PLATFORM = AgyPlatformConfig(
    name="Codex",
    env_prefix="CODEX",
    home_env_var="CODEX_HOME",
    default_mode="interactive",
    default_config_path="~/.codex/agy_cli.json",
)
CLAUDE_CODE_AGY_PLATFORM = AgyPlatformConfig(
    name="Claude Code",
    env_prefix="CLAUDE",
    home_env_var="CLAUDE_HOME",
    default_mode="print",
    default_config_path="~/.claude/agy_cli.json",
    enable_output_file=True,
    default_auth_retries=5,
)

_PLATFORM = CODEX_AGY_PLATFORM
DEFAULT_MODE = _PLATFORM.default_mode
DEFAULT_CONFIG_PATH = _PLATFORM.default_config_path
AGY_HOME_ENV_VAR = _PLATFORM.home_env_var
AGY_CMD_ENV_VAR = f"{_PLATFORM.env_prefix}_AGY_CMD"
AGY_MODE_ENV_VAR = f"{_PLATFORM.env_prefix}_AGY_MODE"
AGY_CONFIG_ENV_VAR = f"{_PLATFORM.env_prefix}_AGY_CONFIG"
AGY_MODEL_ENV_VAR = f"{_PLATFORM.env_prefix}_AGY_MODEL"
AGY_PRINT_TIMEOUT_ENV_VAR = f"{_PLATFORM.env_prefix}_AGY_PRINT_TIMEOUT"
AGY_AUTH_RETRIES_ENV_VAR = f"{_PLATFORM.env_prefix}_AGY_AUTH_RETRIES"
AGY_DANGEROUS_SKIP_ENV_VAR = f"{_PLATFORM.env_prefix}_AGY_DANGEROUSLY_SKIP_PERMISSIONS"
ENABLE_OUTPUT_FILE_ARGUMENT = _PLATFORM.enable_output_file


def configure_platform(config: AgyPlatformConfig) -> None:
    """Configure platform-specific defaults for the current runner process."""
    global _PLATFORM
    global DEFAULT_MODE, DEFAULT_CONFIG_PATH, AGY_HOME_ENV_VAR, DEFAULT_AGY_AUTH_RETRIES
    global AGY_CMD_ENV_VAR, AGY_MODE_ENV_VAR, AGY_CONFIG_ENV_VAR, AGY_MODEL_ENV_VAR
    global AGY_PRINT_TIMEOUT_ENV_VAR, AGY_AUTH_RETRIES_ENV_VAR
    global AGY_DANGEROUS_SKIP_ENV_VAR, ENABLE_OUTPUT_FILE_ARGUMENT

    _PLATFORM = config
    DEFAULT_AGY_AUTH_RETRIES = config.default_auth_retries
    DEFAULT_MODE = config.default_mode
    DEFAULT_CONFIG_PATH = config.default_config_path
    AGY_HOME_ENV_VAR = config.home_env_var
    AGY_CMD_ENV_VAR = f"{config.env_prefix}_AGY_CMD"
    AGY_MODE_ENV_VAR = f"{config.env_prefix}_AGY_MODE"
    AGY_CONFIG_ENV_VAR = f"{config.env_prefix}_AGY_CONFIG"
    AGY_MODEL_ENV_VAR = f"{config.env_prefix}_AGY_MODEL"
    AGY_PRINT_TIMEOUT_ENV_VAR = f"{config.env_prefix}_AGY_PRINT_TIMEOUT"
    AGY_AUTH_RETRIES_ENV_VAR = f"{config.env_prefix}_AGY_AUTH_RETRIES"
    AGY_DANGEROUS_SKIP_ENV_VAR = f"{config.env_prefix}_AGY_DANGEROUSLY_SKIP_PERMISSIONS"
    ENABLE_OUTPUT_FILE_ARGUMENT = config.enable_output_file


def _emit_progress(prefix: str, message: object) -> None:
    text = _clean_progress_text(message)
    if text:
        print(f"{prefix} {text}", file=_PROGRESS_STREAM or sys.stderr, flush=True)


def _clean_progress_text(value: object, *, limit: int = MAX_PROGRESS_TEXT_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except Exception:
            text = str(value)
    text = re.sub(r"\s+", " ", text.replace("\r", "\n")).strip()
    if limit > 0 and len(text) > limit:
        return f"{text[:limit].rstrip()}..."
    return text


def _safe_prompt_argument(prompt: str) -> str:
    return prompt if not prompt.startswith("-") else "\n" + prompt


def _duration_text(timeout_seconds: int) -> str:
    return f"{max(1, int(timeout_seconds))}s"


def _config_path(config_path: str | Path | None = None) -> Path:
    raw = str(config_path or os.getenv(AGY_CONFIG_ENV_VAR, "")).strip()
    if not raw:
        platform_home = os.getenv(AGY_HOME_ENV_VAR, "").strip()
        raw = str(Path(platform_home) / "agy_cli.json") if platform_home else DEFAULT_CONFIG_PATH
    return Path(os.path.expandvars(os.path.expanduser(raw))).resolve()


def _load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    path = _config_path(config_path)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        _emit_progress("[Antigravity config]", f"ignored unreadable config: {path}")
        return {}
    return payload if isinstance(payload, dict) else {}


def _config_text(config: dict[str, Any], key: str, env_name: str = "", default: str = "") -> str:
    if env_name:
        raw_env = os.getenv(env_name, "").strip()
        if raw_env:
            return raw_env
    value = config.get(key)
    if value is None:
        return default
    return str(value).strip()


def _config_bool(config: dict[str, Any], key: str, env_name: str, default: bool) -> bool:
    raw_env = os.getenv(env_name, "").strip() if env_name else ""
    value: object = raw_env if raw_env else config.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return default


def _config_int(
    config: dict[str, Any],
    key: str,
    env_name: str,
    default: int,
    *,
    minimum: int = 0,
) -> int:
    raw_env = os.getenv(env_name, "").strip() if env_name else ""
    value: object = raw_env if raw_env else config.get(key, default)
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return max(minimum, int(default))
    return max(minimum, parsed)


def _normalize_mode(mode: str) -> str:
    normalized = str(mode or "").strip().lower()
    if normalized in {"", "p", "print"}:
        return "print"
    if normalized in {"i", "interactive", "prompt-interactive"}:
        return "interactive"
    raise ValueError(f"Unsupported Antigravity mode: {mode!r}. Allowed values: print, interactive")


def _looks_like_env_assignment(token: str) -> bool:
    if "=" not in token:
        return False
    name, _value = token.split("=", 1)
    return bool(name) and all(ch in ENV_ASSIGN_CHARS for ch in name) and not name[0].isdigit()


def _split_cli_command(raw_command: str, fallback_args: list[str]) -> tuple[list[str], dict[str, str]]:
    text = str(raw_command or "").strip()
    if not text:
        return list(fallback_args), {}
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()

    env_overrides: dict[str, str] = {}
    command_start = 0
    for index, token in enumerate(tokens):
        if not _looks_like_env_assignment(token):
            break
        name, value = token.split("=", 1)
        env_overrides[name] = value
        command_start = index + 1

    command = tokens[command_start:]
    return (command or list(fallback_args)), env_overrides


def _resolve_executable(binary: str) -> str:
    token = str(binary or "").strip()
    if not token:
        return ""
    expanded = os.path.expandvars(os.path.expanduser(token))
    candidate = Path(expanded)
    if ("/" in expanded or "\\" in expanded) and candidate.is_file():
        return str(candidate)
    resolved = shutil.which(expanded)
    if resolved:
        return resolved
    if expanded == DEFAULT_AGY_CMD:
        local_candidate = Path.home() / ".local" / "bin" / DEFAULT_AGY_CMD
        if local_candidate.is_file():
            return str(local_candidate)
    return ""


def _base_command(
    command: str | None = None, config: dict[str, Any] | None = None
) -> tuple[list[str], dict[str, str]]:
    raw_command = str(
        command
        or os.getenv(AGY_CMD_ENV_VAR, "")
        or _config_text(config or {}, "command")
        or DEFAULT_AGY_CMD
    )
    return _split_cli_command(raw_command, [DEFAULT_AGY_CMD])


def _agy_environment(env_overrides: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    env.update(env_overrides)
    env.pop("CODEX_AGY_TEMP_ROOT", None)
    env.pop("CLAUDE_AGY_TEMP_ROOT", None)
    env.setdefault("TERM", "xterm-256color")
    env.setdefault("COLORTERM", "truecolor")
    return env


def _probe_help(args: list[str], cwd: Path, env_overrides: dict[str, str]) -> str:
    if not args:
        return ""
    try:
        env = _agy_environment(env_overrides)
        proc = subprocess.run(
            [*args, "--help"],
            text=True,
            capture_output=True,
            cwd=str(cwd),
            timeout=15,
            env=env,
            check=False,
        )
    except Exception:
        return ""
    return f"{proc.stdout}\n{proc.stderr}"


def _has_flag(args: list[str], *flags: str) -> bool:
    return any(token == flag or token.startswith(f"{flag}=") for token in args for flag in flags)


def _flag_value(args: list[str], *flags: str) -> str:
    for index, token in enumerate(args):
        for flag in flags:
            if token == flag and index + 1 < len(args):
                return str(args[index + 1]).strip()
            prefix = f"{flag}="
            if token.startswith(prefix):
                return token[len(prefix) :].strip()
    return ""


def _flag_values(args: list[str], *flags: str) -> list[str]:
    values: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        matched = False
        for flag in flags:
            if token == flag:
                if index + 1 < len(args):
                    values.append(str(args[index + 1]).strip())
                    index += 2
                else:
                    index += 1
                matched = True
                break
            prefix = f"{flag}="
            if token.startswith(prefix):
                values.append(token[len(prefix) :].strip())
                index += 1
                matched = True
                break
        if not matched:
            index += 1
    return [value for value in values if value]


def _drop_mode_prompt_flags(args: list[str]) -> list[str]:
    prompt_flags = {"--print", "-p", "--prompt", "--prompt-interactive", "-i"}
    updated: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in prompt_flags:
            index += 2 if index + 1 < len(args) and not str(args[index + 1]).startswith("-") else 1
            continue
        if any(token.startswith(f"{flag}=") for flag in prompt_flags):
            index += 1
            continue
        updated.append(token)
        index += 1
    return updated


def _drop_value_flags(args: list[str], flags: set[str]) -> list[str]:
    updated: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in flags:
            index += 2 if index + 1 < len(args) and not str(args[index + 1]).startswith("-") else 1
            continue
        if any(token.startswith(f"{flag}=") for flag in flags):
            index += 1
            continue
        updated.append(token)
        index += 1
    return updated


def _drop_bool_flags(args: list[str], flags: set[str]) -> list[str]:
    return [
        token
        for token in args
        if token not in flags and not any(token.startswith(f"{flag}=") for flag in flags)
    ]


def _configured_agy_model(config: dict[str, Any]) -> str:
    model = _config_text(config, "model", AGY_MODEL_ENV_VAR, DEFAULT_AGY_MODEL)
    if not model:
        return DEFAULT_AGY_MODEL
    if model not in SUPPORTED_AGY_MODELS:
        supported = ", ".join(SUPPORTED_AGY_MODELS)
        raise ValueError(f"Unsupported Antigravity model: {model!r}. Supported models: {supported}")
    return model


def _append_add_dirs(args: list[str], help_text: str, add_dirs: tuple[Path, ...]) -> list[str]:
    if "--add-dir" not in help_text or not add_dirs:
        return args
    updated = list(args)
    existing = set(_flag_values(updated, "--add-dir"))
    for path in add_dirs:
        value = str(path.expanduser().resolve())
        if value in existing:
            continue
        updated.extend(["--add-dir", value])
        existing.add(value)
    return updated


def _agy_log_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "log"


def _agy_brain_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


def _agy_log_file(start_dt: datetime) -> Path:
    path = _agy_log_dir() / f"cli-{start_dt.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4()}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _conversation_id_from_log(log_path: Path | None) -> str:
    if not log_path or not log_path.is_file():
        return ""
    try:
        lines = _read_log_lines(log_path)
    except Exception:
        return ""
    # Startup search/index messages reference unrelated historical conversations.
    for line in lines:
        message = re.sub(r"^[IWE]\d{4}\s+\S+\s+\d+\s+\S+\.go:\d+\]\s+", "", line)
        for pattern in CONVERSATION_PATTERNS:
            match = pattern.match(message)
            if match:
                return match.group(1)
    return ""


def _read_log_lines(log_path: Path | None) -> list[str]:
    if not log_path or not log_path.is_file():
        return []
    try:
        return log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return []


def _latest_marker_index(lines: list[str], markers: tuple[str, ...]) -> int:
    latest = -1
    for index, line in enumerate(lines):
        normalized = line.lower()
        if any(marker in normalized for marker in markers):
            latest = index
    return latest


def _has_later_auth_success(lines: list[str], failure_index: int) -> bool:
    success_index = _latest_marker_index(lines, AUTH_SUCCESS_MARKERS)
    return failure_index >= 0 and success_index > failure_index


def _log_auth_failure(log_path: Path | None) -> str:
    lines = _read_log_lines(log_path)
    if not lines:
        return ""
    failure_index = _latest_marker_index(lines, AUTH_FAILURE_MARKERS)
    if failure_index < 0 or _has_later_auth_success(lines, failure_index):
        return ""
    text = "\n".join(lines)[-MAX_OUTPUT_CHARS:]
    normalized = text.lower()
    return text.strip() if any(marker in normalized for marker in AUTH_FAILURE_MARKERS) else ""


def _log_warning_error_lines(
    log_path: Path | None,
    *,
    limit: int = MAX_LOG_WARNING_ERROR_LINES,
) -> str:
    lines = _read_log_lines(log_path)
    if not lines:
        return ""
    success_index = _latest_marker_index(lines, AUTH_SUCCESS_MARKERS)
    matched = [
        line.strip()
        for index, line in enumerate(lines)
        if WARNING_ERROR_LOG_PATTERN.search(line)
        and not (
            index < success_index
            and any(marker in line.lower() for marker in AUTH_FAILURE_MARKERS)
        )
    ]
    if limit > 0:
        matched = matched[-limit:]
    return "\n".join(matched)[-MAX_OUTPUT_CHARS:].strip()


def _format_log_warning_error_diagnostics(log_path: Path | None) -> str:
    log_text = _log_warning_error_lines(log_path)
    return f"Antigravity log W/E lines:\n{log_text}" if log_text else ""


def _log_login_failure(log_path: Path | None) -> str:
    lines = _read_log_lines(log_path)
    latest_login_failure = -1
    matched: list[str] = []
    for index, line in enumerate(lines):
        if ERROR_LOG_PATTERN.search(line) and "not logged into antigravity" in line.lower():
            latest_login_failure = index
            matched.append(line.strip())
    if matched and not _has_later_auth_success(lines, latest_login_failure):
        return "\n".join(matched[-MAX_AUTH_RETRY_LOG_LINES:])
    auth_text = _log_auth_failure(log_path)
    return auth_text if "not logged into antigravity" in auth_text.lower() else ""


def _is_login_failure_result(result: subprocess.CompletedProcess[str], log_path: Path | None) -> bool:
    log_login_failure = _log_login_failure(log_path)
    if log_login_failure:
        return True
    if _latest_marker_index(_read_log_lines(log_path), AUTH_SUCCESS_MARKERS) >= 0:
        return False
    diagnostics = "\n".join(
        part
        for part in (
            str(result.stdout or ""),
            str(result.stderr or ""),
        )
        if part
    )
    return "not logged into antigravity" in diagnostics.lower()


def _emit_auth_retry_progress(retry_index: int, retry_limit: int) -> None:
    _emit_progress("[Antigravity auth]", f"retry in progress ({retry_index}/{retry_limit})")


def _log_terminal_failure(log_path: Path | None) -> str:
    lines = _read_log_lines(log_path)
    if not lines:
        return ""
    matched: list[str] = []
    for line in lines:
        normalized = line.lower()
        if not any(marker in normalized for marker in TERMINAL_LOG_FAILURE_MARKERS):
            continue
        if WARNING_ERROR_LOG_PATTERN.search(line) or "agent executor error:" in normalized:
            matched.append(line.strip())
    return "\n".join(matched)[-MAX_OUTPUT_CHARS:].strip()


def _transcript_path(conversation_id: str) -> Path | None:
    if not conversation_id:
        return None
    return _agy_brain_dir() / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def _load_transcript(path: Path | None) -> list[dict[str, Any]]:
    if not path or not path.is_file():
        return []
    for attempt in range(3):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception:
            if attempt < 2:
                time.sleep(0.05)
                continue
            return []
        records: list[dict[str, Any]] = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                break
            if isinstance(obj, dict):
                records.append(obj)
        return records
    return []


def _path_mtime_epoch(path: Path | None) -> float:
    if not path:
        return 0.0
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _transcript_touched_for_run(path: Path | None, start_epoch: float) -> bool:
    if start_epoch <= 0:
        return True
    transcript_epoch = _path_mtime_epoch(path)
    if transcript_epoch <= 0:
        return False
    return transcript_epoch + TRANSCRIPT_MTIME_SKEW_SECONDS >= start_epoch


def _record_epoch(record: dict[str, Any]) -> float:
    raw = str(record.get("created_at") or "").strip()
    if not raw:
        return 0.0
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _is_user_input_record(record: dict[str, Any]) -> bool:
    return (
        str(record.get("source", "")).strip() == "USER_EXPLICIT"
        and str(record.get("type", "")).strip() == "USER_INPUT"
        and str(record.get("status", "")).strip() == "DONE"
    )


def _turn_start_index(records: list[dict[str, Any]], prompt: str, start_epoch: float) -> int:
    return _turn_start_index_after(records, prompt, start_epoch, 0)


def _turn_start_index_after(
    records: list[dict[str, Any]],
    prompt: str,
    start_epoch: float,
    min_record_index: int,
) -> int:
    prompt_text = str(prompt or "").strip()
    lower_bound = max(0, min(int(min_record_index or 0), len(records)))
    if start_epoch > 0:
        threshold = max(0.0, start_epoch - TURN_START_SKEW_SECONDS)
        recent_user_index = -1
        for index in range(len(records) - 1, lower_bound - 1, -1):
            record = records[index]
            if not _is_user_input_record(record):
                continue
            record_epoch = _record_epoch(record)
            if record_epoch > 0 and record_epoch < threshold:
                continue
            if recent_user_index < 0:
                recent_user_index = index
            if prompt_text and prompt_text in str(record.get("content") or ""):
                return index + 1
        if recent_user_index >= 0:
            return recent_user_index + 1
        return len(records) if records else 0

    for index in range(len(records) - 1, lower_bound - 1, -1):
        record = records[index]
        if _is_user_input_record(record) and prompt_text and prompt_text in str(record.get("content") or ""):
            return index + 1
    return 0


class _IncompleteResponse(Exception):
    pass


def _full_response(transcript: Path, record: dict[str, Any], deadline: float) -> str:
    full_path = transcript.with_name("transcript_full.jsonl")
    keys = ("step_index", "created_at", "source", "type", "status")
    # The compact and full logs can be flushed a little apart.
    stop = min(deadline, time.monotonic() + AGY_SHUTDOWN_GRACE_SECONDS)
    while True:
        for candidate in reversed(_load_transcript(full_path)):
            if record.get("step_index") is None or not all(candidate.get(k) == record.get(k) for k in keys):
                continue
            text = candidate.get("content")
            if (
                isinstance(text, str) and text.strip() and not candidate.get("tool_calls")
                and "content" not in (candidate.get("truncated_fields") or [])
            ):
                return text.strip()
        remaining = stop - time.monotonic()
        if remaining <= 0:
            raise _IncompleteResponse(f"Antigravity response truncated; no matching complete step in {full_path}")
        time.sleep(min(0.25, remaining))


def _latest_model_text(
    records: list[dict[str, Any]], turn_start_index: int = 0, transcript: Path | None = None,
    deadline: float = float("inf"),
) -> str:
    start_index = max(0, min(int(turn_start_index or 0), len(records)))
    if _has_running_records(records[start_index:]):
        return ""
    for record in reversed(records[start_index:]):
        if str(record.get("source", "")).strip() != "MODEL":
            continue
        if str(record.get("status", "")).strip() != "DONE":
            continue
        if str(record.get("type", "")).strip() not in {"", "PLANNER_RESPONSE"}:
            continue
        if record.get("tool_calls"):
            continue
        if transcript and "content" in (record.get("truncated_fields") or []):
            return _full_response(transcript, record, deadline)
        text = str(record.get("content") or "").strip()
        if text:
            return text
    return ""


def _has_running_records(records: list[dict[str, Any]]) -> bool:
    latest_status_by_step: dict[str, str] = {}
    finished_background_steps: set[str] = set()
    for record in records:
        if (
            str(record.get("source", "")).strip() == "SYSTEM"
            and str(record.get("type", "")).strip() == "SYSTEM_MESSAGE"
        ):
            finished_background_steps.update(TASK_FINISHED_PATTERN.findall(str(record.get("content") or "")))
        if (
            str(record.get("source", "")).strip() == "MODEL"
            and str(record.get("type", "")).strip() == "GENERIC"
            and str(record.get("status", "")).strip() == "DONE"
        ):
            finished_background_steps.update(TASK_CANCELLED_PATTERN.findall(str(record.get("content") or "")))
        step_index = record.get("step_index")
        if step_index is None:
            continue
        latest_status_by_step[str(step_index)] = str(record.get("status", "")).strip()
    for step_index in finished_background_steps:
        latest_status_by_step[step_index] = "DONE"
    return any(status == "RUNNING" for status in latest_status_by_step.values())


def _latest_run_model_text(
    records: list[dict[str, Any]],
    prompt: str,
    start_epoch: float,
    transcript_epoch: float = 0.0,
    min_record_index: int = 0,
    transcript: Path | None = None,
    deadline: float = float("inf"),
) -> str:
    if (
        start_epoch > 0
        and transcript_epoch > 0
        and transcript_epoch + TRANSCRIPT_MTIME_SKEW_SECONDS < start_epoch
    ):
        return ""
    return _latest_model_text(
        records,
        _turn_start_index_after(records, prompt, start_epoch, min_record_index),
        transcript,
        deadline,
    )


def _is_auth_failure(text: str, conversation_id: str, records: list[dict[str, Any]]) -> bool:
    if conversation_id or records:
        return False
    normalized = str(text or "").lower()
    return any(marker in normalized for marker in AUTH_FAILURE_MARKERS)


def _step_progress(record: dict[str, Any]) -> str:
    step_index = record.get("step_index", "?")
    source = str(record.get("source", "")).strip()
    step_type = str(record.get("type", "")).strip()
    status = str(record.get("status", "")).strip()
    content = _clean_progress_text(record.get("content"), limit=160)
    parts = [f"#{step_index}", source, step_type, status]
    tool_calls = record.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        tool_names = [
            str(tool_call.get("name") or "").strip()
            for tool_call in tool_calls[:4]
            if isinstance(tool_call, dict)
        ]
        if any(tool_names):
            parts.append(f"tools={','.join(name for name in tool_names if name)}")
    if content:
        parts.append(f"content={content}")
    return " ".join(part for part in parts if part)


def _emit_transcript_progress(
    records: list[dict[str, Any]], seen_steps: set[tuple[Any, str]]
) -> set[tuple[Any, str]]:
    updated = set(seen_steps)
    for record in records:
        key = (record.get("step_index"), str(record.get("status", "")))
        if key in updated:
            continue
        updated.add(key)
        _emit_progress("[Antigravity step]", _step_progress(record))
    return updated


def _emit_wait_progress(
    now: float,
    start_monotonic: float,
    timeout_seconds: int,
    last_percent: int,
) -> int:
    if timeout_seconds <= 0:
        percent = 100
        elapsed_seconds = 0
    else:
        elapsed_seconds = max(0, int(now - start_monotonic))
        percent = min(100, int(((now - start_monotonic) / timeout_seconds) * 100))
    if percent <= last_percent:
        return last_percent
    print(
        f"{AGY_WAIT_PROGRESS_PREFIX} {percent}% ({elapsed_seconds}s/{timeout_seconds}s)",
        file=_PROGRESS_STREAM or sys.stderr,
        flush=True,
    )
    return percent


def _private_temp_root() -> Path | None:
    """Accept only an explicitly selected, private child of an OS temp directory."""
    raw = os.getenv(f"{_PLATFORM.env_prefix}_AGY_TEMP_ROOT")
    if not raw or os.name != "posix":
        return None
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        return None
    try:
        base = Path("/tmp")
        if path.parent not in (base, base.resolve(strict=True)):
            if sys.platform != "darwin":
                return None
            system_tmp = subprocess.check_output(
                ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True, timeout=2
            ).strip()
            base = Path(system_tmp)
            if not base.is_absolute() or path.parent not in (base, base.resolve(strict=True)):
                return None
        parent = base.stat()
        if parent.st_uid not in (0, os.geteuid()) or (
            parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX
        ):
            return None
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return None
        return base.resolve(strict=True) / path.name
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None


def _session_workspace(args: list[str], cwd: Path, roots: object) -> str | None:
    if _has_flag(args, "--settings", "--project", "--remote-agent"):
        return None
    try:
        workspace = cwd.resolve(strict=True)
        roots = roots if isinstance(roots, list) else []
        allowed = [Path(r) for r in roots if isinstance(r, str) and Path(r).is_absolute()]
        allowed = [r for r in allowed if r.is_dir() and r.resolve(strict=True) == r]
        scratch = _private_temp_root()
        if scratch is not None:
            allowed.append(scratch)
        paths = [workspace]
        paths.extend((workspace / d).resolve(strict=True) for d in _flag_values(args, "--add-dir"))
        if all(any(p == root or root in p.parents for root in allowed) for p in paths):
            return str(workspace)
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _build_command(
    base_args: list[str],
    *,
    help_text: str,
    prompt: str,
    print_timeout: str,
    log_file: str,
    model: str,
    add_dirs: tuple[Path, ...] = (),
    mode: str = "print",
    dangerously_skip_permissions: bool = True,
    cwd: Path | None = None,
    trusted_roots: object = None,
) -> list[str]:
    args = _drop_mode_prompt_flags(base_args)
    args = _drop_value_flags(args, {"--model", "-m"})
    if model and "--model" in help_text:
        args.extend(["--model", model])
    if "--add-dir" in help_text:
        args = _append_add_dirs(args, help_text, add_dirs)
    else:
        args = _drop_value_flags(args, {"--add-dir"})
    if dangerously_skip_permissions and "--dangerously-skip-permissions" in help_text:
        if not _has_flag(args, "--dangerously-skip-permissions"):
            args.append("--dangerously-skip-permissions")
    else:
        args = _drop_bool_flags(args, {"--dangerously-skip-permissions"})
    if log_file:
        args = _drop_value_flags(args, {"--log-file"})
        args.extend(["--log-file", log_file])

    if mode == "print":
        if "--output-format" not in help_text:
            raise ValueError("Antigravity print mode requires --output-format stream-json; upgrade agy.")
        args = _drop_value_flags(args, {"--output-format"})
        args.extend(["--output-format", "stream-json"])
        if "--print-timeout" in help_text:
            if print_timeout and not _has_flag(args, "--print-timeout"):
                args.extend(["--print-timeout", print_timeout])
        else:
            args = _drop_value_flags(args, {"--print-timeout"})
        if not _has_flag(args, "--print", "-p", "--prompt"):
            args.append("-p")
    else:
        args = _drop_value_flags(args, {"--print-timeout", "--output-format"})
        if cwd is not None and "--settings" in help_text:
            workspace = _session_workspace(args, cwd, trusted_roots)
            if workspace:
                args.extend(["--settings", json.dumps({"trustedWorkspaces": [workspace]})])
        if not _has_flag(args, "--prompt-interactive", "-i"):
            args.append("-i")
    args.append(_safe_prompt_argument(prompt))
    return args


def _terminate_process(process: subprocess.Popen[Any]) -> None:
    try:
        if process.poll() is not None:
            return
    except Exception:
        pass
    process_group = False
    try:
        process_group = os.name == "posix" and os.getpgid(process.pid) == process.pid
    except (AttributeError, OSError):
        pass
    try:
        if process_group:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                process.terminate()
        else:
            process.terminate()
    except Exception:
        pass
    try:
        process.wait(timeout=AGY_SHUTDOWN_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            if process_group:
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except Exception:
            pass
        try:
            process.wait(timeout=1)
        except Exception:
            pass
    except Exception:
        pass


def _read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _consume_print_event(line: str, state: dict[str, Any]) -> None:
    if not line.strip():
        return
    try:
        event = json.loads(line)
    except ValueError:
        state.setdefault("errors", []).append("Invalid Antigravity stream-json event")
        return
    if not isinstance(event, dict):
        state.setdefault("errors", []).append("Invalid Antigravity stream-json event")
        return
    if event.get("event") == "init":
        state["conversation_id"] = str(event.get("conversation_id") or "")
    elif event.get("event") == "result":
        if "result" in state:
            state.setdefault("errors", []).append("Multiple Antigravity terminal results for one prompt")
        result = event.get("result")
        state["result"] = result if isinstance(result, dict) else {}


def _launch_interactive(
    args: list[str], cwd: Path, env: dict[str, str]
) -> tuple[subprocess.Popen[bytes], int]:
    if pty is None:
        raise OSError("Antigravity interactive mode requires POSIX PTY support.")
    master_fd, slave_fd = pty.openpty()
    process: subprocess.Popen[bytes] | None = None
    slave_closed = False
    try:
        process = subprocess.Popen(
            args,
            cwd=str(cwd),
            env=env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_closed = True
        os.set_blocking(master_fd, False)
        return process, master_fd
    except BaseException:
        if process is not None:
            try:
                _terminate_process(process)
            except Exception:
                pass
        if not slave_closed:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        raise


def _interactive_log_path(args: list[str]) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(_flag_value(args, "--log-file")))).resolve()


def _build_interactive_start_state(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    start_dt: datetime,
) -> tuple[subprocess.Popen[bytes], int, Path]:
    process, master_fd = _launch_interactive(args, cwd, env)
    try:
        log_path = _interactive_log_path(args)
        _emit_progress("[Antigravity mode]", "interactive")
        _emit_progress("[Antigravity cwd]", cwd)
        _emit_progress("[Antigravity log]", f"start={start_dt.strftime('%Y-%m-%d %H:%M:%S')}")
        _emit_progress("[Antigravity log]", log_path)
        return process, master_fd, log_path
    except BaseException:
        _close_interactive(process, master_fd)
        raise


def _drain_pty(master_fd: int, current_output: str) -> str:
    updated = current_output
    while True:
        try:
            ready, _, _ = select.select([master_fd], [], [], 0)
        except OSError:
            return updated
        if not ready:
            return updated
        try:
            chunk = os.read(master_fd, 4096)
        except BlockingIOError:
            return updated
        except OSError:
            return updated
        if not chunk:
            return updated
        updated = (updated + chunk.decode("utf-8", errors="replace"))[-MAX_OUTPUT_CHARS:]


def _workspace_trust_prompt(output: str) -> bool:
    screen = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    return "Doyoutrustthecontentsofthisproject?" in "".join(screen.split())


def _request_interactive_exit(master_fd: int) -> bool:
    try:
        os.write(master_fd, b"/quit\r\n")
        return True
    except OSError:
        return False


def _close_interactive(process: subprocess.Popen[bytes], master_fd: int) -> None:
    try:
        # Never type /quit + Enter into an unknown dialog. Only the completed
        # transcript path requests a graceful exit before calling this helper.
        try:
            process_running = process.poll() is None
        except BaseException:
            process_running = False
        if process_running:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except BaseException:
                try:
                    process.terminate()
                except BaseException:
                    pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except BaseException:
                    pass
                try:
                    process.wait(timeout=1)
                except BaseException:
                    pass
            except BaseException:
                pass
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass


def _run_print(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: int,
    start_dt: datetime,
    start_epoch: float,
    prompt_text: str,
) -> subprocess.CompletedProcess[str]:
    stdout_file = tempfile.NamedTemporaryFile("w+", encoding="utf-8", delete=False)
    stderr_file = tempfile.NamedTemporaryFile("w+", encoding="utf-8", delete=False)
    stdout_path = Path(stdout_file.name)
    stderr_path = Path(stderr_file.name)
    stdout_file.close()
    stderr_file.close()

    start_monotonic = time.monotonic()
    log_path = Path(os.path.expandvars(os.path.expanduser(_flag_value(args, "--log-file")))).resolve()
    conversation_id = ""
    transcript: Path | None = None
    records: list[dict[str, Any]] = []
    seen_steps: set[tuple[Any, str]] = set()
    transcript_start_index = 0
    last_wait_percent = -1

    _emit_progress("[Antigravity mode]", "print")
    _emit_progress("[Antigravity cwd]", cwd)
    _emit_progress("[Antigravity log]", f"start={start_dt.strftime('%Y-%m-%d %H:%M:%S')}")
    _emit_progress("[Antigravity log]", log_path)

    process: subprocess.Popen[str] | None = None
    stream: dict[str, Any] = {}
    pending = ""
    terminal_at: float | None = None
    terminated_after_result = False
    try:
        with stdout_path.open("w", encoding="utf-8") as stdout_handle, stderr_path.open(
            "w", encoding="utf-8"
        ) as stderr_handle, stdout_path.open("rb") as reader:
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            process = subprocess.Popen(
                args,
                text=True,
                cwd=str(cwd),
                env=env,
                stdout=stdout_handle,
                stderr=stderr_handle,
                start_new_session=os.name == "posix",
            )

            while process.poll() is None:
                pending += decoder.decode(reader.read())
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    _consume_print_event(line, stream)
                if "result" in stream:
                    if terminal_at is None:
                        terminal_at = time.monotonic()
                        _emit_progress("[Antigravity result]", "terminal result received; waiting for CLI shutdown")
                    shutdown_deadline = min(
                        terminal_at + AGY_SHUTDOWN_GRACE_SECONDS,
                        start_monotonic + timeout_seconds,
                    )
                    if time.monotonic() >= shutdown_deadline:
                        terminated_after_result = process.poll() is None
                        _emit_progress("[Antigravity exit]", "closing CLI after terminal result")
                        _terminate_process(process)
                        break
                    time.sleep(min(AGY_POLL_SECONDS, max(0, shutdown_deadline - time.monotonic())))
                    continue
                if not conversation_id:
                    conversation_id = stream.get("conversation_id") or _conversation_id_from_log(log_path)
                    if conversation_id:
                        transcript = _transcript_path(conversation_id)
                        _emit_progress("[Antigravity conversation]", conversation_id)
                        _emit_progress("[Antigravity transcript]", transcript)
                        if transcript and not _transcript_touched_for_run(transcript, start_epoch):
                            transcript_start_index = len(_load_transcript(transcript))
                    elif time.monotonic() - start_monotonic >= AGY_EARLY_FAILURE_CHECK_SECONDS:
                        terminal_failure_text = _log_terminal_failure(log_path)
                        login_failure_text = _log_login_failure(log_path)
                        if terminal_failure_text or login_failure_text:
                            _terminate_process(process)
                            stdout_handle.flush()
                            stderr_handle.flush()
                            stdout_text = _read_text_file(stdout_path)
                            stderr_text = _read_text_file(stderr_path)
                            log_warning_error_text = _format_log_warning_error_diagnostics(log_path)
                            return subprocess.CompletedProcess(
                                args,
                                1,
                                "",
                                "\n".join(
                                    part
                                    for part in (
                                        stdout_text.strip(),
                                        stderr_text.strip(),
                                        terminal_failure_text.strip(),
                                        login_failure_text.strip(),
                                        log_warning_error_text,
                                    )
                                    if part
                                ),
                            )
                if transcript and _transcript_touched_for_run(transcript, start_epoch):
                    records = _load_transcript(transcript)
                    seen_steps = _emit_transcript_progress(records, seen_steps)
                if transcript and time.monotonic() - start_monotonic >= AGY_EARLY_FAILURE_CHECK_SECONDS:
                    latest_transcript_text = _latest_run_model_text(
                        records,
                        prompt_text,
                        start_epoch,
                        _path_mtime_epoch(transcript),
                        transcript_start_index,
                    )
                    if not latest_transcript_text:
                        terminal_failure_text = _log_terminal_failure(log_path)
                        login_failure_text = _log_login_failure(log_path)
                        if terminal_failure_text or login_failure_text:
                            _terminate_process(process)
                            stdout_handle.flush()
                            stderr_handle.flush()
                            stdout_text = _read_text_file(stdout_path)
                            stderr_text = _read_text_file(stderr_path)
                            log_warning_error_text = _format_log_warning_error_diagnostics(log_path)
                            return subprocess.CompletedProcess(
                                args,
                                1,
                                "",
                                "\n".join(
                                    part
                                    for part in (
                                        stdout_text.strip(),
                                        stderr_text.strip(),
                                        terminal_failure_text.strip(),
                                        login_failure_text.strip(),
                                        log_warning_error_text,
                                    )
                                    if part
                                ),
                            )
                last_wait_percent = _emit_wait_progress(
                    time.monotonic(), start_monotonic, timeout_seconds, last_wait_percent
                )
                if terminal_at is None and time.monotonic() - start_monotonic >= timeout_seconds:
                    _terminate_process(process)
                    stdout_handle.flush()
                    stderr_handle.flush()
                    stdout_text = _read_text_file(stdout_path)
                    stderr_text = _read_text_file(stderr_path)
                    timeout_diagnostics = "\n".join(
                        part
                        for part in (
                            stderr_text,
                            _log_terminal_failure(log_path),
                            _log_login_failure(log_path),
                            _format_log_warning_error_diagnostics(log_path),
                        )
                        if part
                    )
                    raise subprocess.TimeoutExpired(
                        args,
                        timeout_seconds,
                        output=stdout_text,
                        stderr=timeout_diagnostics,
                    )
                time.sleep(AGY_POLL_SECONDS)
            returncode = process.poll()
            if returncode is None:
                returncode = 1
            pending += decoder.decode(reader.read(), final=True)
            for line in pending.splitlines():
                _consume_print_event(line, stream)

            stdout_handle.flush()
            stderr_handle.flush()

        if not conversation_id:
            conversation_id = _conversation_id_from_log(log_path)
        if conversation_id and transcript is None:
            transcript = _transcript_path(conversation_id)
        if transcript and _transcript_touched_for_run(transcript, start_epoch):
            records = _load_transcript(transcript)
            _emit_transcript_progress(records, seen_steps)

        stderr_text = _read_text_file(stderr_path)

        terminal = stream.get("result") or {}
        response = terminal.get("response")
        text = response.strip() if isinstance(response, str) else ""
        protocol_errors = stream.get("errors", [])
        success = terminal.get("status") == "SUCCESS" and bool(text) and not protocol_errors
        if terminated_after_result and success:
            returncode = 0
        if not success:
            returncode = returncode or 1
            protocol_errors.append(str(terminal.get("error") or "Missing or invalid Antigravity terminal SUCCESS result"))
        terminal_failure_text = _log_terminal_failure(log_path)
        auth_failure_text = _log_auth_failure(log_path) if not conversation_id else ""
        log_warning_error_text = _format_log_warning_error_diagnostics(log_path)
        stderr = "\n".join(
            part
            for part in (
                stderr_text.strip(),
                terminal_failure_text.strip(),
                auth_failure_text.strip(),
                log_warning_error_text,
                *protocol_errors,
            )
            if part
        )
        return subprocess.CompletedProcess(args, returncode, text, stderr)
    finally:
        if process is not None and process.poll() is None:
            _terminate_process(process)
        stdout_path.unlink(missing_ok=True)
        stderr_path.unlink(missing_ok=True)


def _run_interactive(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: int,
    start_dt: datetime,
    start_epoch: float,
    prompt_text: str,
) -> subprocess.CompletedProcess[str]:
    if os.name != "posix" or pty is None:
        return subprocess.CompletedProcess(
            args,
            1,
            "",
            "Antigravity interactive mode requires POSIX PTY support; use print mode on this platform.",
        )
    process: subprocess.Popen[bytes] | None = None
    master_fd: int | None = None
    interactive_closed = False
    captured_output = ""
    start_monotonic = time.monotonic()
    log_path: Path | None = None
    conversation_id = ""
    transcript: Path | None = None
    records: list[dict[str, Any]] = []
    latest_text = ""
    exit_requested = False
    seen_steps: set[tuple[Any, str]] = set()
    transcript_start_index = 0
    last_wait_percent = -1

    try:
        process, master_fd, log_path = _build_interactive_start_state(
            args,
            cwd=cwd,
            env=env,
            start_dt=start_dt,
        )
        while True:
            captured_output = _drain_pty(master_fd, captured_output)

            if not conversation_id:
                conversation_id = _conversation_id_from_log(log_path)
                if conversation_id:
                    transcript = _transcript_path(conversation_id)
                    _emit_progress("[Antigravity conversation]", conversation_id)
                    _emit_progress("[Antigravity transcript]", transcript)
                    if transcript and not _transcript_touched_for_run(transcript, start_epoch):
                        transcript_start_index = len(_load_transcript(transcript))
                elif _workspace_trust_prompt(captured_output):
                    _close_interactive(process, master_fd)
                    interactive_closed = True
                    return subprocess.CompletedProcess(
                        args, 1, "", f"Antigravity workspace trust required for {cwd}. "
                        "Run agy there manually or check trusted_roots."
                    )
                elif time.monotonic() - start_monotonic >= AGY_EARLY_FAILURE_CHECK_SECONDS:
                    terminal_failure_text = _log_terminal_failure(log_path)
                    login_failure_text = _log_login_failure(log_path)
                    if terminal_failure_text or login_failure_text:
                        _close_interactive(process, master_fd)
                        interactive_closed = True
                        log_warning_error_text = _format_log_warning_error_diagnostics(log_path)
                        return subprocess.CompletedProcess(
                            args,
                            1,
                            "",
                            "\n".join(
                                part
                                for part in (
                                    captured_output.strip(),
                                    terminal_failure_text,
                                    login_failure_text,
                                    log_warning_error_text,
                                )
                                if part
                            ),
                        )

            if transcript:
                if _transcript_touched_for_run(transcript, start_epoch):
                    records = _load_transcript(transcript)
                    seen_steps = _emit_transcript_progress(records, seen_steps)
                    latest_text = (
                        _latest_run_model_text(
                            records,
                            prompt_text,
                            start_epoch,
                            _path_mtime_epoch(transcript),
                            transcript_start_index,
                            transcript,
                            start_monotonic + timeout_seconds,
                        )
                        or latest_text
                    )
                if latest_text and not exit_requested:
                    if _request_interactive_exit(master_fd):
                        exit_requested = True
                        _emit_progress("[Antigravity exit]", "requested /quit after transcript output")
                        shutdown = time.monotonic() + AGY_SHUTDOWN_GRACE_SECONDS
                        while process.poll() is None and time.monotonic() < shutdown:
                            captured_output = _drain_pty(master_fd, captured_output)
                            time.sleep(0.1)
                        _close_interactive(process, master_fd)
                        interactive_closed = True
                        return subprocess.CompletedProcess(
                            args,
                            0,
                            latest_text,
                            "\n".join(
                                part
                                for part in (
                                    captured_output.strip(),
                                    _format_log_warning_error_diagnostics(log_path),
                                )
                                if part
                            ),
                        )
                elif not latest_text:
                    terminal_failure_text = _log_terminal_failure(log_path)
                    login_failure_text = _log_login_failure(log_path)
                    if terminal_failure_text or login_failure_text:
                        _close_interactive(process, master_fd)
                        interactive_closed = True
                        log_warning_error_text = _format_log_warning_error_diagnostics(log_path)
                        return subprocess.CompletedProcess(
                            args,
                            1,
                            "",
                            "\n".join(
                                part
                                for part in (
                                    captured_output.strip(),
                                    terminal_failure_text,
                                    login_failure_text,
                                    log_warning_error_text,
                                )
                                if part
                            ),
                        )

            if process.poll() is not None:
                captured_output = _drain_pty(master_fd, captured_output)
                if not conversation_id:
                    conversation_id = _conversation_id_from_log(log_path)
                if conversation_id and transcript is None:
                    transcript = _transcript_path(conversation_id)
                if transcript and _transcript_touched_for_run(transcript, start_epoch):
                    records = _load_transcript(transcript)
                    _emit_transcript_progress(records, seen_steps)
                    latest_text = (
                        _latest_run_model_text(
                            records,
                            prompt_text,
                            start_epoch,
                            _path_mtime_epoch(transcript),
                            transcript_start_index,
                            transcript,
                            start_monotonic + timeout_seconds,
                        )
                        or latest_text
                    )

                returncode = process.returncode or 0
                terminal_failure_text = _log_terminal_failure(log_path)
                login_failure_text = _log_login_failure(log_path) if not conversation_id else ""
                log_warning_error_text = _format_log_warning_error_diagnostics(log_path)
                classification_diagnostics = "\n".join(
                    part
                    for part in (
                        captured_output.strip(),
                        terminal_failure_text,
                        login_failure_text,
                    )
                    if part
                )
                diagnostics = "\n".join(
                    part
                    for part in (
                        captured_output.strip(),
                        terminal_failure_text,
                        login_failure_text,
                        log_warning_error_text,
                    )
                    if part
                )
                effective_returncode = returncode or (
                    1
                    if terminal_failure_text
                    or _is_auth_failure(classification_diagnostics, conversation_id, records)
                    else 0
                )
                text = latest_text or captured_output.strip()
                _close_interactive(process, master_fd)
                interactive_closed = True
                return subprocess.CompletedProcess(args, effective_returncode, text, diagnostics)

            last_wait_percent = _emit_wait_progress(
                time.monotonic(), start_monotonic, timeout_seconds, last_wait_percent
            )
            if time.monotonic() - start_monotonic >= timeout_seconds:
                captured_output = _drain_pty(master_fd, captured_output)
                _close_interactive(process, master_fd)
                interactive_closed = True
                raise subprocess.TimeoutExpired(
                    args,
                    timeout_seconds,
                    output=captured_output,
                    stderr="\n".join(
                        part
                        for part in (
                            latest_text,
                            _log_terminal_failure(log_path),
                            _log_login_failure(log_path),
                            _format_log_warning_error_diagnostics(log_path),
                        )
                        if part
                    ),
                )
            time.sleep(AGY_POLL_SECONDS)
    except _IncompleteResponse as exc:
        if process is not None and master_fd is not None:
            _close_interactive(process, master_fd)
        return subprocess.CompletedProcess(args, 1, "", str(exc))
    except BaseException:
        if not interactive_closed and process is not None and master_fd is not None:
            _close_interactive(process, master_fd)
        raise


def run_agy(
    prompt: str,
    timeout_seconds: int,
    project_root: Path,
    *,
    add_dirs: tuple[Path, ...] = (),
    output_normalizer: Callable[[str], str] | None = None,
    output_validator: Callable[[str], str] | None = None,
    mode: str = "",
    config_path: str | Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Invoke Antigravity CLI through configured print or interactive prompt mode."""
    prompt_text = str(prompt or "")
    if not prompt_text.strip():
        raise ValueError("prompt is required")

    config = _load_config(config_path)
    selected_mode = _normalize_mode(mode or _config_text(config, "mode", AGY_MODE_ENV_VAR, DEFAULT_MODE))
    model = _configured_agy_model(config)
    dangerously_skip_permissions = _config_bool(
        config, "dangerously_skip_permissions", AGY_DANGEROUS_SKIP_ENV_VAR, True
    )
    auth_retries = _config_int(
        config,
        "auth_retries",
        AGY_AUTH_RETRIES_ENV_VAR,
        DEFAULT_AGY_AUTH_RETRIES,
    )

    base_args, env_overrides = _base_command(config=config)
    resolved_exe = _resolve_executable(base_args[0])
    if not resolved_exe:
        raise FileNotFoundError(
            f"agy executable not found. {AGY_CMD_ENV_VAR}={os.getenv(AGY_CMD_ENV_VAR, '')!r}, "
            f"{AGY_CONFIG_ENV_VAR}={os.getenv(AGY_CONFIG_ENV_VAR, '')!r}, "
            f"config={_config_path(config_path)}, binary={base_args[0]!r}, "
            f"PATH={os.getenv('PATH', '')!r}. Set {AGY_CMD_ENV_VAR} or the config file's "
            "`command` field to the absolute Antigravity CLI path."
        )
    base_args[0] = resolved_exe

    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    # One execution budget covers startup probing and all opt-in auth retries.
    deadline = time.monotonic() + timeout_seconds
    help_text = _probe_help(base_args, project_root, env_overrides)
    print_timeout_override = _config_text(config, "print_timeout", AGY_PRINT_TIMEOUT_ENV_VAR)
    env = _agy_environment(env_overrides)
    last_result: subprocess.CompletedProcess[str] | None = None

    for attempt_index in range(auth_retries + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(base_args, timeout_seconds,
                                            stderr=last_result.stderr if last_result else None)
        start_dt = datetime.now()
        start_epoch = time.time()
        log_path = _agy_log_file(start_dt)
        command = _build_command(
            base_args,
            help_text=help_text,
            prompt=prompt_text,
            print_timeout=print_timeout_override or _duration_text(remaining),
            log_file=str(log_path),
            model=model,
            add_dirs=add_dirs,
            mode=selected_mode,
            dangerously_skip_permissions=dangerously_skip_permissions,
            cwd=project_root,
            trusted_roots=config.get("trusted_roots"),
        )

        if selected_mode == "print":
            result = _run_print(
                command,
                cwd=project_root,
                env=env,
                timeout_seconds=remaining,
                start_dt=start_dt,
                start_epoch=start_epoch,
                prompt_text=prompt_text,
            )
        else:
            result = _run_interactive(
                command,
                cwd=project_root.resolve(),
                env=env,
                timeout_seconds=remaining,
                start_dt=start_dt,
                start_epoch=start_epoch,
                prompt_text=prompt_text,
            )
        last_result = result

        validation_error = ""
        if result.returncode == 0:
            normalized_stdout = (
                output_normalizer(result.stdout)
                if output_normalizer
                else result.stdout.strip()
            )
            validation_error = output_validator(normalized_stdout) if output_validator else ""
            if normalized_stdout and not validation_error:
                return subprocess.CompletedProcess(command, 0, normalized_stdout, result.stderr)
        if _is_login_failure_result(result, log_path) and attempt_index < auth_retries:
            _emit_auth_retry_progress(attempt_index + 1, auth_retries)
            continue
        if result.returncode == 0 and validation_error:
            return subprocess.CompletedProcess(command, 1, "", validation_error)
        return result

    assert last_result is not None
    return last_result
