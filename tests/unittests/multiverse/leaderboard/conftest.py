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

"""A complete valid submission, built once for the leaderboard tests."""

import copy

import pytest

from tests.unittests.multiverse.leaderboard import builders


@pytest.fixture(scope="session")
def _valid_submission():
  return builders.submission()


@pytest.fixture
def valid(_valid_submission):
  """A valid score file of all 400 tasks and its members, free to change."""
  document, members = _valid_submission
  return copy.deepcopy(document), dict(members)


@pytest.fixture(scope="session")
def evaluation_folders(tmp_path_factory):
  """Four finished evaluations of all 400 tasks. Tests must not change them."""
  return builders.write_evaluations(tmp_path_factory.mktemp("evaluations"))
