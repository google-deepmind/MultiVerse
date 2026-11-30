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

"""Tests for multiverse.vllm_deployment.config."""

import copy
import json
import os
from pathlib import Path

from pydantic import ValidationError
import pytest

from multiverse.vllm_deployment.config import DEFAULT_PROFILES_PATH
from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.config import load_server_config
from multiverse.vllm_deployment.config import load_server_tokens
from multiverse.vllm_deployment.config import ModelProfile
from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.config import read_token_file
from multiverse.vllm_deployment.config import require_gpu_count
from multiverse.vllm_deployment.config import require_managed_profile
from multiverse.vllm_deployment.config import require_pinned_revision
from multiverse.vllm_deployment.config import resolve_profile_runtime
from multiverse.vllm_deployment.config import ServerConfig
from multiverse.vllm_deployment.config import validate_immutable_image_ref
from multiverse.vllm_deployment.config import validate_server_config_profiles
from multiverse.vllm_deployment.config import VllmConfigurationError

REVISION = "a" * 40
DIGEST = "1" * 64


def _profile(**overrides):
  value = {
      "repository": "Example/Model-8B",
      "revision": REVISION,
      "served_model_name": "example-8b",
      "tensor_parallel_size": 1,
      "max_model_len": 262144,
      "gpu_memory_utilization": 0.9,
      "max_num_seqs": 16,
      "max_num_batched_tokens": 65536,
      "dtype": "auto",
      "disable_custom_all_reduce": True,
      "enable_prefix_caching": True,
      "stream_interval": 20,
      "language_model_only": True,
      "enable_auto_tool_choice": True,
      "tool_call_parser": "hermes",
      "reasoning_parser": "deepseek_r1",
  }
  value.update(overrides)
  return value


def _registry(**profile_overrides):
  return ProfileRegistry.model_validate({
      "schema_version": 1,
      "profiles": {"example-8b": _profile(**profile_overrides)},
  })


def _model_file(
    profile_id: str, generation=None, capabilities=None, **profile_overrides
):
  """A complete model declaration; capabilities overrides merge in."""
  profile = _profile(**profile_overrides)
  name = profile.pop("served_model_name")
  return {
      "alias": profile_id.replace("-", "_"),
      "name": name,
      "provider": "vllm",
      "capabilities": {
          "supports_thinking": False,
          "supports_sampling": True,
          **(capabilities or {}),
      },
      "generation": generation or {},
      "deployment": {"profile_id": profile_id, **profile},
  }


def _write_model_dir(tmp_path: Path, *payloads, filenames=None) -> Path:
  directory = tmp_path / "profiles"
  directory.mkdir(exist_ok=True)
  for index, payload in enumerate(payloads):
    name = (filenames or {}).get(
        index, f"{payload['deployment']['profile_id']}.json"
    )
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")
  return directory


def _runtime(**overrides):
  value = {
      "gpu_ids": ["0"],
      "shared_memory_bytes": 64 * 1024 * 1024,
      "tmpfs_bytes": 1024 * 1024,
      "pids_limit": 32,
      "log_max_size_bytes": 64 * 1024,
      "inference_max_body_bytes": 384 * 1024,
      "startup_timeout_seconds": 30,
  }
  value.update(overrides)
  return value


def _server_payload(tmp_path: Path, **overrides):
  value = {
      "schema_version": 1,
      "container_engine": "docker",
      "image_ref": f"registry.example.invalid/multiverse/vllm@sha256:{DIGEST}",
      "expected_image_id": f"sha256:{'2' * 64}",
      "expected_platform": "linux/amd64",
      "model_root": str(tmp_path / "models"),
      "runtime_cache_root": str(tmp_path / "cache"),
      "state_dir": str(tmp_path / "state"),
      "controller_id_file": str(tmp_path / "state" / "controller-id"),
      "state_file": str(tmp_path / "state" / "deployment.json"),
      "lock_file": str(tmp_path / "state" / "controller.lock"),
      "control_token_file": str(tmp_path / "secrets" / "control.token"),
      "inference_token_file": str(tmp_path / "secrets" / "inference.token"),
      "hf_token_file": None,
      "podman_home": None,
      "podman_runtime_dir": None,
      "controller_host": "127.0.0.1",
      "controller_port": 8000,
      "inference_host": "127.0.0.1",
      "inference_port": 8777,
      "container_port": 8000,
      "profiles": {"example-8b": _runtime()},
  }
  value.update(overrides)
  return value


def _server(tmp_path: Path, **overrides):
  return ServerConfig.model_validate(_server_payload(tmp_path, **overrides))


def _write_token(path: Path, value: str, mode: int = 0o600):
  path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  path.write_text(value + "\n", encoding="ascii")
  path.chmod(mode)


def test_checked_in_profiles_and_example_are_strictly_valid():
  registry = load_profile_registry()
  example = Path(
      "multiverse/vllm_deployment/server_config.example.json"
  ).resolve()
  server = load_server_config(example, registry)

  assert {
      "qwen3.6-35b-a3b",
      "qwen3.6-35b-a3b-fp8-a40",
  } <= set(registry.profiles)
  assert server.image_ref == server.expected_image_id
  profile = registry.profiles["qwen3.6-35b-a3b"]
  assert profile.revision == "995ad96eacd98c81ed38be0c5b274b04031597b0"
  assert profile.tensor_parallel_size == 2
  assert profile.tool_call_parser == "qwen3_xml"
  assert profile.pytorch_cuda_alloc_conf == "expandable_segments:True"
  a40 = registry.profiles["qwen3.6-35b-a3b-fp8-a40"]
  assert a40.repository == "Qwen/Qwen3.6-35B-A3B-FP8"
  assert a40.revision == "95a723d08a9490559dae23d0cff1d9466213d989"
  assert a40.tensor_parallel_size == 1
  assert a40.max_model_len == 262144
  assert a40.quantization == "fp8"
  assert a40.tool_call_parser == "qwen3_coder"
  assert set(server.profiles) <= set(registry.profiles)
  assert server.container_engine == "podman"
  for served in ("qwen3.6-35b-a3b", "qwen3.6-35b-a3b-fp8"):
    from multiverse.model_registry.model_config import get_model_configuration

    info = get_model_configuration(f"vllm/{served}", vllm_profile="local")
    assert info.supports_thinking
    assert info.max_tokens == 81920
    assert info.context_window == 262144


def test_podman_requires_dedicated_home_and_runtime_paths(tmp_path: Path):
  with pytest.raises(ValidationError, match="required for Podman"):
    ServerConfig.model_validate(
        _server_payload(tmp_path, container_engine="podman")
    )

  podman = _server(
      tmp_path,
      container_engine="podman",
      podman_home=tmp_path / "podman-home",
      podman_runtime_dir=tmp_path / "podman-runtime",
  )
  assert podman.container_engine == "podman"

  with pytest.raises(ValidationError, match="must be absent"):
    ServerConfig.model_validate(
        _server_payload(tmp_path, podman_home=tmp_path / "unexpected-home")
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state_dir", Path("cache/example-8b")),
        ("runtime_cache_root", Path("models/cache")),
        ("model_root", Path("state/models")),
    ],
)
def test_runtime_service_roots_must_not_contain_each_other(
    tmp_path: Path, field: str, value: Path
) -> None:
  payload = _server_payload(tmp_path, **{field: str(tmp_path / value)})
  if field == "state_dir":
    payload.update({
        "controller_id_file": str(tmp_path / value / "controller-id"),
        "state_file": str(tmp_path / value / "deployment.json"),
        "lock_file": str(tmp_path / value / "controller.lock"),
    })

  with pytest.raises(ValidationError, match="must not overlap"):
    ServerConfig.model_validate(payload)


def test_controller_state_files_must_be_directly_under_state_root(
    tmp_path: Path,
) -> None:
  payload = _server_payload(
      tmp_path,
      state_file=str(tmp_path / "elsewhere" / "deployment.json"),
  )

  with pytest.raises(ValidationError, match="direct children"):
    ServerConfig.model_validate(payload)


def test_token_files_must_not_be_under_any_runtime_service_root(
    tmp_path: Path,
) -> None:
  payload = _server_payload(
      tmp_path,
      inference_token_file=str(tmp_path / "state" / "inference.token"),
  )

  with pytest.raises(ValidationError, match="runtime service roots"):
    ServerConfig.model_validate(payload)


def test_models_are_frozen_and_forbid_unknown_fields():
  profile = ModelProfile.model_validate(_profile())
  with pytest.raises(ValidationError):
    profile.repository = "Other/Model"
  with pytest.raises(ValidationError, match="extra_forbidden"):
    ModelProfile.model_validate({**_profile(), "extra_args": "--shell"})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repository", "Example/Model; touch /tmp/pwn"),
        ("repository", "../Model"),
        ("revision", "--upload-pack=id"),
        ("revision", "main; id"),
        ("revision", "a..b"),
        ("revision", ""),
        ("served_model_name", "--model"),
        ("served_model_name", "model/name"),
        ("tensor_parallel_size", "1"),
        ("tensor_parallel_size", 0),
        ("gpu_memory_utilization", "0.9"),
        ("gpu_memory_utilization", 1.5),
        ("max_num_seqs", "16"),
        ("max_model_len", 0),
        ("stream_interval", 0),
        ("enable_auto_tool_choice", 1),
        ("enable_prefix_caching", "true"),
        # A text value is one inert command-line word: never another flag,
        # and never whitespace, a quote or a shell metacharacter.
        ("dtype", "--trust-remote-code"),
        ("dtype", "float 32"),
        ("dtype", ""),
        ("quantization", "fp8;id"),
        ("tool_call_parser", "-hermes"),
        ("tool_call_parser", "hermes --api-key x"),
        ("tool_call_parser", "$(id)"),
        ("reasoning_parser", "qwen3|sh"),
        ("reasoning_parser", "qwen3'"),
        ("pytorch_cuda_alloc_conf", "expandable_segments:True x"),
        ("pytorch_cuda_alloc_conf", "`id`"),
        ("pytorch_cuda_alloc_conf", "a" * 129),
    ],
)
def test_profile_rejects_untrusted_or_loosely_typed_values(field, value):
  with pytest.raises(ValidationError):
    ModelProfile.model_validate(_profile(**{field: value}))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        # No field has a list of allowed values; the vLLM server decides
        # which parser, dtype, quantization or allocator setting it supports.
        ("revision", "main"),
        ("revision", "v1.0"),
        ("revision", "refs/pr/12"),
        ("revision", "995ad96"),
        ("revision", "A" * 40),
        ("dtype", "float32"),
        ("dtype", "bfloat16"),
        ("quantization", "awq"),
        ("quantization", "bitsandbytes"),
        ("tool_call_parser", "unknown"),
        ("tool_call_parser", "llama3_json"),
        ("tool_call_parser", "Mistral.v11"),
        ("reasoning_parser", "unknown"),
        ("reasoning_parser", "openai_gptoss"),
        ("pytorch_cuda_alloc_conf", "expandable_segments:True"),
        ("pytorch_cuda_alloc_conf", "max_split_size_mb:128"),
        (
            "pytorch_cuda_alloc_conf",
            "expandable_segments:True,max_split_size_mb:128",
        ),
    ],
)
def test_profile_accepts_any_safely_spelled_value(field, value):
  profile = ModelProfile.model_validate(_profile(**{field: value}))
  assert getattr(profile, field) == value


_OPTIONAL_PROFILE_FIELDS = (
    "revision",
    "tensor_parallel_size",
    "gpu_memory_utilization",
    "max_num_seqs",
    "max_num_batched_tokens",
    "dtype",
    "quantization",
    "disable_custom_all_reduce",
    "enable_prefix_caching",
    "stream_interval",
    "language_model_only",
    "tool_call_parser",
    "reasoning_parser",
    "pytorch_cuda_alloc_conf",
)


def test_profile_requires_only_the_repository_and_the_context_length():
  minimal = {
      "repository": "Example/Model-8B",
      "max_model_len": 32768,
      "served_model_name": "example-8b",
  }
  profile = ModelProfile.model_validate(minimal)
  for field in _OPTIONAL_PROFILE_FIELDS:
    assert getattr(profile, field) is None, field
  assert profile.enable_auto_tool_choice is False
  assert set(ModelProfile.model_fields) == {
      *minimal,
      *_OPTIONAL_PROFILE_FIELDS,
      "enable_auto_tool_choice",
  }
  for required in minimal:
    incomplete = {
        key: value for key, value in minimal.items() if key != required
    }
    with pytest.raises(ValidationError, match=required):
      ModelProfile.model_validate(incomplete)


@pytest.mark.parametrize("field", _OPTIONAL_PROFILE_FIELDS)
def test_each_optional_profile_field_may_be_absent_or_null(field):
  complete = _profile(
      quantization="fp8", pytorch_cuda_alloc_conf="expandable_segments:True"
  )
  # Auto tool choice follows the parser, so it is left to be derived here.
  complete.pop("enable_auto_tool_choice")
  absent = {key: value for key, value in complete.items() if key != field}
  for payload in (absent, {**absent, field: None}):
    profile = ModelProfile.model_validate(payload)
    assert getattr(profile, field) is None
    assert profile.enable_auto_tool_choice is (field != "tool_call_parser")


def test_auto_tool_choice_is_derived_from_the_tool_call_parser():
  without = _profile()
  without.pop("enable_auto_tool_choice")
  assert ModelProfile.model_validate(without).enable_auto_tool_choice is True
  without.pop("tool_call_parser")
  assert ModelProfile.model_validate(without).enable_auto_tool_choice is False
  # Written out and consistent with the parser, both spellings are accepted.
  assert ModelProfile.model_validate(_profile()).enable_auto_tool_choice is True
  assert (
      ModelProfile.model_validate(
          {**without, "enable_auto_tool_choice": False}
      ).enable_auto_tool_choice
      is False
  )
  # A derived value and a written one are the same profile.
  assert ModelProfile.model_validate(
      {**_profile(), "enable_auto_tool_choice": None}
  ) == ModelProfile.model_validate(_profile())


def test_profile_parser_settings_must_be_coherent():
  with pytest.raises(ValidationError, match="required") as missing_parser:
    ModelProfile.model_validate(_profile(tool_call_parser=None))
  with pytest.raises(ValidationError, match="must be absent") as disabled:
    ModelProfile.model_validate(_profile(enable_auto_tool_choice=False))
  for error in (missing_parser, disabled):
    assert "true exactly when a tool_call_parser is given" in str(error.value)
  with pytest.raises(ValidationError, match="must not exceed"):
    ModelProfile.model_validate(
        _profile(max_num_batched_tokens=262145, max_model_len=262144)
    )


def test_registry_rejects_duplicate_served_names_and_unsafe_profile_ids():
  payload = {
      "schema_version": 1,
      "profiles": {
          "one": _profile(),
          "two": _profile(revision="b" * 40),
      },
  }
  with pytest.raises(ValidationError, match="must be unique"):
    ProfileRegistry.model_validate(payload)

  payload["profiles"] = {"../escape": _profile()}
  with pytest.raises(ValidationError, match="profile IDs"):
    ProfileRegistry.model_validate(payload)


def test_json_loader_rejects_duplicate_keys(tmp_path: Path):
  directory = tmp_path / "profiles"
  directory.mkdir()
  (directory / "example-8b.json").write_text(
      '{"alias":"example_8b","alias":"example_8b","profile_id":"example-8b"}',
      encoding="utf-8",
  )
  with pytest.raises(VllmConfigurationError, match="duplicate JSON field"):
    load_profile_registry(directory)


def test_directory_loader_reads_one_model_per_file(tmp_path: Path):
  directory = _write_model_dir(
      tmp_path,
      _model_file(
          "example-8b",
          generation={"thinking_level": "HIGH"},
          capabilities={
              "max_output_tokens": 4096,
              "supports_thinking": True,
              "thinking_efforts": ["low", "medium", "high"],
          },
      ),
      _model_file(
          "example-8b-fp8",
          served_model_name="example-8b-fp8",
          revision="b" * 40,
          quantization="fp8",
      ),
  )
  (directory / "notes.txt").write_text("ignored", encoding="utf-8")

  registry = load_profile_registry(directory)

  assert set(registry.profiles) == {"example-8b", "example-8b-fp8"}
  assert registry.profiles["example-8b-fp8"].quantization == "fp8"
  assert not hasattr(registry, "clients")
  assert registry.profiles["example-8b"].served_model_name == "example-8b"


def test_per_file_registry_hash_matches_inline_registry_without_client(
    tmp_path: Path,
):
  directory = _write_model_dir(
      tmp_path,
      _model_file("example-8b", capabilities={"max_output_tokens": 1024}),
  )

  from_files = load_profile_registry(directory)

  assert from_files.profile_hash("example-8b") == _registry().profile_hash(
      "example-8b"
  )


@pytest.mark.parametrize(
    ("payload", "filename", "message"),
    [
        (
            {**_model_file("example-8b"), "schema_version": 1},
            None,
            "schema_version",
        ),
        (
            _model_file(
                "example-8b", capabilities={"supports_thinking": "yes"}
            ),
            None,
            "supports_thinking",
        ),
        (
            _model_file("example-8b", generation={"temperature": 0.5}),
            None,
            "temperature",
        ),
        (
            _model_file(
                "example-8b", capabilities={"max_output_tokens": 262145}
            ),
            None,
            "max_output_tokens must not exceed",
        ),
        (
            _model_file("example-8b", capabilities={"context_window": 262145}),
            None,
            "context_window must not exceed",
        ),
        (_model_file("example-8b", extra_flag=True), None, "extra_flag"),
    ],
)
def test_directory_loader_rejects_file_level_errors(
    tmp_path: Path, payload, filename, message
):
  directory = _write_model_dir(
      tmp_path, payload, filenames={0: filename} if filename else None
  )
  with pytest.raises(VllmConfigurationError, match=message) as info:
    load_profile_registry(directory)
  assert (filename or "example-8b.json") in str(info.value)


def test_client_capabilities_may_be_smaller_than_the_server_limit(tmp_path):
  payload = _model_file("example-8b")
  payload["capabilities"].update(
      context_window=4096, max_input_tokens=3072, max_output_tokens=1024
  )
  directory = _write_model_dir(tmp_path, payload)
  assert "example-8b" in load_profile_registry(directory).profiles


@pytest.mark.parametrize(
    "field", ["context_window", "max_input_tokens", "max_output_tokens"]
)
def test_client_capabilities_cannot_exceed_server_limit(tmp_path, field):
  payload = _model_file("example-8b")
  payload["capabilities"][field] = 262145
  directory = _write_model_dir(tmp_path, payload)
  with pytest.raises(
      VllmConfigurationError,
      match=f"capabilities.{field} must not exceed deployment.max_model_len",
  ):
    load_profile_registry(directory)


def test_client_only_vllm_model_is_not_a_hosted_profile(tmp_path):
  payload = _model_file("example-8b", capabilities={"max_output_tokens": 1024})
  payload.pop("deployment")
  directory = tmp_path / "profiles"
  directory.mkdir()
  (directory / "client-only.json").write_text(json.dumps(payload))
  from multiverse.model_registry.model_config import _load_model_registrations

  registration = _load_model_registrations(directory)[0][1]
  assert registration.to_model_info().max_tokens == 1024
  assert load_profile_registry(directory).profiles == {}


def _self_hosted_file(alias="self_hosted", name="self-hosted-8b", **deployment):
  """A model file whose deployment section has no profile_id."""
  return {
      "alias": alias,
      "name": name,
      "provider": "vllm",
      "capabilities": {
          "context_window": 32768,
          "max_output_tokens": 4096,
          "supports_thinking": False,
          "supports_sampling": True,
      },
      "generation": {},
      "deployment": {
          "repository": "Example/Model-8B",
          "max_model_len": 32768,
          **deployment,
      },
  }


def _write_named(tmp_path: Path, **payloads) -> Path:
  directory = tmp_path / "profiles"
  directory.mkdir(parents=True, exist_ok=True)
  for filename, payload in payloads.items():
    (directory / f"{filename}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
  return directory


def test_self_hosted_recipe_is_a_model_but_not_a_managed_profile(tmp_path):
  from multiverse.model_registry.model_config import _load_model_registrations

  directory = _write_named(
      tmp_path,
      recipe=_self_hosted_file(
          tool_call_parser="llama3_json", reasoning_parser="deepseek_r1"
      ),
      managed=_model_file("example-8b"),
  )

  registrations = {
      registration.alias: registration
      for _, registration in _load_model_registrations(directory)
  }
  # The recipe is an ordinary vLLM model for evaluation ...
  info = registrations["self_hosted"].to_model_info()
  assert info.transport == "vllm"
  assert info.context_window == 32768
  assert registrations["self_hosted"].deployment["tool_call_parser"] == (
      "llama3_json"
  )
  # ... and it registers nothing with the secured controller.
  registry = load_profile_registry(directory)
  assert set(registry.profiles) == {"example-8b"}
  assert "self-hosted-8b" not in {
      profile.served_model_name for profile in registry.profiles.values()
  }


def test_self_hosted_recipe_does_not_change_a_managed_profile_hash(tmp_path):
  alone = _write_named(tmp_path / "alone", managed=_model_file("example-8b"))
  together = _write_named(
      tmp_path / "together",
      managed=_model_file("example-8b"),
      recipe=_self_hosted_file(),
  )
  assert load_profile_registry(together).profile_hash(
      "example-8b"
  ) == load_profile_registry(alone).profile_hash("example-8b")


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            _self_hosted_file(tool_call_parser="--api-key"),
            "tool_call_parser must start with a letter or digit",
        ),
        (
            {
                **_self_hosted_file(),
                "deployment": {"repository": "Example/Model-8B"},
            },
            "max_model_len",
        ),
        (
            {**_self_hosted_file(), "deployment": {"max_model_len": 32768}},
            "repository",
        ),
        (
            _self_hosted_file(max_model_len=16384),
            (
                "capabilities.context_window must not exceed"
                " deployment.max_model_len"
            ),
        ),
        (
            _self_hosted_file(enable_auto_tool_choice=True),
            "tool_call_parser is required",
        ),
        (
            _self_hosted_file(profile_id="Not Safe"),
            "deployment.profile_id",
        ),
        (
            _self_hosted_file(served_model_name="other"),
            "deployment.served_model_name: use the model's name field",
        ),
        (_self_hosted_file(extra_args="--shell"), "extra_args"),
    ],
)
def test_self_hosted_recipe_is_still_validated_by_both_readers(
    tmp_path, payload, message
):
  from multiverse.model_registry.model_config import _load_model_registrations

  directory = _write_named(tmp_path, recipe=payload)
  for load in (_load_model_registrations, load_profile_registry):
    with pytest.raises(ValueError, match=message):
      load(directory)


def test_checked_in_qwen_profile_identities_are_unchanged():
  """The complete profiles hash exactly as before the schema was relaxed.

  The values were recorded from origin/main c34c190, where every field was
  required. A deployment whose running container or report was made there
  must still match.
  """
  registry = load_profile_registry()
  assert registry.profile_hash("qwen3.6-35b-a3b") == (
      "ff44f90cf7d77db5047f3ef26b47f252810e5e54252ee0a58fa3cc763b7393f5"
  )
  assert registry.profile_hash("qwen3.6-35b-a3b-fp8-a40") == (
      "161e7032e284374f4077874eeecc63ddabc9e7c98228dcc198494ec8d225d9ee"
  )
  assert registry.profiles["qwen3.6-35b-a3b-fp8-a40"].model_dump(
      mode="json"
  ) == {
      "disable_custom_all_reduce": True,
      "dtype": "auto",
      "enable_auto_tool_choice": True,
      "enable_prefix_caching": True,
      "gpu_memory_utilization": 0.94,
      "language_model_only": True,
      "max_model_len": 262144,
      "max_num_batched_tokens": 8192,
      "max_num_seqs": 4,
      "pytorch_cuda_alloc_conf": "expandable_segments:True",
      "quantization": "fp8",
      "reasoning_parser": "qwen3",
      "repository": "Qwen/Qwen3.6-35B-A3B-FP8",
      "revision": "95a723d08a9490559dae23d0cff1d9466213d989",
      "served_model_name": "qwen3.6-35b-a3b-fp8",
      "stream_interval": 20,
      "tensor_parallel_size": 1,
      "tool_call_parser": "qwen3_coder",
  }


def test_written_and_derived_auto_tool_choice_hash_the_same():
  derived = _profile()
  derived.pop("enable_auto_tool_choice")
  written = ProfileRegistry.model_validate(
      {"schema_version": 1, "profiles": {"example-8b": _profile()}}
  )
  left_out = ProfileRegistry.model_validate(
      {"schema_version": 1, "profiles": {"example-8b": derived}}
  )
  assert written.profile_hash("example-8b") == left_out.profile_hash(
      "example-8b"
  )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"revision": None},
            (
                "example-8b: the secured deployment needs deployment.revision"
                " to be a full 40-character lowercase commit, and it is not set"
            ),
        ),
        (
            {"revision": "main"},
            (
                "needs deployment.revision to be a full 40-character lowercase"
                " commit, and it is 'main'.*a branch or tag can move"
            ),
        ),
        (
            {"tensor_parallel_size": None},
            (
                "example-8b: the secured deployment needs"
                " deployment.tensor_parallel_size, and it is not set.*explicit"
                " GPU IDs"
            ),
        ),
    ],
)
def test_secured_host_names_what_an_enabled_profile_lacks(
    tmp_path, overrides, message
):
  """The schema accepts these profiles; the secured deployment does not."""
  registry = _registry(**overrides)
  config = _server(tmp_path)
  with pytest.raises(VllmConfigurationError, match=message):
    validate_server_config_profiles(config, registry)
  with pytest.raises(VllmConfigurationError, match=message):
    resolve_profile_runtime("example-8b", registry, config)
  path = tmp_path / "server.json"
  path.write_text(json.dumps(_server_payload(tmp_path)), encoding="utf-8")
  with pytest.raises(VllmConfigurationError, match=message):
    load_server_config(path, registry)


def test_secured_host_checks_only_the_profiles_it_enables(tmp_path):
  registry = ProfileRegistry.model_validate({
      "schema_version": 1,
      "profiles": {
          "example-8b": _profile(),
          "not-enabled": {
              "repository": "Example/Other-8B",
              "max_model_len": 32768,
              "served_model_name": "other-8b",
              "revision": "main",
          },
      },
  })
  resolved = resolve_profile_runtime("example-8b", registry, _server(tmp_path))
  assert resolved.model.revision == REVISION
  assert require_pinned_revision("example-8b", resolved.model) == REVISION
  assert require_gpu_count("example-8b", resolved.model) == 1


def test_secured_tools_explain_a_profile_that_is_not_managed(tmp_path):
  directory = _write_named(tmp_path, recipe=_self_hosted_file())
  registry = load_profile_registry(directory)
  assert registry.profiles == {}
  with pytest.raises(VllmConfigurationError) as error:
    require_managed_profile("self-hosted-8b", registry, directory)
  message = str(error.value)
  assert "unknown profile: self-hosted-8b" in message
  assert str(directory) in message
  assert '"profile_id": "self-hosted-8b"' in message
  assert "self-hosted recipe" in message
  unknown = _server_payload(tmp_path)
  unknown["profiles"] = {"self-hosted-8b": _runtime()}
  with pytest.raises(
      VllmConfigurationError,
      match="unknown profiles.*deployment.profile_id of a model file",
  ):
    validate_server_config_profiles(
        ServerConfig.model_validate(unknown), registry
    )


def test_directory_loader_rejects_cross_file_duplicates(tmp_path: Path):
  directory = _write_model_dir(
      tmp_path,
      _model_file("one"),
      _model_file("two", revision="b" * 40),
  )
  with pytest.raises(
      VllmConfigurationError, match="served_model_name values must be unique"
  ):
    load_profile_registry(directory)


def test_directory_loader_rejects_missing_empty_or_file_paths(tmp_path: Path):
  with pytest.raises(VllmConfigurationError, match="directory is missing"):
    load_profile_registry(tmp_path / "absent")
  empty = tmp_path / "empty"
  empty.mkdir()
  with pytest.raises(VllmConfigurationError, match="has no JSON files"):
    load_profile_registry(empty)
  single_file = tmp_path / "profiles.json"
  single_file.write_text("{}", encoding="utf-8")
  with pytest.raises(VllmConfigurationError, match="directory is missing"):
    load_profile_registry(single_file)


def test_file_names_do_not_change_deployment_hash(tmp_path):
  directory = _write_model_dir(
      tmp_path, _model_file("example-8b"), filenames={0: "renamed.json"}
  )
  assert load_profile_registry(directory).profile_hash(
      "example-8b"
  ) == _registry().profile_hash("example-8b")


def test_api_only_directory_has_no_managed_deployments(tmp_path):
  (tmp_path / "api.json").write_text(
      json.dumps({"alias": "api", "name": "api", "provider": "openai"})
  )
  assert load_profile_registry(tmp_path).profiles == {}


def test_profile_hash_is_canonical_and_identity_sensitive():
  registry = _registry()
  reordered = _profile()
  reordered = {key: reordered[key] for key in reversed(reordered)}
  registry_reordered = ProfileRegistry.model_validate(
      {"profiles": {"example-8b": reordered}, "schema_version": 1}
  )
  changed = _registry(served_model_name="example-8b-v2")

  assert registry.profile_hash("example-8b") == registry_reordered.profile_hash(
      "example-8b"
  )
  assert registry.profile_hash("example-8b") != changed.profile_hash(
      "example-8b"
  )
  assert len(registry.profile_hash("example-8b")) == 64


@pytest.mark.parametrize(
    "value",
    [
        "vllm/vllm-openai:latest",
        "vllm/vllm-openai@sha256:short",
        f"vllm/vllm-openai:latest@sha256:{DIGEST}",
        f"VLLM/vllm-openai@sha256:{DIGEST}",
        f"vllm/vllm-openai;touch@sha256:{DIGEST}",
        f"vllm/vllm-openai@sha256:{DIGEST}\n",
    ],
)
def test_image_reference_rejects_mutable_or_unsafe_values(value):
  with pytest.raises(ValueError):
    validate_immutable_image_ref(value)


def test_image_reference_accepts_digest_and_registry_port():
  value = f"registry.example.invalid:5000/multiverse/vllm@sha256:{DIGEST}"
  assert validate_immutable_image_ref(value) == value
  local_image_id = f"sha256:{DIGEST}"
  assert validate_immutable_image_ref(local_image_id) == local_image_id


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("controller_host", "0.0.0.0"),
        ("inference_host", "localhost"),
        ("model_root", "relative/models"),
        ("model_root", "/srv/../models"),
        ("inference_port", "8777"),
        ("profiles", {}),
        ("profiles", {"example-8b": _runtime(gpu_ids=["all"])}),
        ("profiles", {"example-8b": _runtime(gpu_ids=["0", "0"])}),
        ("profiles", {"../escape": _runtime()}),
    ],
)
def test_server_config_rejects_unsafe_or_loose_values(tmp_path, field, value):
  with pytest.raises((ValidationError, ValueError, TypeError)):
    ServerConfig.model_validate(_server_payload(tmp_path, **{field: value}))


def test_server_config_forbids_unknown_fields(tmp_path: Path):
  with pytest.raises(ValidationError, match="extra_forbidden"):
    ServerConfig.model_validate(
        _server_payload(tmp_path, container_name="caller-controlled")
    )


def test_local_image_reference_must_match_expected_id(tmp_path: Path):
  with pytest.raises(ValidationError, match="must equal"):
    ServerConfig.model_validate(
        _server_payload(
            tmp_path,
            image_ref=f"sha256:{'3' * 64}",
            expected_image_id=f"sha256:{'2' * 64}",
        )
    )


def test_server_profile_binding_rejects_unknown_and_wrong_gpu_count(tmp_path):
  registry = _registry(tensor_parallel_size=2)
  wrong_count = _server(tmp_path)
  with pytest.raises(VllmConfigurationError, match="exactly 2"):
    resolve_profile_runtime("example-8b", registry, wrong_count)

  unknown_payload = _server_payload(tmp_path)
  unknown_payload["profiles"] = {"unknown": _runtime()}
  unknown = ServerConfig.model_validate(unknown_payload)
  with pytest.raises(VllmConfigurationError, match="unknown profiles"):
    resolve_profile_runtime("example-8b", _registry(), unknown)


def test_server_may_enable_a_reviewed_subset(tmp_path: Path):
  registry = ProfileRegistry.model_validate({
      "schema_version": 1,
      "profiles": {
          "example-8b": _profile(),
          "other-8b": _profile(revision="b" * 40, served_model_name="other-8b"),
      },
  })
  resolved = resolve_profile_runtime("example-8b", registry, _server(tmp_path))
  assert resolved.profile_id == "example-8b"


def test_owner_only_tokens_are_loaded_and_redacted(tmp_path: Path):
  config = _server(tmp_path)
  control = "c" * 43
  inference = "i" * 43
  _write_token(config.control_token_file, control)
  _write_token(config.inference_token_file, inference)

  tokens = load_server_tokens(config)

  assert tokens.control.get_secret_value() == control
  assert tokens.inference.get_secret_value() == inference
  assert control not in repr(tokens)
  assert inference not in repr(tokens)


def test_token_reader_rejects_weak_permissions_and_symlinks(tmp_path: Path):
  target = tmp_path / "target.token"
  _write_token(target, "x" * 43, mode=0o640)
  with pytest.raises(VllmConfigurationError, match="owner-only"):
    read_token_file(target)

  target.chmod(0o600)
  link = tmp_path / "link.token"
  link.symlink_to(target)
  with pytest.raises(VllmConfigurationError, match="securely open"):
    read_token_file(link)

  real_parent = tmp_path / "real"
  real_parent.mkdir()
  parent_token = real_parent / "token"
  _write_token(parent_token, "y" * 43)
  parent_link = tmp_path / "linked-parent"
  parent_link.symlink_to(real_parent, target_is_directory=True)
  with pytest.raises(VllmConfigurationError, match="securely open"):
    read_token_file(parent_link / "token")


def test_token_reader_rejects_short_malformed_and_equal_tokens(tmp_path: Path):
  config = _server(tmp_path)
  _write_token(config.control_token_file, "too-short")
  _write_token(config.inference_token_file, "i" * 43)
  with pytest.raises(VllmConfigurationError, match="at least 43"):
    load_server_tokens(config)

  _write_token(config.control_token_file, "z" * 43)
  _write_token(config.inference_token_file, "z" * 43)
  with pytest.raises(VllmConfigurationError, match="must be distinct"):
    load_server_tokens(config)

  malformed = tmp_path / "malformed.token"
  _write_token(malformed, ("a" * 42) + " ")
  with pytest.raises(VllmConfigurationError, match="unsafe"):
    read_token_file(malformed)

  misplaced_padding = tmp_path / "misplaced-padding.token"
  _write_token(misplaced_padding, ("a" * 21) + "=" + ("b" * 21))
  with pytest.raises(VllmConfigurationError, match="unsafe"):
    read_token_file(misplaced_padding)


def test_default_registry_path_is_beside_builtin_model_configs():
  assert DEFAULT_PROFILES_PATH.name == "configs"
  assert DEFAULT_PROFILES_PATH.parent.name == "model_registry"
  assert DEFAULT_PROFILES_PATH.parents[1].name == "multiverse"
  assert DEFAULT_PROFILES_PATH.is_dir()


def test_flat_profile_is_rejected_not_skipped(tmp_path: Path):
  directory = tmp_path / "profiles"
  directory.mkdir()
  flat = {"schema_version": 1, "profile_id": "example-8b", **_profile()}
  (directory / "example-8b.json").write_text(json.dumps(flat))
  with pytest.raises(VllmConfigurationError, match="flat vLLM profile"):
    load_profile_registry(directory)
