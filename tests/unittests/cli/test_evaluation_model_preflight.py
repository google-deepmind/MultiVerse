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

"""`multiverse eval` refuses a name that holds results of another model."""

import json
from unittest.mock import patch

from click.testing import CliRunner
from multiverse_cli import commands
from multiverse_cli import runtime
import pytest

from multiverse import config
from multiverse.model_registry import model_config
from multiverse.results import run_layout

RUN_TS = "20261128_100000_000000-aaaaaaaa"


def _invoke_eval(arguments, model_of_the_name=None):
  """Runs `multiverse eval` with every step outside the command mocked.

  Args:
    arguments: The options of the command.
    model_of_the_name: What stands in for the check of the model of the
      evaluation; without one the check finds nothing.

  Returns:
    The result and the names of the mocked steps in the order they ran.
  """
  steps = []

  def step(name, result=None):
    def run(*_arguments, **_options):
      steps.append(name)
      return result

    return run

  def check(eval_name, action_model):
    steps.append(("model_of_the_name", eval_name, action_model))
    if model_of_the_name is not None:
      model_of_the_name()

  with (
      patch.object(commands, "check_uv_installed"),
      patch.object(commands, "resolve_content_tar", return_value="content.tar"),
      patch.object(commands, "_sync_host_environment", return_value=False),
      patch.object(commands, "_preflight_dataset_or_exit"),
      patch.object(commands, "_preflight_samples_or_exit"),
      patch.object(
          commands, "_preflight_evaluation_model_or_exit", side_effect=check
      ),
      patch.object(
          commands,
          "_check_default_settings_or_exit",
          side_effect=step("model_check"),
      ),
      patch.object(
          commands,
          "_build_docker_image",
          side_effect=step("build", "sha256:" + "e" * 64),
      ),
      patch.object(
          commands,
          "_run_evaluation_process",
          side_effect=step("run", (0, None)),
      ),
  ):
    result = CliRunner().invoke(commands.cli, ["eval", *arguments])
  return result, steps


def test_the_model_of_the_name_is_checked_before_a_request_or_a_build():
  result, steps = _invoke_eval([
      "--eval_name",
      "name",
      "--action_model",
      "gemini_3_5_flash",
      "--settings",
      "ST",
      "IF",
  ])

  assert result.exit_code == 0, result.output
  # Once for the call: the task settings of a name are one evaluation.
  assert steps == [
      ("model_of_the_name", "name/ST", "gemini_3_5_flash"),
      "model_check",
      "build",
      "run",
      "run",
  ]


def test_the_run_of_an_input_dataset_is_checked_under_its_own_name(tmp_path):
  dataset = tmp_path / "tasks.parquet"
  dataset.write_bytes(b"")
  result, steps = _invoke_eval([
      "--eval_name",
      "name",
      "--action_model",
      "gemini_3_5_flash",
      "--input",
      str(dataset),
  ])

  assert result.exit_code == 0, result.output
  assert steps[0] == ("model_of_the_name", "name", "gemini_3_5_flash")


def test_a_name_of_another_model_stops_the_command_before_everything_else():
  def refuse():
    raise SystemExit(1)

  result, steps = _invoke_eval(
      ["--eval_name", "name", "--action_model", "gemini_3_1_pro_high"],
      model_of_the_name=refuse,
  )

  assert result.exit_code == 1
  assert steps == [("model_of_the_name", "name/ST", "gemini_3_1_pro_high")]


@pytest.mark.parametrize(
    "arguments",
    (
        # The runner names the run, with the model in the name.
        ["--action_model", "gemini_3_5_flash", "--settings", "ST"],
        # The resolved name of a run with a self-hosted model has the
        # fingerprint of its vLLM route, which the runner computes.
        ["--eval_name", "name", "--action_model", "vllm/served-model"],
        [
            "--eval_name",
            "name",
            "--action_model",
            "gemini_3_5_flash",
            "--verifier_model",
            "vllm/served-model",
        ],
    ),
)
def test_the_runner_alone_checks_what_the_command_cannot_resolve(arguments):
  result, steps = _invoke_eval(arguments)

  assert result.exit_code == 0, result.output
  assert steps[:2] == ["model_check", "build"]


def _write_result(folder, sample, model):
  folder.mkdir(parents=True, exist_ok=True)
  (folder / f"{sample}.{RUN_TS}.json").write_text(
      json.dumps({"sample_id": sample, "model_name": model})
  )


def test_the_same_model_continues_and_another_model_is_refused(
    tmp_path, monkeypatch, capsys
):
  monkeypatch.setattr(config, "RESULTS_DIR", tmp_path)
  _write_result(tmp_path / "check" / "ST", "00001_a", "gemini-3.5-flash")
  # The registry prints a line for a name it resolves for the first time.
  model_config.get_model_configuration.cache_clear()

  # The alias of the model that the results name, for the same setting and
  # for the next one, and any model for a name without results.
  runtime.preflight_evaluation_model_or_exit("check/ST", "gemini_3_5_flash")
  runtime.preflight_evaluation_model_or_exit("check/IF", "gemini_3_5_flash")
  runtime.preflight_evaluation_model_or_exit("other/ST", "gemini_3_1_pro_high")
  # A check that finds nothing prints nothing.
  assert capsys.readouterr() == ("", "")

  model_config.get_model_configuration.cache_clear()
  with pytest.raises(SystemExit) as stopped:
    runtime.preflight_evaluation_model_or_exit(
        "check/IF", "gemini_3_1_pro_high"
    )

  assert stopped.value.code == 1
  printed = capsys.readouterr()
  assert printed.out == ""
  assert printed.err == (
      "Error: The evaluation 'check' holds results of the model"
      f" gemini-3.5-flash, in {tmp_path / 'check' / 'ST'}. An evaluation is"
      " tied to one model. Use a different --eval_name to evaluate"
      " gemini-3.1-pro-preview.\n"
  )
  # Nothing was written.
  assert sorted(path.name for path in (tmp_path / "check").iterdir()) == ["ST"]


def test_a_check_that_cannot_be_made_is_left_to_the_runner(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(config, "RESULTS_DIR", tmp_path)
  _write_result(tmp_path / "check", "00001_a", "gemini-3.5-flash")

  def broken(*_arguments):
    raise RuntimeError("the results directory cannot be read")

  monkeypatch.setattr(run_layout, "check_evaluation_model", broken)

  runtime.preflight_evaluation_model_or_exit("check", "gemini_3_1_pro_high")
