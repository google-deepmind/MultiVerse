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

"""Tests of what the commands print for a model file that cannot be used."""

from unittest.mock import patch

from click.testing import CliRunner
from multiverse_cli import commands
from multiverse_cli import runtime
import pytest

from multiverse.model_registry.model_config import ModelFileError

# What the registry says when a user's file and a shipped one name one model.
_MESSAGE = (
    "configs/shipped.json: name: two files describe the model vllm/a-model:"
    " this one and configs/mine.json. A model has one file."
)


def test_a_command_ends_with_the_message_of_the_file_and_no_traceback():
  with patch(
      "multiverse.vllm_deployment.self_hosted.render_commands",
      side_effect=ModelFileError(_MESSAGE),
  ):
    result = CliRunner().invoke(commands.cli, ["vllm_commands", "a_model"])

  assert result.exit_code == 1
  assert result.output == f"Error: a model file cannot be used.\n{_MESSAGE}\n"
  assert isinstance(result.exception, SystemExit)


def test_another_error_of_a_command_is_not_taken_for_a_model_file():
  with patch(
      "multiverse.vllm_deployment.self_hosted.render_commands",
      side_effect=ValueError("something else"),
  ):
    result = CliRunner().invoke(commands.cli, ["vllm_commands", "a_model"])

  assert isinstance(result.exception, ValueError)
  assert "a model file cannot be used" not in result.output


def test_eval_reads_the_model_files_before_it_builds_the_image():
  with (
      patch.object(
          commands, "_read_model_files", side_effect=ModelFileError(_MESSAGE)
      ),
      patch.object(commands, "check_uv_installed"),
      patch.object(commands, "resolve_content_tar", return_value="content.tar"),
      patch.object(commands, "_sync_host_environment", return_value=False),
      patch.object(commands, "_preflight_dataset_or_exit") as dataset,
      patch.object(commands, "_check_default_settings_or_exit") as model_check,
      patch.object(commands, "_build_docker_image") as build,
      patch.object(commands, "_run_evaluation_process") as run,
  ):
    result = CliRunner().invoke(
        commands.cli,
        ["eval", "--action_model", "a_model", "--settings", "ST"],
    )

  assert result.exit_code == 1
  assert result.output.endswith(
      f"Error: a model file cannot be used.\n{_MESSAGE}\n"
  )
  # Nothing is downloaded, asked of a provider, built or run.
  dataset.assert_not_called()
  model_check.assert_not_called()
  build.assert_not_called()
  run.assert_not_called()


def test_reading_the_model_files_raises_the_error_of_a_file():
  with patch.object(
      runtime.importlib, "import_module", side_effect=ModelFileError(_MESSAGE)
  ) as imported:
    with pytest.raises(ModelFileError, match="two files describe the model"):
      runtime.read_model_files()

  imported.assert_called_once_with("multiverse.model_registry.model_config")


def test_reading_the_model_files_reports_nothing_else():
  # Any other failure belongs to the step of the command that meets it.
  with patch.object(
      runtime.importlib, "import_module", side_effect=RuntimeError("other")
  ):
    runtime.read_model_files()


def test_the_shipped_model_files_can_all_be_used():
  runtime.read_model_files()
