# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the multiverse CLI helpers + click-runner smoke for commands.

Heavy-side-effect commands (eval, view, playground, harness_serve) are
exercised via --help / arg-validation paths only — they shell out to
subprocess and docker which we don't want to invoke in unit tests.
"""

from contextlib import contextmanager
from contextlib import nullcontext
import datetime
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import ANY
from unittest.mock import MagicMock
from unittest.mock import patch

from click.testing import CliRunner
from multiverse_cli import commands as multiverse_cli
from multiverse_cli import runtime as cli_runtime


@contextmanager
def _eval_settings_file(contents):
  with CliRunner().isolated_filesystem():
    path = Path(".env.eval")
    path.write_text(contents, encoding="utf-8")
    yield path


class TestDockerImageIdentity(unittest.TestCase):

  def _assert_real_launcher_interrupt(
      self, *, group_directed: bool, signum: int = signal.SIGINT
  ):
    child_code = textwrap.dedent("""
        import os
        import time
        from multiverse.benchmark.runner import _install_latched_termination_handlers
        from multiverse.benchmark.runner import _start_launcher_watchdog_from_environment

        _install_latched_termination_handlers()
        _start_launcher_watchdog_from_environment()
        print(f"CHILD_READY {os.getpid()}", flush=True)
        try:
          time.sleep(30)
        except KeyboardInterrupt:
          print("CHILD_CLEANUP", flush=True)
          time.sleep(0.15)
          os._exit(130)
        """)
    parent_code = textwrap.dedent(f"""
        import sys
        from multiverse_cli.commands import _run_evaluation_process

        outcome = _run_evaluation_process(
            [sys.executable, "-c", {child_code!r}], env=None
        )
        print("PARENT_RESULT", *outcome, flush=True)
        raise SystemExit(128 + outcome[1] if outcome[1] else outcome[0])
        """)
    process = subprocess.Popen(
        [sys.executable, "-c", parent_code],
        cwd=Path(__file__).resolve().parents[3],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    lines = []
    try:
      deadline = time.monotonic() + 10
      while time.monotonic() < deadline:
        readable, _, _ = select.select([process.stdout], [], [], 0.2)
        if not readable:
          continue
        line = process.stdout.readline()
        if not line:
          break
        lines.append(line)
        if "CHILD_READY" in line:
          break
      self.assertTrue(
          any("CHILD_READY" in line for line in lines), "".join(lines)
      )

      started = time.monotonic()
      if group_directed:
        os.killpg(process.pid, signum)
      else:
        os.kill(process.pid, signum)
      tail, _ = process.communicate(timeout=5)
      lines.append(tail)
      elapsed = time.monotonic() - started
    finally:
      if process.poll() is None:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)

    output = "".join(lines)
    self.assertLess(elapsed, 5, output)
    expected_exit_code = 128 + signum
    self.assertEqual(process.returncode, expected_exit_code, output)
    self.assertIn("CHILD_CLEANUP", output)
    self.assertIn(f"PARENT_RESULT 130 {signum}", output)

  def test_pid_directed_sigint_reaches_runner_and_finishes_cleanup(self):
    self._assert_real_launcher_interrupt(group_directed=False)

  def test_group_sigint_is_forwarded_once_to_detached_runner(self):
    self._assert_real_launcher_interrupt(group_directed=True)

  def test_pid_directed_term_and_hup_are_forwarded_to_runner(self):
    for signum in (signal.SIGTERM, signal.SIGHUP):
      with self.subTest(signum=signum):
        self._assert_real_launcher_interrupt(
            group_directed=False, signum=signum
        )

  def test_launcher_sigkill_triggers_runner_watchdog_cleanup(self):
    child_code = textwrap.dedent("""
        import os
        import time
        from multiverse.benchmark.runner import _install_latched_termination_handlers
        from multiverse.benchmark.runner import _start_launcher_watchdog_from_environment

        _install_latched_termination_handlers()
        _start_launcher_watchdog_from_environment()
        print(f"CHILD_READY {os.getpid()}", flush=True)
        try:
          time.sleep(30)
        except KeyboardInterrupt:
          print("CHILD_WATCHDOG_CLEANUP", flush=True)
          time.sleep(0.15)
          os._exit(130)
        """)
    parent_code = textwrap.dedent(f"""
        import sys
        from multiverse_cli.commands import _run_evaluation_process

        _run_evaluation_process(
            [sys.executable, "-c", {child_code!r}], env=None
        )
        """)
    process = subprocess.Popen(
        [sys.executable, "-c", parent_code],
        cwd=Path(__file__).resolve().parents[3],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    child_pid = None
    lines = []
    try:
      deadline = time.monotonic() + 10
      while time.monotonic() < deadline:
        readable, _, _ = select.select([process.stdout], [], [], 0.2)
        if not readable:
          continue
        line = process.stdout.readline()
        if not line:
          break
        lines.append(line)
        if line.startswith("CHILD_READY "):
          child_pid = int(line.split()[1])
          break
      self.assertIsNotNone(child_pid, "".join(lines))

      started = time.monotonic()
      os.kill(process.pid, signal.SIGKILL)
      tail, _ = process.communicate(timeout=5)
      lines.append(tail)
      elapsed = time.monotonic() - started
    finally:
      if process.poll() is None:
        process.kill()
        process.wait(timeout=5)
      if child_pid is not None:
        try:
          os.killpg(child_pid, signal.SIGKILL)
        except ProcessLookupError:
          pass

    output = "".join(lines)
    self.assertLess(elapsed, 5, output)
    self.assertEqual(process.returncode, -signal.SIGKILL, output)
    self.assertIn("CHILD_WATCHDOG_CLEANUP", output)

  @patch("multiverse_cli.commands.os.killpg")
  @patch("multiverse_cli.commands.subprocess.Popen")
  def test_eval_launcher_detaches_runner_and_forwards_sigint_once(
      self, popen, killpg
  ):
    process = MagicMock()
    wait_calls = 0

    def interrupt_wait_once():
      nonlocal wait_calls
      wait_calls += 1
      if wait_calls == 1:
        signal.raise_signal(signal.SIGINT)
      # A repeated signal after the first request is latched must not raise or
      # forward a second time.
      signal.raise_signal(signal.SIGINT)
      return 130

    process.wait.side_effect = interrupt_wait_once
    process.poll.return_value = None
    popen.return_value = process

    return_code, requested_signal = multiverse_cli._run_evaluation_process(
        ["python", "runner.py"], env={"TEST": "1"}
    )

    self.assertEqual(return_code, 130)
    self.assertEqual(requested_signal, signal.SIGINT)
    popen.assert_called_once()
    popen_args = popen.call_args
    self.assertEqual(popen_args.args[0], ["python", "runner.py"])
    self.assertTrue(popen_args.kwargs["start_new_session"])
    watchdog_fd = popen_args.kwargs["pass_fds"][0]
    self.assertEqual(
        popen_args.kwargs["env"]["MULTIVERSE_LAUNCHER_WATCHDOG_FD"],
        str(watchdog_fd),
    )
    self.assertEqual(popen_args.kwargs["env"]["TEST"], "1")
    killpg.assert_called_once_with(process.pid, signal.SIGINT)
    process.send_signal.assert_not_called()
    process.kill.assert_not_called()
    process.terminate.assert_not_called()

  @patch("multiverse_cli.commands.subprocess.Popen")
  def test_eval_launcher_hands_build_attestation_over_inherited_pipe(
      self, popen
  ):
    process = MagicMock(pid=7311)
    process.wait.return_value = 0
    expected = {
        "schema_version": 1,
        "evaluation_runtime_image_id": "sha256:" + "a" * 64,
        "harness_server_runtime_image_id": "sha256:" + "b" * 64,
        "cli_built_runtime_image_ids": {},
    }

    def read_attestation(_command, **kwargs):
      descriptor = int(kwargs["env"]["MULTIVERSE_RUNTIME_BUILD_ATTESTATION_FD"])
      self.assertIn(descriptor, kwargs["pass_fds"])
      payload = os.read(descriptor, 4096)
      self.assertEqual(json.loads(payload.decode("ascii")), expected)
      return process

    popen.side_effect = read_attestation

    return_code, requested_signal = multiverse_cli._run_evaluation_process(
        ["python", "runner.py"],
        env={"TEST": "1"},
        runtime_build_attestation=expected,
    )

    self.assertEqual(return_code, 0)
    self.assertIsNone(requested_signal)

  def test_eval_launcher_closes_all_pipes_when_attestation_write_stalls(self):
    created_descriptors = []
    real_pipe = os.pipe

    def tracked_pipe():
      descriptors = real_pipe()
      created_descriptors.extend(descriptors)
      return descriptors

    prior_handlers = {
        signum: signal.getsignal(signum)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    with (
        patch("multiverse_cli.commands.os.pipe", side_effect=tracked_pipe),
        patch("multiverse_cli.commands.os.write", return_value=0),
    ):
      with self.assertRaisesRegex(OSError, "made no progress"):
        multiverse_cli._run_evaluation_process(
            ["python", "runner.py"],
            env={"TEST": "1"},
            runtime_build_attestation={"schema_version": 1},
        )

    self.assertGreaterEqual(len(created_descriptors), 4)
    for descriptor in created_descriptors:
      with self.assertRaises(OSError):
        os.fstat(descriptor)
    self.assertEqual(
        {
            signum: signal.getsignal(signum)
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        },
        prior_handlers,
    )

  @patch("multiverse_cli.commands.os.killpg")
  @patch("multiverse_cli.commands.subprocess.Popen")
  def test_eval_launcher_latches_term_during_popen_setup(self, popen, killpg):
    process = MagicMock(pid=7312)
    process.wait.return_value = 143
    process.poll.return_value = None

    def start_after_term(*_args, **_kwargs):
      signal.raise_signal(signal.SIGTERM)
      return process

    popen.side_effect = start_after_term

    return_code, requested_signal = multiverse_cli._run_evaluation_process(
        ["python", "runner.py"], env={"TEST": "1"}
    )

    self.assertEqual(return_code, 143)
    self.assertEqual(requested_signal, signal.SIGTERM)
    killpg.assert_called_once_with(process.pid, signal.SIGTERM)

  @patch("multiverse_cli.commands.os.killpg")
  @patch("multiverse_cli.commands.subprocess.Popen")
  def test_eval_launcher_ignores_repeat_signal_during_forward_poll(
      self, popen, killpg
  ):
    process = MagicMock(pid=7313)
    wait_calls = 0

    def request_term_then_finish():
      nonlocal wait_calls
      wait_calls += 1
      if wait_calls == 1:
        signal.raise_signal(signal.SIGTERM)
      return 143

    def repeat_during_poll():
      signal.raise_signal(signal.SIGHUP)
      return None

    process.wait.side_effect = request_term_then_finish
    process.poll.side_effect = repeat_during_poll
    popen.return_value = process

    return_code, requested_signal = multiverse_cli._run_evaluation_process(
        ["python", "runner.py"], env=None
    )

    self.assertEqual(return_code, 143)
    self.assertEqual(requested_signal, signal.SIGTERM)
    killpg.assert_called_once_with(process.pid, signal.SIGTERM)

  @patch("multiverse_cli.commands.subprocess.Popen")
  def test_eval_launcher_latches_first_signal_during_finalization(self, popen):
    process = MagicMock(pid=7314)
    process.wait.return_value = 0
    popen.return_value = process
    real_close = os.close

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
      with self.subTest(signum=signum):
        close_calls = 0

        def signal_on_watchdog_writer_close(descriptor):
          nonlocal close_calls
          close_calls += 1
          if close_calls == 2:
            signal.raise_signal(signum)
          return real_close(descriptor)

        with patch(
            "multiverse_cli.commands.os.close",
            side_effect=signal_on_watchdog_writer_close,
        ):
          return_code, requested_signal = (
              multiverse_cli._run_evaluation_process(
                  ["python", "runner.py"], env=None
              )
          )

        self.assertEqual(return_code, 0)
        self.assertEqual(requested_signal, signum)

  def test_eval_exits_130_after_runner_finishes_interrupt_cleanup(self):
    with (
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ) as sync,
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit"),
        patch.object(
            multiverse_cli,
            "_build_docker_image",
            return_value="sha256:" + "e" * 64,
        ),
        patch.object(
            multiverse_cli,
            "_run_evaluation_process",
            return_value=(130, signal.SIGINT),
        ),
    ):
      result = CliRunner().invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--eval_name",
              "interrupt-test",
              "--agent_model",
              "gemini_3_1_pro_high",
          ],
      )

    self.assertEqual(result.exit_code, 130, result.output)
    sync.assert_called_once_with()

  def test_eval_no_sync_bypasses_only_host_sync(self):
    image_id = "sha256:" + "e" * 64
    with (
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed") as check_uv,
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit") as preflight,
        patch.object(
            multiverse_cli, "_build_docker_image", return_value=image_id
        ) as build,
        patch.object(multiverse_cli, "_sync_host_environment") as sync,
        patch.object(
            multiverse_cli, "_run_evaluation_process", return_value=(0, None)
        ) as run,
    ):
      result = CliRunner().invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--agent_model",
              "gemini_3_1_pro_high",
              "--settings",
              "ST",
              "--no_sync",
          ],
      )

    self.assertEqual(result.exit_code, 0, result.output)
    check_uv.assert_not_called()
    sync.assert_not_called()
    preflight.assert_called_once()
    build.assert_called_once()
    run.assert_called_once()

  def test_eval_rejects_force_and_force_score_together_before_build(self):
    result = CliRunner().invoke(
        multiverse_cli.cli,
        [
            "eval",
            "--agent_model",
            "gemini_3_1_pro_high",
            "--force",
            "--force_score",
        ],
    )

    self.assertEqual(result.exit_code, 2, result.output)
    self.assertIn("mutually exclusive", result.output)

  def test_force_help_requires_repeating_force_after_interrupted_wipe(self):
    result = CliRunner().invoke(multiverse_cli.cli, ["eval", "--help"])

    self.assertEqual(result.exit_code, 0, result.output)
    normalized = " ".join(result.output.split())
    self.assertIn("rerun the same --force command", normalized)
    self.assertIn("old results that survived", normalized)

  @patch("multiverse_cli.commands.subprocess.run")
  def test_build_returns_iidfile_identity(self, mock_run):
    image_id = "sha256:" + "a" * 64

    def write_iid(command, **kwargs):
      iid_path = command[command.index("--iidfile") + 1]
      with open(iid_path, "w", encoding="utf-8") as fh:
        fh.write(image_id + "\n")
      return MagicMock(returncode=0)

    mock_run.side_effect = write_iid

    resolved = multiverse_cli._build_docker_image(["-t", "mutable-tag", "."])

    self.assertEqual(resolved, image_id)
    command = mock_run.call_args.args[0]
    self.assertEqual(command[:3], ["docker", "build", "--iidfile"])
    self.assertIn("mutable-tag", command)

  @patch("multiverse_cli.commands.subprocess.run")
  def test_build_rejects_missing_iidfile(self, mock_run):
    mock_run.return_value = MagicMock(returncode=0)

    with self.assertRaisesRegex(RuntimeError, "did not write"):
      multiverse_cli._build_docker_image(["-t", "mutable-tag", "."])

  @patch("multiverse_cli.commands.subprocess.run")
  def test_inspect_returns_immutable_identity(self, mock_run):
    image_id = "sha256:" + "b" * 64
    mock_run.return_value = MagicMock(returncode=0, stdout=image_id + "\n")

    self.assertEqual(
        multiverse_cli._inspect_docker_image_id("some:tag"), image_id
    )

  @patch("multiverse_cli.commands.subprocess.run")
  def test_resolve_pulls_only_when_image_is_missing(self, mock_run):
    image_id = "sha256:" + "c" * 64
    mock_run.side_effect = [
        multiverse_cli.subprocess.CalledProcessError(
            1, ["docker", "image", "inspect"]
        ),
        MagicMock(returncode=0),
        MagicMock(returncode=0, stdout=image_id),
    ]

    self.assertEqual(
        multiverse_cli._resolve_docker_image_id("remote:tag"), image_id
    )
    self.assertEqual(
        mock_run.call_args_list[1].args[0], ["docker", "pull", "remote:tag"]
    )

  def test_rejects_mutable_or_malformed_reference(self):
    for value in ("some:tag", "sha256:short", "", "sha256:" + "G" * 64):
      with self.subTest(value=value):
        with self.assertRaisesRegex(RuntimeError, "immutable image ID"):
          multiverse_cli._require_docker_image_id(value, source="test")

  def test_eval_hands_captured_ids_to_runner(self):
    evaluator_id = "sha256:" + "e" * 64
    harness_id = "sha256:" + "f" * 64
    opencode_id = "sha256:" + "d" * 64
    runner = CliRunner()

    with (
        patch.dict(os.environ, {"OPENCODE_IMAGE": ""}),
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit"),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ),
        patch.object(
            multiverse_cli,
            "_build_docker_image",
            side_effect=[evaluator_id, harness_id, opencode_id],
        ) as build,
        patch.object(
            multiverse_cli, "_run_evaluation_process", return_value=(0, None)
        ) as run,
    ):
      result = runner.invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--eval_name",
              "identity-test",
              "--agent_model",
              "gemini_3_1_pro_high",
              "--harness",
              "opencode",
          ],
      )

    self.assertEqual(result.exit_code, 0, result.output)
    runner_call = run.call_args
    command = runner_call.args[0]
    self.assertEqual(
        command[:3],
        [sys.executable, "-m", "multiverse.benchmark.runner"],
    )
    self.assertEqual(command[command.index("--image_name") + 1], evaluator_id)
    self.assertEqual(
        runner_call.kwargs["env"]["MULTIVERSE_HARNESS_IMAGE"], harness_id
    )
    self.assertEqual(runner_call.kwargs["env"]["OPENCODE_IMAGE"], opencode_id)
    self.assertEqual(
        runner_call.kwargs["runtime_build_attestation"],
        {
            "schema_version": 1,
            "evaluation_runtime_image_id": evaluator_id,
            "harness_server_runtime_image_id": harness_id,
            "cli_built_runtime_image_ids": {"opencode": opencode_id},
        },
    )
    self.assertEqual(build.call_count, 3)
    self.assertEqual(
        build.call_args_list[0].args[0][:2],
        ["-f", "docker/eval.Dockerfile"],
    )
    self.assertEqual(
        build.call_args_list[1].args[0][:2],
        ["-f", "docker/harness.Dockerfile"],
    )
    self.assertEqual(
        build.call_args_list[2].args[0][:2],
        ["-f", "docker/opencode.Dockerfile"],
    )
    self.assertEqual(build.call_args_list[2].args[0][-1], "docker")
    for build_call in build.call_args_list[:2]:
      self.assertIn("CONTENT_TAR=content.tar", build_call.args[0])

  def test_eval_marks_configured_opencode_image_as_not_cli_built(self):
    evaluator_id = "sha256:" + "e" * 64
    harness_id = "sha256:" + "f" * 64
    prebuilt_id = "sha256:" + "d" * 64

    with (
        _eval_settings_file("OPENCODE_IMAGE=custom/opencode:1\n"),
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit"),
        patch.object(
            multiverse_cli,
            "_build_docker_image",
            side_effect=[evaluator_id, harness_id],
        ) as build,
        patch.object(
            multiverse_cli, "_resolve_docker_image_id", return_value=prebuilt_id
        ) as resolve,
        patch.object(multiverse_cli.subprocess, "run"),
        patch.object(
            multiverse_cli, "_run_evaluation_process", return_value=(0, None)
        ) as run,
    ):
      result = CliRunner().invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--eval_name",
              "prebuilt-identity-test",
              "--agent_model",
              "gemini_3_1_pro_high",
              "--harness",
              "opencode",
          ],
      )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(build.call_count, 2)
    resolve.assert_called_once_with("custom/opencode:1")
    self.assertEqual(
        run.call_args.kwargs["runtime_build_attestation"][
            "cli_built_runtime_image_ids"
        ],
        {},
    )

  def test_eval_forwards_explicit_vllm_profile_to_runner(self):
    evaluator_id = "sha256:" + "e" * 64
    runner = CliRunner()

    with (
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit"),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ),
        patch.object(
            multiverse_cli, "_build_docker_image", return_value=evaluator_id
        ),
        patch.object(
            multiverse_cli, "_run_evaluation_process", return_value=(0, None)
        ) as run,
    ):
      result = runner.invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--eval_name",
              "vllm-identity-test",
              "--agent_model",
              "vllm/CaseSensitive-Model",
              "--vllm_profile",
              "local",
          ],
      )

    self.assertEqual(result.exit_code, 0, result.output)
    command = run.call_args.args[0]
    self.assertEqual(command[command.index("--vllm_profile") + 1], "local")
    model_index = command.index("--agent_model") + 1
    self.assertEqual(command[model_index], "vllm/CaseSensitive-Model")
    # The address of the local profile goes with it, here the default one.
    self.assertEqual(command[command.index("--vllm_host") + 1], "127.0.0.1")
    self.assertEqual(command[command.index("--vllm_port") + 1], "8777")

  def _invoke_patched_eval(self, arguments, *, stub_model_check=False):
    """One `multiverse eval` call with every step that acts stubbed.

    Returns the result and the stubs by name. Nothing is built, synchronized
    or started, whatever the command line is. The check of the default
    settings starts nothing for an alias or a vLLM reference; a test that
    counts the steps stubs it as well.
    """
    evaluator_id = "sha256:" + "e" * 64
    with (
        patch.object(multiverse_cli, "_preflight_dataset_or_exit") as dataset,
        patch.object(multiverse_cli, "check_uv_installed") as check_uv,
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ) as content_tar,
        patch.object(multiverse_cli, "_preflight_samples_or_exit") as samples,
        (
            patch.object(
                multiverse_cli,
                "_check_default_settings_or_exit",
                return_value=None,
            )
            if stub_model_check
            else nullcontext()
        ) as model_check,
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ) as sync,
        patch.object(
            multiverse_cli, "_build_docker_image", return_value=evaluator_id
        ) as build,
        patch.object(
            multiverse_cli, "_run_evaluation_process", return_value=(0, None)
        ) as run,
    ):
      result = CliRunner().invoke(multiverse_cli.cli, ["eval", *arguments])
    stubs = {
        "dataset": dataset,
        "check_uv": check_uv,
        "content_tar": content_tar,
        "samples": samples,
        "model_check": model_check,
        "sync": sync,
        "build": build,
        "run": run,
    }
    return result, {
        name: stub for name, stub in stubs.items() if stub is not None
    }

  def _runner_commands(self, arguments):
    """The runner commands of one `multiverse eval` call, one per run."""
    result, stubs = self._invoke_patched_eval(arguments)

    self.assertEqual(result.exit_code, 0, result.output)
    return [call.args[0] for call in stubs["run"].call_args_list]

  def test_eval_forwards_verifier_votes_to_every_setting(self):
    for options, votes in (
        ([], "1"),
        (["--verifier_votes", "1"], "1"),
        (["--verifier_votes", "3", "--force_score"], "3"),
    ):
      with self.subTest(options=options):
        commands = self._runner_commands([
            "--eval_name",
            "vote-test",
            "--agent_model",
            "gemini_3_1_pro_high",
            *options,
        ])
        self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
        for command in commands:
          self.assertEqual(
              command[command.index("--verifier_votes") + 1], votes
          )

  def test_eval_forwards_its_output_folder_to_every_setting(self):
    for options, expected in (
        ([], None),
        (["--output", "relative-output"], os.path.abspath("relative-output")),
        (["--output=/data/multiverse"], "/data/multiverse"),
    ):
      with self.subTest(options=options):
        commands = self._runner_commands([
            "--eval_name",
            "output-test",
            "--agent_model",
            "gemini_3_1_pro_high",
            *options,
        ])
        self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
        for command in commands:
          if expected is None:
            self.assertNotIn("--output", command)
          else:
            self.assertEqual(command[command.index("--output") + 1], expected)

  def test_eval_rejects_invalid_verifier_votes_before_setup(self):
    for votes in ("0", "-1", "2", "5", "1.5"):
      with self.subTest(votes=votes):
        result, stubs = self._invoke_patched_eval(
            ["--agent_model", "gemini_3_1_pro_high", "--verifier_votes", votes]
        )
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn("Invalid value for '--verifier_votes'", result.output)
        stubs["dataset"].assert_not_called()
        stubs["run"].assert_not_called()

  def _assert_vllm_address(self, command, host, port):
    """The runner command names the address once, as two arguments."""
    self.assertEqual(command.count("--vllm_host"), 1, command)
    self.assertEqual(command.count("--vllm_port"), 1, command)
    self.assertEqual(command[command.index("--vllm_host") + 1], host)
    self.assertEqual(command[command.index("--vllm_port") + 1], port)

  def test_eval_without_a_vllm_profile_runs_every_setting_as_local(self):
    """A vLLM model with no --vllm_profile is the user's own endpoint."""
    for selection in (
        ["--agent_model", "vllm/served-model"],
        ["--agent_model", "vllm_qwen3_6_35b_a3b_fp8_a40"],
        [
            "--agent_model",
            "gemini_3_1_pro_high",
            "--verifier_model",
            "vllm/served-model",
        ],
        [
            "--agent_model",
            "gemini_3_1_pro_high",
            "--user_simulator_model",
            "vllm_qwen3_1_7b_e2e",
        ],
    ):
      with self.subTest(selection=selection):
        commands = self._runner_commands(
            ["--eval_name", "default-profile-test", *selection]
        )
        # One runner per task setting, each with the resolved profile.
        self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
        for command in commands:
          self.assertEqual(command.count("--vllm_profile"), 1)
          self.assertEqual(
              command[command.index("--vllm_profile") + 1], "local"
          )
          # No address is given: each runner gets the default one.
          self._assert_vllm_address(command, "127.0.0.1", "8777")

  def test_eval_hands_the_vllm_address_to_every_runner(self):
    """--vllm_host and --vllm_port reach the runner of each task setting."""
    cases = (
        (
            ["--vllm_host", "203.0.113.5", "--vllm_port", "31255"],
            ("203.0.113.5", "31255"),
        ),
        # Each option has its own default.
        (
            ["--vllm_host", "gpu-host.example.org"],
            ("gpu-host.example.org", "8777"),
        ),
        (["--vllm_port", "18777"], ("127.0.0.1", "18777")),
        # The default written out is the default.
        (
            ["--vllm_host", "127.0.0.1", "--vllm_port", "8777"],
            ("127.0.0.1", "8777"),
        ),
        (["--vllm_host", "::1"], ("::1", "8777")),
        (["--vllm_host", "[2001:db8::5]"], ("[2001:db8::5]", "8777")),
        # Surrounding spaces are not part of a host.
        (["--vllm_host", "  gpu-host  "], ("gpu-host", "8777")),
        # With the profile written out, the address goes with it as well.
        (
            ["--vllm_profile", "local", "--vllm_host", "10.0.0.5"],
            ("10.0.0.5", "8777"),
        ),
    )
    selections = (
        ["--agent_model", "vllm/served-model"],
        ["--agent_model", "vllm_qwen3_6_35b_a3b_fp8_a40"],
        [
            "--agent_model",
            "gemini_3_1_pro_high",
            "--verifier_model",
            "vllm/served-model",
        ],
        [
            "--agent_model",
            "gemini_3_1_pro_high",
            "--user_simulator_model",
            "vllm_qwen3_1_7b_e2e",
        ],
    )
    for address, (host, port) in cases:
      for selection in selections:
        with self.subTest(address=address, selection=selection):
          commands = self._runner_commands(
              ["--eval_name", "vllm-address-test", *selection, *address]
          )
          self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
          for command in commands:
            self.assertEqual(
                command[:3],
                [sys.executable, "-m", "multiverse.benchmark.runner"],
            )
            self.assertEqual(
                command[command.index("--vllm_profile") + 1], "local"
            )
            self._assert_vllm_address(command, host, port)

  def test_eval_address_builds_the_address_that_the_runner_freezes(self):
    """What the CLI hands over is what the evaluation package turns into the
    address of the run."""
    from multiverse.credentials.views import local_vllm_api_base

    for address, expected in (
        ([], "http://127.0.0.1:8777/v1"),
        (
            ["--vllm_host", "203.0.113.5", "--vllm_port", "31255"],
            "http://203.0.113.5:31255/v1",
        ),
        (["--vllm_host", "gpu-host"], "http://gpu-host:8777/v1"),
        (["--vllm_host", "::1"], "http://[::1]:8777/v1"),
        (["--vllm_host", "[::1]"], "http://[::1]:8777/v1"),
    ):
      with self.subTest(address=address):
        (command,) = self._runner_commands([
            "--eval_name",
            "vllm-address-test",
            "--settings",
            "ST",
            "--agent_model",
            "vllm/served-model",
            *address,
        ])
        self.assertEqual(
            local_vllm_api_base(
                command[command.index("--vllm_host") + 1],
                command[command.index("--vllm_port") + 1],
            ),
            expected,
        )

  def test_eval_uses_hosted_only_when_it_is_given(self):
    commands = self._runner_commands([
        "--eval_name",
        "hosted-profile-test",
        "--agent_model",
        "vllm/served-model",
        "--vllm_profile",
        "hosted",
    ])
    self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
    for command in commands:
      self.assertEqual(command[command.index("--vllm_profile") + 1], "hosted")
      # The hosted profile has its own endpoint setting: no address of the
      # user's own server is handed over.
      self.assertNotIn("--vllm_host", command)
      self.assertNotIn("--vllm_port", command)

  def test_eval_hands_no_vllm_address_over_for_the_hosted_profile(self):
    """An address given next to --vllm_profile hosted does not reach a run."""
    commands = self._runner_commands([
        "--eval_name",
        "hosted-profile-test",
        "--agent_model",
        "vllm/served-model",
        "--vllm_profile",
        "hosted",
        "--vllm_host",
        "203.0.113.5",
        "--vllm_port",
        "31255",
    ])
    self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
    for command in commands:
      self.assertEqual(command[command.index("--vllm_profile") + 1], "hosted")
      self.assertNotIn("--vllm_host", command)
      self.assertNotIn("--vllm_port", command)
      self.assertNotIn("203.0.113.5", command)
      self.assertNotIn("31255", command)

  def test_eval_without_a_vllm_model_forwards_no_profile(self):
    commands = self._runner_commands(
        ["--eval_name", "api-test", "--agent_model", "gemini_3_1_pro_high"]
    )
    self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
    for command in commands:
      self.assertNotIn("--vllm_profile", command)
      self.assertNotIn("--vllm_host", command)
      self.assertNotIn("--vllm_port", command)

  def test_eval_without_a_vllm_model_hands_no_vllm_address_over(self):
    """An address given without a vLLM model does not reach a run."""
    commands = self._runner_commands([
        "--eval_name",
        "api-test",
        "--agent_model",
        "gemini_3_1_pro_high",
        "--vllm_host",
        "203.0.113.5",
        "--vllm_port",
        "31255",
    ])
    self.assertEqual(len(commands), len(multiverse_cli._TASK_SETTINGS))
    for command in commands:
      self.assertNotIn("--vllm_profile", command)
      self.assertNotIn("--vllm_host", command)
      self.assertNotIn("--vllm_port", command)
      self.assertNotIn("203.0.113.5", command)
      self.assertNotIn("31255", command)

  def test_eval_refuses_a_vllm_address_that_is_not_a_host_and_a_port(self):
    """A URL, a host with a port, or a port that is no port is a usage error
    before anything is checked, built, synchronized or started."""
    host_message = (
        "Invalid value for '--vllm_host': a host name or an IP address,"
        " without a scheme, a port or a path; the port goes in --vllm_port"
    )
    cases = (
        ("--vllm_host=http://x", host_message),
        ("--vllm_host=http://203.0.113.5:8777/v1", host_message),
        ("--vllm_host=host:1", host_message),
        ("--vllm_host=beef:1", host_message),
        ("--vllm_host=10:8777", host_message),
        ("--vllm_host=203.0.113.5:8777", host_message),
        ("--vllm_host=[::1]:8777", host_message),
        ("--vllm_host=a/b", host_message),
        ("--vllm_host=user@h", host_message),
        ("--vllm_host=gpu host", host_message),
        ("--vllm_host=", host_message),
        ("--vllm_port=0", "Invalid value for '--vllm_port'"),
        ("--vllm_port=65536", "Invalid value for '--vllm_port'"),
        ("--vllm_port=http", "Invalid value for '--vllm_port'"),
        ("--vllm_port=8777/v1", "Invalid value for '--vllm_port'"),
    )
    selections = (
        ["--agent_model", "vllm/served-model"],
        # The options are checked as given, also where no run would use them.
        ["--agent_model", "gemini_3_1_pro_high"],
        ["--agent_model", "vllm/served-model", "--vllm_profile", "hosted"],
    )
    for option, message in cases:
      for selection in selections:
        with self.subTest(option=option, selection=selection):
          result, stubs = self._invoke_patched_eval(
              ["--eval_name", "vllm-address-test", *selection, option],
              stub_model_check=True,
          )
          self.assertEqual(result.exit_code, 2, result.output)
          self.assertIn(message, " ".join(result.output.split()))
          self.assertEqual(len(stubs), 8)
          for name, stub in stubs.items():
            self.assertEqual(stub.call_count, 0, name)

  def test_cli_vllm_defaults_match_the_evaluation_package(self):
    """The CLI cannot import the evaluation package at start, so its help
    text and defaults repeat three constants; they must not drift."""
    from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE
    from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_HOST
    from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_PORT
    from multiverse.credentials.views import local_vllm_api_base
    from multiverse.model_registry.model_config import DEFAULT_VLLM_PROFILE

    self.assertEqual(multiverse_cli._DEFAULT_VLLM_PROFILE, DEFAULT_VLLM_PROFILE)
    options = {option.name: option for option in multiverse_cli.eval.params}
    self.assertEqual(options["vllm_host"].default, DEFAULT_LOCAL_VLLM_HOST)
    self.assertEqual(options["vllm_port"].default, DEFAULT_LOCAL_VLLM_PORT)
    self.assertEqual(
        local_vllm_api_base(
            options["vllm_host"].default, options["vllm_port"].default
        ),
        DEFAULT_LOCAL_VLLM_BASE,
    )
    result = CliRunner().invoke(multiverse_cli.cli, ["eval", "--help"])
    self.assertEqual(result.exit_code, 0, result.output)
    help_text = " ".join(result.output.split())
    self.assertIn(f"[default: {DEFAULT_LOCAL_VLLM_HOST}]", help_text)
    self.assertIn(f"[default: {DEFAULT_LOCAL_VLLM_PORT};", help_text)
    self.assertIn(f"Default: {DEFAULT_VLLM_PROFILE}", help_text)
    self.assertIn(
        "your own vLLM server at --vllm_host and --vllm_port", help_text
    )
    # The `multiverse vllm_commands` help repeats the default port as well.
    commands_help = " ".join(
        CliRunner()
        .invoke(multiverse_cli.cli, ["vllm_commands", "--help"])
        .output.split()
    )
    self.assertIn(f"(default: {DEFAULT_LOCAL_VLLM_PORT})", commands_help)

  def _invoke_eval(self, extra_arguments, on_run=None):
    evaluator_id = "sha256:" + "e" * 64

    with (
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit"),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ),
        patch.object(
            multiverse_cli, "_build_docker_image", return_value=evaluator_id
        ),
        patch.object(
            multiverse_cli,
            "_run_evaluation_process",
            side_effect=on_run,
            return_value=(0, None),
        ) as run,
    ):
      result = CliRunner().invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--eval_name",
              "placement-test",
              "--agent_model",
              "gemini_3_1_pro_high",
              *extra_arguments,
          ],
      )

    self.assertEqual(result.exit_code, 0, result.output)
    return run.call_args.kwargs["env"]

  def test_eval_forwards_the_developer_instruction_placement(self):
    """The runner reads this variable and hands it to every container, so the
    worker-written harness files and the evaluator-composed prompts cannot
    disagree about where the developer instructions went."""
    environment = self._invoke_eval(
        ["--developer_instruction_placement", "user"]
    )

    self.assertEqual(
        environment["MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT"], "user"
    )

  def test_eval_ignores_shell_placement_and_preserves_the_callers_setting(self):
    key = "MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT"
    with _eval_settings_file(""), patch.dict(os.environ, {key: "user"}):
      self.assertNotIn(key, self._invoke_eval([]))
      self.assertEqual(os.environ[key], "user")

  def test_eval_forwards_the_limit_on_a_model_request(self):
    """multiverse.config reads this variable in the runner, which hands it to
    the evaluation container."""
    environment = self._invoke_eval(["--model_call_timeout_seconds", "1500"])

    self.assertEqual(
        environment["MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS"], "1500"
    )

  def test_eval_uses_flags_then_file_then_defaults(self):
    timeout = "MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS"
    placement = "MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT"
    shell = {timeout: "900", placement: "user", "MULTIVERSE_API_VERSION": "bad"}
    settings = (
        f"{timeout}=300\n{placement}=system\nMULTIVERSE_API_VERSION=v1.0.0\n"
    )
    with _eval_settings_file(settings) as path, patch.dict(os.environ, shell):
      self.assertEqual(self._invoke_eval([])[timeout], "300")
      with patch.object(
          multiverse_cli, "_check_default_settings_or_exit", return_value=None
      ) as check:

        def edit_during_preflight(*args, **kwargs):
          self.assertEqual(os.environ[timeout], "480")
          self.assertEqual(os.environ[placement], "system")
          path.write_text(f"{timeout}=720\n", encoding="utf-8")

        check.side_effect = edit_during_preflight
        snapshots = set()

        def check_container_settings(command, **kwargs):
          snapshot = Path(command[command.index("--eval_settings_file") + 1])
          snapshots.add(snapshot)
          self.assertIn(f"{timeout}=480\n", snapshot.read_text())
          self.assertIn(f"{placement}=system\n", snapshot.read_text())
          self.assertNotIn("API_KEY", snapshot.read_text())
          return 0, None

        environment = self._invoke_eval(
            ["--model_call_timeout_seconds", "480"],
            on_run=check_container_settings,
        )
        self.assertEqual(len(snapshots), 1)
        self.assertFalse(snapshots.pop().exists())
      self.assertEqual(environment[timeout], "480")
      self.assertEqual(environment[placement], "system")
      self.assertEqual(environment["MULTIVERSE_API_VERSION"], "v1.0.0")
      self.assertEqual(self._invoke_eval([])[timeout], "720")
      path.unlink()
      self.assertNotIn(timeout, self._invoke_eval([]))
      self.assertEqual(os.environ[timeout], "900")

  def test_private_or_generated_names_are_rejected_in_eval_settings(self):
    for key in (
        "OPENAI_API_KEY",
        "SLACK_WEBHOOK_URL",
        "MULTIVERSE_PROGRESS_FD",
    ):
      with self.subTest(key=key), _eval_settings_file(f"{key}=secret-marker"):
        result = CliRunner().invoke(multiverse_cli.cli, ["eval", "--help"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn(key, result.output)
        self.assertNotIn("secret-marker", result.output)

  def test_eval_rejects_a_limit_outside_the_allowed_range(self):
    for value in ("0", "3601", "12.5", "soon"):
      with self.subTest(value=value):
        result = CliRunner().invoke(
            multiverse_cli.cli,
            [
                "eval",
                "--agent_model",
                "gemini_3_1_pro_high",
                "--model_call_timeout_seconds",
                value,
            ],
        )

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("--model_call_timeout_seconds", result.output)

  def test_eval_rejects_an_unknown_developer_instruction_placement(self):
    result = CliRunner().invoke(
        multiverse_cli.cli,
        [
            "eval",
            "--agent_model",
            "gemini_3_1_pro_high",
            "--developer_instruction_placement",
            "sytsem",
        ],
    )

    self.assertNotEqual(result.exit_code, 0)
    self.assertIn("sytsem", result.output)

  def test_eval_respects_explicit_opencode_image(self):
    evaluator_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    opencode_id = "sha256:" + "c" * 64
    runner = CliRunner()

    with (
        _eval_settings_file("OPENCODE_IMAGE=registry/opencode:test\n"),
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value="content.tar"
        ),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit"),
        patch.object(
            multiverse_cli,
            "_build_docker_image",
            side_effect=[evaluator_id, harness_id],
        ) as build,
        patch.object(
            multiverse_cli,
            "_resolve_docker_image_id",
            return_value=opencode_id,
        ) as resolve,
        patch.object(
            multiverse_cli, "_run_evaluation_process", return_value=(0, None)
        ) as run,
    ):
      result = runner.invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--eval_name",
              "opencode-override-test",
              "--agent_model",
              "gemini_3_1_pro_high",
              "--harness",
              "opencode",
          ],
      )

    self.assertEqual(result.exit_code, 0, result.output)
    resolve.assert_called_once_with("registry/opencode:test")
    self.assertEqual(build.call_count, 2)
    self.assertEqual(run.call_args.kwargs["env"]["OPENCODE_IMAGE"], opencode_id)

  def test_runtime_dockerfiles_require_versioned_content_tar(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    for name in (
        "docker/eval.Dockerfile",
        "dev/dev.Dockerfile",
        "docker/harness.Dockerfile",
        "docker/playground.Dockerfile",
    ):
      with self.subTest(dockerfile=name):
        lines = [
            line.strip() for line in (root / name).read_text().splitlines()
        ]
        self.assertIn("ARG CONTENT_TAR", lines)
        self.assertFalse(
            any(line.startswith("ARG CONTENT_TAR=") for line in lines),
            f"{name} must not hide a content archive default",
        )

  def test_eval_image_uses_exact_openhands_dependency_overlay(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    dockerfile = (root / "docker/eval.Dockerfile").read_text()
    lock_path = root / "docker/openhands-requirements.lock"

    self.assertIn("RUN pip install 'uv==0.12.0'", dockerfile)
    self.assertIn(
        "COPY pyproject.toml uv.lock docker/openhands-requirements.lock ./",
        dockerfile,
    )
    self.assertIn(
        "RUN uv pip install --no-deps --requirement "
        "openhands-requirements.lock",
        dockerfile,
    )
    self.assertNotIn("uv pip install 'openhands-sdk", dockerfile)

    requirements = [
        line.strip()
        for line in lock_path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    self.assertGreater(len(requirements), 100)
    pins = {}
    for requirement in requirements:
      package_and_version = requirement.split(";", 1)[0].strip()
      self.assertEqual(
          package_and_version.count("=="),
          1,
          f"OpenHands overlay requirement is not exact: {requirement}",
      )
      package, version = package_and_version.split("==", 1)
      self.assertTrue(package and version, requirement)
      pins[package] = version

    self.assertEqual(
        {
            package: pins.get(package)
            for package in (
                "agent-client-protocol",
                "aiofile",
                "blake3",
                "caio",
                "cyclopts",
                "litellm",
                "lmnr",
                "openai",
                "openhands-agent-server",
                "openhands-sdk",
                "openhands-workspace",
            )
        },
        {
            "agent-client-protocol": "0.11.1",
            "aiofile": "3.11.1",
            "blake3": "1.0.9",
            "caio": "0.9.25",
            "cyclopts": "4.22.3",
            "litellm": "1.94.0",
            "lmnr": "0.7.59",
            "openai": "2.51.0",
            "openhands-agent-server": "1.40.1",
            "openhands-sdk": "1.40.1",
            "openhands-workspace": "1.40.1",
        },
    )

  def test_every_uv_sync_dockerfile_pins_the_installer(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    dockerfiles = sorted(
        [*(root / "docker").glob("*.Dockerfile"), root / "dev/dev.Dockerfile"]
    )
    sync_dockerfiles = [
        path for path in dockerfiles if "RUN uv sync" in path.read_text()
    ]

    self.assertEqual(
        [path.name for path in sync_dockerfiles],
        [
            "dev.Dockerfile",
            "eval.Dockerfile",
            "harness.Dockerfile",
            "playground.Dockerfile",
        ],
    )
    for path in sync_dockerfiles:
      with self.subTest(dockerfile=path.name):
        dockerfile = path.read_text()
        self.assertEqual(dockerfile.count("pip install 'uv==0.12.0'"), 1)
        self.assertNotIn("pip install uv", dockerfile)

  def test_hermes_image_uses_exact_dependency_closure(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    dockerfile = (root / "docker/hermes.Dockerfile").read_text()
    lock_path = root / "docker/hermes-requirements.lock"

    self.assertIn(
        "COPY docker/hermes-requirements.lock /tmp/hermes-requirements.lock",
        dockerfile,
    )
    self.assertIn(
        "python -m pip install --no-cache-dir 'pip==24.2'", dockerfile
    )
    self.assertIn(
        "python -m pip install --no-cache-dir --no-deps \\\n"
        "      --requirement /tmp/hermes-requirements.lock",
        dockerfile,
    )
    self.assertIn("python -m pip check", dockerfile)
    self.assertNotIn(
        'RUN pip install --no-cache-dir \\\n    "hermes-agent[mcp,acp] @',
        dockerfile,
    )

    requirements = [
        line.strip()
        for line in lock_path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    self.assertEqual(len(requirements), 66)
    self.assertEqual(len(requirements), len(set(requirements)))
    for requirement in requirements:
      self.assertFalse(requirement.startswith("-"), requirement)
      self.assertNotIn("${", requirement)
      self.assertNotIn("file:", requirement)

    direct_requirements = [line for line in requirements if " @ " in line]
    self.assertEqual(
        direct_requirements,
        [
            "hermes-agent[mcp,acp] @ "
            "git+https://github.com/NousResearch/hermes-agent.git@"
            "023149f665bc2dc87dc200a6d3ce6fb091a2076b"
        ],
    )

    pins = {}
    for requirement in requirements:
      if " @ " in requirement:
        continue
      self.assertEqual(
          requirement.count("=="),
          1,
          f"Hermes runtime requirement is not exact: {requirement}",
      )
      package, version = requirement.split("==", 1)
      self.assertTrue(package and version, requirement)
      self.assertEqual(package, package.lower().replace("_", "-"))
      pins[package] = version

    self.assertEqual(
        {
            package: pins.get(package)
            for package in (
                "cffi",
                "cryptography",
                "fastapi",
                "uvicorn",
                "websockets",
            )
        },
        {
            "cffi": "2.1.0",
            "cryptography": "49.0.0",
            "fastapi": "0.140.13",
            "uvicorn": "0.52.0",
            "websockets": "16.1.1",
        },
    )

  def test_dockerfiles_live_under_the_docker_and_dev_directories(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    expected = {
        "eval.Dockerfile",
        "harness.Dockerfile",
        "hermes.Dockerfile",
        "openclaw.Dockerfile",
        "openclaw-boundary.Dockerfile",
        "openclaw-sandbox.Dockerfile",
        "opencode.Dockerfile",
        "playground.Dockerfile",
        "vllm-cpu-test.Dockerfile",
        "vllm.Dockerfile",
    }

    self.assertEqual(
        {path.name for path in (root / "docker").glob("*.Dockerfile")},
        expected,
    )
    self.assertEqual(
        [path.name for path in (root / "dev").glob("*.Dockerfile")],
        ["dev.Dockerfile"],
    )
    self.assertEqual(list(root.glob("Dockerfile*")), [])

  def test_openclaw_boundary_image_copies_every_rest_gate_import(self):
    """`rest_gate.py` is the boundary image's entrypoint; every module it
    imports (transitively) from the MultiVerse tree must be copied in, or the
    image fails at import time before serving a single request."""
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    dockerfile = (root / "docker/openclaw-boundary.Dockerfile").read_text()
    self.assertIn("COPY multiverse/harnesses/openclaw/policy.py", dockerfile)
    self.assertIn(
        "COPY multiverse/harnesses/openclaw/projection.py", dockerfile
    )
    self.assertIn("COPY multiverse/tool_server/filesystem.py", dockerfile)

  def test_opencode_image_build_attests_source_and_runtime_inputs(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    dockerfile = (root / "docker/opencode.Dockerfile").read_text()
    runtime_patch = (
        root / "docker/patches/opencode/opencode-stream-http-status.patch"
    ).read_text()
    target_patch = (
        root / "docker/patches/opencode/opencode-exact-build-target.patch"
    ).read_text()
    retry_patch_path = (
        root / "docker/patches/opencode/opencode-bounded-retry-terminal.patch"
    )
    retry_patch = retry_patch_path.read_text()
    terminal_finish_patch_path = (
        root / "docker/patches/opencode/opencode-terminal-finish-evidence.patch"
    )
    terminal_finish_patch = terminal_finish_patch_path.read_text()

    self.assertIn(
        "oven/bun@sha256:4de475389889577f346c636f956b42a5c31501b654664e9ae5726f94d7bb5349",
        dockerfile,
    )
    self.assertIn(
        "OPENCODE_SOURCE_REV=4d8ac17c263c0e58fb99c25cc636684dffb45a50",
        dockerfile,
    )
    self.assertIn("RUN echo '{}' > /tmp/models-dev-api.json", dockerfile)
    self.assertIn("OPENCODE_DISABLE_MODELS_FETCH=true", dockerfile)
    self.assertNotIn("models_snapshot", dockerfile)
    self.assertNotIn("MODELS_DEV_SOURCE_REV", dockerfile)
    self.assertNotIn("bun run script/build.ts", dockerfile)
    self.assertIn(
        "FROM ghcr.io/anomalyco/opencode@sha256:27dbced5ab6a815631a620e55c49e74d826b399da37f044385453e28df1852ed",
        dockerfile,
    )
    self.assertIn("ARG TARGETARCH", dockerfile)
    self.assertIn(
        'amd64) opencode_target="opencode-linux-x64-baseline-musl"',
        dockerfile,
    )
    self.assertIn(
        'arm64) opencode_target="opencode-linux-arm64-musl"',
        dockerfile,
    )
    self.assertIn("unsupported OpenCode TARGETARCH", dockerfile)
    self.assertIn('--target="${opencode_target}" --skip-install', dockerfile)
    self.assertIn("/tmp/multiverse-opencode", dockerfile)
    self.assertNotIn(
        "/src/opencode/packages/opencode/dist/"
        "opencode-linux-x64-baseline-musl/bin/opencode",
        dockerfile,
    )
    self.assertIn("registries remain external inputs", dockerfile)
    self.assertNotIn("fully reproducible output", dockerfile)
    self.assertNotIn("--skip-embed-web-ui", dockerfile)
    self.assertIn(
        "20ca5b0995a990bb9346bc24de84e5f3204692e997e0fd5ccd19abbd31675e13",
        dockerfile,
    )
    self.assertIn(
        "48fb8dcde71bb89eff01ff406154f38aa99529b666da11c711d4a52bd8d6390d",
        dockerfile,
    )
    retry_digest = hashlib.sha256(retry_patch_path.read_bytes()).hexdigest()
    self.assertEqual(
        retry_digest,
        "9ecd958f35312ec80e7e14c9aa1b23c7470554a566bd97de7a6f037fc5de9ef7",
    )
    self.assertIn(retry_digest, dockerfile)
    terminal_finish_digest = hashlib.sha256(
        terminal_finish_patch_path.read_bytes()
    ).hexdigest()
    self.assertEqual(
        terminal_finish_digest,
        "1bcb2b6b2e534ec0c7e4d63db1ac89773879bed28c3abd6a315507f437af8e61",
    )
    self.assertIn(terminal_finish_digest, dockerfile)
    self.assertIn(
        'finishReason !== "error" && finishReason !== "unknown"',
        terminal_finish_patch,
    )
    self.assertIn("terminal error finish reasons", dockerfile)
    self.assertIn("RETRY_MAX_ATTEMPTS = 10", retry_patch)
    self.assertIn("meta.attempt >= RETRY_MAX_ATTEMPTS", retry_patch)
    self.assertIn("wait > RETRY_MAX_DELAY_NO_HEADERS", retry_patch)
    self.assertIn("retryBackoffError = undefined", retry_patch)
    self.assertIn("retryBackoffError = info.error", retry_patch)
    self.assertIn("const backoffError = retryBackoffError", retry_patch)
    self.assertIn("Effect.catch(halt)", retry_patch)
    self.assertIn("Effect.onInterrupt", retry_patch)
    self.assertIn("record aborts during retry backoff", dockerfile)
    self.assertIn("policy permits success on the tenth", retry_patch)
    self.assertIn(
        "policy uses all ten attempts with empty response headers", retry_patch
    )
    self.assertIn(
        "policy uses all ten attempts with unrelated response headers",
        retry_patch,
    )
    self.assertIn("caps empty and unrelated response headers", dockerfile)
    self.assertIn(
        "do not retain stale errors during an active retry", dockerfile
    )
    self.assertIn("statusCode?: number", runtime_patch)
    self.assertIn("streamStatusCode(body.code)", runtime_patch)
    self.assertIn("--target=", target_patch)
    self.assertIn("targets.length !== 1", target_patch)
    # The reviewed snapshot above is baked in at build time only; without
    # this, the runtime binary still live-fetches models.dev/api.json
    # whenever the container has network access, silently overriding the
    # attested catalog with unreviewed, mutable data.
    runtime_stage = dockerfile.split(
        "FROM ghcr.io/anomalyco/opencode@sha256:"
        "27dbced5ab6a815631a620e55c49e74d826b399da37f044385453e28df1852ed"
    )[1]
    self.assertIn("ENV OPENCODE_DISABLE_MODELS_FETCH=true", runtime_stage)

  def test_openclaw_recipe_pins_public_source_and_vendored_patch(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    dockerfile = (root / "docker/openclaw.Dockerfile").read_text(
        encoding="utf-8"
    )
    base_patch = root / "docker/patches/openclaw/openclaw-runtime-base.patch"
    forced_sandbox_patch = (
        root
        / "docker/patches/openclaw/openclaw-forced-sandbox-no-python-node.patch"
    )
    terminal_patch = (
        root / "docker/patches/openclaw/openclaw-terminal-outcomes.patch"
    )
    structured_terminal_fix_patch = (
        root / "docker/patches/openclaw/openclaw-structured-terminal-fix.patch"
    )
    forced_sandbox_terminal_patch = (
        root / "docker/patches/openclaw/openclaw-forced-sandbox-terminal.patch"
    )
    reasoning_patch = (
        root / "docker/patches/openclaw/openclaw-google-native-reasoning.patch"
    )
    timeout_guidance_patch = (
        root / "docker/patches/openclaw/openclaw-timeout-guidance.patch"
    )
    compaction_patch = (
        root / "docker/patches/openclaw/openclaw-compaction-reasoning.patch"
    )
    accounting_patch = (
        root / "docker/patches/openclaw/openclaw-model-call-accounting.patch"
    )
    regional_strict_patch = (
        root / "docker/patches/openclaw/openclaw-regional-openai-strict.patch"
    )
    no_vertex_providers_patch = (
        root / "docker/patches/openclaw/openclaw-no-vertex-providers.patch"
    )
    gateway_policy_patch = (
        root / "docker/patches/openclaw/openclaw-gemini-3-8-flash.patch"
    )
    gateway_policy_digest = hashlib.sha256(
        gateway_policy_patch.read_bytes()
    ).hexdigest()
    self.assertEqual(
        gateway_policy_digest,
        "725c1199986b0706f24d6fd82c0dfdbe01fa134336891e37e4c2a189fafeff90",
    )
    self.assertIn(gateway_policy_digest, dockerfile)
    self.assertEqual(
        hashlib.sha256(base_patch.read_bytes()).hexdigest(),
        "e9468d771f1ff0279f08424403bddd204740bf22931ee1f2cbdd3536e19ae453",
    )
    self.assertEqual(
        hashlib.sha256(forced_sandbox_patch.read_bytes()).hexdigest(),
        "e02475680138b01d903420280a0ced1e975ef5ca18e17466bdbb36456d87ea12",
    )
    self.assertEqual(
        hashlib.sha256(terminal_patch.read_bytes()).hexdigest(),
        "57ce772f2d7d2bd8349b03da03239f62a90ee65396b2a4a23e56c0d6e775bf8f",
    )
    structured_terminal_fix_digest = hashlib.sha256(
        structured_terminal_fix_patch.read_bytes()
    ).hexdigest()
    self.assertEqual(
        structured_terminal_fix_digest,
        "9ce6e4a214726003c2e04aaab5a71cfa88f8471125fd2ac42daf83f53033b1b9",
    )
    self.assertIn(structured_terminal_fix_digest, dockerfile)
    forced_sandbox_terminal_digest = hashlib.sha256(
        forced_sandbox_terminal_patch.read_bytes()
    ).hexdigest()
    self.assertEqual(
        forced_sandbox_terminal_digest,
        "2a19715e108a17d5cad05b4b5fdd2c8afffbe3a47dece08c819c64a5c1632811",
    )
    self.assertIn(forced_sandbox_terminal_digest, dockerfile)
    base_patch_text = base_patch.read_text(encoding="utf-8")
    self.assertIn("SAFE_GATE_REJECTION_CODES", base_patch_text)
    self.assertIn("reason ${reasonCode} state ${state}", base_patch_text)
    self.assertNotIn("String(result.body.detail)", base_patch_text)
    terminal_patch_text = terminal_patch.read_text(encoding="utf-8")
    self.assertIn("incompleteAssistantTurnTerminal", terminal_patch_text)
    self.assertIn("provider_failure_unclassified", terminal_patch_text)
    self.assertIn("boundedDiagnosticToken", terminal_patch_text)
    structured_terminal_fix_text = structured_terminal_fix_patch.read_text(
        encoding="utf-8"
    )
    self.assertIn(
        'providerStopReason === "refusal" || providerStopReason ==='
        ' "sensitive"',
        structured_terminal_fix_text,
    )
    self.assertIn(
        'meta.aborted === true && (!terminal || terminal.kind === "success")',
        structured_terminal_fix_text,
    )
    self.assertIn(
        'responseText: finalAssistantVisibleText ?? ""',
        structured_terminal_fix_text,
    )
    self.assertIn(
        'params.responseText.trim() === ""', structured_terminal_fix_text
    )
    self.assertIn(
        '"preserves %s and ends the agent after one model attempt"',
        structured_terminal_fix_text,
    )
    forced_sandbox_terminal_text = forced_sandbox_terminal_patch.read_text(
        encoding="utf-8"
    )
    self.assertIn(
        "forced_sandbox_cleanup_unproven", forced_sandbox_terminal_text
    )
    self.assertIn(
        "getForcedSandboxBoundaryFailureCode", forced_sandbox_terminal_text
    )
    self.assertEqual(
        hashlib.sha256(reasoning_patch.read_bytes()).hexdigest(),
        "bfab7acd0ce2c74a33344dee717c129ac76ad94064bdbfa85b78a5ba821fb645",
    )
    reasoning_patch_text = reasoning_patch.read_text(encoding="utf-8")
    self.assertIn('ctx.provider === "google"', reasoning_patch_text)
    self.assertNotIn("google-vertex", reasoning_patch_text)
    self.assertEqual(
        hashlib.sha256(timeout_guidance_patch.read_bytes()).hexdigest(),
        "0ed45598a5e2f8b08fffcebb4bea1a66a54db3855654ec7cd4256eea03a19bb8",
    )
    self.assertEqual(
        hashlib.sha256(compaction_patch.read_bytes()).hexdigest(),
        "61fe560fe36504c03b3036bde89d952056bbedef7220db6a51ee648b2b905e49",
    )
    self.assertEqual(
        hashlib.sha256(accounting_patch.read_bytes()).hexdigest(),
        "af4f534bce731b9339d2f314ca3c4a21e30cbb574180657ef2934cfd10c8791d",
    )
    self.assertEqual(
        hashlib.sha256(regional_strict_patch.read_bytes()).hexdigest(),
        "af35519e8584189363ffb2f37c9e4b6bac6abaf6378aaa58ea37b50b3c832eca",
    )
    self.assertEqual(
        hashlib.sha256(no_vertex_providers_patch.read_bytes()).hexdigest(),
        "ed2b8f5c46da785a3e8f2fb844d93eb8441c55e767f2adf4279ff166e38f4750",
    )
    no_vertex_providers = no_vertex_providers_patch.read_text(encoding="utf-8")
    self.assertIn(
        '+    hookAliases: ["google-antigravity"],', no_vertex_providers
    )
    self.assertIn('+  "enabledByDefault": false,', no_vertex_providers)
    self.assertIn("rejectVertexProvider", no_vertex_providers)
    self.assertIn("filterVertexProviders", no_vertex_providers)
    self.assertIn("resolveExplicitModelWithRegistry", no_vertex_providers)
    self.assertIn("resolveModelFromRegistry", no_vertex_providers)
    self.assertIn(
        "completeWithPreparedSimpleCompletionModel", no_vertex_providers
    )
    regional_strict = regional_strict_patch.read_text(encoding="utf-8")
    self.assertIn("https://us.api.openai.com/v1", regional_strict)
    self.assertIn(
        'endpoint.hostname?.endsWith(".api.openai.com")', regional_strict
    )
    timeout_guidance = timeout_guidance_patch.read_text(encoding="utf-8")
    self.assertIn("ExecTimeoutGuidance", timeout_guidance)
    self.assertIn("hard ${guidance.maximumTimeoutSec}-second", timeout_guidance)
    self.assertIn(
        "Split longer work into smaller bounded commands", timeout_guidance
    )
    self.assertLess(
        dockerfile.index(
            "git apply /tmp/openclaw-forced-sandbox-no-python-node.patch"
        ),
        dockerfile.index("git apply /tmp/openclaw-terminal.patch"),
    )
    self.assertLess(
        dockerfile.index(
            "git apply /tmp/openclaw-google-native-reasoning.patch"
        ),
        dockerfile.index("git apply /tmp/openclaw-timeout-guidance.patch"),
    )
    self.assertLess(
        dockerfile.index("git apply /tmp/openclaw-timeout-guidance.patch"),
        dockerfile.index("git apply /tmp/openclaw-compaction-reasoning.patch"),
    )
    self.assertLess(
        dockerfile.index("git apply /tmp/openclaw-compaction-reasoning.patch"),
        dockerfile.index("git apply /tmp/openclaw-model-call-accounting.patch"),
    )
    self.assertLess(
        dockerfile.index("git apply /tmp/openclaw-model-call-accounting.patch"),
        dockerfile.index(
            "git apply --unidiff-zero"
            " /tmp/openclaw-regional-openai-strict.patch"
        ),
    )
    self.assertLess(
        dockerfile.index(
            "git apply --unidiff-zero"
            " /tmp/openclaw-regional-openai-strict.patch"
        ),
        dockerfile.index("git apply /tmp/openclaw-no-vertex-providers.patch"),
    )
    self.assertLess(
        dockerfile.index(
            "git apply /tmp/openclaw-structured-terminal-fix.patch"
        ),
        dockerfile.index(
            "git apply /tmp/openclaw-forced-sandbox-terminal.patch"
        ),
    )
    self.assertLess(
        dockerfile.index("git apply /tmp/openclaw-drain-before-kill.patch"),
        dockerfile.index("git apply /tmp/openclaw-tool-call-ids.patch"),
    )
    self.assertLess(
        dockerfile.index("git apply /tmp/openclaw-tool-call-ids.patch"),
        dockerfile.index("git apply /tmp/openclaw-boundary-sidecar.patch"),
    )
    self.assertIn("https://github.com/openclaw/openclaw.git", dockerfile)
    self.assertIn("115f05d5952adeaa8043311c24c4b8a3803481ba", dockerfile)
    self.assertIn("ea5c3043ee157e224633c78542d13e447211e641", dockerfile)
    self.assertIn("3a267352b82695b7b4cb193c7506172c6e093aa8", dockerfile)
    routing_patch = (
        root / "docker/patches/openclaw/openclaw-compaction-routing.patch"
    )
    retry_patch = (
        root / "docker/patches/openclaw/openclaw-retry-continuation.patch"
    )
    self.assertIn(
        hashlib.sha256(retry_patch.read_bytes()).hexdigest(), dockerfile
    )
    self.assertIn(
        "COPY patches/openclaw/openclaw-retry-continuation.patch", dockerfile
    )
    self.assertLess(
        dockerfile.index("git apply /tmp/openclaw-compaction-routing.patch"),
        dockerfile.index("git apply /tmp/openclaw-retry-continuation.patch"),
    )
    for test_file in (
        "src/agents/pi-retry-settings.test.ts",
        "src/agents/pi-embedded-runner/run.retry-continuation.test.ts",
        "extensions/anthropic/multiverse-model-policy.test.ts",
        "extensions/openai/multiverse-model-policy.test.ts",
    ):
      self.assertIn(test_file, dockerfile)
    self.assertIn(
        hashlib.sha256(routing_patch.read_bytes()).hexdigest(), dockerfile
    )
    self.assertIn(
        "COPY patches/openclaw/openclaw-compaction-routing.patch", dockerfile
    )
    self.assertIn(
        "git apply /tmp/openclaw-compaction-routing.patch", dockerfile
    )
    self.assertIn(
        "src/agents/pi-embedded-runner/compaction-routing.test.ts", dockerfile
    )
    self.assertLess(
        dockerfile.index("git apply /tmp/openclaw-gemini-3-8-flash.patch"),
        dockerfile.index("git apply /tmp/openclaw-compaction-routing.patch"),
    )
    self.assertIn("git commit-tree", dockerfile)
    self.assertIn(
        "MultiVerse OpenClaw runtime that scores a Gemini malformed function"
        " call",
        dockerfile,
    )
    self.assertIn("SOURCE_DATE_EPOCH=1789084800", dockerfile)
    self.assertIn('"builtAt":1789084800000', dockerfile)
    self.assertIn("2026-09-11T00:00:00.000Z", dockerfile)
    self.assertIn("b1bdc29d332f4ac91f0c448b8fdf44bd6ba941b1", dockerfile)
    # The runtime is built from the pinned Node image like upstream's own
    # runtime stage, not layered on a prebuilt image: node_modules is kept in
    # the build stage, pruned to production dependencies and copied over.
    self.assertNotIn("openclaw-patched", dockerfile)
    self.assertNotIn("OPENCLAW_RUNTIME_BASE=", dockerfile)
    self.assertNotIn("FROM ${OPENCLAW_RUNTIME_BASE}", dockerfile)
    runtime_stage = dockerfile.rsplit("\nFROM ", 1)[1]
    self.assertTrue(runtime_stage.startswith("${NODE_IMAGE}\n"))
    self.assertNotIn("target=/app/node_modules", dockerfile)
    self.assertIn("pnpm ui:build", dockerfile)
    self.assertIn("pnpm qa:lab:build", dockerfile)
    self.assertIn("FROM build AS runtime-assets", dockerfile)
    self.assertIn(
        "CI=true NPM_CONFIG_FROZEN_LOCKFILE=false pnpm prune --prod", dockerfile
    )
    self.assertIn("node scripts/postinstall-bundled-plugins.mjs", dockerfile)
    self.assertIn(
        "COPY --from=runtime-assets --chown=node:node /app/node_modules"
        " ./node_modules",
        runtime_stage,
    )
    self.assertIn(
        "COPY --from=build --chown=node:node /app/dist ./dist", runtime_stage
    )
    self.assertIn("procps hostname curl git lsof openssl", runtime_stage)
    self.assertIn("USER node", runtime_stage)
    self.assertIn(
        'CMD ["node", "openclaw.mjs", "gateway", "--allow-unconfigured"]',
        runtime_stage,
    )
    self.assertNotIn("multiverse-runtime-overrides", dockerfile)
    self.assertIn(
        "sha256sum /app/node_modules/@mariozechner/pi-ai/"
        "dist/providers/anthropic.js",
        runtime_stage,
    )
    for runtime_file in (
        "dist/providers/openai-completions.js",
        "dist/utils/tool-call-ids.js",
    ):
      self.assertIn(
          f"node_modules/@mariozechner/pi-ai/{runtime_file}", dockerfile
      )
    self.assertNotIn("dist/providers/google-shared.js", dockerfile)
    self.assertIn(
        "test/vitest/vitest.unit-fast.config.ts \\\n"
        "      src/agents/pi-ai-tool-call-ids.test.ts",
        dockerfile,
    )
    self.assertIn("extensions/google/transport-stream.test.ts", dockerfile)
    self.assertNotIn("OPENCLAW_PI_CODING_AGENT_ORIGINAL_SHA256", dockerfile)
    self.assertNotIn("OPENCLAW_PI_CODING_AGENT_PATCHED_SHA256", dockerfile)
    self.assertNotIn("pi-coding-agent-compaction-sha256", dockerfile)
    self.assertNotIn("compaction/compaction.js | cut", dockerfile)
    self.assertNotIn("/home/", dockerfile)

  def test_openclaw_required_labels_match_dockerfile_recipe(self):
    """_REQUIRED_OPENCLAW_LABELS must track every Dockerfile ARG/LABEL bump.

    A Dockerfile revision/tree/patch-hash bump that isn't mirrored here lets a
    freshly-built image silently fail the runtime attestation check in
    _resolve_openclaw_image_id -- every OpenClaw eval breaks at startup with
    no signal until someone actually runs one. Parse the Dockerfile's ARG
    defaults and LABEL assignments directly so this can't drift again.
    """
    from multiverse.harnesses.openclaw.backend import _REQUIRED_OPENCLAW_LABELS

    root = Path(multiverse_cli.__file__).resolve().parents[2]
    dockerfile = (root / "docker/openclaw.Dockerfile").read_text(
        encoding="utf-8"
    )
    arg_defaults = dict(
        re.findall(r'^ARG (\w+)="([^"]*)"', dockerfile, re.MULTILINE)
    )
    label_assignments = re.findall(
        r'^\s*([\w.-]+)="(\$\{\w+\}|[^"]*)"\s*\\?$', dockerfile, re.MULTILINE
    )
    resolved_labels = {}
    for label_name, raw_value in label_assignments:
      match = re.fullmatch(r"\$\{(\w+)\}", raw_value)
      resolved_labels[label_name] = (
          arg_defaults[match.group(1)] if match else raw_value
      )

    for label_name, expected_value in _REQUIRED_OPENCLAW_LABELS.items():
      self.assertIn(
          label_name,
          resolved_labels,
          f"{label_name!r} is checked at runtime but not set by the "
          "Dockerfile's LABEL instruction",
      )
      self.assertEqual(
          resolved_labels[label_name],
          expected_value,
          f"_REQUIRED_OPENCLAW_LABELS[{label_name!r}] is stale relative to "
          "docker/openclaw.Dockerfile",
      )

    # The reverse direction: every MultiVerse attestation label the image
    # carries must be checked at runtime, or an image built from an older
    # recipe for that component would still pass attestation.
    unattested = sorted(
        label_name
        for label_name in resolved_labels
        if label_name.startswith("io.multiverse.openclaw.")
        and label_name not in _REQUIRED_OPENCLAW_LABELS
    )
    self.assertEqual(
        unattested,
        [],
        "docker/openclaw.Dockerfile sets labels that _REQUIRED_OPENCLAW_LABELS"
        " never checks",
    )


class TestReleasedApiRuntimes(unittest.TestCase):
  """Selected releases reach Docker and verified local source caches."""

  def _write_release(
      self, repository, version="v1.1.0", payload=b"release", *, omit=()
  ):
    api_dir = Path(repository) / "api_runtime" / version
    file_list = []
    for name, content in {
        "APIs/example/__init__.py": payload,
        "DBs/example.json": b"{}",
        "Schemas/example.json": b"{}",
        "Scripts/helper.py": b"pass\n",
    }.items():
      if name.split("/", 1)[0] in omit:
        continue
      path = api_dir / name
      path.parent.mkdir(parents=True, exist_ok=True)
      path.write_bytes(content)
      file_list.append(f"{hashlib.sha256(content).hexdigest()}  {name}\n")
    (api_dir / "SHA256SUMS").write_text("".join(file_list))
    manifest = {
        "api_version": version,
        "debranded": True,
        "archive": "content.tar",
        "sha256": cli_runtime.archive_identity(api_dir).sha256,
    }
    (api_dir / "manifest.json").write_text(json.dumps(manifest))
    return api_dir / "content.tar"

  def setUp(self):
    self._cwd = os.getcwd()
    selected = patch.dict(os.environ, {"MULTIVERSE_API_VERSION": "v1.1.0"})
    selected.start()
    self.addCleanup(selected.stop)

  def tearDown(self):
    os.chdir(self._cwd)

  def test_each_released_archive_is_selected_by_its_version(self):
    with tempfile.TemporaryDirectory() as td:
      for version in ("v1.0.0", "v1.1.0"):
        self._write_release(td, version, version.encode())
      os.chdir(td)
      for version in ("v1.0.0", "v1.1.0"):
        with self.subTest(version=version):
          self.assertEqual(
              multiverse_cli.resolve_content_tar(api_version=version),
              f"api_runtime/{version}/content.tar",
          )
      self.assertEqual(
          multiverse_cli.resolve_content_tar(),
          "api_runtime/v1.1.0/content.tar",
      )

  def test_explicit_repository_root_is_independent_of_cwd(self):
    with tempfile.TemporaryDirectory() as td:
      repository = Path(td) / "release"
      archive = self._write_release(repository, "v1.0.0")
      os.chdir(td)
      self.assertEqual(
          multiverse_cli.resolve_content_tar(repository, api_version="v1.0.0"),
          str(archive),
      )
      source = cli_runtime.resolve_api_source_root("v1.0.0", repository)
      self.assertEqual(
          (Path(source) / "example/__init__.py").read_bytes(), b"release"
      )
      self.assertTrue(Path(source).is_relative_to(repository))

  def test_missing_release_does_not_fall_back_to_other_archives(self):
    with tempfile.TemporaryDirectory() as td:
      self._write_release(td, "v1.1.0")
      (Path(td) / "api_runtime/content.tar").write_bytes(b"unversioned")
      os.chdir(td)
      with self.assertRaisesRegex(
          multiverse_cli.click.ClickException, "API release files not found"
      ):
        multiverse_cli.resolve_content_tar(api_version="v1.0.0")

  def test_selected_sources_are_cached_separately_and_verified_on_reuse(self):
    with tempfile.TemporaryDirectory() as td:
      roots = {}
      for version in ("v1.0.0", "v1.1.0"):
        self._write_release(td, version, version.encode())
        roots[version] = Path(cli_runtime.resolve_api_runtime_root(version, td))
        self.assertEqual(
            (roots[version] / "APIs/example/__init__.py").read_bytes(),
            version.encode(),
        )
      self.assertNotEqual(roots["v1.0.0"], roots["v1.1.0"])
      with patch.object(
          cli_runtime,
          "_copy_api_release",
          wraps=cli_runtime._copy_api_release,
      ) as extract:
        self.assertEqual(
            cli_runtime.resolve_api_runtime_root("v1.0.0", td),
            str(roots["v1.0.0"]),
        )
        extract.assert_not_called()
        (roots["v1.0.0"] / "APIs/example/__init__.py").write_bytes(
            b"corrupted cache"
        )
        self.assertEqual(
            cli_runtime.resolve_api_runtime_root("v1.0.0", td),
            str(roots["v1.0.0"]),
        )
        extract.assert_called_once()
      self.assertEqual(
          (roots["v1.0.0"] / "APIs/example/__init__.py").read_bytes(), b"v1.0.0"
      )
      self.assertEqual(
          (roots["v1.1.0"] / "APIs/example/__init__.py").read_bytes(), b"v1.1.0"
      )

  def test_local_archive_edits_get_a_new_cache_with_reviewed_provenance(self):
    with tempfile.TemporaryDirectory() as td:
      archive = self._write_release(td)
      manifest_path = archive.parent / "manifest.json"
      manifest_bytes = manifest_path.read_bytes()
      before = Path(cli_runtime.resolve_api_runtime_root("v1.1.0", td))
      self._write_release(td, payload=b"modified release")
      manifest_path.write_bytes(manifest_bytes)
      after = Path(cli_runtime.resolve_api_runtime_root("v1.1.0", td))
      self.assertNotEqual(before, after)
      self.assertEqual(
          (before / "APIs/example/__init__.py").read_bytes(), b"release"
      )
      self.assertEqual(
          (after / "APIs/example/__init__.py").read_bytes(), b"modified release"
      )
      metadata = json.loads((after / ".multiverse-runtime.json").read_text())
      self.assertTrue(metadata["modified_archive"])
      self.assertEqual(
          metadata["release_sha256"], json.loads(manifest_bytes)["sha256"]
      )
      self.assertEqual(
          multiverse_cli.resolve_content_tar(td, api_version="v1.1.0"),
          str(archive),
      )
      self.assertEqual(
          metadata["content_sha256"],
          hashlib.sha256(archive.read_bytes()).hexdigest(),
      )

  def test_sources_reject_invalid_manifest_before_extraction(self):
    with tempfile.TemporaryDirectory() as td:
      archive = self._write_release(td)
      manifest_path = archive.parent / "manifest.json"
      manifest = json.loads(manifest_path.read_text())
      for overrides in (
          {"debranded": False},
          {"api_version": "v1.0.0"},
          {"sha256": ""},
          {"archive": "other.tar"},
      ):
        with self.subTest(overrides=overrides):
          manifest_path.write_text(json.dumps({**manifest, **overrides}))
          with patch.object(cli_runtime, "_copy_api_release") as extract:
            with self.assertRaisesRegex(
                multiverse_cli.click.ClickException, "manifest must describe"
            ):
              cli_runtime.resolve_api_source_root("v1.1.0", td)
            extract.assert_not_called()

  def test_missing_api_archive_tree_is_reported_without_publishing_a_cache(
      self,
  ):
    with tempfile.TemporaryDirectory() as td:
      archive = self._write_release(td, omit=("APIs",))
      with self.assertRaisesRegex(
          multiverse_cli.click.ClickException, "API release must contain"
      ):
        cli_runtime.resolve_api_source_root("v1.1.0", td)
      digest = cli_runtime.archive_identity(archive.parent).sha256
      self.assertFalse(
          (Path(td) / "api_runtime/.cache/v1.1.0" / digest).exists()
      )

  def test_explicit_dataset_is_required(self):
    with self.assertRaisesRegex(
        multiverse_cli.click.ClickException, "No bundled default dataset"
    ):
      multiverse_cli._require_explicit_input(None)
    multiverse_cli._require_explicit_input("data/ST")
    multiverse_cli._require_explicit_input(
        "hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    )

  def _invoke_released_eval(
      self, arguments, run_results=None, checked_settings=None
  ):
    """Run `multiverse eval` with every step outside the command mocked.

    Returns the result, the mocks and the (run name, dataset) of each runner
    invocation, in order. `checked_settings` is what the check request of
    the models without a configuration returns.
    """
    with (
        patch.object(
            multiverse_cli,
            "_check_default_settings_or_exit",
            return_value=checked_settings,
        ) as model_check,
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli,
            "resolve_content_tar",
            return_value="api_runtime/v1.1.0/content.tar",
        ),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ),
        patch.object(
            multiverse_cli, "_preflight_dataset_or_exit"
        ) as dataset_preflight,
        patch.object(
            multiverse_cli, "_preflight_samples_or_exit"
        ) as samples_preflight,
        patch.object(
            multiverse_cli,
            "_build_docker_image",
            return_value="sha256:" + "e" * 64,
        ) as build,
        patch.object(
            multiverse_cli,
            "_run_evaluation_process",
            side_effect=run_results,
            return_value=(0, None),
        ) as run,
    ):
      result = CliRunner().invoke(
          multiverse_cli.cli,
          ["eval", "--agent_model", "gemini_3_flash", *arguments],
      )
    runs = []
    for call in run.call_args_list:
      command = call.args[0]
      runs.append((
          (
              command[command.index("--eval_name") + 1]
              if "--eval_name" in command
              else None
          ),
          command[command.index("--input") + 1],
      ))
    mocks = {
        "dataset_preflight": dataset_preflight,
        "samples_preflight": samples_preflight,
        "build": build,
        "run": run,
        "model_check": model_check,
    }
    return result, mocks, runs

  def test_eval_passes_the_number_of_tasks_to_run_at_once_to_the_runner(self):
    result, mocks, _ = self._invoke_released_eval(
        ["--settings", "ST", "IF", "--max_concurrency", "2"]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    for call in mocks["run"].call_args_list:
      command = call.args[0]
      self.assertEqual(command[command.index("--max_concurrency") + 1], "2")

    # Without the option the runner uses its default.
    result, mocks, _ = self._invoke_released_eval(["--settings", "ST"])

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertNotIn("--max_concurrency", mocks["run"].call_args.args[0])

  def test_the_bare_harness_is_the_default_of_the_harness_option(self):
    by_default, default_mocks, _ = self._invoke_released_eval(
        ["--settings", "ST", "--eval_name", "run"]
    )
    named, named_mocks, _ = self._invoke_released_eval(
        ["--settings", "ST", "--eval_name", "run", "--harness", "bare"]
    )

    self.assertEqual(by_default.exit_code, 0, by_default.output)
    self.assertEqual(named.exit_code, 0, named.output)
    command = default_mocks["run"].call_args.args[0]
    # The runner is told an end-user harness only, and no command line names
    # the agent: the harness decides it.
    self.assertNotIn("--harness", command)
    self.assertNotIn("--agent", command)
    # Each launch owns a different temporary Docker settings file.
    expected = list(command)
    expected[expected.index("--eval_settings_file") + 1] = ANY
    self.assertEqual(named_mocks["run"].call_args.args[0], expected)
    # One image: the harness image is built for an end-user harness only.
    self.assertEqual(default_mocks["build"].call_count, 1)
    self.assertEqual(named_mocks["build"].call_count, 1)

  def test_an_end_user_harness_is_passed_to_the_runner_without_an_agent(self):
    result, mocks, _ = self._invoke_released_eval(
        ["--settings", "ST", "--eval_name", "run", "--harness", "openhands"]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    command = mocks["run"].call_args.args[0]
    self.assertEqual(command[command.index("--harness") + 1], "openhands")
    self.assertNotIn("--agent", command)

  def test_the_help_of_eval_names_the_bare_harness_as_the_default(self):
    result = CliRunner().invoke(multiverse_cli.cli, ["eval", "--help"])

    self.assertEqual(result.exit_code, 0, result.output)
    # The help text is wrapped to the width of the terminal.
    text = " ".join(result.output.split())
    self.assertIn("[bare|opencode|openclaw|openhands|hermes]", text)
    self.assertIn("[default: bare]", text)
    self.assertNotIn("--agent", text.split())

  def test_eval_refuses_fewer_than_one_task_at_once(self):
    result, mocks, _ = self._invoke_released_eval(
        ["--settings", "ST", "--max_concurrency", "0"]
    )

    self.assertEqual(result.exit_code, 2, result.output)
    self.assertIn("--max_concurrency", result.output)
    mocks["build"].assert_not_called()

  def test_eval_checks_the_models_of_its_own_clients_before_the_build(self):
    """The agent model, the user simulator and the verifier are called by
    MultiVerse's clients; the check decides which of them have no file."""
    result, mocks, _ = self._invoke_released_eval(
        ["--agent_model", "openai/a-model-without-a-file", "--settings", "ST"]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    mocks["model_check"].assert_called_once_with(
        [
            "openai/a-model-without-a-file",
            multiverse_cli.DEFAULT_USER_SIMULATOR_MODEL,
            multiverse_cli.DEFAULT_VERIFIER_MODEL,
        ],
        opencode_models=(),
    )

  def test_eval_checks_the_action_model_under_a_harness_as_well(self):
    """A harness reads the same default settings, and whether a provider
    accepts them does not depend on who sends the request."""
    result, mocks, _ = self._invoke_released_eval([
        "--agent_model",
        "openai/a-model-without-a-file",
        "--settings",
        "ST",
        "--harness",
        "openhands",
    ])

    self.assertEqual(result.exit_code, 0, result.output)
    mocks["model_check"].assert_called_once_with(
        [
            "openai/a-model-without-a-file",
            multiverse_cli.DEFAULT_USER_SIMULATOR_MODEL,
            multiverse_cli.DEFAULT_VERIFIER_MODEL,
        ],
        opencode_models=(),
    )

  def test_eval_names_the_action_model_that_runs_under_opencode(self):
    """OpenCode needs the limits of a model, which have no default, so the
    check is told which model it would run."""
    result, mocks, _ = self._invoke_released_eval([
        "--agent_model",
        "openai/a-model-without-a-file",
        "--settings",
        "ST",
        "--harness",
        "opencode",
    ])

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(
        mocks["model_check"].call_args.kwargs["opencode_models"],
        ["openai/a-model-without-a-file"],
    )

  def test_the_check_command_lists_only_references_for_opencode(self):
    completed = MagicMock(returncode=0)
    with patch.object(
        multiverse_cli.subprocess, "run", return_value=completed
    ) as run:
      multiverse_cli._check_default_settings_or_exit(
          ["openai/a-model-without-a-file", "gemini_3_5_flash"],
          opencode_models=["openai/a-model-without-a-file", "gemini_3_5_flash"],
      )

    command = run.call_args.args[0]
    position = command.index("--opencode_models")
    self.assertEqual(command[position + 1 :], ["openai/a-model-without-a-file"])
    self.assertEqual(command[position - 1], "openai/a-model-without-a-file")

  def test_eval_hands_what_the_check_found_to_every_run(self):
    found = '{"openai/a-model-without-a-file":{"send_temperature":false}}'
    result, mocks, runs = self._invoke_released_eval(
        ["--agent_model", "openai/a-model-without-a-file"],
        checked_settings=found,
    )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(len(runs), 4)
    for call in mocks["run"].call_args_list:
      self.assertEqual(
          call.kwargs["env"]["MULTIVERSE_RESOLVED_DEFAULT_SETTINGS"], found
      )

  def test_eval_never_takes_checked_settings_from_the_shell(self):
    with patch.dict(
        os.environ, {"MULTIVERSE_RESOLVED_DEFAULT_SETTINGS": '{"x":{}}'}
    ):
      for arguments in (
          ["--settings", "ST"],
          ["--settings", "ST", "--no_model_check"],
      ):
        with self.subTest(arguments=arguments):
          result, mocks, _ = self._invoke_released_eval(arguments)
          self.assertEqual(result.exit_code, 0, result.output)
          self.assertNotIn(
              "MULTIVERSE_RESOLVED_DEFAULT_SETTINGS",
              mocks["run"].call_args.kwargs["env"],
          )

  def test_eval_no_model_check_sends_no_check_request(self):
    result, mocks, _ = self._invoke_released_eval([
        "--agent_model",
        "openai/a-model-without-a-file",
        "--settings",
        "ST",
        "--no_model_check",
    ])

    self.assertEqual(result.exit_code, 0, result.output)
    mocks["model_check"].assert_not_called()

  def test_the_check_is_started_only_for_provider_references(self):
    """An alias always has a configuration file, so a run that names aliases
    only starts nothing."""
    with patch.object(multiverse_cli.subprocess, "run") as run:
      found = multiverse_cli._check_default_settings_or_exit(
          ["gemini_3_flash", "gemini_3_1_pro_high", "vllm/served-model"]
      )

    self.assertIsNone(found)
    run.assert_not_called()

  def test_the_check_returns_what_it_wrote_for_the_run(self):
    settings = {"anthropic/a-model-without-a-file": {"max_tokens": 128000}}

    def fake_check(command, check):
      path = command[command.index("--resolved_out") + 1]
      Path(path).write_text(json.dumps(settings))
      return subprocess.CompletedProcess(command, 0)

    with patch.object(
        multiverse_cli.subprocess, "run", side_effect=fake_check
    ) as run:
      found = multiverse_cli._check_default_settings_or_exit([
          "Anthropic/a-model-without-a-file",
          "gemini_3_flash",
          "Anthropic/a-model-without-a-file",
      ])

    self.assertEqual(json.loads(found), settings)
    command = run.call_args.args[0]
    self.assertEqual(
        command[1:3], ["-m", "multiverse.providers.default_settings_check"]
    )
    # Only the provider references are handed over, each once.
    self.assertEqual(command[-1], "Anthropic/a-model-without-a-file")
    self.assertEqual(command.count("Anthropic/a-model-without-a-file"), 1)
    self.assertNotIn("gemini_3_flash", command)

  def test_a_rejected_check_stops_the_command(self):
    with patch.object(
        multiverse_cli.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 1),
    ):
      with self.assertRaises(SystemExit) as stopped:
        multiverse_cli._check_default_settings_or_exit(
            ["openai/a-model-without-a-file"]
        )

    self.assertEqual(stopped.exception.code, 1)

  def test_a_check_that_found_nothing_to_change_returns_nothing(self):
    def fake_check(command, check):
      path = command[command.index("--resolved_out") + 1]
      Path(path).write_text("{}")
      return subprocess.CompletedProcess(command, 0)

    with patch.object(multiverse_cli.subprocess, "run", side_effect=fake_check):
      found = multiverse_cli._check_default_settings_or_exit(
          ["openai/a-model-without-a-file"]
      )

    self.assertIsNone(found)

  def test_eval_runs_the_four_settings_of_the_released_dataset(self):
    """Each setting is a run of its own on its own data file and in its own
    results folder inside the folder of the evaluation, which is what
    `multiverse submit` reads. The image is built once for all of them."""
    result, mocks, runs = self._invoke_released_eval(
        ["--eval_name", "my-model"]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(
        runs,
        [
            (
                f"my-model/{setting}",
                f"hf://datasets/google/MultiVerse@v1.1.0/data/{setting}",
            )
            for setting in ("ST", "IF", "MT", "MTIF")
        ],
    )
    mocks["build"].assert_called_once()
    self.assertEqual(
        [call.args[0] for call in mocks["dataset_preflight"].call_args_list],
        [reference for _, reference in runs],
    )

  def test_eval_settings_select_and_order_the_runs(self):
    result, _, runs = self._invoke_released_eval(
        ["--eval_name", "my-model", "--settings", "mt", "ST", "--limit", "2"]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(
        runs,
        [
            ("my-model/MT", "hf://datasets/google/MultiVerse@v1.1.0/data/MT"),
            ("my-model/ST", "hf://datasets/google/MultiVerse@v1.1.0/data/ST"),
        ],
    )

  def test_eval_names_the_setting_also_for_one_setting(self):
    """A later call for one setting of an evaluation continues its run."""
    result, _, runs = self._invoke_released_eval(
        ["--eval_name", "my-model", "--settings", "IF"]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual([name for name, _ in runs], ["my-model/IF"])

  def test_eval_name_of_the_settings_is_one_folder_name(self):
    """The runner takes at most <eval_name>/<SETTING>, so a name with a path
    separator stops here, before the image build."""
    for eval_name in ("lab/my-model", "my-model/ST", "lab\\my-model"):
      with self.subTest(eval_name=eval_name):
        result, mocks, runs = self._invoke_released_eval(
            ["--eval_name", eval_name, "--settings", "ST"]
        )
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn("--eval_name names one folder", result.output)
        self.assertIn("<eval_name>/<SETTING>", result.output)
        mocks["build"].assert_not_called()
        self.assertEqual(runs, [])

  def test_eval_input_keeps_a_name_of_two_components_as_given(self):
    """With --input the run is saved under --eval_name as it is, so a run can
    be saved into the folder of an evaluation by naming its setting."""
    reference = "hf://datasets/my-lab/tasks@main/data/ST"
    result, _, runs = self._invoke_released_eval(
        ["--eval_name", "my-model/ST", "--input", reference]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(runs, [("my-model/ST", reference)])

  def test_eval_without_a_name_is_named_once_by_the_command(self):
    result, _, runs = self._invoke_released_eval(["--settings", "ST", "IF"])

    self.assertEqual(result.exit_code, 0, result.output)
    # The date, the model and the harness; the task settings are saved inside
    # the one name, as for a name that was given.
    generated = cli_runtime.generated_eval_name("gemini_3_flash", None)
    self.assertRegex(generated, r"^\d{6}-gemini_3_flash-bare$")
    self.assertEqual(
        [name for name, _ in runs], [f"{generated}/ST", f"{generated}/IF"]
    )
    self.assertIn(
        f"No --eval_name given: the evaluation is {generated}", result.output
    )

  def test_the_generated_name_tells_evaluations_apart(self):
    day = datetime.date(2026, 11, 28)
    name = functools.partial(cli_runtime.generated_eval_name, today=day)

    # Without an end-user harness, the name says the bare harness.
    self.assertEqual(
        name("gemini_3_5_flash", None), "261128-gemini_3_5_flash-bare"
    )
    # A provider/model reference, an end-user harness, a self-hosted model.
    self.assertEqual(
        name("openai/gpt-6-luna", "openhands"),
        "261128-openai_gpt-6-luna-openhands",
    )
    self.assertEqual(
        name("inkling_2_mini", None, vllm_profile="local"),
        "261128-inkling_2_mini-bare-vllm-local",
    )
    # One --input dataset is part of the name, and so is the placement of
    # the developer instructions when it is not the default.
    self.assertEqual(
        name(
            "gemini_3_5_flash",
            None,
            dataset="MultiVerse-v1.1.0-ST",
            instructions_in_user_turn=True,
        ),
        "261128-MultiVerse-v1.1.0-ST-gemini_3_5_flash-bare-diuser",
    )

  def test_eval_of_an_input_dataset_without_a_name_names_the_dataset(self):
    reference = "hf://datasets/google/MultiVerse@v1.1.0/data/MT"
    result, _, runs = self._invoke_released_eval(["--input", reference])

    self.assertEqual(result.exit_code, 0, result.output)
    ((name, _),) = runs
    self.assertRegex(
        name, r"^\d{6}-MultiVerse-v1\.1\.0-MT-gemini_3_flash-bare$"
    )

  def test_eval_data_version_is_selected_apart_from_the_api_version(self):
    result, mocks, runs = self._invoke_released_eval(
        ["--settings", "ST", "--data_version", "1.0.0"]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(
        [reference for _, reference in runs],
        ["hf://datasets/google/MultiVerse@v1.0.0/data/ST"],
    )
    command = mocks["run"].call_args.args[0]
    self.assertEqual(command[command.index("--api_version") + 1], "v1.1.0")

  def test_eval_input_is_one_run_under_the_given_name(self):
    reference = "hf://datasets/my-lab/tasks@main/data/ST"
    result, mocks, runs = self._invoke_released_eval(
        ["--eval_name", "my-tasks", "--input", reference]
    )

    self.assertEqual(result.exit_code, 0, result.output)
    self.assertEqual(runs, [("my-tasks", reference)])
    mocks["dataset_preflight"].assert_not_called()

  def test_eval_rejects_input_with_settings_or_data_version(self):
    reference = "hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    for extra in (["--settings", "ST"], ["--data_version", "v1.1.0"]):
      with self.subTest(extra=extra):
        result, mocks, _ = self._invoke_released_eval(
            ["--input", reference, *extra]
        )
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn("not combined with", result.output)
        mocks["build"].assert_not_called()

  def test_eval_rejects_unknown_settings_and_versions(self):
    for arguments, message in (
        (["--settings", "ST", "XL"], "'XL' is not a task setting"),
        (["--settings", "ST", "st"], "named more than once"),
        (["--settings", ""], "is not a task setting"),
        (["--settings", "ST,MT"], "separate task settings with spaces"),
        (["--settings"], "requires an argument"),
        (["--data_version", "latest"], "is not a data release"),
    ):
      with self.subTest(arguments=arguments):
        result, mocks, _ = self._invoke_released_eval(arguments)
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn(message, result.output)
        mocks["build"].assert_not_called()

  def test_eval_samples_need_one_setting(self):
    result, mocks, _ = self._invoke_released_eval(["--samples", "task-a"])
    self.assertEqual(result.exit_code, 2, result.output)
    self.assertIn("select that setting with --settings", result.output)
    mocks["build"].assert_not_called()

    result, mocks, runs = self._invoke_released_eval(
        ["--samples", "task-a", "--settings", "MT"]
    )
    self.assertEqual(result.exit_code, 0, result.output)
    mocks["samples_preflight"].assert_called_once_with(
        "task-a", "hf://datasets/google/MultiVerse@v1.1.0/data/MT"
    )
    self.assertEqual(len(runs), 1)

  def test_eval_goes_on_to_the_next_setting_after_a_failed_run(self):
    result, _, runs = self._invoke_released_eval(
        ["--eval_name", "my-model"],
        run_results=[(0, None), (1, None), (0, None), (1, None)],
    )

    self.assertEqual(result.exit_code, 1, result.output)
    self.assertEqual(len(runs), 4)
    self.assertIn(
        "The evaluation of IF, MTIF ended with an error", result.output
    )

  def test_eval_interrupt_stops_the_remaining_settings(self):
    result, _, runs = self._invoke_released_eval(
        ["--eval_name", "my-model"],
        run_results=[(0, None), (130, signal.SIGINT)],
    )

    self.assertEqual(result.exit_code, 128 + signal.SIGINT, result.output)
    self.assertEqual([name for name, _ in runs], ["my-model/ST", "my-model/IF"])

  def test_eval_stops_the_remaining_settings_when_the_endpoint_is_gone(self):
    endpoint_gone = cli_runtime.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE
    result, _, runs = self._invoke_released_eval(
        ["--eval_name", "my-model"],
        run_results=[(0, None), (endpoint_gone, None)],
    )

    self.assertEqual(result.exit_code, endpoint_gone, result.output)
    self.assertEqual([name for name, _ in runs], ["my-model/ST", "my-model/IF"])
    self.assertIn("The task settings MT, MTIF were not started", result.output)
    self.assertNotIn("Evaluation script failed", result.output)
    self.assertNotIn("ended with an error", result.output)

  def test_eval_passes_on_the_endpoint_exit_status_of_the_last_setting(self):
    endpoint_gone = cli_runtime.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE
    result, _, runs = self._invoke_released_eval(
        ["--eval_name", "my-model", "--settings", "ST"],
        run_results=[(endpoint_gone, None)],
    )

    self.assertEqual(result.exit_code, endpoint_gone, result.output)
    self.assertEqual([name for name, _ in runs], ["my-model/ST"])
    self.assertNotIn("were not started", result.output)

  def test_data_versions_and_task_settings(self):
    self.assertEqual(cli_runtime.normalize_data_version("1.1.0"), "v1.1.0")
    self.assertEqual(cli_runtime.normalize_data_version(" V2.10.3 "), "v2.10.3")
    for value in ("", "v1.1", "main", "v1.1.0-rc1"):
      with self.subTest(value=value):
        with self.assertRaises(ValueError):
          cli_runtime.normalize_data_version(value)
    self.assertEqual(
        cli_runtime.parse_task_settings(["MTIF", "st"]), ("MTIF", "ST")
    )
    with self.assertRaisesRegex(ValueError, "with spaces"):
      cli_runtime.parse_task_settings(["MTIF,st"])
    self.assertEqual(
        cli_runtime.released_dataset_reference("MT", "v1.0.0"),
        "hf://datasets/google/MultiVerse@v1.0.0/data/MT",
    )

  def test_unreadable_dataset_stops_before_the_image_build(self):
    """A data release that does not exist is reported once, with the cause,
    and no image is built."""
    from multiverse.benchmark import tasks as sample_extraction

    reference = "hf://datasets/google/MultiVerse@v9.9.9/data/ST"
    with (
        patch.object(
            sample_extraction,
            "dataset_files",
            side_effect=sample_extraction.DatasetUnavailableError(
                f"Cannot download {reference}"
            ),
        ),
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli,
            "resolve_content_tar",
            return_value="api_runtime/v1.1.0/content.tar",
        ),
        patch.object(multiverse_cli, "_build_docker_image") as build,
    ):
      result = CliRunner().invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--agent_model",
              "gemini_3_flash",
              "--data_version",
              "v9.9.9",
          ],
      )

    self.assertEqual(result.exit_code, 1, result.output)
    self.assertIn(f"Cannot download {reference}", result.output)
    build.assert_not_called()

  def test_harness_serve_sample_requires_explicit_dataset(self):
    result = CliRunner().invoke(
        multiverse_cli.cli, ["harness_serve", "wanted-task"]
    )
    self.assertEqual(result.exit_code, 1, result.output)
    self.assertIn("pass --input", result.output)

  def test_input_is_a_hub_reference_or_an_existing_path(self):
    reference = "hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    self.assertEqual(
        cli_runtime.validate_input_reference(None, None, reference), reference
    )
    self.assertEqual(
        cli_runtime.normalize_input_reference(reference), reference
    )
    self.assertEqual(
        cli_runtime.normalize_input_reference("data/ST"),
        os.path.abspath("data/ST"),
    )
    with tempfile.TemporaryDirectory() as directory:
      self.assertEqual(
          cli_runtime.validate_input_reference(None, None, directory),
          directory,
      )
      missing = os.path.join(directory, "data", "ST")
      result = CliRunner().invoke(
          multiverse_cli.cli,
          ["harness_serve", "wanted-task", "--input", missing],
      )
    self.assertEqual(result.exit_code, 2, result.output)
    self.assertIn("does not exist", result.output)

  def test_eval_forwards_a_hub_reference_unchanged(self):
    reference = "hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    with (
        patch.object(multiverse_cli, "check_uv_installed"),
        patch.object(
            multiverse_cli,
            "resolve_content_tar",
            return_value="api_runtime/v1.1.0/content.tar",
        ),
        patch.object(
            multiverse_cli, "_sync_host_environment", return_value=False
        ),
        patch.object(multiverse_cli, "_preflight_samples_or_exit") as preflight,
        patch.object(
            multiverse_cli,
            "_build_docker_image",
            return_value="sha256:" + "e" * 64,
        ),
        patch.object(
            multiverse_cli, "_run_evaluation_process", return_value=(0, None)
        ) as run,
    ):
      result = CliRunner().invoke(
          multiverse_cli.cli,
          ["eval", "--agent_model", "gemini_3_flash", "--input", reference],
      )
    self.assertEqual(result.exit_code, 0, result.output)
    preflight.assert_called_once_with(None, reference)
    command = run.call_args.args[0]
    self.assertEqual(command[command.index("--input") + 1], reference)

  def test_eval_forwards_selected_release_to_builds_and_runner(self):
    evaluator_id = "sha256:" + "e" * 64
    harness_id = "sha256:" + "f" * 64
    with tempfile.NamedTemporaryFile(suffix=".parquet") as dataset:
      for version in ("v1.0.0", "v1.1.0"):
        with self.subTest(version=version):
          content_tar = f"api_runtime/{version}/content.tar"
          with (
              patch.object(multiverse_cli, "check_uv_installed"),
              patch.object(
                  multiverse_cli,
                  "resolve_content_tar",
                  return_value=content_tar,
              ) as resolve,
              patch.object(
                  multiverse_cli, "_sync_host_environment", return_value=False
              ),
              patch.object(
                  multiverse_cli, "_preflight_samples_or_exit"
              ) as preflight,
              patch.object(
                  multiverse_cli,
                  "_build_docker_image",
                  side_effect=[evaluator_id, harness_id],
              ) as build,
              patch.object(
                  multiverse_cli,
                  "_run_evaluation_process",
                  return_value=(0, None),
              ) as run,
          ):
            result = CliRunner().invoke(
                multiverse_cli.cli,
                [
                    "eval",
                    "--api_version",
                    version.removeprefix("v"),
                    "--agent_model",
                    "gemini_3_flash",
                    "--harness",
                    "openhands",
                    "--input",
                    dataset.name,
                ],
            )
          self.assertEqual(result.exit_code, 0, result.output)
          resolve.assert_called_once_with(api_version=version)
          preflight.assert_called_once_with(None, dataset.name)
          self.assertEqual(build.call_count, 2)
          for build_call in build.call_args_list:
            self.assertIn(f"CONTENT_TAR={content_tar}", build_call.args[0])
            self.assertIn(f"API_VERSION={version}", build_call.args[0])
          command = run.call_args.args[0]
          self.assertEqual(command[command.index("--api_version") + 1], version)
          self.assertEqual(
              run.call_args.kwargs["env"]["MULTIVERSE_API_VERSION"], version
          )
          self.assertEqual(command[command.index("--harness") + 1], "openhands")
          self.assertEqual(
              command[command.index("--input") + 1],
              os.path.abspath(dataset.name),
          )

  def test_playground_builds_the_selected_release(self):
    image_id = "sha256:" + "a" * 64
    for version in ("v1.0.0", "v1.1.0"):
      with self.subTest(version=version):
        content_tar = f"api_runtime/{version}/content.tar"
        with (
            patch.object(
                multiverse_cli, "resolve_content_tar", return_value=content_tar
            ) as resolve,
            patch.object(
                multiverse_cli, "_build_docker_image", return_value=image_id
            ) as build,
            patch.object(multiverse_cli.subprocess, "run") as run,
        ):
          result = CliRunner().invoke(
              multiverse_cli.cli, ["playground", "--api_version", version]
          )
        self.assertEqual(result.exit_code, 0, result.output)
        resolve.assert_called_once_with(api_version=version)
        self.assertIn(f"CONTENT_TAR={content_tar}", build.call_args.args[0])
        self.assertIn(f"API_VERSION={version}", build.call_args.args[0])
        self.assertIn(image_id, run.call_args.args[0])

  def test_unsupported_versions_stop_before_runtime_resolution(self):
    for command in ("eval", "playground", "harness_serve"):
      for version in ("v0.9.9", "latest", "v2.0.0"):
        with self.subTest(command=command, version=version):
          with (
              patch.object(
                  multiverse_cli, "resolve_content_tar"
              ) as resolve_archive,
              patch.object(
                  multiverse_cli, "resolve_api_source_root"
              ) as resolve_source,
              patch.object(multiverse_cli, "_build_docker_image") as build,
          ):
            result = CliRunner().invoke(
                multiverse_cli.cli, [command, "--api_version", version]
            )
          self.assertEqual(result.exit_code, 2, result.output)
          self.assertIn("Unsupported API release", result.output)
          resolve_archive.assert_not_called()
          resolve_source.assert_not_called()
          build.assert_not_called()


class TestCheckUvInstalled(unittest.TestCase):

  def test_passes_when_uv_available(self):
    with patch("shutil.which", return_value="/usr/local/bin/uv"):
      # Should not raise
      multiverse_cli.check_uv_installed()

  def test_exits_when_uv_missing(self):
    with patch("shutil.which", return_value=None):
      with self.assertRaises(SystemExit) as ctx:
        multiverse_cli.check_uv_installed()
      self.assertEqual(ctx.exception.code, 1)


class TestCliHelp(unittest.TestCase):
  """Click smoke tests: --help on each command must exit 0 and print docs."""

  def setUp(self):
    self.runner = CliRunner()

  def test_root_help(self):
    res = self.runner.invoke(multiverse_cli.cli, ["--help"])
    self.assertEqual(res.exit_code, 0)
    self.assertIn("MultiVerse CLI", res.output)

  def test_cli_module_imports_without_repository_on_pythonpath(self):
    cli_dir = str(Path(multiverse_cli.__file__).resolve().parents[1])
    with tempfile.TemporaryDirectory() as td:
      completed = subprocess.run(
          [
              sys.executable,
              "-c",
              "from multiverse_cli.main import cli; print(cli.name)",
          ],
          cwd=td,
          env={**os.environ, "PYTHONPATH": cli_dir},
          capture_output=True,
          text=True,
          check=False,
      )

    self.assertEqual(completed.returncode, 0, completed.stderr)
    self.assertEqual(completed.stdout.strip(), "cli")

  def test_runtime_surface_policy_reads_current_release_selection(self):
    from multiverse.harnesses.openclaw import policy as openclaw_policy
    from multiverse.harnesses.openclaw import rest_gate as openclaw_rest_gate

    for version in ("v1.0.0", "v1.1.0"):
      with self.subTest(version=version):
        with patch.dict(os.environ, {"MULTIVERSE_API_VERSION": version}):
          self.assertEqual(openclaw_policy.get_api_version(), version)
          self.assertEqual(openclaw_rest_gate.get_api_version(), version)

  def test_every_runtime_image_ships_the_canonical_release_module(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    for dockerfile in (
        "docker/eval.Dockerfile",
        "dev/dev.Dockerfile",
        "docker/harness.Dockerfile",
        "docker/playground.Dockerfile",
        "docker/openclaw-boundary.Dockerfile",
    ):
      with self.subTest(dockerfile=dockerfile):
        source = (root / dockerfile).read_text(encoding="utf-8")
        self.assertIn("cli/multiverse_cli/release.py", source)

  def test_eval_help_lists_required_options(self):
    res = self.runner.invoke(multiverse_cli.cli, ["eval", "--help"])
    self.assertEqual(res.exit_code, 0)
    self.assertIn("--eval_name", res.output)
    self.assertIn("--agent_model", res.output)
    self.assertIn("--vllm_profile", res.output)
    self.assertIn("--harness", res.output)

  def test_eval_accepts_vllm_reference_without_profile(self):
    """A vLLM model with no --vllm_profile passes validation as `local`.

    Asserts the call gets past the vLLM validation -- `check_uv_installed`
    runs -- rather than stopping with a usage error.
    """
    with (
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed") as check_uv,
        patch.object(
            multiverse_cli,
            "resolve_content_tar",
            side_effect=RuntimeError("stop"),
        ),
    ):
      res = self.runner.invoke(
          multiverse_cli.cli,
          ["eval", "--agent_model", "vllm/model"],
      )

    self.assertNotIn("--vllm_profile", res.output)
    check_uv.assert_called_once()

  def test_eval_rejects_profile_without_vllm_reference_before_setup(self):
    with (
        patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
        patch.object(multiverse_cli, "check_uv_installed") as check_uv,
        patch.object(multiverse_cli, "_build_docker_image") as build,
    ):
      res = self.runner.invoke(
          multiverse_cli.cli,
          [
              "eval",
              "--agent_model",
              "gemini_3_flash",
              "--vllm_profile",
              "hosted",
          ],
      )

    self.assertEqual(res.exit_code, 2, res.output)
    self.assertIn("requires at least one", res.output)
    check_uv.assert_not_called()
    build.assert_not_called()

  def test_eval_rejects_unsupported_vllm_routes_before_setup(self):
    cases = (
        ("local_vllm/model", None, "unsupported vLLM prefix"),
        ("hosted_vllm/model", "hosted", "unsupported vLLM prefix"),
        ("litellm/vllm/model", "local", "cannot be selected through LiteLLM"),
        ("vllm///", "local", "must be 'vllm/<model>'"),
    )
    for model, profile, message in cases:
      command = ["eval", "--agent_model", model]
      if profile:
        command.extend(["--vllm_profile", profile])
      with (
          self.subTest(model=model),
          patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
          patch.object(multiverse_cli, "check_uv_installed") as check_uv,
          patch.object(multiverse_cli, "_build_docker_image") as build,
      ):
        res = self.runner.invoke(multiverse_cli.cli, command)
        self.assertEqual(res.exit_code, 2, res.output)
        self.assertIn(message, res.output)
        check_uv.assert_not_called()
        build.assert_not_called()

  def test_eval_rejects_vertex_model_routes_before_setup(self):
    for model in (
        "google-vertex/gemini-2.5-pro",
        "anthropic-vertex/claude-opus-4-6",
        "vertex_ai_beta/gemini-2.5-pro",
        "google-vertex-anthropic/claude-opus-4-6",
        "litellm/vertex_ai/gemini-2.5-pro",
        "litellm/vertex-ai-beta/gemini-2.5-pro",
        "litellm/anthropic-vertex/claude-opus-4-6",
        "google/projects/p/locations/l/publishers/google/models/gemini",
    ):
      with (
          self.subTest(model=model),
          patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
          patch.object(multiverse_cli, "check_uv_installed") as check_uv,
          patch.object(multiverse_cli, "_build_docker_image") as build,
      ):
        res = self.runner.invoke(
            multiverse_cli.cli, ["eval", "--agent_model", model]
        )
        self.assertEqual(res.exit_code, 2, res.output)
        self.assertIn("Vertex AI routing is unsupported", res.output)
        check_uv.assert_not_called()
        build.assert_not_called()

  def test_eval_allows_vertex_lookalike_custom_providers(self):
    """A provider id merely containing "vertex" is an ordinary custom provider.

    Asserts the route gets past Vertex validation -- `check_uv_installed` runs
    -- rather than merely producing some other error message.
    """
    for model in (
        "google-vertex-compatible/gemini-2.5-pro",
        "anthropic-vertex-compatible/claude-opus-4-6",
        "custom-vertex-proxy/model",
    ):
      with (
          self.subTest(model=model),
          patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
          patch.object(multiverse_cli, "check_uv_installed") as check_uv,
          patch.object(
              multiverse_cli,
              "resolve_content_tar",
              side_effect=RuntimeError("stop"),
          ),
      ):
        res = self.runner.invoke(
            multiverse_cli.cli, ["eval", "--agent_model", model]
        )
        self.assertNotIn("Vertex AI routing is unsupported", res.output)
        check_uv.assert_called_once()

  def test_eval_rejects_models_json_vertex_alias_before_setup(self):
    with self.runner.isolated_filesystem():
      Path("models.json").write_text(
          json.dumps({
              "vertex-alias": {
                  "name": "gemini-2.5-pro",
                  "provider": "google-vertex",
              }
          }),
          encoding="utf-8",
      )
      with (
          patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
          patch.object(multiverse_cli, "check_uv_installed") as check_uv,
          patch.object(multiverse_cli, "_build_docker_image") as build,
      ):
        res = self.runner.invoke(
            multiverse_cli.cli, ["eval", "--agent_model", "vertex-alias"]
        )

    self.assertEqual(res.exit_code, 2, res.output)
    self.assertIn("Vertex AI routing is unsupported", res.output)
    check_uv.assert_not_called()
    build.assert_not_called()

  def test_eval_rejects_vertex_selector_before_setup(self):
    with self.runner.isolated_filesystem():
      Path(".env").write_text(
          "GOOGLE_GENAI_USE_VERTEXAI=true\n", encoding="utf-8"
      )
      with (
          patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
          patch.object(multiverse_cli, "check_uv_installed") as check_uv,
          patch.object(multiverse_cli, "_build_docker_image") as build,
      ):
        res = self.runner.invoke(
            multiverse_cli.cli, ["eval", "--agent_model", "gemini_3_flash"]
        )

    self.assertEqual(res.exit_code, 2, res.output)
    self.assertIn("GOOGLE_GENAI_USE_VERTEXAI", res.output)
    check_uv.assert_not_called()
    build.assert_not_called()

  def test_eval_rejects_dotenv_whitespace_vertex_selector_before_setup(self):
    for assignment in (
        "GEMINI_USE_VERTEX = true\n",
        "export GEMINI_USE_VERTEX = true\n",
        "GEMINI_USE_VERTEX=o\\ff\n",
        "GEMINI_USE_VERTEX=f\\alse\n",
    ):
      with self.subTest(assignment=assignment):
        with self.runner.isolated_filesystem():
          Path(".env").write_text(assignment, encoding="utf-8")
          with (
              patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
              patch.object(multiverse_cli, "check_uv_installed") as check_uv,
              patch.object(multiverse_cli, "_build_docker_image") as build,
          ):
            res = self.runner.invoke(
                multiverse_cli.cli,
                ["eval", "--agent_model", "gemini_3_flash"],
            )

        self.assertEqual(res.exit_code, 2, res.output)
        self.assertIn("GEMINI_USE_VERTEX", res.output)
        check_uv.assert_not_called()
        build.assert_not_called()

  def test_eval_rejects_whitespace_wrapped_vertex_config_env_name(self):
    with self.runner.isolated_filesystem():
      Path("models.json").write_text(
          json.dumps({
              "hidden-route": {
                  "name": "gemini-2.5-pro",
                  "provider": "google",
                  "api_key_env": "  GOOGLE_APPLICATION_CREDENTIALS  ",
              }
          }),
          encoding="utf-8",
      )
      with (
          patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
          patch.object(multiverse_cli, "check_uv_installed") as check_uv,
          patch.object(multiverse_cli, "_build_docker_image") as build,
      ):
        res = self.runner.invoke(
            multiverse_cli.cli, ["eval", "--agent_model", "hidden-route"]
        )

    self.assertEqual(res.exit_code, 2, res.output)
    self.assertIn("GOOGLE_APPLICATION_CREDENTIALS", res.output)
    check_uv.assert_not_called()
    build.assert_not_called()

  def test_eval_ignores_ambient_vertex_selector_and_restores_caller(self):
    for file_text in (
        "",
        "GEMINI_USE_VERTEX=off\n",
        "GEMINI_USE_VERTEX =\n",
        "GEMINI_USE_VERTEX\n",
    ):
      with self.subTest(file_text=file_text):
        with self.runner.isolated_filesystem():
          Path(".env").write_text(file_text, encoding="utf-8")
          with (
              patch.dict(os.environ, {"GEMINI_USE_VERTEX": "true"}),
              patch.object(multiverse_cli, "_preflight_dataset_or_exit"),
              patch.object(multiverse_cli, "check_uv_installed") as check_uv,
              patch.object(
                  multiverse_cli,
                  "resolve_content_tar",
                  side_effect=RuntimeError,
              ),
          ):
            res = self.runner.invoke(
                multiverse_cli.cli,
                ["eval", "--agent_model", "gemini_3_flash"],
            )
            self.assertEqual(os.environ["GEMINI_USE_VERTEX"], "true")

        self.assertNotIn("Vertex AI routing is unsupported", res.output)
        check_uv.assert_called_once()

  def test_eval_rejects_unknown_harness(self):
    res = self.runner.invoke(
        multiverse_cli.cli,
        [
            "eval",
            "--eval_name",
            "x",
            "--agent_model",
            "y",
            "--harness",
            "not_a_harness",
        ],
    )
    self.assertNotEqual(res.exit_code, 0)
    self.assertIn("not_a_harness", res.output)

  def test_view_help(self):
    res = self.runner.invoke(multiverse_cli.cli, ["view", "--help"])
    self.assertEqual(res.exit_code, 0)

  def test_view_serves_this_machine_only_unless_a_host_is_given(self):
    for arguments, host in (
        (["view", "run-a"], "127.0.0.1"),
        (["view", "run-a", "--host", "0.0.0.0"], "0.0.0.0"),
    ):
      with self.subTest(host=host):
        with patch.object(multiverse_cli.subprocess, "run") as run:
          res = self.runner.invoke(multiverse_cli.cli, arguments)
        self.assertEqual(res.exit_code, 0, res.output)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--host") + 1], host)

  def test_view_takes_several_evaluations_as_separate_arguments(self):
    with patch.object(multiverse_cli.subprocess, "run") as run:
      res = self.runner.invoke(
          multiverse_cli.cli, ["view", "run-a", "/results/run-b", "--port", "1"]
      )

    self.assertEqual(res.exit_code, 0, res.output)
    command = run.call_args.args[0]
    viewer = command.index("multiverse.results.viewer")
    self.assertEqual(
        command[viewer + 1 : viewer + 3], ["run-a", "/results/run-b"]
    )

  def test_view_needs_an_evaluation(self):
    with patch.object(multiverse_cli.subprocess, "run") as run:
      res = self.runner.invoke(multiverse_cli.cli, ["view"])

    self.assertNotEqual(res.exit_code, 0)
    run.assert_not_called()

  def test_playground_help(self):
    res = self.runner.invoke(multiverse_cli.cli, ["playground", "--help"])
    self.assertEqual(res.exit_code, 0)

  def test_samples_command_is_not_offered(self):
    res = self.runner.invoke(multiverse_cli.cli, ["samples", "--help"])
    self.assertEqual(res.exit_code, 2, res.output)
    self.assertIn("No such command 'samples'", res.output)

  def test_run_dev_requires_dataset(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    completed = subprocess.run(
        ["bash", "dev/run_dev.sh", "sample", "model", "eval"],
        cwd=root,
        env={**os.environ, "MULTIVERSE_DATASET": ""},
        capture_output=True,
        text=True,
        check=False,
    )

    self.assertEqual(completed.returncode, 1)
    self.assertIn("Set MULTIVERSE_DATASET", completed.stdout)

  def test_run_dev_rejects_vertex_before_setup(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    completed = subprocess.run(
        ["bash", "dev/run_dev.sh", "sample", "model", "eval"],
        cwd=root,
        env={**os.environ, "GEMINI_USE_VERTEX": "true"},
        capture_output=True,
        text=True,
        check=False,
    )

    self.assertEqual(completed.returncode, 1)
    self.assertIn(
        "GEMINI_USE_VERTEX: Vertex AI routing is unsupported",
        completed.stderr,
    )

  def test_run_dev_rejects_vertex_model_before_setup(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    completed = subprocess.run(
        [
            "bash",
            "dev/run_dev.sh",
            "sample",
            "google-vertex/gemini-2.5-pro",
            "eval",
        ],
        cwd=root,
        env={
            key: value
            for key, value in os.environ.items()
            if key not in {"GEMINI_USE_VERTEX", "GOOGLE_GENAI_USE_VERTEXAI"}
        },
        capture_output=True,
        text=True,
        check=False,
    )

    self.assertEqual(completed.returncode, 1)
    self.assertIn("Vertex AI routing is unsupported", completed.stderr)
    self.assertNotIn("Building", completed.stdout)

  def test_run_openhands_rejects_vertex_before_runtime_mutation(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as temporary_directory:
      temporary_root = Path(temporary_directory)
      (temporary_root / ".env").write_text("GEMINI_API_KEY=fake\n")
      (temporary_root / ".venv").symlink_to(root / ".venv", True)
      (temporary_root / "multiverse").symlink_to(root / "multiverse", True)
      (temporary_root / "models.json").symlink_to(root / "models.json")
      completed = subprocess.run(
          [
              "bash",
              str(root / "dev/run_openhands.sh"),
              "task",
              "litellm/vertex_ai/gemini-2.5-pro",
          ],
          cwd=temporary_root,
          env={
              key: value
              for key, value in os.environ.items()
              if key not in {"GEMINI_USE_VERTEX", "GOOGLE_GENAI_USE_VERTEXAI"}
          },
          capture_output=True,
          text=True,
          check=False,
      )

    self.assertEqual(completed.returncode, 1)
    self.assertIn("Vertex AI routing is unsupported", completed.stderr)
    self.assertNotIn("Harness server not running", completed.stdout)

  def test_manual_scripts_do_not_forward_vertex_or_adc_settings(self):
    root = Path(multiverse_cli.__file__).resolve().parents[2]
    run_dev = (root / "dev/run_dev.sh").read_text(encoding="utf-8")
    run_openhands = (root / "dev/run_openhands.sh").read_text(encoding="utf-8")

    self.assertIn('--env-file "$SANITIZED_ENV_FILE"', run_dev)
    self.assertNotIn("--env-file .env \\\n", run_dev)
    self.assertNotIn("${HOST_PROJECT_ROOT}/.env:/content/.env", run_dev)
    for name in (
        "GEMINI_USE_VERTEX",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "ANTHROPIC_VERTEX_USE_GCP_METADATA",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "CLOUD_ML_REGION",
        "GCLOUD_PROJECT",
        "GOOGLE_CLOUD_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_PROJECT_ID",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_VERTEX_PROJECT",
        "GOOGLE_VERTEX_LOCATION",
        "VERTEXAI_API_BASE",
        "VERTEXAI_CREDENTIALS",
        "VERTEXAI_LOCATION",
        "VERTEXAI_PROJECT",
        "VERTEX_API_BASE",
        "VERTEX_CREDENTIALS",
        "VERTEX_LOCATION",
        "VERTEX_PROJECT",
        "DEFAULT_VERTEXAI_LOCATION",
        "DEFAULT_VERTEXAI_PROJECT",
    ):
      self.assertIn(f"-e {name}=", run_dev)
      self.assertIn(f"-e {name}=", run_openhands)

  def test_harness_serve_help(self):
    res = self.runner.invoke(multiverse_cli.cli, ["harness_serve", "--help"])
    self.assertEqual(res.exit_code, 0)

  def test_harness_serve_inherits_the_environment_api_selection(self):
    with (
        patch.dict(os.environ, {"MULTIVERSE_API_VERSION": "v1.0.0"}),
        patch.object(
            multiverse_cli,
            "resolve_api_source_root",
            return_value="/release/api_runtime/.cache/v1.0.0/hash/APIs",
        ) as resolve,
        patch.object(multiverse_cli.subprocess, "run") as run,
    ):
      res = self.runner.invoke(
          multiverse_cli.cli, ["harness_serve", "--no_docker"]
      )
    self.assertEqual(res.exit_code, 0, res.output)
    resolve.assert_called_once_with(api_version="v1.0.0")
    self.assertEqual(
        run.call_args.kwargs["env"]["MULTIVERSE_API_VERSION"], "v1.0.0"
    )

  def test_harness_serve_uses_canonical_dockerized_runtime(self):
    image_id = "sha256:" + "d" * 64
    content_tar = "api_runtime/v1.1.0/content.tar"
    process = MagicMock()
    process.wait.return_value = 0
    with (
        patch.object(
            multiverse_cli, "resolve_content_tar", return_value=content_tar
        ),
        patch.object(
            multiverse_cli, "_build_docker_image", return_value=image_id
        ) as build,
        patch.object(multiverse_cli.subprocess, "run"),
        patch.object(
            multiverse_cli.subprocess, "Popen", return_value=process
        ) as popen,
    ):
      res = self.runner.invoke(multiverse_cli.cli, ["harness_serve"])

    self.assertEqual(res.exit_code, 0, res.output)
    build.assert_called_once()
    self.assertIn(f"CONTENT_TAR={content_tar}", build.call_args.args[0])
    self.assertIn("API_VERSION=v1.1.0", build.call_args.args[0])
    command = popen.call_args.args[0]
    self.assertIn(image_id, command)
    self.assertEqual(command[command.index("--api-root") + 1], "/content/APIs")

  def test_local_harness_serve_passes_selected_source_and_environment(self):
    for version in ("v1.0.0", "v1.1.0"):
      with self.subTest(version=version):
        api_root = os.path.abspath(f"api_runtime/.cache/{version}/hash/APIs")
        with (
            patch.dict(os.environ, {"MULTIVERSE_API_VERSION": "v1.0.0"}),
            patch.object(
                multiverse_cli, "resolve_api_source_root", return_value=api_root
            ) as resolve,
            patch.object(
                multiverse_cli.subprocess,
                "run",
                return_value=MagicMock(returncode=0),
            ) as run,
        ):
          res = self.runner.invoke(
              multiverse_cli.cli,
              ["harness_serve", "--no_docker", "--api_version", version],
          )

        self.assertEqual(res.exit_code, 0, res.output)
        resolve.assert_called_once_with(api_version=version)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--api-root") + 1], api_root)
        self.assertEqual(
            run.call_args.kwargs["env"]["MULTIVERSE_API_VERSION"], version
        )

  def test_harness_sample_requires_explicit_dataset_before_lookup(self):
    with (
        patch.object(multiverse_cli, "_resolve_sample_path") as resolve_sample,
        patch.object(multiverse_cli, "_build_docker_image") as build,
    ):
      res = self.runner.invoke(
          multiverse_cli.cli, ["harness_serve", "sample-id"]
      )

    self.assertEqual(res.exit_code, 1, res.output)
    self.assertIn("No bundled default dataset", res.output)
    resolve_sample.assert_not_called()
    build.assert_not_called()

  def test_unknown_subcommand_fails(self):
    res = self.runner.invoke(multiverse_cli.cli, ["nonexistent-cmd"])
    self.assertNotEqual(res.exit_code, 0)


if __name__ == "__main__":
  unittest.main()
