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

from unittest import mock

from multiverse_cli import commands
import pytest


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
def no_slack_message_is_sent():
  """`multiverse eval` reads SLACK_WEBHOOK_URL from the .env of the checkout.

  A developer may have a real webhook there, and no test may post to it. A
  test that is about the message replaces this stand-in with its own.
  """
  with mock.patch.object(commands, "_slack_webhook_url", return_value=None):
    yield
