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

"""Host-environment purity tests for the Vertex AI routing checks.

`VERTEX_RUNTIME_SETTING_NAMES` deliberately includes generic names such
as GOOGLE_APPLICATION_CREDENTIALS and GOOGLE_CLOUD_PROJECT. Unsetting those in
place erases unrelated host credentials, including for routes that never touch
Google, so validation must be pure and sanitization must happen only in an
explicit copied child mapping.
"""

import ast
import os
from pathlib import Path

import pytest

from multiverse.credentials import views
from multiverse.credentials.environment import EnvConfig
from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.credentials.environment import VertexRoutingUnsupportedError

# Generic, non-Vertex-specific names whose loss breaks unrelated host tooling.
GENERIC_GCP_NAMES = (
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GCLOUD_PROJECT",
    "GOOGLE_CLOUD_API_KEY",
)


@pytest.fixture(autouse=True)
def no_installed_credential_snapshot(monkeypatch):
  """Read configuration from the files these tests write, not a snapshot.

  `install_credential_snapshot()` sets a process-global that makes
  `EnvConfig.load` ignore its `env_path` argument entirely. Another test in
  the suite can leave one installed, which silently turns the env-file cases
  below into no-ops.
  """
  monkeypatch.setattr(views, "_ACTIVE_SNAPSHOT", None)


@pytest.fixture
def seeded_host_environment(monkeypatch):
  """Seed sentinel values for every Vertex AI runtime setting name."""
  expected = {}
  for name in VERTEX_RUNTIME_SETTING_NAMES:
    # A Vertex AI *selector* must stay absent; a truthy value would
    # legitimately fail closed and is covered by its own test below.
    value = f"host-owned-{name.lower()}"
    monkeypatch.setenv(name, value)
    expected[name] = value
  for name in VERTEX_RUNTIME_SETTING_NAMES:
    if name.startswith(
        ("GEMINI_USE_", "GOOGLE_GENAI_USE_", "ANTHROPIC_VERTEX_USE_")
    ):
      monkeypatch.delenv(name, raising=False)
      expected.pop(name, None)
  return expected


def assert_host_environment_preserved(expected):
  erased = [name for name in expected if os.environ.get(name) is None]
  rewritten = [
      name
      for name, value in expected.items()
      if os.environ.get(name) is not None and os.environ[name] != value
  ]
  assert not erased, f"validation erased host variables: {erased}"
  assert not rewritten, f"validation rewrote host variables: {rewritten}"


def test_env_config_load_does_not_mutate_host_environment(
    tmp_path, seeded_host_environment
):
  env_file = tmp_path / ".env"
  env_file.write_text("GEMINI_API_KEY=unit-test-key\n", encoding="utf-8")

  EnvConfig.load(env_file)

  assert_host_environment_preserved(seeded_host_environment)


def test_env_config_load_on_absent_file_does_not_mutate_host_environment(
    tmp_path, seeded_host_environment
):
  EnvConfig.load(tmp_path / "definitely-absent.env")

  assert_host_environment_preserved(seeded_host_environment)


def test_env_config_load_fails_closed_without_mutating_host(
    tmp_path, seeded_host_environment
):
  env_file = tmp_path / ".env"
  env_file.write_text("GEMINI_USE_VERTEX=true\n", encoding="utf-8")

  with pytest.raises(VertexRoutingUnsupportedError):
    EnvConfig.load(env_file)

  # Failing closed must not be a licence to mutate the host either.
  assert_host_environment_preserved(seeded_host_environment)


def test_require_vertex_disabled_in_env_file_is_pure(
    tmp_path, seeded_host_environment
):
  env_file = tmp_path / ".env"
  env_file.write_text("GEMINI_API_KEY=unit-test-key\n", encoding="utf-8")

  require_vertex_disabled_in_env_file(env_file)

  assert_host_environment_preserved(seeded_host_environment)


def test_model_validation_is_pure_for_a_non_google_route(
    seeded_host_environment,
):
  """Validating an OpenAI-only route leaves unrelated host GCP variables set."""
  from multiverse.model_registry.model_config import validate_vertex_disabled_for_model

  validate_vertex_disabled_for_model("openai/gpt-5.4")

  assert_host_environment_preserved(seeded_host_environment)
  for name in GENERIC_GCP_NAMES:
    assert (
        os.environ.get(name) is not None
    ), f"{name} was erased while validating a route with no Google involvement"


def test_every_genai_client_pins_an_explicit_transport():
  """Purity is only safe because no client infers its transport from ambient
  process state. Keep that invariant enforced rather than documented.
  """
  project_root = Path(__file__).resolve().parents[4]
  offenders = []
  for source_path in (project_root / "multiverse").rglob("*.py"):
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
      if not isinstance(node, ast.Call):
        continue
      function = node.func
      if not (
          isinstance(function, ast.Attribute)
          and function.attr == "Client"
          and isinstance(function.value, ast.Name)
          and function.value.id == "genai"
      ):
        continue
      keywords = {keyword.arg for keyword in node.keywords}
      if "vertexai" not in keywords:
        offenders.append(
            f"{source_path.relative_to(project_root)}:{node.lineno}"
        )

  assert not offenders, (
      "genai.Client(...) must pin vertexai= explicitly so a Vertex AI route"
      f" cannot be selected from ambient state: {offenders}"
  )
