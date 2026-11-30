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

"""Keep the command-line tests away from this checkout and from real servers."""

import os
from unittest import mock

from multiverse_cli import commands
from multiverse_cli import env_setup
import pytest


@pytest.fixture(autouse=True)
def the_test_folder_stands_for_the_checkout(monkeypatch):
  """The commands read .env and .env.eval from the checkout.

  A developer's checkout may hold real keys and a real Slack webhook, so the
  tests read the files of the folder they run in instead. A command that a
  test starts as a process of its own does the same in its launcher.
  """
  monkeypatch.setattr(env_setup, "checkout_dir", os.getcwd)


@pytest.fixture(autouse=True)
def no_results_directory_is_read():
  """`multiverse eval` reads the results directory for the model of a name.

  A test that is about that check replaces this stand-in with its own.
  """
  with mock.patch.object(commands, "_preflight_evaluation_model_or_exit"):
    yield


class _NoViewer:
  """Stands in for the result viewer of an evaluation: none is started."""

  address = None
  problem = "not started in tests"

  def __init__(self, *_arguments, **_options):
    pass

  def __enter__(self):
    return self

  def __exit__(self, *_exc):
    return None


@pytest.fixture(autouse=True)
def no_result_viewer_is_started():
  """`multiverse eval` starts the result viewer of its evaluation.

  A test that is about the viewer replaces this stand-in with its own.
  """
  with mock.patch.object(commands._viewer_process, "ResultViewer", _NoViewer):
    yield


@pytest.fixture(autouse=True)
def no_slack_message_is_sent(monkeypatch):
  """`multiverse eval` reads SLACK_WEBHOOK_URL from the .env of the checkout.

  A developer may have a real webhook there or in the shell, and no test may
  post to it. The stand-in covers the tests that call the command, and the
  webhook is taken out of the environment for the tests that start the
  command as a process of its own, in a folder without a .env. A test that
  is about the message replaces the stand-in with its own.
  """
  monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
  with mock.patch.object(commands, "_slack_webhook_url", return_value=None):
    yield


@pytest.fixture(autouse=True)
def no_api_key_is_asked_for(monkeypatch):
  """`multiverse eval` asks for the Gemini key in a terminal that has none.

  A test that runs the command on a pseudo-terminal would wait for an answer
  that nobody types. A key is therefore in the environment of every test, as
  on a machine that is set up; a test that is about the questions removes it.
  """
  monkeypatch.setenv("GEMINI_API_KEY", "a-key-of-the-tests")
