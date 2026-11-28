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
import re
import traceback
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import requests

from multiverse.benchmark.run_plan import RunPlan
from multiverse.credentials.views import LOCAL_VLLM_BASE_SETTING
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
  """A server double: `response` answers /v1/models, `version` /version.

  `version` is the JSON body of the version route (any value), a `_Response`,
  or an exception to raise. Without it the route does not exist (404), as on
  a server that is not vLLM.
  """

  def __init__(
      self, response: _Response | None = None, error=None, version=...
  ):
    self.response = response or _Response()
    self.error = error
    self.version = version
    self.trust_env = True
    self.calls = []
    self.closed = False

  def get(self, url, **kwargs):
    self.calls.append((url, kwargs))
    if url.endswith("/version"):
      if isinstance(self.version, BaseException):
        raise self.version
      if isinstance(self.version, _Response):
        return self.version
      if self.version is ...:
        return _Response(404, payload=b'{"detail":"Not Found"}', headers={})
      return _Response(payload=json.dumps(self.version).encode(), headers={})
    if self.error is not None:
      raise self.error
    return self.response

  def close(self):
    self.closed = True

  def urls(self, suffix: str) -> list[str]:
    return [url for url, _ in self.calls if url.endswith(suffix)]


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
  """The fingerprint covers the record without what is only recorded.

  That is `served_models` and, in a record of the local profile, the hash of
  the address of the user's own server: the address is recorded with each
  endpoint, and it is no part of the route's identity.
  """
  outside = {"served_models"}
  if routing["profile"] == "local":
    outside.add("api_base_sha256")
    for endpoint in routing["endpoints"]:
      # Still recorded, with every endpoint.
      assert re.fullmatch(r"[0-9a-f]{64}", endpoint["api_base_sha256"])
  retained = {
      key: value for key, value in routing.items() if key != "fingerprint"
  }
  if "endpoints" in retained:
    retained["endpoints"] = [
        {key: value for key, value in endpoint.items() if key not in outside}
        for endpoint in retained["endpoints"]
    ]
  canonical = json.dumps(
      retained, sort_keys=True, separators=(",", ":"), ensure_ascii=True
  ).encode("utf-8")
  assert routing["fingerprint"] == hashlib.sha256(canonical).hexdigest()


VLLM_VERSION = "0.34.1rc1.dev312+ge5515106e"
# The two checked-in Qwen model files: aliases, served names, and the six
# `deployment` fields that a served-model record copies as declared.
QWEN_ALIAS = "vllm_qwen3_6_35b_a3b"
QWEN_SERVED = "qwen3.6-35b-a3b"
QWEN_DECLARED = {
    "repository": "Qwen/Qwen3.6-35B-A3B",
    "revision": "995ad96eacd98c81ed38be0c5b274b04031597b0",
    # The file has no quantization field: declared as absent, written null.
    "quantization": None,
    "dtype": "auto",
    "tool_call_parser": "qwen3_xml",
    "reasoning_parser": "qwen3",
}
# A model file without a `deployment` section, and its served name.
CLIENT_ONLY_ALIAS = "vllm_qwen3_1_7b_e2e"
CLIENT_ONLY_SERVED = "qwen3-1.7b-e2e"


def _vllm_models_payload(models: dict) -> bytes:
  """A /v1/models body as vLLM writes it; a value of ... leaves the field out."""
  entries = []
  for model_id, max_model_len in models.items():
    entry = {
        "id": model_id,
        "object": "model",
        "created": 1764300000,
        "owned_by": "vllm",
        "root": "/models/weights",
        "parent": None,
    }
    if max_model_len is not ...:
      entry["max_model_len"] = max_model_len
    entries.append(entry)
  return json.dumps({"object": "list", "data": entries}).encode()


def _local_routing_for(
    served: dict, model_names=("vllm/inkling-2-mini",), version=..., **kwargs
):
  """The local routing record of a server that lists `served`.

  `version` is what its version route answers; see `_Session`.
  """
  return _preflight_local(
      list(model_names),
      kwargs.pop("snapshot", None) or _Snapshot(api_key=""),
      session_factory=lambda: _Session(
          response=_Response(payload=_vllm_models_payload(served), headers={}),
          version=version,
      ),
      **kwargs,
  )


def _served_models(routing: dict) -> dict:
  """The `served_models` object of a record with one endpoint, or {}."""
  (endpoint,) = routing["endpoints"]
  return endpoint.get("served_models", {})


def test_local_routing_describes_each_configured_model_as_served():
  routing = _local_routing_for(
      {QWEN_SERVED: 262144},
      model_names=(QWEN_ALIAS,),
      version={"version": VLLM_VERSION},
  )

  assert routing == {
      "schema_version": 1,
      "provider": "vllm",
      "profile": "local",
      "trust": "user_managed_unattested",
      "configured_models": [QWEN_SERVED],
      "endpoints": [{
          "api_base_sha256": hashlib.sha256(API_BASE.encode()).hexdigest(),
          "configured_models": [QWEN_SERVED],
          "reported_model_count": 1,
          "served_models": {
              QWEN_SERVED: {
                  # Reported by the server: /v1/models and /version.
                  "max_model_len": 262144,
                  "vllm_version": VLLM_VERSION,
                  # Declared by the model file's deployment section.
                  **QWEN_DECLARED,
              }
          },
      }],
      "fingerprint": routing["fingerprint"],
  }
  assert list(_served_models(routing)[QWEN_SERVED]) == [
      "max_model_len",
      "vllm_version",
      "repository",
      "revision",
      "quantization",
      "dtype",
      "tool_call_parser",
      "reasoning_parser",
  ]
  _assert_canonical_fingerprint(routing)
  # The record is JSON for the run metadata.
  assert json.loads(json.dumps(routing)) == routing
  # The served name selects the same model file as its alias.
  assert (
      _local_routing_for(
          {QWEN_SERVED: 262144},
          model_names=(f"vllm/{QWEN_SERVED}",),
          version={"version": VLLM_VERSION},
      )
      == routing
  )


def test_declared_fields_are_copied_as_written_and_not_checked():
  """What the file declares is recorded even when the server differs."""
  routing = _local_routing_for(
      # The file declares a 262144-token server; this one serves less.
      {"qwen3.6-35b-a3b-fp8": 32768},
      model_names=("vllm_qwen3_6_35b_a3b_fp8_a40",),
  )

  assert _served_models(routing) == {
      "qwen3.6-35b-a3b-fp8": {
          "max_model_len": 32768,
          "repository": "Qwen/Qwen3.6-35B-A3B-FP8",
          "revision": "95a723d08a9490559dae23d0cff1d9466213d989",
          "quantization": "fp8",
          "dtype": "auto",
          "tool_call_parser": "qwen3_coder",
          "reasoning_parser": "qwen3",
      }
  }


@pytest.mark.parametrize(
    ("model", "served_name"),
    [
        (CLIENT_ONLY_ALIAS, CLIENT_ONLY_SERVED),
        (f"vllm/{CLIENT_ONLY_SERVED}", CLIENT_ONLY_SERVED),
        ("vllm/inkling-2-mini", "inkling-2-mini"),
    ],
    ids=["file-without-deployment", "its-served-name", "no-model-file"],
)
def test_model_without_a_deployment_section_has_only_reported_keys(
    model, served_name
):
  reported = _local_routing_for(
      {served_name: 262144},
      model_names=(model,),
      version={"version": VLLM_VERSION},
  )
  assert _served_models(reported) == {
      served_name: {"max_model_len": 262144, "vllm_version": VLLM_VERSION}
  }

  # Nothing reported and nothing declared: the model is left out, and with
  # no model left the object is left out too. No null, no empty object.
  silent = _local_routing_for({served_name: ...}, model_names=(model,))
  assert silent["endpoints"] == [{
      "api_base_sha256": hashlib.sha256(API_BASE.encode()).hexdigest(),
      "configured_models": [served_name],
      "reported_model_count": 1,
  }]
  assert "served_models" not in json.dumps(silent)
  _assert_canonical_fingerprint(silent)


@pytest.mark.parametrize(
    "reported",
    [
        ...,
        None,
        "262144",
        262144.0,
        True,
        0,
        -1,
        10_000_001,
        [262144],
        {"value": 262144},
    ],
    ids=[
        "absent",
        "null",
        "text",
        "float",
        "boolean",
        "zero",
        "negative",
        "beyond-the-schema-bound",
        "list",
        "object",
    ],
)
def test_max_model_len_is_left_out_unless_it_is_a_positive_integer(reported):
  routing = _local_routing_for(
      {"inkling-2-mini": reported}, version={"version": VLLM_VERSION}
  )

  # The key is left out, never written as null; the rest of the record stays.
  assert _served_models(routing) == {
      "inkling-2-mini": {"vllm_version": VLLM_VERSION}
  }
  assert "max_model_len" not in json.dumps(routing)
  _assert_canonical_fingerprint(routing)


@pytest.mark.parametrize(
    "version",
    [
        VLLM_VERSION,
        "0.8.5",
        "0.8.5.post1",
        "1.0.0rc2",
        "0.1.dev1+g1234567.d20260101",
        "2026.11.28",
    ],
)
def test_vllm_version_is_recorded_for_every_model_of_the_endpoint(version):
  routing = _local_routing_for(
      {"model-a": 131072, "model-b": ...},
      model_names=("vllm/model-a", "vllm/model-b"),
      version={"version": version, "other": "ignored"},
  )

  assert _served_models(routing) == {
      "model-a": {"max_model_len": 131072, "vllm_version": version},
      # The server reports no window for this one; it still has the version.
      "model-b": {"vllm_version": version},
  }


_NOT_A_VERSION = [
    # The route does not exist, or does not answer 200.
    ...,
    _Response(404, payload=b'{"detail":"Not Found"}', headers={}),
    _Response(500, payload=b'{"version":"0.8.5"}', headers={}),
    _Response(401, payload=b'{"version":"0.8.5"}', headers={}),
    # A redirect is never followed.
    _Response(302, payload=b'{"version":"0.8.5"}', headers={"Location": "/"}),
    # The body is not the JSON object vLLM writes.
    _Response(payload=b"0.8.5", headers={}),
    _Response(payload=b"\xff\xfe", headers={}),
    _Response(payload=b'["0.8.5"]', headers={}),
    _Response(payload=b"{" + b" " * 5000 + b'"version":"0.8.5"}', headers={}),
    {},
    {"vllm_version": "0.8.5"},
    {"version": None},
    {"version": 85},
    {"version": ["0.8.5"]},
    # A string that is not shaped like a version is not copied.
    {"version": ""},
    {"version": "latest"},
    {"version": "v0.8.5"},
    {"version": "0.8.5 (custom build)"},
    {"version": "0.8.5\nX-Injected: 1"},
    {"version": "0.8.5/../../etc"},
    {"version": "0." + "9" * 80},
    # The request fails.
    requests.ConnectionError("refused"),
    requests.ReadTimeout("slow"),
    requests.TooManyRedirects("loop"),
    RuntimeError("anything else"),
]


@pytest.mark.parametrize("version", _NOT_A_VERSION)
def test_version_request_never_fails_the_preflight(version):
  """Whatever the version route does, the run starts and the key is absent."""
  routing = _local_routing_for({"inkling-2-mini": 262144}, version=version)

  assert routing["profile"] == "local"
  assert _served_models(routing) == {
      "inkling-2-mini": {"max_model_len": 262144}
  }
  assert "vllm_version" not in json.dumps(routing)
  _assert_canonical_fingerprint(routing)


def test_version_request_follows_the_rules_of_the_readiness_probe():
  sessions = []

  def session_factory():
    sessions.append(
        _Session(
            response=_Response(
                payload=_vllm_models_payload({"inkling-2-mini": 262144}),
                headers={},
            ),
            version={"version": VLLM_VERSION},
        )
    )
    return sessions[-1]

  routing = _preflight_local(
      ["vllm/inkling-2-mini"],
      _Snapshot(api_base="http://127.0.0.1:18777/v1/", api_key=API_KEY),
      session_factory=session_factory,
  )

  assert _served_models(routing)["inkling-2-mini"]["vllm_version"] == (
      VLLM_VERSION
  )
  models_session, version_session = sessions
  assert models_session.urls("/models") == ["http://127.0.0.1:18777/v1/models"]
  # The server root of the validated loopback endpoint, not under /v1.
  assert version_session.calls == [(
      "http://127.0.0.1:18777/version",
      {
          # No credential is sent to the version route.
          "headers": {"Accept": "application/json"},
          "allow_redirects": False,
          "stream": True,
          "timeout": (2.0, 3.0),
      },
  )]
  for session in sessions:
    assert session.trust_env is False
    assert session.closed
  assert API_KEY not in json.dumps(routing)


def test_version_that_repeats_a_credential_is_not_recorded():
  """An endpoint is untrusted: it must not put a key into run metadata."""
  key = "0123456789abcdef0123456789abcdef"
  for reflected in (key, f"0.{key}", f"{key}.post1"):
    routing = _local_routing_for(
        {"inkling-2-mini": 262144},
        version={"version": reflected},
        snapshot=_Snapshot(api_keys=("first-key", key)),
    )
    assert _served_models(routing) == {
        "inkling-2-mini": {"max_model_len": 262144}
    }
    assert key not in json.dumps(routing)


def test_version_is_not_requested_when_the_readiness_probe_fails():
  session = _Session(
      response=_Response(status_code=503, headers={}),
      version={"version": VLLM_VERSION},
  )
  with pytest.raises(TransientInfrastructureError):
    _preflight_local(
        ["vllm/inkling-2-mini"],
        _Snapshot(api_key=""),
        session_factory=lambda: session,
    )
  assert session.urls("/version") == []


@pytest.mark.parametrize(
    ("version_route", "expected"),
    [
        ("version", VLLM_VERSION),
        ("redirect", None),
        ("slow", None),
        ("missing", None),
    ],
)
def test_served_models_over_a_real_loopback_connection(
    monkeypatch, version_route, expected
):
  """The real HTTP client against a listener on a loopback port."""
  from http.server import BaseHTTPRequestHandler
  from http.server import ThreadingHTTPServer
  import threading

  from multiverse.vllm_deployment import benchmark_preflight

  monkeypatch.setattr(
      benchmark_preflight, "VERSION_TIMEOUT_SECONDS", (0.5, 0.2)
  )
  release = threading.Event()
  requested = []

  class Server(BaseHTTPRequestHandler):

    def log_message(self, *args):
      pass

    def _json(self, status, body, **headers):
      payload = json.dumps(body).encode()
      self.send_response(status)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(payload)))
      for name, value in headers.items():
        self.send_header(name, value)
      self.end_headers()
      self.wfile.write(payload)

    def do_GET(self):
      requested.append((self.path, self.headers.get("Authorization")))
      if self.path == "/v1/models":
        self._json(
            200,
            json.loads(_vllm_models_payload({"inkling-2-mini": 262144})),
        )
      elif self.path == "/version" and version_route == "version":
        self._json(200, {"version": VLLM_VERSION})
      elif self.path == "/version" and version_route == "redirect":
        self._json(307, {}, Location="/elsewhere")
      elif self.path == "/version" and version_route == "slow":
        release.wait(5)
      elif self.path == "/elsewhere":
        self._json(200, {"version": "9.9.9"})
      else:
        self._json(404, {"detail": "Not Found"})

  server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    routing = _preflight_local(
        ["vllm/inkling-2-mini"],
        _Snapshot(
            api_base=f"http://127.0.0.1:{server.server_port}/v1",
            api_key=API_KEY,
        ),
    )
  finally:
    release.set()
    server.shutdown()
    server.server_close()
    thread.join(5)

  record = {"max_model_len": 262144}
  if expected is not None:
    record["vllm_version"] = expected
  assert _served_models(routing) == {"inkling-2-mini": record}
  # The models request carries the credential; the version request does
  # not, and a redirect from it is not followed.
  assert requested == [
      ("/v1/models", f"Bearer {API_KEY}"),
      ("/version", None),
  ]
  _assert_canonical_fingerprint(routing)


def test_served_models_never_change_a_route_identity_or_result_folder(
    tmp_path, monkeypatch
):
  """Whatever the server reports and the file declares, one route and folder.

  The values recorded before the object existed are the reference: a record
  made with nothing to report and nothing declared is that record.
  """
  from multiverse.benchmark import runner as runner_mod
  from multiverse.credentials.views import create_credential_snapshot
  from multiverse.model_registry.model_config import canonical_model_dir_name
  from multiverse.vllm_deployment import benchmark_preflight
  from multiverse.vllm_deployment.benchmark_preflight import routing_identity

  monkeypatch.delenv("MULTIVERSE_VLLM_PROFILE", raising=False)
  declared = benchmark_preflight.get_vllm_deployment

  def recorded(window, version, deployment=declared):
    """One invocation: its routing record and what is derived from it."""
    monkeypatch.setattr(benchmark_preflight, "get_vllm_deployment", deployment)
    snapshot = create_credential_snapshot(
        [QWEN_ALIAS],
        env_path=tmp_path / "absent.env",
        environ={},
        vllm_profile="local",
        local_vllm_base=API_BASE,
    )
    try:
      routing = _local_routing_for(
          {QWEN_SERVED: window},
          model_names=(QWEN_ALIAS,),
          version=version,
          snapshot=snapshot,
      )
      return routing, {
          "fingerprint": routing["fingerprint"],
          "api_base_sha256": [
              endpoint["api_base_sha256"] for endpoint in routing["endpoints"]
          ],
          "model_route_fingerprints": runner_mod._model_route_fingerprints(
              snapshot, (QWEN_ALIAS,)
          ),
          "model_scoring_route_fingerprints": (
              runner_mod._model_scoring_route_fingerprints(
                  snapshot, (QWEN_ALIAS,)
              )
          ),
          "result_folder": canonical_model_dir_name(
              QWEN_ALIAS,
              vllm_profile="local",
              vllm_routing_fingerprint=routing["fingerprint"],
          ),
      }
    finally:
      snapshot.cleanup()

  # No served_models at all: what was recorded before the object existed.
  bare, reference = recorded(..., ..., deployment=lambda _model: None)
  assert "served_models" not in json.dumps(bare)
  assert reference["api_base_sha256"] == [
      hashlib.sha256(API_BASE.encode()).hexdigest()
  ]
  # The identity of the bare record: the record without the hash of the
  # server's address, which is recorded and is not covered by the fingerprint.
  bare_identity = {
      **bare,
      "endpoints": [
          {
              key: value
              for key, value in endpoint.items()
              if key != "api_base_sha256"
          }
          for endpoint in bare["endpoints"]
      ],
  }
  assert bare_identity != bare
  assert (
      reference["fingerprint"]
      == hashlib.sha256(
          json.dumps(
              {
                  key: value
                  for key, value in bare_identity.items()
                  if key != "fingerprint"
              },
              sort_keys=True,
              separators=(",", ":"),
              ensure_ascii=True,
          ).encode("utf-8")
      ).hexdigest()
  )
  assert reference["result_folder"] == (
      f"vllm_local_{QWEN_SERVED}__{reference['fingerprint'][:12]}"
  )

  invocations = {
      "declared only": recorded(..., ...),
      "first start": recorded(262144, {"version": VLLM_VERSION}),
      "restarted with a larger window": recorded(
          400000, {"version": VLLM_VERSION}
      ),
      "restarted with another vLLM": recorded(400000, {"version": "0.35.0"}),
      "deployment section edited": recorded(
          262144,
          {"version": VLLM_VERSION},
          deployment=lambda _model: {
              "repository": "Other/Weights",
              "max_model_len": 400000,
              "quantization": "awq",
          },
      ),
      "deployment section removed": recorded(
          262144, {"version": VLLM_VERSION}, deployment=lambda _model: None
      ),
  }

  seen = [
      json.dumps(_served_models(routing)) for routing, _ in invocations.values()
  ]
  assert len(set(seen)) == len(seen), "the invocations must differ"
  for name, (routing, derived) in invocations.items():
    assert _served_models(routing), name
    assert derived == reference, name
    # Without the object, the record is the reference record, byte for byte.
    without_served_models = {
        **routing,
        "endpoints": [
            {
                key: value
                for key, value in endpoint.items()
                if key != "served_models"
            }
            for endpoint in routing["endpoints"]
        ],
    }
    assert without_served_models == bare, name
    assert json.dumps(without_served_models, sort_keys=True) == json.dumps(
        bare, sort_keys=True
    ), name
    # Its identity is the identity of the reference record, byte for byte.
    assert routing_identity(routing) == bare_identity, name
    assert json.dumps(routing_identity(routing), sort_keys=True) == json.dumps(
        bare_identity, sort_keys=True
    ), name
    _assert_canonical_fingerprint(routing)
    # routing_identity returns a copy and leaves its argument alone.
    assert "served_models" in routing["endpoints"][0], name
    assert "api_base_sha256" in routing["endpoints"][0], name
  assert routing_identity(bare) == bare_identity
  assert "api_base_sha256" in bare["endpoints"][0]
  assert routing_identity(bare_identity) == bare_identity


@pytest.mark.parametrize("deployment", ["declared", "not-declared"])
def test_local_server_address_never_changes_a_route_identity_or_result_folder(
    tmp_path, monkeypatch, deployment
):
  """One route and one result folder, whatever address the server has.

  A rented machine has a new address each time. The address is asked for the
  models, and its hash is recorded with the endpoint; the routing fingerprint,
  the route fingerprint of the model and the result folder stay the same, so
  a resumed evaluation finds its stored results.
  """
  from multiverse.benchmark import runner as runner_mod
  from multiverse.credentials.views import create_credential_snapshot
  from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE
  from multiverse.model_registry.model_config import canonical_model_dir_name
  from multiverse.vllm_deployment import benchmark_preflight
  from multiverse.vllm_deployment.benchmark_preflight import routing_identity

  monkeypatch.delenv("MULTIVERSE_VLLM_PROFILE", raising=False)
  if deployment == "not-declared":
    monkeypatch.setattr(
        benchmark_preflight, "get_vllm_deployment", lambda _model: None
    )
  addresses = (
      None,
      DEFAULT_LOCAL_VLLM_BASE,
      "http://127.0.0.1:18777/v1",
      "http://203.0.113.5:8777/v1",
      "http://203.0.113.5:31255/v1",
      "http://gpu.example:31255/v1",
      "http://[2001:db8::5]:8777/v1",
  )

  def recorded(local_vllm_base):
    """One invocation against one address: its record and what follows."""
    sessions = []

    def session_factory():
      sessions.append(
          _Session(
              response=_Response(
                  payload=_vllm_models_payload({QWEN_SERVED: 262144}),
                  headers={},
              ),
              version={"version": VLLM_VERSION},
          )
      )
      return sessions[-1]

    snapshot = create_credential_snapshot(
        [QWEN_ALIAS],
        env_path=tmp_path / "absent.env",
        environ={},
        vllm_profile="local",
        local_vllm_base=local_vllm_base,
    )
    try:
      routing = _preflight_local(
          [QWEN_ALIAS], snapshot, session_factory=session_factory
      )
      return {
          "routing": routing,
          "asked": [url for session in sessions for url, _ in session.calls],
          "model_route_fingerprints": runner_mod._model_route_fingerprints(
              snapshot, (QWEN_ALIAS,)
          ),
          "result_folder": canonical_model_dir_name(
              QWEN_ALIAS,
              vllm_profile="local",
              vllm_routing_fingerprint=routing["fingerprint"],
          ),
      }
    finally:
      snapshot.cleanup()

  runs = {address: recorded(address) for address in addresses}

  for address, run in runs.items():
    api_base = address or DEFAULT_LOCAL_VLLM_BASE
    # The server at this address is the one that is asked.
    assert run["asked"] == [
        f"{api_base}/models",
        f"{api_base.removesuffix('/v1')}/version",
    ], address
    # The address is recorded with the endpoint, as its hash.
    (endpoint,) = run["routing"]["endpoints"]
    assert endpoint["api_base_sha256"] == (
        hashlib.sha256(api_base.encode()).hexdigest()
    ), address
    assert api_base not in json.dumps(run["routing"]), address
    _assert_canonical_fingerprint(run["routing"])
    # The identity has neither the address hash nor the served models.
    identity = routing_identity(run["routing"])
    assert identity["endpoints"] == [
        {"configured_models": [QWEN_SERVED], "reported_model_count": 1}
    ], address
    assert identity["fingerprint"] == run["routing"]["fingerprint"], address

  # Seven invocations, six addresses: the default one is given two ways.
  recorded_addresses = {
      run["routing"]["endpoints"][0]["api_base_sha256"] for run in runs.values()
  }
  assert len(recorded_addresses) == len(addresses) - 1
  reference = runs[None]
  for address, run in runs.items():
    assert run["routing"]["fingerprint"] == (
        reference["routing"]["fingerprint"]
    ), address
    assert routing_identity(run["routing"]) == (
        routing_identity(reference["routing"])
    ), address
    assert json.dumps(
        routing_identity(run["routing"]), sort_keys=True
    ) == json.dumps(
        routing_identity(reference["routing"]), sort_keys=True
    ), address
    assert run["model_route_fingerprints"] == (
        reference["model_route_fingerprints"]
    ), address
    assert run["result_folder"] == reference["result_folder"], address
  assert reference["result_folder"] == (
      f"vllm_local_{QWEN_SERVED}__{reference['routing']['fingerprint'][:12]}"
  )
  assert set(reference["model_route_fingerprints"]) == {QWEN_ALIAS}
  assert reference["model_route_fingerprints"][QWEN_ALIAS] is not None
  # Records of two addresses differ as records, and only in the address.
  first, second = (
      runs["http://203.0.113.5:31255/v1"]["routing"],
      runs["http://gpu.example:31255/v1"]["routing"],
  )
  assert first != second
  assert first["endpoints"][0]["api_base_sha256"] != (
      second["endpoints"][0]["api_base_sha256"]
  )
  assert {
      **first,
      "endpoints": [{**first["endpoints"][0], "api_base_sha256": None}],
  } == {
      **second,
      "endpoints": [{**second["endpoints"][0], "api_base_sha256": None}],
  }


def test_served_models_lists_only_configured_models_with_something_to_record():
  routing = _local_routing_for(
      {
          "model-a": 131072,
          "model-b": ...,
          "model-c": 32768,
          QWEN_SERVED: ...,
          # Served, not configured: a server-authored name is never copied.
          "sk-reflected-secret": 65536,
      },
      model_names=("vllm/model-c", QWEN_ALIAS, "vllm/model-a", "vllm/model-b"),
  )

  assert routing["endpoints"] == [{
      "api_base_sha256": hashlib.sha256(API_BASE.encode()).hexdigest(),
      "configured_models": ["model-a", "model-b", "model-c", QWEN_SERVED],
      "reported_model_count": 5,
      "served_models": {
          "model-a": {"max_model_len": 131072},
          # model-b: nothing reported and no model file, so it is left out.
          "model-c": {"max_model_len": 32768},
          # Nothing reported, but its model file has a deployment section.
          QWEN_SERVED: QWEN_DECLARED,
      },
  }]
  assert "sk-reflected-secret" not in json.dumps(routing)
  _assert_canonical_fingerprint(routing)


def test_served_models_stay_with_their_endpoint_when_endpoints_are_sorted():
  """Each endpoint has its own models, windows and vLLM version."""
  servers = {
      "http://127.0.0.1:8801": ("model-a", 1000, "0.8.1"),
      "http://127.0.0.1:8802": ("model-b", 2000, "0.8.2"),
      # This server reports nothing, and its model has no model file.
      "http://127.0.0.1:8803": ("model-c", ..., ...),
  }
  bases = {
      f"vllm/{served}": origin + "/v1"
      for origin, (served, _, _) in servers.items()
  }

  class _PerModelSnapshot(_Snapshot):

    def api_base_for_model(self, model_name: str) -> str:
      return bases[model_name]

  def session_factory():
    session = _Session()

    def get(url, **kwargs):
      origin = url.removesuffix("/v1/models").removesuffix("/version")
      served, window, version = servers[origin]
      if url.endswith("/version"):
        if version is ...:
          return _Response(404, payload=b"{}", headers={})
        return _Response(
            payload=json.dumps({"version": version}).encode(), headers={}
        )
      return _Response(
          payload=_vllm_models_payload({served: window}), headers={}
      )

    session.get = get
    return session

  # Endpoints are ordered by their configured models. The address is no part
  # of the order: here the hashes of the three addresses are in another one.
  address_hashes = [
      hashlib.sha256(bases[f"vllm/{served}"].encode()).hexdigest()
      for served in ("model-a", "model-b", "model-c")
  ]
  assert address_hashes != sorted(address_hashes)
  fingerprints = set()
  for order in (
      list(bases),
      list(reversed(bases)),
      ["vllm/model-b", "vllm/model-c", "vllm/model-a"],
  ):
    routing = preflight_selected_vllm(
        order,
        _PerModelSnapshot(api_key=""),
        vllm_profile="local",
        report_path=None,
        session_factory=session_factory,
    )
    fingerprints.add(routing["fingerprint"])
    assert len(routing["endpoints"]) == 3
    assert [e["configured_models"] for e in routing["endpoints"]] == [
        ["model-a"],
        ["model-b"],
        ["model-c"],
    ]
    assert [e["api_base_sha256"] for e in routing["endpoints"]] == (
        address_hashes
    )
    for endpoint in routing["endpoints"]:
      (served,) = endpoint["configured_models"]
      origin = bases[f"vllm/{served}"].removesuffix("/v1")
      assert endpoint["api_base_sha256"] == (
          hashlib.sha256(bases[f"vllm/{served}"].encode()).hexdigest()
      )
      _, window, version = servers[origin]
      if window is ...:
        assert "served_models" not in endpoint
      else:
        assert endpoint["served_models"] == {
            served: {"max_model_len": window, "vllm_version": version}
        }
    _assert_canonical_fingerprint(routing)
  # One route, in whatever order its models are selected.
  assert len(fingerprints) == 1


def test_hosted_routing_record_has_no_served_models(tmp_path):
  """The hosted record has no endpoints list; its shape is unchanged."""
  report_path = _write_report(tmp_path / "report.json")
  session = _Session(
      response=_Response(payload=_vllm_models_payload({PROFILE_ID: 262144})),
      version={"version": VLLM_VERSION},
  )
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

  assert set(routing) == {
      "schema_version",
      "provider",
      "profile",
      "trust",
      "configured_models",
      "deployment",
      "fingerprint",
  }
  assert "served_models" not in json.dumps(routing)
  # The hosted profile is described by its attested report; the server is
  # asked for its models only.
  assert session.urls("/version") == []
  assert len(session.calls) == 1
  _assert_canonical_fingerprint(routing)


def test_changed_served_models_do_not_stop_a_resume_or_a_rescore(tmp_path):
  """Two invocations of one eval, with the server restarted in between."""
  from multiverse.benchmark import runner as runner_mod
  from multiverse.model_registry.model_config import canonical_model_dir_name
  from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD

  model = "vllm/inkling-2-mini"
  plan = RunPlan(**{
      **_local_run_plan().__dict__,
      "action_models": (model,),
      "verifier_model": model,
  })
  digest = "a" * 64

  def invocation(window, version):
    routing = _local_routing_for(
        {"inkling-2-mini": window}, version={"version": version}
    )
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {
            model: {
                "name": "inkling-2-mini",
                "provider": "vllm",
                "transport": "vllm",
            }
        },
        "model_route_fingerprints": {model: "1" * 64},
        "vllm_routing": routing,
    }
    folder = canonical_model_dir_name(
        model,
        vllm_profile="local",
        vllm_routing_fingerprint=routing["fingerprint"],
    )
    return metadata, folder

  first_metadata, first_folder = invocation(262144, VLLM_VERSION)
  later_metadata, later_folder = invocation(400000, "0.35.0")
  assert _served_models(first_metadata["vllm_routing"]) == {
      "inkling-2-mini": {"max_model_len": 262144, "vllm_version": VLLM_VERSION}
  }
  assert _served_models(later_metadata["vllm_routing"]) == {
      "inkling-2-mini": {"max_model_len": 400000, "vllm_version": "0.35.0"}
  }
  assert first_folder == later_folder

  # The identity stamped into a result file names the route by fingerprint
  # only, so the served models are in run metadata and in no result file.
  stamped = runner_mod._resume_inference_identity_projection(
      first_metadata,
      plan,
      model,
      first_folder,
      sample_inference_sha256=digest,
  )
  assert stamped["vllm_routing"] == {
      "provider": "vllm",
      "profile": "local",
      "fingerprint": first_metadata["vllm_routing"]["fingerprint"],
  }
  for recorded_only_in_metadata in ("served_models", "262144", VLLM_VERSION):
    assert recorded_only_in_metadata not in json.dumps(stamped)
  scoring = runner_mod._scoring_identity_projection(
      first_metadata, plan, model, first_folder
  )
  assert "served_models" not in json.dumps(scoring)
  result_path = tmp_path / "result.json"
  result_path.write_text(
      json.dumps({INFERENCE_IDENTITY_FIELD: stamped}), encoding="utf-8"
  )

  # The later invocation resumes the case of the first one.
  valid, reason = runner_mod._validate_resume_source_identity(
      str(result_path),
      model,
      plan=plan,
      current_metadata=later_metadata,
      resolved_model_name=later_folder,
      sample_inference_sha256=digest,
  )
  assert valid, reason
  assert runner_mod._resume_source_matches_exact_current_identity(
      str(result_path),
      model,
      plan=plan,
      current_metadata=later_metadata,
      resolved_model_name=later_folder,
      sample_inference_sha256=digest,
  )
  # The score of a local vLLM verifier is reused too.
  assert scoring == runner_mod._scoring_identity_projection(
      later_metadata, plan, model, later_folder
  )
  # One invocation's metadata, written and read back, is still itself: the
  # runner's check that its own snapshot was persisted holds with the object.
  for metadata in (first_metadata, later_metadata):
    assert runner_mod._run_input_evidence_projection(
        json.loads(json.dumps(metadata)), plan
    ) == runner_mod._run_input_evidence_projection(metadata, plan)


def test_runner_persists_the_served_models_in_the_run_metadata():
  from multiverse.benchmark import runner as runner_mod

  routing = _local_routing_for(
      {QWEN_SERVED: 262144},
      model_names=(QWEN_ALIAS,),
      version={"version": VLLM_VERSION},
  )
  with (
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
  assert metadata["vllm_routing"]["endpoints"][0]["served_models"] == {
      QWEN_SERVED: {
          "max_model_len": 262144,
          "vllm_version": VLLM_VERSION,
          **QWEN_DECLARED,
      }
  }
  # In the run metadata under vllm_routing only, and without the endpoint.
  assert json.dumps(metadata).count("served_models") == 1
  assert API_BASE not in json.dumps(metadata)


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
      # What the model file declares; this server reports no context window
      # and has no version route. It is outside the fingerprint.
      "served_models": {
          LOCAL_SERVED_MODEL: {
              "repository": "Qwen/Qwen3.6-35B-A3B-FP8",
              "revision": "95a723d08a9490559dae23d0cff1d9466213d989",
              "quantization": "fp8",
              "dtype": "auto",
              "tool_call_parser": "qwen3_coder",
              "reasoning_parser": "qwen3",
          }
      },
  }]
  _assert_canonical_fingerprint(routing)
  assert session.calls == [
      (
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
      ),
      # The version request: the server root of the same loopback endpoint,
      # with no credential, no redirect, and a short timeout.
      (
          "http://127.0.0.1:8777/version",
          {
              "headers": {"Accept": "application/json"},
              "allow_redirects": False,
              "stream": True,
              "timeout": (2.0, 3.0),
          },
      ),
  ]
  assert session.trust_env is False
  rendered = json.dumps(routing)
  assert API_BASE not in rendered
  assert API_KEY not in rendered


def test_default_profile_and_endpoint_are_the_written_out_local_route(
    tmp_path, monkeypatch
):
  """No profile and no endpoint give the route of `local` at the default."""
  from multiverse.credentials.views import create_credential_snapshot
  from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE
  from multiverse.model_registry.model_config import canonical_model_dir_name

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
      environ={},
      vllm_profile="local",
      local_vllm_base=DEFAULT_LOCAL_VLLM_BASE,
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

  # Each preflight asks the default endpoint for its models, then its version.
  assert [url for session in sessions for url, _ in session.calls] == [
      "http://127.0.0.1:8777/v1/models",
      "http://127.0.0.1:8777/version",
  ] * 2
  assert routing["profile"] == "local"
  assert routing["trust"] == "user_managed_unattested"
  assert routing["endpoints"] == [{
      "api_base_sha256": (
          hashlib.sha256(DEFAULT_LOCAL_VLLM_BASE.encode()).hexdigest()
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


def test_local_not_listening_message_names_the_options_and_the_default(
    tmp_path,
):
  from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE

  refused = requests.ConnectionError()
  refused.__cause__ = ConnectionRefusedError(
      errno.ECONNREFUSED, "connection refused"
  )
  expected = (
      "no vLLM server is listening at the address of this run; start the"
      " server, or pass --vllm_host and --vllm_port when it is not at the"
      " default http://127.0.0.1:8777/v1"
  )
  assert DEFAULT_LOCAL_VLLM_BASE in expected
  # The message is the same wherever the server of the run is: it names the
  # two options and the public default, and never the address that was given.
  for api_base in (API_BASE, "http://203.0.113.5:31255/v1"):
    with pytest.raises(TransientInfrastructureError) as local:
      _preflight_local(
          ["vllm/model-a"],
          _Snapshot(api_base=api_base, api_key=""),
          session_factory=lambda: _Session(error=refused),
      )
    assert local.value.error_kind == "endpoint_unavailable"
    assert local.value.phase == "vllm_local_preflight"
    assert str(local.value) == (
        "transient infrastructure (vllm_local_preflight/endpoint_unavailable):"
        f" {expected}"
    )
    assert "--vllm_host" in str(local.value)
    assert "--vllm_port" in str(local.value)
    assert "http://127.0.0.1:8777/v1" in str(local.value)
    assert "203.0.113.5" not in str(local.value)
    assert "31255" not in str(local.value)

  # A socket error that no retry mends has the same words, as a setup error.
  unavailable = requests.ConnectionError()
  unavailable.__cause__ = OSError(errno.EADDRNOTAVAIL, "address not available")
  with pytest.raises(SetupInfrastructureError) as setup:
    _preflight_local(
        ["vllm/model-a"],
        _Snapshot(api_base="http://203.0.113.5:31255/v1", api_key=""),
        session_factory=lambda: _Session(error=unavailable),
    )
  assert setup.value.error_kind == "endpoint_unavailable"
  assert str(setup.value) == (
      "setup infrastructure (vllm_local_preflight/endpoint_unavailable):"
      f" {expected}"
  )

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
  # The hosted profile has no address options and no default.
  assert str(hosted.value) == (
      "transient infrastructure (vllm_hosted_preflight/endpoint_unavailable):"
      " the configured hosted vLLM loopback endpoint is not listening"
  )
  assert "--vllm_host" not in str(hosted.value)
  assert "--vllm_port" not in str(hosted.value)
  assert "8777" not in str(hosted.value)


@pytest.mark.parametrize(
    "api_base",
    [
        "http://203.0.113.5:31255/v1",
        "http://gpu.example:8777/v1",
        "http://localhost:8777/v1",
        "http://[2001:db8::5]:8777/v1",
    ],
)
def test_another_host_is_asked_for_the_local_profile_and_never_for_hosted(
    tmp_path, api_base
):
  """The user's own server may be on any host; the attested deployment is
  reached on a loopback port only."""
  local_session = _Session(
      response=_Response(payload=_models_payload("model-a"), headers={})
  )
  routing = _preflight_local(
      ["vllm/model-a"],
      _Snapshot(api_base=api_base, api_key=""),
      session_factory=lambda: local_session,
  )
  assert local_session.urls("/models") == [api_base + "/models"]
  assert routing["endpoints"] == [{
      "api_base_sha256": hashlib.sha256(api_base.encode()).hexdigest(),
      "configured_models": ["model-a"],
      "reported_model_count": 1,
  }]
  assert api_base not in json.dumps(routing)
  _assert_canonical_fingerprint(routing)

  report_path = _write_report(tmp_path / "report.json")
  hosted_session = _Session()
  with (
      patch(
          "multiverse.vllm_deployment.benchmark_preflight.get_model_configuration",
          return_value=_hosted_configuration(),
      ),
      pytest.raises(SetupInfrastructureError) as hosted,
  ):
    _preflight_hosted(
        [MODEL_ALIAS],
        _Snapshot(api_base=api_base),
        report_path=report_path,
        session_factory=lambda: hosted_session,
    )
  assert hosted.value.error_kind == "invalid_endpoint"
  assert hosted.value.phase == "vllm_hosted_preflight"
  assert hosted_session.calls == []
  assert api_base not in str(hosted.value)


@pytest.mark.parametrize(
    "api_base",
    [
        "https://127.0.0.1:8777/v1",
        "https://gpu.example:8777/v1",
        "http://gpu.example/v1",
        "http://user:password@gpu.example:8777/v1",
        "http://gpu.example:8777/v1?route=other",
        "http://gpu.example:8777/v1#fragment",
        "http://gpu.example:8777/other",
    ],
)
def test_local_preflight_refuses_another_address_form_before_network(api_base):
  """A frozen address is checked again before anything is asked of it."""
  session = _Session()
  with pytest.raises(SetupInfrastructureError) as refused:
    _preflight_local(
        ["vllm/model-a"],
        _Snapshot(api_base=api_base, api_key=""),
        session_factory=lambda: session,
    )
  assert refused.value.error_kind == "invalid_endpoint"
  assert refused.value.phase == "vllm_local_preflight"
  assert str(refused.value) == (
      "setup infrastructure (vllm_local_preflight/invalid_endpoint): the"
      " frozen local vLLM endpoint is invalid"
  )
  assert session.calls == []


def _local_identities(tmp_path, monkeypatch, document):
  """The identities a local run records for one model file."""
  from multiverse.benchmark import runner as runner_mod
  from multiverse.credentials.views import create_credential_snapshot
  from multiverse.model_registry import model_config
  from multiverse.vllm_deployment import benchmark_preflight

  directory = tmp_path / f"configs-{len(list(tmp_path.iterdir()))}"
  directory.mkdir()
  (directory / "model.json").write_text(json.dumps(document), encoding="utf-8")
  ((_, registration),) = model_config._load_model_registrations(directory)
  registry = dict(model_config.ModelConfig.MODEL_CONFIGS)
  registry["identity_probe"] = registration.to_model_info()
  monkeypatch.setattr(model_config.ModelConfig, "MODEL_CONFIGS", registry)
  # The model file is registered for this test only, so its deployment
  # section is handed to the preflight the way the registry would.
  monkeypatch.setattr(
      benchmark_preflight,
      "get_vllm_deployment",
      lambda _model: registration.deployment,
  )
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
        # The record without its description of the served models, which is
        # where the declared deployment fields are written.
        "vllm_routing": benchmark_preflight.routing_identity(routing),
        "result_folder": model_config.canonical_model_dir_name(
            model,
            vllm_profile="local",
            vllm_routing_fingerprint=routing["fingerprint"],
        ),
    }, _served_models(routing)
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

  documents = (client_only, self_hosted, other_recipe, managed)
  recorded, served = zip(*(
      _local_identities(tmp_path, monkeypatch, document)
      for document in documents
  ))

  assert recorded[0]["result_folder"] == (
      "vllm_local_identity-probe__"
      + recorded[0]["vllm_routing"]["fingerprint"][:12]
  )
  assert "deployment" not in recorded[0]["model_behavior_identity"]
  for other in recorded[1:]:
    assert other == recorded[0]
  # The section is recorded, in the run metadata's description of the served
  # models and nowhere else: the declared fields as written, null if absent.
  assert served[0] == {}
  for document, description in zip(documents[1:], served[1:]):
    assert description == {
        "identity-probe": {
            field: document["deployment"].get(field)
            for field in (
                "repository",
                "revision",
                "quantization",
                "dtype",
                "tool_call_parser",
                "reasoning_parser",
            )
        }
    }
  assert len({json.dumps(description) for description in served}) == 4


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
  assert session.urls("/models") == [API_BASE + "/models"]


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
  # One model list and one version request for the endpoint, not per model.
  assert session.urls("/models") == [API_BASE + "/models"]
  assert session.urls("/version") == ["http://127.0.0.1:8777/version"]
  assert len(session.calls) == 2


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
              # The address of the run, as its frozen settings carry it.
              LOCAL_VLLM_BASE_SETTING: API_BASE,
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
