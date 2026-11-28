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

"""Tests for multiverse.vllm_deployment.benchmark_preflight."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import traceback
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import requests

from multiverse.benchmark.run_plan import RunPlan
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.vllm_deployment.benchmark_preflight import preflight_selected_vllm
from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.report import DeploymentReport
from multiverse.vllm_deployment.report import DeploymentReportError
from multiverse.vllm_deployment.report import load_deployment_report

PROFILE_ID = "qwen3.6-35b-a3b"
MODEL_ALIAS = "vllm/qwen3.6-35b-a3b"
LOCAL_MODEL_ALIAS = "vllm/qwen3.6-35b-a3b-fp8"
LOCAL_SERVED_MODEL = "qwen3.6-35b-a3b-fp8"
CASE_SENSITIVE_LOCAL_ALIAS = "vllm/Qwen/CaseSensitive-ID"
CASE_SENSITIVE_LOCAL_ID = "Qwen/CaseSensitive-ID"
API_BASE = "http://127.0.0.1:8777/v1"
API_KEY = "inference-key-not-a-real-secret"
DEPLOYMENT_ID = "1" * 32
IMAGE_DIGEST = "sha256:" + "d" * 64


class _Snapshot:

  def __init__(
      self,
      *,
      api_base: str = API_BASE,
      api_key: str = API_KEY,
      api_keys: tuple[str, ...] | None = None,
  ):
    self.api_base = api_base
    self.api_key = api_key
    self.api_keys = api_keys

  def api_base_for_model(self, _model_name: str) -> str:
    return self.api_base

  def primary_key_for_model(self, _model_name: str) -> str:
    return self.api_key

  def key_pool_for_model(self, _model_name: str) -> tuple[str, ...]:
    if self.api_keys is not None:
      return self.api_keys
    return (self.api_key,) if self.api_key else ()


class _Response:

  def __init__(
      self,
      status_code: int = 200,
      payload: bytes | None = None,
      headers: dict[str, str] | None = None,
  ):
    self.status_code = status_code
    self.payload = payload if payload is not None else _models_payload()
    if headers is None:
      registry = load_profile_registry()
      self.headers = {
          "X-MultiVerse-Deployment-Id": DEPLOYMENT_ID,
          "X-MultiVerse-Profile-Hash": registry.profile_hash(PROFILE_ID),
          "X-MultiVerse-Image-Digest": IMAGE_DIGEST,
          "X-MultiVerse-Policy-Version": "1",
      }
    else:
      self.headers = headers
    self.closed = False

  def iter_content(self, chunk_size: int):
    assert chunk_size == 4096
    yield self.payload

  def close(self):
    self.closed = True


class _Session:

  def __init__(self, response: _Response | None = None, error=None):
    self.response = response or _Response()
    self.error = error
    self.trust_env = True
    self.calls = []
    self.closed = False

  def get(self, url, **kwargs):
    self.calls.append((url, kwargs))
    if self.error is not None:
      raise self.error
    return self.response

  def close(self):
    self.closed = True


def _models_payload(*model_ids: str) -> bytes:
  ids = model_ids or (PROFILE_ID,)
  return json.dumps(
      {"object": "list", "data": [{"id": i} for i in ids]}
  ).encode()


def _report_payload(**changes):
  registry = load_profile_registry()
  profile = registry.profiles[PROFILE_ID]
  payload = {
      "schema_version": 1,
      "policy_version": "1",
      "deployment_id": DEPLOYMENT_ID,
      "profile_id": PROFILE_ID,
      "profile_hash": registry.profile_hash(PROFILE_ID),
      "served_model_name": profile.served_model_name,
      "model_revision": profile.revision,
      "image_digest": IMAGE_DIGEST,
      "status": "passed",
  }
  payload.update(changes)
  return payload


def _write_report(path: Path, **changes) -> Path:
  path.write_text(json.dumps(_report_payload(**changes)), encoding="utf-8")
  path.chmod(0o600)
  return path


def _hosted_configuration():
  return SimpleNamespace(
      provider="vllm",
      name=PROFILE_ID,
      transport="vllm",
      vllm_profile="hosted",
  )


def _local_configuration():
  return SimpleNamespace(
      provider="vllm",
      name=LOCAL_SERVED_MODEL,
      transport="vllm",
      vllm_profile="local",
  )


def _preflight_hosted(model_names, credential_snapshot, **kwargs):
  return preflight_selected_vllm(
      model_names,
      credential_snapshot,
      vllm_profile="hosted",
      **kwargs,
  )


def _preflight_local(model_names, credential_snapshot, **kwargs):
  return preflight_selected_vllm(
      model_names,
      credential_snapshot,
      vllm_profile="local",
      report_path=None,
      **kwargs,
  )


def _assert_canonical_fingerprint(routing: dict) -> None:
  retained = {
      key: value for key, value in routing.items() if key != "fingerprint"
  }
  canonical = json.dumps(
      retained, sort_keys=True, separators=(",", ":"), ensure_ascii=True
  ).encode("utf-8")
  assert routing["fingerprint"] == hashlib.sha256(canonical).hexdigest()


def test_load_report_requires_strict_minimal_schema(tmp_path):
  report_path = _write_report(tmp_path / "report.json")
  report = load_deployment_report(report_path)

  assert report == DeploymentReport.model_validate(_report_payload())
  assert report.provenance() == {
      key: value
      for key, value in _report_payload().items()
      if key != "deployment_id"
  }

  _write_report(tmp_path / "extra.json", endpoint=API_BASE)
  with pytest.raises(DeploymentReportError, match="approved schema"):
    load_deployment_report(tmp_path / "extra.json")


def test_load_report_rejects_duplicates_symlinks_and_public_mode(tmp_path):
  duplicate = tmp_path / "duplicate.json"
  payload = _report_payload()
  serialized = json.dumps(payload)
  duplicate.write_text(
      serialized[:-1] + ',"status":"passed"}', encoding="utf-8"
  )
  duplicate.chmod(0o600)
  with pytest.raises(DeploymentReportError, match="duplicate"):
    load_deployment_report(duplicate)

  target = _write_report(tmp_path / "target.json")
  link = tmp_path / "link.json"
  link.symlink_to(target)
  with pytest.raises(DeploymentReportError, match="unavailable"):
    load_deployment_report(link)

  target.chmod(0o644)
  with pytest.raises(DeploymentReportError, match="owner-only"):
    load_deployment_report(target)

  fifo = tmp_path / "report.fifo"
  os.mkfifo(fifo, mode=0o600)
  with pytest.raises(DeploymentReportError, match="regular file"):
    load_deployment_report(fifo)


def test_non_hosted_models_do_not_read_report_or_network():
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=SimpleNamespace(provider="openai", name="gpt"),
  ):
    result = preflight_selected_vllm(
        ["openai/gpt"],
        _Snapshot(),
        vllm_profile=None,
        report_path="/does/not/exist",
        session_factory=lambda: (_ for _ in ()).throw(
            AssertionError("network touched")
        ),
    )

  assert result is None


def test_valid_preflight_uses_only_frozen_base_and_disables_proxy_redirects(
    tmp_path,
):
  report_path = _write_report(tmp_path / "report.json")
  session = _Session()
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=_hosted_configuration(),
  ):
    routing = _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        session_factory=lambda: session,
    )

  assert routing["provider"] == "vllm"
  assert routing["profile"] == "hosted"
  assert routing["trust"] == "smoke_certified_attested"
  assert (
      routing["deployment"]
      == DeploymentReport.model_validate(_report_payload()).provenance()
  )
  _assert_canonical_fingerprint(routing)
  assert session.trust_env is False
  assert session.closed
  assert session.response.closed
  assert len(session.calls) == 1
  url, kwargs = session.calls[0]
  assert url == "http://127.0.0.1:8777/v1/models"
  assert kwargs["allow_redirects"] is False
  assert kwargs["stream"] is True
  assert kwargs["headers"]["Authorization"] == f"Bearer {API_KEY}"
  assert "url" not in routing["deployment"]


def test_local_preflight_returns_only_unattested_non_secret_provenance():
  session = _Session(
      response=_Response(
          # An endpoint is untrusted even on loopback.  If it reflects the
          # bearer credential as another model ID, membership still succeeds
          # but retained provenance must never copy the reflected string.
          payload=_models_payload(LOCAL_SERVED_MODEL, API_KEY),
          headers={},
      )
  )
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=_local_configuration(),
  ):
    routing = _preflight_local(
        [LOCAL_MODEL_ALIAS],
        _Snapshot(),
        session_factory=lambda: session,
    )

  assert routing["provider"] == "vllm"
  assert routing["profile"] == "local"
  assert routing["trust"] == "user_managed_unattested"
  assert routing["configured_models"] == [LOCAL_SERVED_MODEL]
  assert routing["endpoints"] == [{
      "api_base_sha256": hashlib.sha256(API_BASE.encode()).hexdigest(),
      "configured_models": [LOCAL_SERVED_MODEL],
      "reported_model_count": 2,
  }]
  _assert_canonical_fingerprint(routing)
  assert session.calls == [(
      "http://127.0.0.1:8777/v1/models",
      {
          "headers": {
              "Accept": "application/json",
              "Authorization": f"Bearer {API_KEY}",
          },
          "allow_redirects": False,
          "stream": True,
          "timeout": (3.05, 30.0),
      },
  )]
  rendered = json.dumps(routing)
  assert API_BASE not in rendered
  assert API_KEY not in rendered


def test_default_profile_and_endpoint_are_the_written_out_local_route(
    tmp_path, monkeypatch
):
  """No profile and no endpoint give the route of `local` at the default."""
  from multiverse.credentials.views import create_credential_snapshot
  from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_API_BASE
  from multiverse.models.model_config import canonical_model_dir_name

  monkeypatch.delenv("MULTIVERSE_VLLM_PROFILE", raising=False)
  model = "vllm/qwen3-1.7b-e2e"
  sessions = []

  def session_factory():
    sessions.append(
        _Session(
            response=_Response(
                payload=_models_payload("qwen3-1.7b-e2e"), headers={}
            )
        )
    )
    return sessions[-1]

  defaulted = create_credential_snapshot(
      [model], env_path=tmp_path / "absent.env", environ={}
  )
  written_out = create_credential_snapshot(
      [model],
      env_path=tmp_path / "absent.env",
      environ={"LOCAL_VLLM_API_BASE": DEFAULT_LOCAL_VLLM_API_BASE},
      vllm_profile="local",
  )
  try:
    routing = preflight_selected_vllm(
        [model],
        defaulted,
        vllm_profile=None,
        report_path=None,
        session_factory=session_factory,
    )
    explicit = _preflight_local(
        [model], written_out, session_factory=session_factory
    )
    route_fingerprints = {
        snapshot.route_fingerprint_for_model(model)
        for snapshot in (defaulted, written_out)
    }
  finally:
    defaulted.cleanup()
    written_out.cleanup()

  assert [session.calls[0][0] for session in sessions] == [
      "http://127.0.0.1:8777/v1/models"
  ] * 2
  assert routing["profile"] == "local"
  assert routing["trust"] == "user_managed_unattested"
  assert routing["endpoints"] == [{
      "api_base_sha256": (
          hashlib.sha256(DEFAULT_LOCAL_VLLM_API_BASE.encode()).hexdigest()
      ),
      "configured_models": ["qwen3-1.7b-e2e"],
      "reported_model_count": 1,
  }]
  _assert_canonical_fingerprint(routing)
  # One route: the same run metadata record, model route fingerprint, and
  # result folder whether the default was written out or left unset.
  assert routing == explicit
  assert len(route_fingerprints) == 1 and None not in route_fingerprints
  folders = {
      canonical_model_dir_name(
          model,
          vllm_profile=record["profile"],
          vllm_routing_fingerprint=record["fingerprint"],
      )
      for record in (routing, explicit)
  }
  assert folders == {
      f"vllm_local_qwen3-1.7b-e2e__{routing['fingerprint'][:12]}"
  }


def test_local_not_listening_message_names_the_setting_and_its_default(
    tmp_path,
):
  refused = requests.ConnectionError()
  refused.__cause__ = ConnectionRefusedError(
      errno.ECONNREFUSED, "connection refused"
  )
  with pytest.raises(TransientInfrastructureError) as local:
    _preflight_local(
        ["vllm/model-a"],
        _Snapshot(api_key=""),
        session_factory=lambda: _Session(error=refused),
    )
  assert local.value.error_kind == "endpoint_unavailable"
  assert "LOCAL_VLLM_API_BASE" in str(local.value)
  assert "http://127.0.0.1:8777/v1" in str(local.value)

  report_path = _write_report(tmp_path / "report.json")
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(TransientInfrastructureError) as hosted,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        session_factory=lambda: _Session(error=refused),
    )
  assert "LOCAL_VLLM_API_BASE" not in str(hosted.value)
  assert "8777" not in str(hosted.value)


def _local_identities(tmp_path, monkeypatch, document):
  """The identities a local run records for one model file."""
  from multiverse.benchmark import runner as runner_mod
  from multiverse.credentials.views import create_credential_snapshot
  from multiverse.models import model_config

  directory = tmp_path / f"configs-{len(list(tmp_path.iterdir()))}"
  directory.mkdir()
  (directory / "model.json").write_text(json.dumps(document), encoding="utf-8")
  ((_, registration),) = model_config._load_model_registrations(directory)
  registry = dict(model_config.ModelConfig.MODEL_CONFIGS)
  registry["identity_probe"] = registration.to_model_info()
  monkeypatch.setattr(model_config.ModelConfig, "MODEL_CONFIGS", registry)
  model_config.get_model_configuration.cache_clear()
  model = f"vllm/{document['name']}"
  snapshot = create_credential_snapshot(
      [model], env_path=tmp_path / "absent.env", environ={}
  )
  try:
    routing = _preflight_local(
        [model],
        snapshot,
        session_factory=lambda: _Session(
            response=_Response(
                payload=_models_payload(document["name"]), headers={}
            )
        ),
    )
    return {
        "model_behavior_identity": runner_mod._model_behavior_identity(
            model, vllm_profile="local"
        ),
        "model_route_fingerprint": runner_mod._model_route_fingerprints(
            snapshot, (model,)
        )[model],
        "model_scoring_route_fingerprint": (
            runner_mod._model_scoring_route_fingerprints(snapshot, (model,))[
                model
            ]
        ),
        "vllm_routing": routing,
        "result_folder": model_config.canonical_model_dir_name(
            model,
            vllm_profile="local",
            vllm_routing_fingerprint=routing["fingerprint"],
        ),
    }
  finally:
    snapshot.cleanup()
    model_config.get_model_configuration.cache_clear()


def test_deployment_section_is_not_part_of_a_local_result_identity(
    tmp_path, monkeypatch
):
  """Adding or changing `deployment` leaves every recorded identity alone.

  A local run records the model's client settings, the endpoint, and the
  configured model names. How the user started the server is not known to
  the run, so the section must not move results to another folder or stop
  a resume.
  """
  monkeypatch.delenv("MULTIVERSE_VLLM_PROFILE", raising=False)
  client_only = {
      "alias": "identity_probe",
      "name": "identity-probe",
      "provider": "vllm",
      "capabilities": {
          "context_window": 65536,
          "max_output_tokens": 1024,
          "supports_thinking": False,
          "supports_sampling": True,
      },
      "generation": {"default_temperature": 0.0},
  }
  self_hosted = {
      **client_only,
      "deployment": {
          "repository": "Example/Identity-Probe",
          "max_model_len": 65536,
          "tool_call_parser": "hermes",
      },
  }
  other_recipe = {
      **client_only,
      "deployment": {
          "repository": "Example/Other-Weights",
          "revision": "main",
          "max_model_len": 131072,
          "quantization": "awq",
          "reasoning_parser": "deepseek_r1",
      },
  }
  managed = {
      **client_only,
      "deployment": {
          **self_hosted["deployment"],
          "profile_id": "identity-probe",
          "revision": "a" * 40,
          "tensor_parallel_size": 1,
      },
  }

  recorded = [
      _local_identities(tmp_path, monkeypatch, document)
      for document in (client_only, self_hosted, other_recipe, managed)
  ]

  assert recorded[0]["result_folder"] == (
      "vllm_local_identity-probe__"
      + recorded[0]["vllm_routing"]["fingerprint"][:12]
  )
  assert "deployment" not in recorded[0]["model_behavior_identity"]
  for other in recorded[1:]:
    assert other == recorded[0]


def test_local_preflight_preserves_case_and_supports_keyless_endpoint():
  session = _Session(
      response=_Response(
          payload=_models_payload(
              "another-local-model", CASE_SENSITIVE_LOCAL_ID
          ),
          headers={},
      )
  )
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.load_deployment_report"
  ) as load_report:
    routing = _preflight_local(
        [CASE_SENSITIVE_LOCAL_ALIAS],
        _Snapshot(api_key=""),
        session_factory=lambda: session,
    )

  load_report.assert_not_called()
  assert routing["configured_models"] == [CASE_SENSITIVE_LOCAL_ID]
  assert routing["endpoints"][0]["configured_models"] == [
      CASE_SENSITIVE_LOCAL_ID
  ]
  assert routing["endpoints"][0]["reported_model_count"] == 2
  assert session.calls[0][1]["headers"]["Authorization"] == "Bearer not-needed"


@pytest.mark.parametrize(
    ("status_code", "exception_type", "error_kind"),
    [
        (401, SetupInfrastructureError, "authentication_rejected"),
        (403, SetupInfrastructureError, "authentication_rejected"),
        (302, SetupInfrastructureError, "redirect_rejected"),
        (400, SetupInfrastructureError, "endpoint_rejected"),
        (429, TransientInfrastructureError, "endpoint_unavailable"),
        (503, TransientInfrastructureError, "endpoint_unavailable"),
    ],
)
def test_local_preflight_classifies_actual_api_response(
    status_code, exception_type, error_kind
):
  session = _Session(response=_Response(status_code=status_code, headers={}))
  with pytest.raises(exception_type) as caught:
    _preflight_local(
        [CASE_SENSITIVE_LOCAL_ALIAS],
        _Snapshot(api_key=""),
        session_factory=lambda: session,
    )

  assert len(session.calls) == 1
  assert session.calls[0][1]["headers"]["Authorization"] == "Bearer not-needed"
  assert caught.value.error_kind == error_kind
  assert caught.value.phase == "vllm_local_preflight"


@pytest.mark.parametrize("first_status", [401, 429, 503])
def test_local_preflight_uses_frozen_rotation_pool(first_status):
  sessions = iter([
      _Session(response=_Response(status_code=first_status, headers={})),
      _Session(
          response=_Response(
              payload=_models_payload(LOCAL_SERVED_MODEL), headers={}
          )
      ),
  ])
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=_local_configuration(),
  ):
    routing = _preflight_local(
        [LOCAL_MODEL_ALIAS],
        _Snapshot(api_key="rejected-key", api_keys=("rejected-key", API_KEY)),
        session_factory=lambda: next(sessions),
    )

  assert routing["endpoints"][0]["configured_models"] == [LOCAL_SERVED_MODEL]


def test_hosted_preflight_uses_frozen_rotation_pool(tmp_path):
  report_path = _write_report(tmp_path / "report.json")
  attempts = [
      _Session(response=_Response(status_code=401)),
      _Session(),
  ]
  sessions = iter(attempts)
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=_hosted_configuration(),
  ):
    report = _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(api_key="rejected-key", api_keys=("rejected-key", API_KEY)),
        report_path=report_path,
        session_factory=lambda: next(sessions),
    )

  assert report is not None
  assert attempts[0].calls[0][1]["headers"]["Authorization"] == (
      "Bearer rejected-key"
  )
  assert attempts[1].calls[0][1]["headers"]["Authorization"] == (
      f"Bearer {API_KEY}"
  )


def test_local_preflight_rejects_case_mismatched_served_model_identity():
  session = _Session(
      response=_Response(
          payload=_models_payload(CASE_SENSITIVE_LOCAL_ID.lower()), headers={}
      )
  )
  with pytest.raises(SetupInfrastructureError) as caught:
    _preflight_local(
        [CASE_SENSITIVE_LOCAL_ALIAS],
        _Snapshot(api_key=""),
        session_factory=lambda: session,
    )

  assert caught.value.error_kind == "model_identity_mismatch"
  assert caught.value.phase == "vllm_local_preflight"


def test_local_preflight_rejects_unknown_action_harness_before_network():
  with pytest.raises(SetupInfrastructureError) as caught:
    _preflight_local(
        [CASE_SENSITIVE_LOCAL_ALIAS],
        _Snapshot(),
        harness="unknown-harness",
        action_model_names=[CASE_SENSITIVE_LOCAL_ALIAS],
        session_factory=lambda: (_ for _ in ()).throw(
            AssertionError("network touched")
        ),
    )

  assert caught.value.error_kind == "unsupported_harness"
  assert caught.value.phase == "vllm_local_preflight"


@pytest.mark.parametrize(
    "harness", ["hermes", "opencode", "openclaw", "openhands"]
)
def test_supported_action_harness_still_checks_selected_vllm_model(harness):
  session = _Session(
      response=_Response(
          payload=_models_payload(LOCAL_SERVED_MODEL), headers={}
      )
  )
  routing = _preflight_local(
      [LOCAL_MODEL_ALIAS],
      _Snapshot(),
      harness=harness,
      action_model_names=[LOCAL_MODEL_ALIAS],
      session_factory=lambda: session,
  )
  assert routing["endpoints"][0]["configured_models"] == [LOCAL_SERVED_MODEL]
  assert session.calls[0][0] == API_BASE + "/models"


def test_external_harness_allows_local_framework_or_verifier_route():
  session = _Session(
      response=_Response(
          payload=_models_payload(CASE_SENSITIVE_LOCAL_ID), headers={}
      )
  )

  routing = _preflight_local(
      ["openai/gpt-5.4", CASE_SENSITIVE_LOCAL_ALIAS],
      _Snapshot(api_key=""),
      harness="openclaw",
      action_model_names=["openai/gpt-5.4"],
      session_factory=lambda: session,
  )

  assert routing["endpoints"][0]["configured_models"] == [
      CASE_SENSITIVE_LOCAL_ID
  ]
  assert len(session.calls) == 1


def test_local_preflight_fetches_each_endpoint_model_list_once():
  session = _Session(
      response=_Response(
          payload=_models_payload("model-a", "model-b"), headers={}
      )
  )

  routing = _preflight_local(
      ["vllm/model-a", "vllm/model-b"],
      _Snapshot(api_key=""),
      session_factory=lambda: session,
  )

  assert routing["endpoints"][0]["configured_models"] == [
      "model-a",
      "model-b",
  ]
  assert len(session.calls) == 1


def test_local_routing_fingerprint_is_independent_of_selection_order():
  def session_factory():
    return _Session(
        response=_Response(
            payload=_models_payload("model-a", "model-b"), headers={}
        )
    )

  first = _preflight_local(
      ["vllm/model-b", "vllm/model-a"],
      _Snapshot(api_key=""),
      session_factory=session_factory,
  )
  second = _preflight_local(
      ["vllm/model-a", "vllm/model-b"],
      _Snapshot(api_key=""),
      session_factory=session_factory,
  )

  assert first == second
  _assert_canonical_fingerprint(first)


def test_live_deployment_attestation_must_match_report(tmp_path):
  report_path = _write_report(tmp_path / "report.json")
  session = _Session(response=_Response(headers={}))
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        session_factory=lambda: session,
    )

  assert caught.value.error_kind == "deployment_attestation_mismatch"


def test_report_identity_mismatch_fails_before_network(tmp_path):
  report_path = _write_report(tmp_path / "report.json", profile_hash="a" * 64)
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        session_factory=lambda: (_ for _ in ()).throw(
            AssertionError("network touched")
        ),
    )

  assert caught.value.disposition == "setup_infra"
  assert caught.value.error_kind == "deployment_identity_mismatch"


def test_rejected_report_values_do_not_appear_in_runner_traceback(tmp_path):
  secret = "unique-controller-secret-that-must-not-be-rendered"
  report_path = _write_report(tmp_path / "report.json", token=secret)
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted([MODEL_ALIAS], _Snapshot(), report_path=report_path)

  rendered = "".join(
      traceback.format_exception(
          type(caught.value), caught.value, caught.value.__traceback__
      )
  )
  assert secret not in rendered
  assert caught.value.error_kind == "deployment_report_invalid"


def test_missing_report_is_run_level_setup(tmp_path):
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted([MODEL_ALIAS], _Snapshot(), report_path=None)

  assert caught.value.disposition == "setup_infra"
  assert caught.value.error_kind == "deployment_report_missing"
  assert caught.value.phase == "vllm_hosted_preflight"


def test_unknown_harness_route_fails_closed_before_report_or_network():
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path="/does/not/exist",
        harness="unknown-harness",
        action_model_names=[MODEL_ALIAS],
        session_factory=lambda: (_ for _ in ()).throw(
            AssertionError("network touched")
        ),
    )

  assert caught.value.error_kind == "unsupported_harness"


@pytest.mark.parametrize(
    "harness", ["hermes", "opencode", "openclaw", "openhands"]
)
def test_hosted_action_route_is_admitted_by_every_harness(tmp_path, harness):
  """Hosted action models pass the harness gate and its full hosted checks."""
  report_path = _write_report(tmp_path / "report.json")
  session = _Session()
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=_hosted_configuration(),
  ):
    report = _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        harness=harness,
        action_model_names=[MODEL_ALIAS],
        session_factory=lambda: session,
    )

  assert report is not None
  assert len(session.calls) == 1


def test_external_harness_does_not_block_hosted_framework_route(tmp_path):
  report_path = _write_report(tmp_path / "report.json")
  session = _Session()
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=_hosted_configuration(),
  ):
    report = _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        harness="openclaw",
        action_model_names=["openai/gpt-5.4"],
        session_factory=lambda: session,
    )

  assert report is not None
  assert len(session.calls) == 1


def test_hosted_profile_rejects_missing_key_before_report_or_network(tmp_path):
  report_path = _write_report(tmp_path / "report.json")
  session = _Session(response=_Response(status_code=401))
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(api_key=""),
        report_path=report_path,
        session_factory=lambda: session,
    )

  assert session.calls == []
  assert caught.value.error_kind == "missing_credential"


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 503, 599])
def test_retryable_http_failures_are_run_level_transient(tmp_path, status_code):
  report_path = _write_report(tmp_path / "report.json")
  session = _Session(response=_Response(status_code=status_code))
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(TransientInfrastructureError) as caught,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        session_factory=lambda: session,
    )

  assert caught.value.disposition == "transient_infra"
  assert caught.value.error_kind == "endpoint_unavailable"


def test_timeout_and_connection_refused_are_transient(tmp_path):
  report_path = _write_report(tmp_path / "report.json")
  with patch(
      "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
      return_value=_hosted_configuration(),
  ):
    with pytest.raises(TransientInfrastructureError) as timeout:
      _preflight_hosted(
          [MODEL_ALIAS],
          _Snapshot(),
          report_path=report_path,
          session_factory=lambda: _Session(error=requests.ConnectTimeout()),
      )
    assert timeout.value.error_kind == "endpoint_timeout"

    refused = requests.ConnectionError()
    refused.__cause__ = ConnectionRefusedError(
        errno.ECONNREFUSED, "connection refused"
    )
    with pytest.raises(TransientInfrastructureError) as unavailable:
      _preflight_hosted(
          [MODEL_ALIAS],
          _Snapshot(),
          report_path=report_path,
          session_factory=lambda: _Session(error=refused),
      )
    assert unavailable.value.error_kind == "endpoint_unavailable"


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        json.dumps({"data": []}).encode(),
        _models_payload(PROFILE_ID, "unexpected-model"),
        _models_payload("wrong-model"),
    ],
)
def test_invalid_or_wrong_model_list_is_setup(tmp_path, payload):
  report_path = _write_report(tmp_path / "report.json")
  session = _Session(response=_Response(payload=payload))
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(),
        report_path=report_path,
        session_factory=lambda: session,
    )

  assert caught.value.error_kind in {
      "invalid_readiness_response",
      "model_identity_mismatch",
  }


def _run_plan() -> RunPlan:
  return RunPlan(
      eval_name="eval",
      input_path="/datasets/tasks.parquet",
      sample_selector=None,
      agent="llm_agent",
      harness=None,
      action_models=(MODEL_ALIAS,),
      user_simulator_model="gemini_3_5_flash",
      verifier_model="gemini_3_5_flash",
      image_name="eval-image",
      tool_version="v1.0.0",
      vllm_profile="hosted",
  )


def _local_run_plan() -> RunPlan:
  return RunPlan(
      eval_name="local-eval",
      input_path="/datasets/tasks.parquet",
      sample_selector=None,
      agent="llm_agent",
      harness=None,
      action_models=(LOCAL_MODEL_ALIAS,),
      user_simulator_model="gemini_3_5_flash",
      verifier_model="gemini_3_5_flash",
      image_name="eval-image",
      tool_version="v1.0.0",
      vllm_profile="local",
  )


def _hosted_routing() -> dict:
  return {
      "schema_version": 1,
      "provider": "vllm",
      "profile": "hosted",
      "trust": "smoke_certified_attested",
      "configured_models": [PROFILE_ID],
      "deployment": (
          DeploymentReport.model_validate(_report_payload()).provenance()
      ),
      "fingerprint": "a" * 64,
  }


def _local_routing() -> dict:
  return {
      "schema_version": 1,
      "provider": "vllm",
      "profile": "local",
      "trust": "user_managed_unattested",
      "configured_models": [LOCAL_SERVED_MODEL],
      "endpoints": [{
          "api_base_sha256": hashlib.sha256(API_BASE.encode()).hexdigest(),
          "configured_models": [LOCAL_SERVED_MODEL],
          "reported_model_count": 1,
      }],
      "fingerprint": "b" * 64,
  }


def test_runner_persists_exact_non_secret_vllm_routing():
  from multiverse.benchmark import runner as runner_mod

  routing = _hosted_routing()
  with (
      patch.object(runner_mod, "runtime_image_metadata", return_value={}),
      patch.object(
          runner_mod,
          "_git_head_info",
          return_value={"git_commit": "c", "git_dirty": False},
      ),
      patch.object(runner_mod, "_update_run_snapshot") as update,
  ):
    runner_mod._write_run_metadata(_run_plan(), routing)

  metadata = update.call_args.args[3]
  assert metadata["vllm_routing"] == routing
  assert "deployment_id" not in metadata["vllm_routing"]["deployment"]
  rendered = json.dumps(metadata)
  assert API_BASE not in rendered
  assert API_KEY not in rendered


def test_runner_persists_unattested_local_routing_without_runtime_secrets():
  from multiverse.benchmark import runner as runner_mod

  routing = _local_routing()
  report_path = "/private/controller/deployment-report.json"
  with (
      patch.dict(
          os.environ,
          {
              "LOCAL_VLLM_API_BASE": API_BASE,
              "LOCAL_VLLM_API_KEY": API_KEY,
              "MULTIVERSE_VLLM_DEPLOYMENT_REPORT": report_path,
          },
      ),
      patch.object(runner_mod, "runtime_image_metadata", return_value={}),
      patch.object(
          runner_mod,
          "_git_head_info",
          return_value={"git_commit": "c", "git_dirty": False},
      ),
      patch.object(runner_mod, "_update_run_snapshot") as update,
  ):
    runner_mod._write_run_metadata(_local_run_plan(), routing)

  metadata = update.call_args.args[3]
  assert metadata["vllm_routing"] == routing
  rendered = json.dumps(metadata)
  assert API_BASE not in rendered
  assert API_KEY not in rendered
  assert report_path not in rendered


def test_runner_plumbs_unified_vllm_routing_into_run_metadata(monkeypatch):
  from multiverse.benchmark import runner as runner_mod

  # main installs the selected profile; restore the caller's environment.
  monkeypatch.delenv("MULTIVERSE_VLLM_PROFILE", raising=False)

  class _StopAfterMetadata(Exception):
    pass

  plan = _local_run_plan()
  args = SimpleNamespace(
      harness=None,
      input=plan.input_path,
      eval_name=plan.eval_name,
      action_models=list(plan.action_models),
      user_simulator_model=plan.user_simulator_model,
      verifier_model=plan.verifier_model,
      samples=plan.sample_selector,
      image_name="sha256:" + "a" * 64,
      vllm_profile="local",
  )
  snapshot = MagicMock()
  snapshot.value.return_value = "/private/controller/deployment-report.json"
  routing = _local_routing()
  with (
      patch.object(
          runner_mod.sample_extraction,
          "resolve_input_reference",
          return_value=plan.input_path,
      ),
      patch.object(runner_mod, "_preflight_sample_selection"),
      patch.object(runner_mod.RunPlan, "from_args", return_value=plan),
      patch.object(
          runner_mod, "create_credential_snapshot", return_value=snapshot
      ),
      patch.object(runner_mod, "install_credential_snapshot"),
      patch.object(
          runner_mod,
          "preflight_selected_vllm",
          return_value=routing,
      ) as vllm_preflight,
      patch.object(runner_mod, "cleanup_orphan_containers"),
      patch.object(runner_mod, "_validate_runtime_api_image"),
      patch.object(runner_mod, "configure_runtime_images"),
      patch.object(
          runner_mod,
          "_write_run_metadata",
          side_effect=_StopAfterMetadata,
      ) as write_metadata,
      pytest.raises(_StopAfterMetadata),
  ):
    runner_mod.main(args)

  vllm_preflight.assert_called_once_with(
      plan.credential_models,
      snapshot,
      vllm_profile=plan.vllm_profile,
      report_path=snapshot.value.return_value,
      harness=plan.harness,
      action_model_names=plan.action_models,
  )
  frozen_plan = RunPlan(**{
      **plan.__dict__,
      "image_name": "sha256:" + "a" * 64,
  })
  write_metadata.assert_called_once()
  metadata_call = write_metadata.call_args
  assert metadata_call.args == (frozen_plan,)
  assert metadata_call.kwargs["vllm_routing"] == routing
  assert metadata_call.kwargs["primary_runtime_images"] == {
      "evaluation_runtime_image": {
          "reference": "sha256:" + "a" * 64,
          "image_id": "sha256:" + "a" * 64,
      }
  }
  assert metadata_call.kwargs["harness_execution"] is None
  assert metadata_call.kwargs["model_route_fingerprints"] == {
      "vllm/qwen3.6-35b-a3b-fp8": None,
      "gemini_3_5_flash": None,
  }
  assert metadata_call.kwargs["model_scoring_route_fingerprints"] == {
      "vllm/qwen3.6-35b-a3b-fp8": None,
      "gemini_3_5_flash": None,
  }


@pytest.mark.parametrize("given", [None, "local", "hosted"])
def test_runner_resolves_the_vllm_profile_before_it_builds_the_plan(
    monkeypatch, given
):
  """No --vllm_profile is `local`; the plan and the environment record it."""
  from multiverse.benchmark import runner as runner_mod

  # The runner owns this variable: it writes the resolved profile for the
  # code it calls. setenv also restores the caller's environment afterwards.
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "hosted")

  class _StopAtPlan(Exception):
    pass

  seen = {}

  def from_args(run_args, **_kwargs):
    seen["plan_profile"] = run_args.vllm_profile
    seen["environment"] = os.environ.get("MULTIVERSE_VLLM_PROFILE")
    raise _StopAtPlan

  args = SimpleNamespace(
      harness=None,
      agent="llm_agent",
      input="/datasets/tasks.parquet",
      eval_name="local-eval",
      action_models=[LOCAL_MODEL_ALIAS],
      user_simulator_model="gemini_3_5_flash",
      verifier_model="gemini_3_5_flash",
      samples=None,
      image_name="sha256:" + "a" * 64,
  )
  if given is not None:
    args.vllm_profile = given
  with (
      patch.object(
          runner_mod.sample_extraction,
          "resolve_input_reference",
          return_value="/datasets/tasks.parquet",
      ),
      patch.object(runner_mod, "_preflight_sample_selection"),
      patch.object(runner_mod.RunPlan, "from_args", side_effect=from_args),
      pytest.raises(_StopAtPlan),
  ):
    runner_mod.main(args)

  expected = given or "local"
  assert seen == {"plan_profile": expected, "environment": expected}
  assert args.vllm_profile == expected
  plan = RunPlan(**{**_local_run_plan().__dict__, "vllm_profile": expected})
  assert plan.metadata_identity()["vllm_profile"] == expected


def test_runner_preflight_failure_happens_before_cleanup_metadata_or_schedule():
  from multiverse.benchmark import runner as runner_mod

  args = SimpleNamespace(
      harness=None,
      input="/datasets/tasks.parquet",
      eval_name="eval",
      action_models=[MODEL_ALIAS],
      user_simulator_model="gemini_3_5_flash",
      verifier_model="gemini_3_5_flash",
      samples=None,
      vllm_profile="hosted",
  )
  snapshot = MagicMock()
  failure = SetupInfrastructureError(
      error_kind="endpoint_unavailable",
      phase="vllm_hosted_preflight",
      detail="not listening",
  )
  with (
      patch.object(runner_mod, "_preflight_sample_selection"),
      patch.object(runner_mod.RunPlan, "from_args", return_value=_run_plan()),
      patch.object(
          runner_mod, "create_credential_snapshot", return_value=snapshot
      ),
      patch.object(runner_mod, "install_credential_snapshot"),
      patch.object(
          runner_mod,
          "preflight_selected_vllm",
          side_effect=failure,
      ),
      patch.object(runner_mod, "cleanup_orphan_containers") as cleanup,
      patch.object(runner_mod, "configure_runtime_images") as configure,
      patch.object(runner_mod, "_write_run_metadata") as write_metadata,
      pytest.raises(SetupInfrastructureError),
  ):
    runner_mod.main(args)

  cleanup.assert_not_called()
  configure.assert_not_called()
  write_metadata.assert_not_called()


def test_invalid_registry_is_not_reported_as_an_invalid_deployment_report(
    tmp_path,
):
  report_path = _write_report(tmp_path / "report.json")
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.load_profile_registry",
          side_effect=ValueError("broken-model.json: invalid JSON"),
      ),
      pytest.raises(SetupInfrastructureError) as caught,
  ):
    _preflight_hosted([MODEL_ALIAS], _Snapshot(), report_path=report_path)
  assert caught.value.error_kind == "model_registry_invalid"
  assert "broken-model.json" in str(caught.value)
