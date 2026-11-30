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

"""The limit on one model request: its default, setting, and bounds."""

import os
import subprocess
import sys

import pytest

import multiverse.config as config
from multiverse.leaderboard import submission_format

_ENV = "MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS"
_PRINT_LIMITS = (
    "from multiverse import config;"
    "from multiverse.providers import timeout;"
    "print(config.LLM_CALL_TIMEOUT_SECONDS,"
    " timeout.get_client_timeout(timeout.LLM_REQUEST_TIMEOUT_OPENAI))"
)


def in_a_new_process(setting):
  """Import the configuration in a new process, as every run does.

  The limit is fixed when a process starts, and other tests hold the
  constants of the module that is already imported, so the module is not
  reloaded here.
  """
  environment = {
      name: value for name, value in os.environ.items() if name != _ENV
  }
  if setting is not None:
    environment[_ENV] = setting
  return subprocess.run(
      [sys.executable, "-c", _PRINT_LIMITS],
      env=environment,
      capture_output=True,
      text=True,
      check=False,
  )


def test_the_variable_is_the_one_the_cli_and_the_runner_use():
  assert config.MODEL_CALL_TIMEOUT_ENV == _ENV


def test_the_default_limit_reaches_the_model_clients():
  done = in_a_new_process(None)

  assert done.returncode == 0, done.stderr
  assert done.stdout.split() == ["240", "240"]


def test_the_selected_limit_reaches_the_model_clients():
  done = in_a_new_process("1500")

  assert done.returncode == 0, done.stderr
  assert done.stdout.split() == ["1500", "1500"]


def test_a_process_does_not_start_with_a_setting_that_is_no_limit():
  done = in_a_new_process("soon")

  assert done.returncode != 0
  assert (
      f"{_ENV} must be a whole number of seconds from 1 to 3600; got 'soon'"
      in done.stderr
  )


def test_the_limit_is_read_from_a_given_environment():
  assert config.model_call_timeout_seconds({}) == 240
  assert config.model_call_timeout_seconds({_ENV: ""}) == 240
  assert config.model_call_timeout_seconds({_ENV: "  "}) == 240
  assert config.model_call_timeout_seconds({_ENV: "900"}) == 900
  assert config.model_call_timeout_seconds({_ENV: " 1 "}) == 1
  assert config.model_call_timeout_seconds({_ENV: "3600"}) == 3600


@pytest.mark.parametrize("value", ["0", "3601", "-5", "12.5", "soon"])
def test_a_setting_that_is_no_limit_is_refused_not_replaced(value):
  # The limit is recorded with the results, so a mistyped one must not turn
  # into the default without notice.
  with pytest.raises(ValueError) as refused:
    config.model_call_timeout_seconds({_ENV: value})

  assert str(refused.value) == (
      f"{_ENV} must be a whole number of seconds from 1 to 3600; got {value!r}"
  )


def test_a_submission_reads_a_result_without_a_limit_as_the_default():
  # The leaderboard's copy of the format cannot import this package, so it
  # states the default and the bounds itself.
  assert (
      submission_format.DEFAULT_MODEL_CALL_TIMEOUT_SECONDS
      == config.DEFAULT_LLM_CALL_TIMEOUT_SECONDS
  )
  assert (
      submission_format.MIN_MODEL_CALL_TIMEOUT_SECONDS
      == config.MIN_LLM_CALL_TIMEOUT_SECONDS
  )
  assert (
      submission_format.MAX_MODEL_CALL_TIMEOUT_SECONDS
      == config.MAX_LLM_CALL_TIMEOUT_SECONDS
  )
