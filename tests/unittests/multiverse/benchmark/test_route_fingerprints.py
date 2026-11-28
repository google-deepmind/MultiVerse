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

"""Tests for the inference and scoring identities of model routes."""

from __future__ import annotations

import hashlib
import json
import re

from multiverse.credentials.views import create_credential_snapshot
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE


def _route_fingerprints(snapshot, model_names):
  return {
      model_name: snapshot.route_fingerprint_for_model(model_name)
      for model_name in model_names
  }


def _scoring_route_fingerprints(snapshot, model_names):
  return {
      model_name: snapshot.scoring_route_fingerprint_for_model(model_name)
      for model_name in model_names
  }


def test_builtin_openai_override_is_part_of_inference_identity(tmp_path):
  source = tmp_path / ".env"
  source.write_text(
      "GEMINI_API_KEY=framework-key\n"
      "OPENAI_API_KEY=action-key\n"
      "OPENAI_BASE_URL=https://private-route.example/v1/\n",
      encoding="utf-8",
  )

  snapshot = create_credential_snapshot(
      ["gpt_5_4"], env_path=source, environ={}
  )
  try:
    fingerprints = _route_fingerprints(snapshot, ("gpt_5_4",))

    assert re.fullmatch(r"[0-9a-f]{64}", fingerprints["gpt_5_4"] or "")
    serialized = json.dumps(fingerprints)
    assert "private-route.example" not in serialized
    assert "action-key" not in serialized
  finally:
    snapshot.cleanup()


def test_builtin_openai_route_change_changes_inference_identity(tmp_path):
  fingerprints = []
  for suffix in ("first", "second"):
    source = tmp_path / f"{suffix}.env"
    source.write_text(
        "GEMINI_API_KEY=framework-key\n"
        "OPENAI_API_KEY=action-key\n"
        f"OPENAI_BASE_URL=https://{suffix}.example/v1\n",
        encoding="utf-8",
    )
    snapshot = create_credential_snapshot(
        ["gpt_5_4"], env_path=source, environ={}
    )
    try:
      fingerprints.append(
          _route_fingerprints(snapshot, ("gpt_5_4",))["gpt_5_4"]
      )
    finally:
      snapshot.cleanup()

  assert fingerprints[0] != fingerprints[1]


def test_only_approved_openai_regional_bases_share_scoring_identity(tmp_path):
  fingerprints = []
  for suffix, base_line in (
      ("default", ""),
      ("approved-us", "OPENAI_BASE_URL=https://us.api.openai.com/v1/\n"),
      ("unknown-a", "OPENAI_BASE_URL=https://first.example/v1\n"),
      ("unknown-b", "OPENAI_BASE_URL=https://second.example/v1\n"),
  ):
    source = tmp_path / f"openai-scoring-{suffix}.env"
    source.write_text(
        "GEMINI_API_KEY=framework-key\nOPENAI_API_KEY=verifier-key\n"
        + base_line,
        encoding="utf-8",
    )
    snapshot = create_credential_snapshot(
        ["gpt_5_4"], env_path=source, environ={}
    )
    try:
      fingerprints.append(
          _scoring_route_fingerprints(snapshot, ("gpt_5_4",))["gpt_5_4"]
      )
    finally:
      snapshot.cleanup()

  default, approved_us, unknown_a, unknown_b = fingerprints
  assert default == approved_us
  assert unknown_a != default
  assert unknown_b != default
  assert unknown_a != unknown_b


def test_anthropic_scoring_identity_binds_every_nondefault_base(tmp_path):
  fingerprints = []
  for suffix, base_line in (
      ("default", ""),
      (
          "explicit-default",
          "ANTHROPIC_BASE_URL=https://api.anthropic.com/\n",
      ),
      ("unknown-a", "ANTHROPIC_BASE_URL=https://first.example/v1\n"),
      ("unknown-a-slashes", "ANTHROPIC_BASE_URL=https://first.example/v1//\n"),
      ("unknown-b", "ANTHROPIC_BASE_URL=https://second.example/v1\n"),
  ):
    source = tmp_path / f"anthropic-scoring-{suffix}.env"
    source.write_text(
        "GEMINI_API_KEY=framework-key\nANTHROPIC_API_KEY=verifier-key\n"
        + base_line,
        encoding="utf-8",
    )
    snapshot = create_credential_snapshot(
        ["claude_sonnet_5"], env_path=source, environ={}
    )
    try:
      fingerprints.append(
          _scoring_route_fingerprints(snapshot, ("claude_sonnet_5",))[
              "claude_sonnet_5"
          ]
      )
    finally:
      snapshot.cleanup()

  default, explicit_default, unknown_a, unknown_a_slashes, unknown_b = (
      fingerprints
  )
  assert default is None
  assert default == explicit_default
  assert unknown_a != default
  assert unknown_a == unknown_a_slashes
  assert unknown_b != default
  assert unknown_a != unknown_b
  serialized = json.dumps(fingerprints)
  assert "first.example" not in serialized
  assert "second.example" not in serialized


def test_litellm_anthropic_scoring_uses_api_base_before_native_base_url(
    tmp_path,
):
  native_model = "claude_sonnet_5"
  litellm_model = "litellm/anthropic/claude-shadow-test"
  fingerprints = []
  for suffix, litellm_base in (
      ("a", "https://litellm-a.example/v1"),
      ("b", "https://litellm-b.example/v1"),
  ):
    source = tmp_path / f"anthropic-shadow-{suffix}.env"
    source.write_text(
        "GEMINI_API_KEY=framework-key\n"
        "ANTHROPIC_API_KEY=verifier-key\n"
        f"ANTHROPIC_API_BASE={litellm_base}\n"
        "ANTHROPIC_BASE_URL=https://native.example\n",
        encoding="utf-8",
    )
    snapshot = create_credential_snapshot(
        [native_model, litellm_model], env_path=source, environ={}
    )
    try:
      fingerprints.append(
          _scoring_route_fingerprints(snapshot, (native_model, litellm_model))
      )
    finally:
      snapshot.cleanup()

  first, second = fingerprints
  assert first[native_model] == second[native_model]
  assert first[litellm_model] != second[litellm_model]
  serialized = json.dumps(fingerprints)
  assert "litellm-a.example" not in serialized
  assert "litellm-b.example" not in serialized
  assert "native.example" not in serialized


def test_litellm_anthropic_disable_suffix_flag_is_unsupported_ambient_state(
    tmp_path,
):
  model_name = "litellm/anthropic/claude-shadow-test"
  source = tmp_path / "anthropic-canonical-route.env"
  source.write_text(
      "GEMINI_API_KEY=framework-key\n"
      "ANTHROPIC_API_KEY=verifier-key\n"
      "ANTHROPIC_API_BASE=https://litellm.example\n",
      encoding="utf-8",
  )
  fingerprints = []
  for environ in (
      {},
      {"LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX": "true"},
  ):
    snapshot = create_credential_snapshot(
        [model_name], env_path=source, environ=environ
    )
    try:
      assert snapshot.value("LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX") == ""
      fingerprints.append(
          snapshot.scoring_route_fingerprint_for_model(model_name)
      )
    finally:
      snapshot.cleanup()

  assert fingerprints[0] == fingerprints[1]


def test_public_gemini_has_fixed_inference_and_scoring_identity(
    tmp_path,
):
  source = tmp_path / ".env"
  source.write_text(
      "GEMINI_API_KEY=action-key\n",
      encoding="utf-8",
  )
  model_name = "gemini_3_5_flash"
  snapshot = create_credential_snapshot(
      [model_name], env_path=source, environ={}
  )
  try:
    assert snapshot.route_fingerprint_for_model(model_name) is None
    assert snapshot.scoring_route_fingerprint_for_model(model_name) == (
        "1c70c02dae76db3401d94f5e7315a2821c456d448ccfee85559ef3a35e822ceb"
    )
  finally:
    snapshot.cleanup()


def test_gcp_settings_do_not_change_public_gemini_identity(tmp_path):
  model_name = "gemini_3_5_flash"
  fingerprints = []
  for suffix, environ in (
      ("plain", {}),
      (
          "gcp-settings",
          {
              "GEMINI_USE_VERTEX": "false",
              "GOOGLE_GENAI_USE_VERTEXAI": "off",
              "GOOGLE_CLOUD_PROJECT": "ignored-project",
              "GOOGLE_CLOUD_LOCATION": "ignored-location",
              "GOOGLE_APPLICATION_CREDENTIALS": "/ignored/adc.json",
          },
      ),
  ):
    source = tmp_path / f"gemini-public-{suffix}.env"
    source.write_text("GEMINI_API_KEY=verifier-key\n", encoding="utf-8")
    snapshot = create_credential_snapshot(
        [model_name], env_path=source, environ=environ
    )
    try:
      fingerprints.append((
          snapshot.route_fingerprint_for_model(model_name),
          snapshot.scoring_route_fingerprint_for_model(model_name),
      ))
      assert all(
          setting not in snapshot.environment
          for setting in (
              "GEMINI_USE_VERTEX",
              "GOOGLE_GENAI_USE_VERTEXAI",
              "GOOGLE_CLOUD_PROJECT",
              "GOOGLE_CLOUD_LOCATION",
              "GOOGLE_APPLICATION_CREDENTIALS",
          )
      )
    finally:
      snapshot.cleanup()

  assert fingerprints[0] == fingerprints[1]


def test_vllm_keeps_its_profile_scoped_route_identity(tmp_path):
  source = tmp_path / ".env"
  source.write_text(
      "GEMINI_API_KEY=framework-key\n"
      "OPENAI_BASE_URL=https://must-not-route-vllm.example/v1\n",
      encoding="utf-8",
  )

  snapshot = create_credential_snapshot(
      ["vllm/qwen3.6-35b-a3b"],
      env_path=source,
      environ={},
      vllm_profile="local",
      local_vllm_base="http://127.0.0.1:8877/v1",
  )
  try:
    fingerprints = _route_fingerprints(snapshot, ("vllm/qwen3.6-35b-a3b",))

    fingerprint = fingerprints["vllm/qwen3.6-35b-a3b"]
    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint or "")
    serialized = json.dumps(fingerprints)
    assert "127.0.0.1" not in serialized
    assert "must-not-route-vllm" not in serialized
  finally:
    snapshot.cleanup()


def _local_vllm_route_fingerprint(tmp_path, model_name, local_vllm_base):
  snapshot = create_credential_snapshot(
      [model_name],
      env_path=tmp_path / "absent.env",
      environ={},
      vllm_profile="local",
      local_vllm_base=local_vllm_base,
  )
  try:
    assert snapshot.api_base_for_model(model_name) == (
        local_vllm_base or DEFAULT_LOCAL_VLLM_BASE
    )
    return snapshot.route_fingerprint_for_model(model_name)
  finally:
    snapshot.cleanup()


def test_local_vllm_address_is_not_part_of_inference_identity(tmp_path):
  """Two runs against two addresses of the user's own server are one route.

  A rented machine has a new address each time, and a resumed evaluation must
  still find the results it stored under the route fingerprint.
  """
  model_name = "vllm/qwen3.6-35b-a3b"
  fingerprints = {
      local_vllm_base: _local_vllm_route_fingerprint(
          tmp_path, model_name, local_vllm_base
      )
      for local_vllm_base in (
          None,
          DEFAULT_LOCAL_VLLM_BASE,
          "http://127.0.0.1:18777/v1",
          "http://203.0.113.5:31255/v1",
          "http://gpu.example:8777/v1",
          "http://[2001:db8::5]:8777/v1",
      )
  }

  assert len(set(fingerprints.values())) == 1
  # The identity of the local profile is the profile alone.
  assert set(fingerprints.values()) == {
      hashlib.sha256(b'{"vllm_profile":"local"}').hexdigest()
  }


def test_local_and_hosted_vllm_have_different_inference_identities(tmp_path):
  """The same model at the same address is another route under `hosted`."""
  model_name = "vllm/qwen3.6-35b-a3b"
  api_base = "http://127.0.0.1:8777/v1"
  source = tmp_path / ".env"
  hosted_fingerprints = []
  for hosted_base in (api_base, "http://127.0.0.1:18777/v1"):
    source.write_text(
        "HOSTED_VLLM_API_KEY=inference-token\n"
        f"HOSTED_VLLM_API_BASE={hosted_base}\n",
        encoding="utf-8",
    )
    hosted = create_credential_snapshot(
        [model_name], env_path=source, environ={}, vllm_profile="hosted"
    )
    try:
      assert hosted.api_base_for_model(model_name) == hosted_base
      hosted_fingerprints.append(hosted.route_fingerprint_for_model(model_name))
    finally:
      hosted.cleanup()
  local = _local_vllm_route_fingerprint(tmp_path, model_name, api_base)

  assert re.fullmatch(r"[0-9a-f]{64}", local or "")
  for hosted_fingerprint in hosted_fingerprints:
    assert re.fullmatch(r"[0-9a-f]{64}", hosted_fingerprint or "")
    assert hosted_fingerprint != local
  # The address of the attested deployment stays part of its identity.
  assert hosted_fingerprints[0] != hosted_fingerprints[1]
  serialized = json.dumps([local, *hosted_fingerprints])
  assert "127.0.0.1" not in serialized
  assert "inference-token" not in serialized
