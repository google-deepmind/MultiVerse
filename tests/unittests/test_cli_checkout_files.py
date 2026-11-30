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

"""The commands read .env and .env.eval from the checkout, from any folder.

Outside tests/unittests/cli, whose conftest puts the test folder in place of
the checkout.
"""

from pathlib import Path

from multiverse_cli import env_setup

from multiverse import config
from multiverse.benchmark import runner


def test_the_env_files_are_those_of_the_checkout_from_any_folder(
    tmp_path, monkeypatch
):
  monkeypatch.chdir(tmp_path)

  checkout = Path(env_setup.checkout_dir())
  assert checkout == config.PROJECT_ROOT.resolve()
  assert Path(env_setup.env_file_path()) == checkout / ".env"
  assert runner.env_path == config.PROJECT_ROOT / ".env"
