from __future__ import annotations

import importlib.util
import contextlib
import io
import json
import os
import subprocess
import tempfile
import textwrap
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import sys


ROOT = Path(__file__).resolve().parents[1]
SHARED_SCRIPTS = ROOT.parent / "common" / "scripts"


def _load_runner_module() -> tuple[object, object]:
    shared_path = str(SHARED_SCRIPTS)
    previous_path = list(sys.path)
    previous_advisory_common = sys.modules.get("advisory_common")
    if shared_path in sys.path:
        sys.path.remove(shared_path)
    sys.path.insert(0, shared_path)
    sys.modules.pop("advisory_common", None)
    try:
        spec = importlib.util.spec_from_file_location(
            "codex_agy_runner_under_test",
            SHARED_SCRIPTS / "agy_runner.py",
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not load Codex agy_runner test module")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        module.configure_platform(module.CODEX_AGY_PLATFORM)
        advisory_spec = importlib.util.spec_from_file_location(
            "advisory_common",
            SHARED_SCRIPTS / "advisory_common.py",
        )
        if advisory_spec is None or advisory_spec.loader is None:
            raise RuntimeError("Could not load advisory_common test module")
        advisory_module = importlib.util.module_from_spec(advisory_spec)
        sys.modules["advisory_common"] = advisory_module
        advisory_spec.loader.exec_module(advisory_module)
        return module, advisory_module
    finally:
        sys.path[:] = previous_path
        if previous_advisory_common is None:
            sys.modules.pop("advisory_common", None)
        else:
            sys.modules["advisory_common"] = previous_advisory_common


agy_runner, advisory_common = _load_runner_module()


class AgyRunnerTests(unittest.TestCase):
    def test_private_scratch_requires_explicit_session_scope(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            with patch.dict(os.environ, {"CODEX_AGY_TEMP_ROOT": tmp}):
                self.assertEqual(agy_runner._session_workspace([], project, None), str(project.resolve()))
                self.assertNotIn("CODEX_AGY_TEMP_ROOT", agy_runner._agy_environment({}))
                self.assertIsNone(agy_runner._session_workspace(["--add-dir", "/tmp"], project, None))
                root.chmod(0o755)
                self.assertIsNone(agy_runner._session_workspace([], project, None))
            with patch.dict(os.environ, {"CODEX_AGY_TEMP_ROOT": ""}):
                self.assertIsNone(agy_runner._session_workspace([], project, None))

    def test_index_warning_cannot_bind_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "cli.log"
            warning = "conversationsearch: oversized step: conversation=11111111-1111-1111-1111-111111111111\n"
            log.write_text(warning, encoding="utf-8")
            self.assertEqual(agy_runner._conversation_id_from_log(log), "")
            current = "22222222-2222-2222-2222-222222222222"
            log.write_text(warning + "Created conversation " + current, encoding="utf-8")
            self.assertEqual(agy_runner._conversation_id_from_log(log), current)

    def test_truncated_answer_uses_matching_full_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "transcript.jsonl"
            step = dict(step_index=4, source="MODEL", type="PLANNER_RESPONSE", status="DONE")
            compact = dict(step, content="a<truncated 1 bytes>c", truncated_fields=["content"])
            full = [dict(step, content="abc"), dict(step, step_index=5, content="unrelated")]
            path.with_name("transcript_full.jsonl").write_text(
                "\n".join(map(json.dumps, full)), encoding="utf-8"
            )
            self.assertEqual(agy_runner._latest_model_text([compact], transcript=path), "abc")

    def test_wrapped_workspace_trust_prompt(self) -> None:
        self.assertTrue(agy_runner._workspace_trust_prompt(
            "Do you \x1b[1mtrust\x1b[0m the con\r\ntents of this project?"
        ))

    def test_session_trust_is_scoped_to_interactive_cwd(self) -> None:
        cwd = Path.cwd().resolve()
        for mode in ("interactive", "print"):
            args = agy_runner._build_command(
                ["agy"], help_text="--settings --output-format", mode=mode,
                prompt="review", print_timeout="", log_file="", model="",
                cwd=cwd, trusted_roots=[str(cwd.parent)],
            )
            if mode == "interactive":
                self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"trustedWorkspaces": [str(cwd)]})
            else:
                self.assertNotIn("--settings", args)

    def test_session_trust_rejects_escapes_and_existing_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "project"
            root.mkdir()
            outside = root.with_name("project-other")
            outside.mkdir()
            link = root / "link"
            link.symlink_to(outside)
            for cwd, args in ((outside, []), (link, []), (root, ["--add-dir", str(link)]),
                              (root, ["--settings={}"])):
                self.assertIsNone(agy_runner._session_workspace(args, cwd, [str(root)]))

    def test_build_command_adds_default_model_and_workspace_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            extra_dir = root / "extra"
            extra_dir.mkdir()
            help_text = "\n".join(
                [
                    "--add-dir",
                    "--dangerously-skip-permissions",
                    "--log-file",
                    "--model",
                    "--print",
                    "--print-timeout",
                    "--output-format",
                ]
            )
            command = agy_runner._build_command(
                ["agy", "--model", "old-model", "-p", "old prompt"],
                help_text=help_text,
                prompt='line 1\nline "2"',
                print_timeout="1200s",
                log_file=str(root / "agy.log"),
                model=agy_runner.DEFAULT_AGY_MODEL,
                add_dirs=(extra_dir,),
            )

        self.assertIn("-p", command)
        self.assertIn("--print-timeout", command)
        self.assertIn("1200s", command)
        self.assertEqual(command[command.index("--model") + 1], agy_runner.DEFAULT_AGY_MODEL)
        self.assertEqual(command[command.index("--add-dir") + 1], str(extra_dir.resolve()))
        self.assertIn("--dangerously-skip-permissions", command)
        self.assertIn("--log-file", command)
        self.assertNotIn("old-model", command)
        self.assertEqual(command[-1], 'line 1\nline "2"')

    def test_build_command_uses_interactive_mode_without_print_timeout(self) -> None:
        command = agy_runner._build_command(
            ["agy", "--print", "old prompt"],
            help_text="--print-timeout\n--dangerously-skip-permissions\n--log-file\n-i, --prompt-interactive",
            prompt="prompt",
            mode="interactive",
            print_timeout="1200s",
            log_file="/tmp/agy.log",
            model=agy_runner.DEFAULT_AGY_MODEL,
        )

        self.assertIn("-i", command)
        self.assertNotIn("-p", command)
        self.assertNotIn("--print", command)
        self.assertNotIn("--print-timeout", command)
        self.assertEqual(command[-1], "prompt")

    def test_build_command_drops_unsupported_managed_flags(self) -> None:
        command = agy_runner._build_command(
            [
                "agy",
                "--dangerously-skip-permissions",
                "--print-timeout",
                "10s",
                "--add-dir",
                "/tmp/old-extra",
            ],
            help_text="--log-file\n-i, --prompt-interactive",
            prompt="prompt",
            mode="interactive",
            print_timeout="1200s",
            log_file="/tmp/agy.log",
            model=agy_runner.DEFAULT_AGY_MODEL,
        )

        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertNotIn("--print-timeout", command)
        self.assertNotIn("10s", command)
        self.assertNotIn("--add-dir", command)
        self.assertNotIn("/tmp/old-extra", command)
        self.assertIn("-i", command)

    def test_probe_help_uses_full_base_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            fake_cli = root / "fake_cli.py"
            fake_cli.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import sys

                    if sys.argv[1:] == ["run", "agy", "--help"]:
                        print("--model\\n--add-dir")
                    else:
                        print("wrong command")
                    """
                ),
                encoding="utf-8",
            )
            fake_cli.chmod(0o755)

            help_text = agy_runner._probe_help([sys.executable, str(fake_cli), "run", "agy"], root, {})

        self.assertIn("--model", help_text)
        self.assertIn("--add-dir", help_text)
        self.assertNotIn("wrong command", help_text)

    def test_default_mode_is_interactive(self) -> None:
        self.assertEqual(agy_runner.DEFAULT_MODE, "interactive")

    def test_default_model_is_gemini_neon_medium(self) -> None:
        self.assertEqual(agy_runner.DEFAULT_AGY_MODEL, "Gemini Neon (Medium)")
        self.assertIn(agy_runner.DEFAULT_AGY_MODEL, agy_runner.SUPPORTED_AGY_MODELS)
        with patch.dict(os.environ, {"CODEX_AGY_MODEL": ""}):
            self.assertEqual(agy_runner._configured_agy_model({}), "Gemini Neon (Medium)")

    def test_mode_can_be_loaded_from_config_or_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            config_path = Path(tmp_dir) / "agy_cli.json"
            config_path.write_text(
                json.dumps({"mode": "interactive", "command": "~/.local/bin/agy"}),
                encoding="utf-8",
            )

            config = agy_runner._load_config(config_path)
            self.assertEqual(agy_runner._normalize_mode(agy_runner._config_text(config, "mode")), "interactive")
            self.assertEqual(agy_runner._base_command(config=config)[0], ["~/.local/bin/agy"])

            with patch.dict(os.environ, {"CODEX_AGY_MODE": "print"}):
                self.assertEqual(
                    agy_runner._normalize_mode(
                        agy_runner._config_text(config, "mode", agy_runner.AGY_MODE_ENV_VAR)
                    ),
                    "print",
                )

    def test_config_int_can_be_loaded_from_config_or_env(self) -> None:
        self.assertEqual(
            agy_runner._config_int(
                {"auth_retries": "3"},
                "auth_retries",
                agy_runner.AGY_AUTH_RETRIES_ENV_VAR,
                agy_runner.DEFAULT_AGY_AUTH_RETRIES,
            ),
            3,
        )
        with patch.dict(os.environ, {"CODEX_AGY_AUTH_RETRIES": "2"}):
            self.assertEqual(
                agy_runner._config_int(
                    {"auth_retries": "3"},
                    "auth_retries",
                    agy_runner.AGY_AUTH_RETRIES_ENV_VAR,
                    agy_runner.DEFAULT_AGY_AUTH_RETRIES,
                ),
                2,
            )

    def test_configured_model_rejects_unsupported_values(self) -> None:
        with patch.dict(os.environ, {"CODEX_AGY_MODEL": "Gemini 3.5 Flash (Low)"}):
            with self.assertRaisesRegex(ValueError, "Unsupported Antigravity model"):
                agy_runner._configured_agy_model({})

    def test_configured_model_accepts_current_overrides(self) -> None:
        for model in ("Gemini Neon (XHigh)", "Claude Sonnet 5.5 (High)"):
            with self.subTest(model=model):
                with patch.dict(os.environ, {"CODEX_AGY_MODEL": ""}):
                    self.assertEqual(agy_runner._configured_agy_model({"model": model}), model)
                with patch.dict(os.environ, {"CODEX_AGY_MODEL": model}):
                    self.assertEqual(agy_runner._configured_agy_model({}), model)

    def test_configure_platform_refreshes_derived_globals(self) -> None:
        try:
            agy_runner.configure_platform(agy_runner.CLAUDE_CODE_AGY_PLATFORM)
            self.assertEqual(agy_runner.DEFAULT_MODE, "print")
            self.assertEqual(agy_runner.DEFAULT_CONFIG_PATH, "~/.claude/agy_cli.json")
            self.assertEqual(agy_runner.AGY_CMD_ENV_VAR, "CLAUDE_AGY_CMD")
            self.assertEqual(agy_runner.AGY_MODEL_ENV_VAR, "CLAUDE_AGY_MODEL")
            self.assertEqual(agy_runner.AGY_AUTH_RETRIES_ENV_VAR, "CLAUDE_AGY_AUTH_RETRIES")
            self.assertTrue(agy_runner.ENABLE_OUTPUT_FILE_ARGUMENT)

            agy_runner.configure_platform(agy_runner.CODEX_AGY_PLATFORM)
            self.assertEqual(agy_runner.DEFAULT_MODE, "interactive")
            self.assertEqual(agy_runner.DEFAULT_CONFIG_PATH, "~/.codex/agy_cli.json")
            self.assertEqual(agy_runner.AGY_CMD_ENV_VAR, "CODEX_AGY_CMD")
            self.assertEqual(agy_runner.AGY_MODEL_ENV_VAR, "CODEX_AGY_MODEL")
            self.assertEqual(agy_runner.AGY_AUTH_RETRIES_ENV_VAR, "CODEX_AGY_AUTH_RETRIES")
            self.assertFalse(agy_runner.ENABLE_OUTPUT_FILE_ARGUMENT)
        finally:
            agy_runner.configure_platform(agy_runner.CODEX_AGY_PLATFORM)

    def test_run_print_closes_after_terminal_success_when_cli_stays_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import json, time\n"
                "print(json.dumps({'event': 'result', 'result': "
                "{'status': 'SUCCESS', 'response': 'final answer'}}), flush=True)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            start = time.monotonic()
            with (
                patch.object(agy_runner, "AGY_SHUTDOWN_GRACE_SECONDS", 0.1),
                patch.object(agy_runner, "AGY_POLL_SECONDS", 0.02),
            ):
                result = agy_runner._run_print(
                    [str(fake_agy), "--log-file", str(root / "agy.log"), "-p", "prompt"],
                    cwd=root, env=os.environ.copy(), timeout_seconds=5,
                    start_dt=datetime.now(), start_epoch=time.time(), prompt_text="prompt",
                )
            self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "final answer")

    def test_run_print_returns_terminal_log_failure_after_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import pathlib
                    import sys
                    import json

                    args = sys.argv[1:]
                    log_path = pathlib.Path(args[args.index("--log-file") + 1])
                    log_path.write_text(
                        "Created conversation 33333333-3333-3333-3333-333333333333\\n"
                        "agent executor error: RESOURCE_EXHAUSTED: Individual quota reached\\n",
                        encoding="utf-8",
                    )
                    print(json.dumps({"event": "result", "result": {
                        "status": "ERROR", "response": "partial answer", "error": "RESOURCE_EXHAUSTED"
                    }}), flush=True)
                    """
                ),
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            log_path = root / "agy.log"

            result = agy_runner._run_print(
                [str(fake_agy), "--log-file", str(log_path), "-p", "prompt"],
                cwd=root,
                env=os.environ.copy(),
                timeout_seconds=5,
                start_dt=datetime.now(),
                start_epoch=time.time(),
                prompt_text="prompt",
            )

        self.assertEqual(result.returncode, 1)
        self.assertIn("RESOURCE_EXHAUSTED", result.stderr)

    def test_run_print_stops_early_on_login_failure_after_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import pathlib
                    import sys
                    import time

                    args = sys.argv[1:]
                    log_path = pathlib.Path(args[args.index("--log-file") + 1])
                    log_path.write_text(
                        "Created conversation 44444444-4444-4444-4444-444444444444\\n"
                        "W0611 01:27:23.377073 log_context.go:117] auth cache warning\\n"
                        "E0611 01:27:23.383676 log.go:398] "
                        "error getting token source: You are not logged into Antigravity.\\n",
                        encoding="utf-8",
                    )
                    time.sleep(30)
                    """
                ),
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            log_path = root / "agy.log"

            with (
                patch.object(agy_runner, "AGY_EARLY_FAILURE_CHECK_SECONDS", 0.1),
                patch.object(agy_runner, "AGY_POLL_SECONDS", 0.05),
                patch.dict(os.environ, {"HOME": str(root)}),
            ):
                result = agy_runner._run_print(
                    [str(fake_agy), "--log-file", str(log_path), "-p", "prompt"],
                    cwd=root,
                    env=os.environ.copy(),
                    timeout_seconds=5,
                    start_dt=datetime.now(),
                    start_epoch=time.time(),
                    prompt_text="prompt",
                )

        self.assertEqual(result.returncode, 1)
        self.assertIn("W0611", result.stderr)
        self.assertIn("E0611", result.stderr)
        self.assertIn("not logged into Antigravity", result.stderr)

    def test_log_warning_error_lines_extracts_antigravity_glog_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            log_path = Path(tmp_dir) / "agy.log"
            log_path.write_text(
                "\n".join(
                    [
                        "I0611 01:27:23.000000 info",
                        "W0611 01:27:23.377073 launchmanager.go:69] warning",
                        "E0611 01:27:23.383676 log.go:398] failure",
                    ]
                ),
                encoding="utf-8",
            )

            text = agy_runner._log_warning_error_lines(log_path)

        self.assertIn("W0611", text)
        self.assertIn("E0611", text)
        self.assertNotIn("I0611", text)

    def test_log_login_failure_detects_error_not_logged_into_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            log_path = Path(tmp_dir) / "agy.log"
            log_path.write_text(
                "W0611 01:27:23.377073 launchmanager.go:69] warning\n"
                "E0611 01:27:23.383676 log.go:398] "
                "error getting token source: You are not logged into Antigravity.\n",
                encoding="utf-8",
            )

            text = agy_runner._log_login_failure(log_path)

        self.assertIn("E0611", text)
        self.assertIn("not logged into Antigravity", text)

    def test_log_login_failure_ignores_recovered_auth_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            log_path = Path(tmp_dir) / "agy.log"
            log_path.write_text(
                "E0611 01:27:23.383676 log.go:398] "
                "error getting token source: You are not logged into Antigravity.\n"
                "I0611 01:27:24.907829 server_oauth.go:216] "
                "OAuth: authenticated successfully as user@example.com\n"
                "W0611 01:27:25.383676 log.go:398] unrelated warning\n",
                encoding="utf-8",
            )

            self.assertEqual(agy_runner._log_login_failure(log_path), "")
            self.assertEqual(agy_runner._log_auth_failure(log_path), "")
            self.assertEqual(
                agy_runner._log_warning_error_lines(log_path),
                "W0611 01:27:25.383676 log.go:398] unrelated warning",
            )

    def test_codex_login_failure_retries_five_times_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            with (
                patch.object(agy_runner, "_resolve_executable", return_value="/usr/local/bin/agy"),
                patch.object(agy_runner, "_probe_help", return_value="-i"),
                patch.object(agy_runner, "_agy_log_file", return_value=root / "missing.log"),
                patch.object(agy_runner, "_run_interactive", return_value=subprocess.CompletedProcess([], 1, "", "auth failed")) as launch,
                patch.object(agy_runner, "_is_login_failure_result", return_value=True),
                patch.dict(os.environ, {}, clear=True),
            ):
                result = agy_runner.run_agy("prompt", 10, root, config_path=root / "missing.json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(launch.call_count, 6)

    def test_codex_login_retries_can_be_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            with (
                patch.object(agy_runner, "_resolve_executable", return_value="/usr/local/bin/agy"),
                patch.object(agy_runner, "_probe_help", return_value="-i"),
                patch.object(agy_runner, "_agy_log_file", return_value=root / "missing.log"),
                patch.object(agy_runner, "_run_interactive", return_value=subprocess.CompletedProcess([], 1, "", "auth failed")) as launch,
                patch.object(agy_runner, "_is_login_failure_result", return_value=True),
                patch.dict(os.environ, {"CODEX_AGY_AUTH_RETRIES": "0"}, clear=True),
            ):
                result = agy_runner.run_agy("prompt", 10, root, config_path=root / "missing.json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(launch.call_count, 1)

    def test_opt_in_retries_share_remaining_execution_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            with (
                patch.object(agy_runner, "_resolve_executable", return_value="/usr/local/bin/agy"),
                patch.object(agy_runner, "_probe_help", return_value="--print-timeout\n--output-format"),
                patch.object(agy_runner, "_agy_log_file", return_value=root / "missing.log"),
                patch.object(agy_runner, "_run_print", side_effect=[subprocess.CompletedProcess([], 1, "", "auth failed"), subprocess.CompletedProcess([], 0, "review", "")]) as launch,
                patch.object(agy_runner, "_is_login_failure_result", side_effect=[True, False]),
                patch.object(agy_runner.time, "monotonic", side_effect=[100, 101, 107]),
                patch.dict(os.environ, {"CODEX_AGY_AUTH_RETRIES": "2"}, clear=True),
            ):
                result = agy_runner.run_agy("prompt", 10, root, mode="print", config_path=root / "missing.json")
        self.assertEqual(result.returncode, 0)
        self.assertEqual([c.kwargs["timeout_seconds"] for c in launch.call_args_list], [9, 3])
        command = launch.call_args_list[1].args[0]
        self.assertEqual(command[command.index("--print-timeout") + 1], "3s")

    def test_exhausted_budget_does_not_launch_another_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            with (
                patch.object(agy_runner, "_resolve_executable", return_value="/usr/local/bin/agy"),
                patch.object(agy_runner, "_probe_help", return_value="-i"),
                patch.object(agy_runner, "_agy_log_file", return_value=root / "missing.log"),
                patch.object(agy_runner, "_run_interactive", return_value=subprocess.CompletedProcess([], 1, "", "auth failed")) as launch,
                patch.object(agy_runner, "_is_login_failure_result", return_value=True),
                patch.object(agy_runner.time, "monotonic", side_effect=[100, 101, 111]),
                patch.dict(os.environ, {"CODEX_AGY_AUTH_RETRIES": "5"}, clear=True),
            ):
                with self.assertRaises(subprocess.TimeoutExpired):
                    agy_runner.run_agy("prompt", 10, root, config_path=root / "missing.json")
        self.assertEqual(launch.call_count, 1)

    def test_run_agy_retries_not_logged_in_log_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            logs = [root / "agy-first.log", root / "agy-second.log"]
            calls: list[list[str]] = []

            def fake_run_interactive(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                calls.append(command)
                log_path = Path(command[command.index("--log-file") + 1])
                if len(calls) == 1:
                    log_path.write_text(
                        "W0611 01:27:23.377073 launchmanager.go:69] warning\n"
                        "E0611 01:27:23.383676 log.go:398] "
                        "error getting token source: You are not logged into Antigravity.\n",
                        encoding="utf-8",
                    )
                    return subprocess.CompletedProcess(command, 1, "", "auth failed")
                log_path.write_text("", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "final advisory", "")

            progress = io.StringIO()
            with (
                patch.object(agy_runner, "_resolve_executable", return_value="/usr/local/bin/agy"),
                patch.object(agy_runner, "_probe_help", return_value="--log-file\n-i\n--model"),
                patch.object(agy_runner, "_agy_log_file", side_effect=logs),
                patch.object(agy_runner, "_run_interactive", side_effect=fake_run_interactive),
                patch.dict(os.environ, {}, clear=True),
                contextlib.redirect_stderr(progress),
            ):
                result = agy_runner.run_agy(
                    "prompt",
                    10,
                    root,
                    mode="interactive",
                    config_path=root / "missing-agy-config.json",
                )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "final advisory")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("W0611", progress.getvalue())
        self.assertNotIn("E0611", progress.getvalue())
        self.assertNotIn("not logged into Antigravity", progress.getvalue())
        self.assertIn("retry in progress (1/5)", progress.getvalue())

    def test_run_agy_does_not_retry_recovered_auth_log_noise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            log_path = root / "agy.log"
            calls: list[list[str]] = []

            def fake_run_interactive(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                calls.append(command)
                Path(command[command.index("--log-file") + 1]).write_text(
                    "E0611 01:27:23.383676 log.go:398] "
                    "error getting token source: You are not logged into Antigravity.\n"
                    "I0611 01:27:24.907829 server_oauth.go:216] "
                    "OAuth auth successfully as ixener@example.com\n"
                    "E0611 01:27:25.383676 log.go:398] "
                    "error getting token source: You are not logged into Antigravity.\n"
                    "I0611 01:27:26.310252 server.go:753] "
                    "Created conversation 11111111-1111-1111-1111-111111111111\n",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, "final advisory", "")

            with (
                patch.object(agy_runner, "_resolve_executable", return_value="/usr/local/bin/agy"),
                patch.object(agy_runner, "_probe_help", return_value="--log-file\n-i\n--model"),
                patch.object(agy_runner, "_agy_log_file", return_value=log_path),
                patch.object(agy_runner, "_run_interactive", side_effect=fake_run_interactive),
                patch.dict(os.environ, {"CODEX_AGY_AUTH_RETRIES": "5"}, clear=True),
            ):
                result = agy_runner.run_agy(
                    "prompt",
                    10,
                    root,
                    mode="interactive",
                    config_path=root / "missing-agy-config.json",
                )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "final advisory")
        self.assertEqual(len(calls), 1)

    def test_run_agy_keeps_valid_result_despite_stale_login_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            log_path = root / "agy.log"

            def fake_run_interactive(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                log_path.write_text(
                    "E0611 01:27:23.383676 log.go:398] "
                    "error getting token source: You are not logged into Antigravity.\n",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, "final advisory", "")

            with (
                patch.object(agy_runner, "_resolve_executable", return_value="/usr/local/bin/agy"),
                patch.object(agy_runner, "_probe_help", return_value="--log-file\n-i\n--model"),
                patch.object(agy_runner, "_agy_log_file", return_value=log_path),
                patch.object(agy_runner, "_run_interactive", side_effect=fake_run_interactive) as launch,
                patch.dict(os.environ, {}, clear=True),
            ):
                result = agy_runner.run_agy(
                    "prompt", 10, root, config_path=root / "missing-agy-config.json",
                    output_validator=lambda text: "" if text == "final advisory" else "invalid",
                )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "final advisory")
        self.assertEqual(launch.call_count, 1)

    def test_latest_model_text_reads_last_done_model_record(self) -> None:
        records = [
            {"source": "MODEL", "status": "STREAMING", "content": "draft"},
            {"source": "USER", "status": "DONE", "content": "prompt"},
            {"source": "MODEL", "status": "DONE", "content": "final"},
        ]

        self.assertEqual(agy_runner._latest_model_text(records), "final")

    def test_latest_model_text_waits_for_running_tool_records(self) -> None:
        records = [
            {"step_index": 0, "source": "USER_EXPLICIT", "status": "DONE", "content": "prompt"},
            {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "RUNNING"},
            {
                "step_index": 2,
                "source": "MODEL",
                "status": "DONE",
                "content": "I am waiting for the unit test task to complete.",
            },
        ]

        self.assertEqual(agy_runner._latest_model_text(records), "")

    def test_latest_model_text_accepts_final_after_running_tool_finishes(self) -> None:
        records = [
            {"step_index": 0, "source": "USER_EXPLICIT", "status": "DONE", "content": "prompt"},
            {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "RUNNING"},
            {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE"},
            {"step_index": 2, "source": "MODEL", "status": "DONE", "content": "final review"},
        ]

        self.assertEqual(agy_runner._latest_model_text(records), "final review")

    def test_latest_model_text_accepts_final_after_background_task_system_message(self) -> None:
        records = [
            {"step_index": 0, "source": "USER_EXPLICIT", "status": "DONE", "content": "prompt"},
            {"step_index": 16, "source": "MODEL", "type": "RUN_COMMAND", "status": "RUNNING"},
            {
                "step_index": 19,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": 'Task id "conversation/task-16" finished with result: OK',
            },
            {"step_index": 20, "source": "MODEL", "status": "DONE", "content": "final review"},
        ]

        self.assertEqual(agy_runner._latest_model_text(records), "final review")

    def test_latest_model_text_accepts_final_after_background_task_cancelled(self) -> None:
        records = [
            {"step_index": 20, "source": "MODEL", "type": "GENERIC", "status": "RUNNING"},
            {
                "step_index": 26, "source": "MODEL", "type": "GENERIC", "status": "DONE",
                "content": 'Created At: 2026-10-24T23:38:45+08:00\r\nTask "conversation/task-20" cancelled. \r\n',
            },
            {
                "step_index": 27, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "content": "final review",
            },
        ]
        self.assertFalse(agy_runner._has_running_records(records))
        self.assertEqual(agy_runner._latest_model_text(records), "final review")
        records[1].update(
            source="SYSTEM", type="SYSTEM_MESSAGE",
            content='Task id "conversation/task-20" was canceled with result: cancelled',
        )
        self.assertFalse(agy_runner._has_running_records(records))
        self.assertEqual(agy_runner._latest_model_text(records), "final review")

    def test_latest_run_model_text_ignores_tool_planner_records(self) -> None:
        start_epoch = datetime(2026, 5, 20, 0, 0, tzinfo=timezone.utc).timestamp()
        records = [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-05-20T00:00:01Z",
                "content": "prompt",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "view_file"}],
                "created_at": "2026-05-20T00:00:02Z",
                "content": "I will inspect files",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-05-20T00:00:03Z",
                "content": "final review",
            },
        ]

        self.assertEqual(
            agy_runner._latest_run_model_text(records, "prompt", start_epoch),
            "final review",
        )

    def test_latest_run_model_text_allows_reasonable_server_clock_skew(self) -> None:
        start_epoch = datetime(2026, 5, 20, 0, 5, tzinfo=timezone.utc).timestamp()
        records = [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-05-20T00:01:00Z",
                "content": "same prompt",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-05-20T00:01:10Z",
                "content": "current final",
            },
        ]

        self.assertEqual(
            agy_runner._latest_run_model_text(records, "same prompt", start_epoch),
            "current final",
        )

    def test_latest_run_model_text_rejects_recent_duplicate_when_transcript_is_stale(self) -> None:
        start_epoch = datetime(2026, 5, 20, 0, 5, tzinfo=timezone.utc).timestamp()
        records = [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-05-20T00:04:00Z",
                "content": "same prompt",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-05-20T00:04:20Z",
                "content": "previous final",
            },
        ]

        self.assertEqual(
            agy_runner._latest_run_model_text(
                records,
                "same prompt",
                start_epoch,
                transcript_epoch=start_epoch - 30,
            ),
            "",
        )

    def test_latest_run_model_text_ignores_records_before_current_run_baseline(self) -> None:
        start_epoch = datetime(2026, 5, 20, 0, 5, tzinfo=timezone.utc).timestamp()
        records = [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-05-20T00:04:00Z",
                "content": "same prompt",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-05-20T00:04:20Z",
                "content": "previous final",
            },
        ]

        self.assertEqual(
            agy_runner._latest_run_model_text(
                records,
                "same prompt",
                start_epoch,
                transcript_epoch=start_epoch,
                min_record_index=len(records),
            ),
            "",
        )

    def test_latest_run_model_text_rejects_stale_duplicate_prompt(self) -> None:
        start_epoch = datetime(2026, 5, 20, 0, 10, tzinfo=timezone.utc).timestamp()
        records = [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-05-19T23:50:00Z",
                "content": "same prompt",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-05-19T23:50:10Z",
                "content": "stale final",
            },
        ]

        self.assertEqual(
            agy_runner._latest_run_model_text(records, "same prompt", start_epoch),
            "",
        )

    def test_record_epoch_treats_naive_iso_timestamp_as_utc(self) -> None:
        self.assertEqual(
            agy_runner._record_epoch({"created_at": "2026-05-20T00:00:00"}),
            datetime(2026, 5, 20, 0, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_record_epoch_honors_explicit_timezone_offset(self) -> None:
        self.assertEqual(
            agy_runner._record_epoch({"created_at": "2026-05-20T08:00:00+08:00"}),
            datetime(2026, 5, 20, 0, 0, tzinfo=timezone.utc).timestamp(),
        )

    @unittest.skipIf(agy_runner.pty is None, "Requires POSIX PTY support")
    def test_run_interactive_reads_transcript_and_requests_quit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import json
                    import os
                    import pathlib
                    import select
                    import sys
                    import time

                    args = sys.argv[1:]
                    log_path = pathlib.Path(args[args.index("--log-file") + 1])
                    prompt = args[-1]
                    conversation_id = "11111111-1111-1111-1111-111111111111"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text(f"Created conversation {conversation_id}\\n", encoding="utf-8")

                    transcript_path = (
                        pathlib.Path(os.environ["HOME"])
                        / ".gemini"
                        / "antigravity-cli"
                        / "brain"
                        / conversation_id
                        / ".system_generated"
                        / "logs"
                        / "transcript.jsonl"
                    )
                    transcript_path.parent.mkdir(parents=True, exist_ok=True)
                    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    records = [
                        {
                            "step_index": 0,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "created_at": now,
                            "content": prompt,
                        },
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": now,
                            "content": "final review",
                        },
                    ]
                    transcript_path.write_text(
                        "\\n".join(json.dumps(record) for record in records) + "\\n",
                        encoding="utf-8",
                    )
                    deadline = time.time() + 3
                    while time.time() < deadline:
                        ready, _, _ = select.select([sys.stdin], [], [], 0.1)
                        if ready and "/quit" in sys.stdin.readline():
                            break
                    """
                ),
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            log_path = root / "agy.log"
            prompt = "prompt"
            env = os.environ.copy()
            env["HOME"] = str(root)
            start_dt = datetime.now()
            start_epoch = time.time()

            with patch.dict(os.environ, {"HOME": str(root)}):
                result = agy_runner._run_interactive(
                    [str(fake_agy), "--log-file", str(log_path), "-i", prompt],
                    cwd=root,
                    env=env,
                    timeout_seconds=5,
                    start_dt=start_dt,
                    start_epoch=start_epoch,
                    prompt_text=prompt,
                )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "final review")

    @unittest.skipIf(agy_runner.pty is None, "Requires POSIX PTY support")
    def test_run_interactive_closes_after_transcript_when_quit_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import json
                    import os
                    import pathlib
                    import sys
                    import time

                    args = sys.argv[1:]
                    log_path = pathlib.Path(args[args.index("--log-file") + 1])
                    prompt = args[-1]
                    conversation_id = "55555555-5555-5555-5555-555555555555"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text(f"Created conversation {conversation_id}\\n", encoding="utf-8")

                    transcript_path = (
                        pathlib.Path(os.environ["HOME"])
                        / ".gemini"
                        / "antigravity-cli"
                        / "brain"
                        / conversation_id
                        / ".system_generated"
                        / "logs"
                        / "transcript.jsonl"
                    )
                    transcript_path.parent.mkdir(parents=True, exist_ok=True)
                    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    records = [
                        {
                            "step_index": 0,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "created_at": now,
                            "content": prompt,
                        },
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": now,
                            "content": "final review",
                        },
                    ]
                    transcript_path.write_text(
                        "\\n".join(json.dumps(record) for record in records) + "\\n",
                        encoding="utf-8",
                    )
                    time.sleep(30)
                    """
                ),
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            log_path = root / "agy.log"
            prompt = "prompt"
            env = os.environ.copy()
            env["HOME"] = str(root)

            started = time.monotonic()
            with (
                patch.dict(os.environ, {"HOME": str(root)}),
                patch.object(agy_runner, "AGY_POLL_SECONDS", 0.05),
                patch.object(agy_runner, "AGY_SHUTDOWN_GRACE_SECONDS", 0.1),
            ):
                result = agy_runner._run_interactive(
                    [str(fake_agy), "--log-file", str(log_path), "-i", prompt],
                    cwd=root,
                    env=env,
                    timeout_seconds=10,
                    start_dt=datetime.now(),
                    start_epoch=time.time(),
                    prompt_text=prompt,
                )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "final review")
        self.assertLess(time.monotonic() - started, 5)

    @unittest.skipIf(agy_runner.pty is None, "Requires POSIX PTY support")
    def test_run_interactive_returns_terminal_log_failure_without_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import pathlib
                    import select
                    import sys
                    import time

                    args = sys.argv[1:]
                    log_path = pathlib.Path(args[args.index("--log-file") + 1])
                    conversation_id = "22222222-2222-2222-2222-222222222222"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text(f"Created conversation {conversation_id}\\n", encoding="utf-8")
                    time.sleep(0.2)
                    with log_path.open("a", encoding="utf-8") as handle:
                        handle.write("agent executor error: RESOURCE_EXHAUSTED: Individual quota reached\\n")
                    deadline = time.time() + 5
                    while time.time() < deadline:
                        ready, _, _ = select.select([sys.stdin], [], [], 0.1)
                        if ready and "/quit" in sys.stdin.readline():
                            break
                    """
                ),
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            log_path = root / "agy.log"
            env = os.environ.copy()
            env["HOME"] = str(root)

            started = time.monotonic()
            with (
                patch.dict(os.environ, {"HOME": str(root)}),
                patch.object(agy_runner, "AGY_POLL_SECONDS", 0.05),
                patch.object(agy_runner, "AGY_SHUTDOWN_GRACE_SECONDS", 0.1),
            ):
                result = agy_runner._run_interactive(
                    [str(fake_agy), "--log-file", str(log_path), "-i", "prompt"],
                    cwd=root,
                    env=env,
                    timeout_seconds=5,
                    start_dt=datetime.now(),
                    start_epoch=time.time(),
                    prompt_text="prompt",
                )

        self.assertEqual(result.returncode, 1)
        self.assertIn("RESOURCE_EXHAUSTED", result.stderr)
        self.assertLess(time.monotonic() - started, 5)

    def test_interactive_mode_reports_non_posix_platform(self) -> None:
        cwd = Path.cwd()
        with patch.object(agy_runner.os, "name", "nt"):
            result = agy_runner._run_interactive(
                ["agy", "-i", "prompt"],
                cwd=cwd,
                env=os.environ.copy(),
                timeout_seconds=1,
                start_dt=datetime.now(),
                start_epoch=time.time(),
                prompt_text="prompt",
            )

        self.assertEqual(result.returncode, 1)
        self.assertIn("POSIX PTY", result.stderr)

    @unittest.skipIf(agy_runner.pty is None, "Requires POSIX PTY support")
    def test_launch_interactive_cleans_up_when_set_blocking_fails(self) -> None:
        class FakeProcess:
            def __init__(self) -> None:
                self.terminated = False
                self.waited = False
                self.killed = False

            def poll(self) -> int | None:
                return 0 if self.terminated else None

            def terminate(self) -> None:
                self.terminated = True

            def wait(self, timeout: float | None = None) -> int:
                self.waited = True
                raise RuntimeError("wait failed")

            def kill(self) -> None:
                self.killed = True
                self.terminated = True

        master_fd, slave_fd = os.pipe()
        fake_process = FakeProcess()

        with (
            patch.object(agy_runner.pty, "openpty", return_value=(master_fd, slave_fd)),
            patch.object(agy_runner.subprocess, "Popen", return_value=fake_process),
            patch.object(agy_runner.os, "set_blocking", side_effect=OSError("boom")),
        ):
            with self.assertRaises(OSError):
                agy_runner._launch_interactive(["agy", "-i", "prompt"], Path.cwd(), os.environ.copy())

        self.assertTrue(fake_process.terminated)
        self.assertTrue(fake_process.waited)
        for fd in (master_fd, slave_fd):
            with self.assertRaises(OSError):
                os.fstat(fd)

    @unittest.skipIf(agy_runner.pty is None, "Requires POSIX PTY support")
    def test_interactive_start_state_closes_launch_when_log_setup_fails(self) -> None:
        class ExitedProcess:
            def poll(self) -> int:
                return 0

        master_fd, slave_fd = os.pipe()
        os.close(slave_fd)

        with (
            patch.object(agy_runner, "_launch_interactive", return_value=(ExitedProcess(), master_fd)),
            patch.object(agy_runner, "_interactive_log_path", side_effect=OSError("boom")),
        ):
            with self.assertRaises(OSError):
                agy_runner._build_interactive_start_state(
                    ["agy", "-i", "prompt"],
                    cwd=Path.cwd(),
                    env=os.environ.copy(),
                    start_dt=datetime.now(),
                )

        with self.assertRaises(OSError):
            os.fstat(master_fd)

    def test_close_interactive_closes_fd_when_poll_is_interrupted(self) -> None:
        class InterruptingProcess:
            def poll(self) -> int | None:
                raise KeyboardInterrupt()

        master_fd, slave_fd = os.pipe()
        os.close(slave_fd)

        agy_runner._close_interactive(InterruptingProcess(), master_fd)

        with self.assertRaises(OSError):
            os.fstat(master_fd)

    def test_loader_restores_advisory_common_module_cache(self) -> None:
        sentinel = types.ModuleType("advisory_common")
        previous = sys.modules.get("advisory_common")
        sys.modules["advisory_common"] = sentinel
        try:
            _module, loaded_common = _load_runner_module()
            self.assertIs(sys.modules["advisory_common"], sentinel)
            self.assertIsNot(loaded_common, sentinel)
        finally:
            if previous is None:
                sys.modules.pop("advisory_common", None)
            else:
                sys.modules["advisory_common"] = previous

    def test_auth_failure_detection_requires_no_transcript_state(self) -> None:
        self.assertTrue(
            agy_runner._is_auth_failure(
                "Authentication required. Error: authentication timed out.",
                "",
                [],
            )
        )
        self.assertFalse(
            agy_runner._is_auth_failure(
                "Authentication required.",
                "conversation-id",
                [],
            )
        )

    def test_log_auth_failure_reads_antigravity_login_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            log_path = Path(tmp_dir) / "agy.log"
            log_path.write_text(
                "Failed to get OAuth token: error getting token source: "
                "You are not logged into Antigravity.",
                encoding="utf-8",
            )

            self.assertIn("not logged", agy_runner._log_auth_failure(log_path))

    def test_log_terminal_failure_ignores_transient_login_noise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            log_path = Path(tmp_dir) / "agy.log"
            log_path.write_text(
                "Failed to get OAuth token: error getting token source: "
                "You are not logged into Antigravity.",
                encoding="utf-8",
            )
            self.assertEqual(agy_runner._log_terminal_failure(log_path), "")

            log_path.write_text(
                "agent executor error: RESOURCE_EXHAUSTED: Individual quota reached",
                encoding="utf-8",
            )
            self.assertIn("RESOURCE_EXHAUSTED", agy_runner._log_terminal_failure(log_path))

            log_path.write_text(
                "<USER_REQUEST>\nPlease review code handling RESOURCE_EXHAUSTED errors.\n</USER_REQUEST>",
                encoding="utf-8",
            )
            self.assertEqual(agy_runner._log_terminal_failure(log_path), "")

            log_path.write_text(
                "E0611 01:27:23.383676 log.go:398] RESOURCE_EXHAUSTED: Individual quota reached",
                encoding="utf-8",
            )
            self.assertIn("RESOURCE_EXHAUSTED", agy_runner._log_terminal_failure(log_path))

    def test_load_transcript_salvages_prior_records_before_partial_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "transcript.jsonl"
            path.write_text(
                json.dumps({"source": "MODEL", "status": "DONE", "content": "ok"})
                + "\n"
                + '{"source": "MODEL", "status"',
                encoding="utf-8",
            )

            records = agy_runner._load_transcript(path)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["content"], "ok")

    def test_shared_prompt_can_name_antigravity_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            project_root = Path(tmp_dir)
            prompt = advisory_common.build_prompt(
                project_root,
                "brief",
                [],
                lane="review",
                focus_root=project_root,
                role_line="role",
                output_contract="contract",
                runner_name="Antigravity CLI",
            )

        self.assertIn("inside Antigravity CLI", prompt)
        self.assertNotIn("inside Gemini CLI", prompt)


if __name__ == "__main__":
    unittest.main()
