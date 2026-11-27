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

"""Tests for multiverse.utils.db_init_filter."""

import pytest

from multiverse.utils.db_init_filter import classify_db_init_shell_command
from multiverse.utils.db_init_filter import is_bundled_api_requirements_install
from multiverse.utils.db_init_filter import is_uv_bootstrap_install


@pytest.mark.parametrize(
    "command",
    (
        "uv pip install -r /content/APIs/requirements.txt",
        "uv pip install --no-cache -r '/content/APIs/requirements.txt'",
        "uv pip install --requirement=/content/APIs/requirements.txt --quiet",
    ),
)
def test_bundled_api_requirements_install_recognizes_trivial_variants(command):
  assert is_bundled_api_requirements_install(command) is True


@pytest.mark.parametrize(
    "command",
    (
        "pip install -r /content/APIs/requirements.txt",
        "uv pip install -r /tmp/requirements.txt",
        "uv pip install -r /content/APIs/requirements.txt extra-package",
    ),
)
def test_bundled_api_requirements_install_rejects_other_installs(command):
  assert is_bundled_api_requirements_install(command) is False


@pytest.mark.parametrize(
    "command",
    (
        "pip install uv",
        "pip install -q uv",
        "pip install --upgrade uv",
        "pip3 install uv",
        "python -m pip install uv",
        "python3 -m pip install uv",
    ),
)
def test_uv_bootstrap_install_recognizes_variants(command):
  assert is_uv_bootstrap_install(command) is True


@pytest.mark.parametrize(
    "command",
    (
        "pip install requests",
        "pip install uv requests",
        "uv pip install uv",
        "pip install",
        "echo pip install uv",
    ),
)
def test_uv_bootstrap_install_rejects_other_commands(command):
  assert is_uv_bootstrap_install(command) is False


@pytest.mark.parametrize(
    "command,expected",
    (
        ("uv pip install -r /content/APIs/requirements.txt", "skip_bundled"),
        ("pip install uv", "skip_uv_bootstrap"),
        ("pip install requests", "forbidden_install"),
        ("uv pip install -r /tmp/requirements.txt", "forbidden_install"),
        ("uv add requests", "forbidden_install"),
        ("python -m pip install numpy", "forbidden_install"),
        ("mkdir -p workspace", "run"),
        ("echo done", "run"),
    ),
)
def test_classify_db_init_shell_command(command, expected):
  assert classify_db_init_shell_command(command) == expected
