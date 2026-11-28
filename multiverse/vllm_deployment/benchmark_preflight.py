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

"""Run-level readiness and identity gate for selected vLLM models."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from typing import Callable

import requests

from multiverse.credentials.views import CredentialSnapshot
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_API_BASE
from multiverse.credentials.views import LOCAL_VLLM_API_BASE_ENV
from multiverse.credentials.views import validate_vllm_base
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.models.model_config import get_model_configuration
from multiverse.models.model_config import validate_vllm_selection
from multiverse.vllm_deployment.config import DEFAULT_PROFILES_PATH
from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.report import DeploymentReport
from multiverse.vllm_deployment.report import DeploymentReportError
from multiverse.vllm_deployment.report import load_deployment_report

DEPLOYMENT_REPORT_ENV = "MULTIVERSE_VLLM_DEPLOYMENT_REPORT"
MODELS_RESPONSE_LIMIT_BYTES = 64 * 1024
READINESS_TIMEOUT_SECONDS = (3.05, 30.0)

SessionFactory = Callable[[], requests.Session]


def _phase(profile: str) -> str:
  return f"vllm_{profile}_preflight"


def _endpoint_label(phase: str) -> str:
  return "local vLLM" if phase == _phase("local") else "hosted vLLM"


def _not_listening_detail(phase: str) -> str:
  """Say that nothing answers, and for the local profile where it looked."""
  detail = (
      f"the configured {_endpoint_label(phase)} loopback endpoint is not"
      " listening"
  )
  if phase == _phase("local"):
    # The setting name and the public default are not secrets; the endpoint
    # a user configured is never copied into a message.
    detail += (
        f"; start the vLLM server, or set {LOCAL_VLLM_API_BASE_ENV} when it is"
        f" not at the default {DEFAULT_LOCAL_VLLM_API_BASE}"
    )
  return detail


def _setup(
    error_kind: str,
    detail: str,
    *,
    phase: str = "vllm_hosted_preflight",
    http_status: int | None = None,
) -> SetupInfrastructureError:
  return SetupInfrastructureError(
      error_kind=error_kind,
      phase=phase,
      detail=detail,
      http_status=http_status,
  )


def _transient(
    error_kind: str,
    detail: str,
    *,
    phase: str = "vllm_hosted_preflight",
    http_status: int | None = None,
) -> TransientInfrastructureError:
  return TransientInfrastructureError(
      error_kind=error_kind,
      phase=phase,
      detail=detail,
      http_status=http_status,
  )


def _validated_models_url(api_base: str, profile: str) -> str:
  """Revalidate the frozen base and derive the one allowed readiness URL."""
  try:
    validate_vllm_base(api_base, profile)
  except (TypeError, ValueError):
    raise _setup(
        "invalid_endpoint",
        f"the frozen {profile} vLLM endpoint is invalid",
        phase=_phase(profile),
    ) from None
  return api_base.rstrip("/") + "/models"


def _exception_errno(error: BaseException) -> int | None:
  """Extract a structural socket errno without classifying exception prose."""
  pending: list[Any] = [error]
  seen: set[int] = set()
  while pending:
    candidate = pending.pop()
    if id(candidate) in seen:
      continue
    seen.add(id(candidate))
    if isinstance(candidate, OSError) and candidate.errno is not None:
      return candidate.errno
    for attribute in ("__cause__", "__context__", "reason"):
      nested = getattr(candidate, attribute, None)
      if isinstance(nested, BaseException):
        pending.append(nested)
    if isinstance(candidate, BaseException):
      pending.extend(
          argument
          for argument in candidate.args
          if isinstance(argument, BaseException)
      )
  return None


def _read_response_body(
    response: requests.Response,
    *,
    phase: str = "vllm_hosted_preflight",
) -> bytes:
  endpoint = _endpoint_label(phase)
  raw_length = response.headers.get("Content-Length")
  if raw_length is not None:
    try:
      content_length = int(raw_length)
    except (TypeError, ValueError):
      raise _setup(
          "invalid_readiness_response",
          f"the {endpoint} readiness response has an invalid length",
          phase=phase,
      ) from None
    if content_length < 0 or content_length > MODELS_RESPONSE_LIMIT_BYTES:
      raise _setup(
          "invalid_readiness_response",
          f"the {endpoint} readiness response is unexpectedly large",
          phase=phase,
      )

  chunks: list[bytes] = []
  total = 0
  for chunk in response.iter_content(chunk_size=4096):
    if not chunk:
      continue
    total += len(chunk)
    if total > MODELS_RESPONSE_LIMIT_BYTES:
      raise _setup(
          "invalid_readiness_response",
          f"the {endpoint} readiness response is unexpectedly large",
          phase=phase,
      )
    chunks.append(chunk)
  return b"".join(chunks)


def _served_model_ids(
    payload: bytes,
    *,
    phase: str = "vllm_hosted_preflight",
) -> tuple[str, ...]:
  endpoint = _endpoint_label(phase)

  def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
      if key in value:
        raise ValueError("duplicate response field")
      value[key] = item
    return value

  try:
    decoded = payload.decode("utf-8")
    root = json.loads(decoded, object_pairs_hook=reject_duplicates)
  except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
    raise _setup(
        "invalid_readiness_response",
        f"the {endpoint} readiness response is not valid JSON",
        phase=phase,
    ) from None
  if type(root) is not dict or type(root.get("data")) is not list:
    raise _setup(
        "invalid_readiness_response",
        f"the {endpoint} readiness response has an invalid model list",
        phase=phase,
    )
  model_ids: list[str] = []
  for item in root["data"]:
    if type(item) is not dict or type(item.get("id")) is not str:
      raise _setup(
          "invalid_readiness_response",
          f"the {endpoint} readiness response has an invalid model entry",
          phase=phase,
      )
    model_id = item["id"]
    if not model_id or len(model_id) > 128:
      raise _setup(
          "invalid_readiness_response",
          f"the {endpoint} readiness response has an invalid model identity",
          phase=phase,
      )
    model_ids.append(model_id)
  if len(model_ids) != len(set(model_ids)):
    raise _setup(
        "invalid_readiness_response",
        f"the {endpoint} readiness response repeats a model identity",
        phase=phase,
    )
  return tuple(model_ids)


def _classify_http_status(
    status_code: int,
    *,
    phase: str = "vllm_hosted_preflight",
) -> None:
  endpoint = _endpoint_label(phase)
  if status_code == 200:
    return
  if status_code in {401, 403}:
    raise _setup(
        "authentication_rejected",
        f"the {endpoint} endpoint rejected the selected inference credential",
        phase=phase,
        http_status=status_code,
    )
  if status_code in {408, 425, 429} or 500 <= status_code <= 599:
    raise _transient(
        "endpoint_unavailable",
        f"the {endpoint} endpoint reported a retryable readiness failure",
        phase=phase,
        http_status=status_code,
    )
  if 300 <= status_code <= 399:
    raise _setup(
        "redirect_rejected",
        f"the {endpoint} endpoint returned a redirect",
        phase=phase,
    )
  raise _setup(
      "endpoint_rejected",
      f"the {endpoint} endpoint rejected the readiness request",
      phase=phase,
  )


def _probe_models_endpoint(
    *,
    api_base: str,
    api_key: str,
    profile: str,
    expected_model: str,
    expected_report: DeploymentReport | None,
    session_factory: SessionFactory,
    phase: str = "vllm_hosted_preflight",
    exact_model_identity: bool = True,
) -> tuple[str, ...]:
  endpoint = _endpoint_label(phase)
  models_url = _validated_models_url(api_base, profile)
  session = session_factory()
  session.trust_env = False
  try:
    try:
      response = session.get(
          models_url,
          headers={
              "Accept": "application/json",
              # Local keyless routes use an inert sentinel. Hosted routes
              # reach this point only with a non-empty frozen credential.
              "Authorization": f"Bearer {api_key}",
          },
          allow_redirects=False,
          stream=True,
          timeout=READINESS_TIMEOUT_SECONDS,
      )
    except requests.Timeout:
      raise _transient(
          "endpoint_timeout",
          f"the {endpoint} readiness request timed out",
          phase=phase,
      ) from None
    except requests.ConnectionError as error:
      socket_errno = _exception_errno(error)
      if socket_errno in {
          errno.EACCES,
          errno.EADDRNOTAVAIL,
          errno.ENOENT,
      }:
        raise _setup(
            "endpoint_unavailable",
            _not_listening_detail(phase),
            phase=phase,
        ) from None
      if socket_errno == errno.ECONNREFUSED:
        raise _transient(
            "endpoint_unavailable",
            _not_listening_detail(phase),
            phase=phase,
        ) from None
      raise _transient(
          "endpoint_connection",
          f"the {endpoint} readiness connection failed",
          phase=phase,
      ) from None
    except requests.RequestException:
      raise _setup(
          "invalid_request",
          f"the {endpoint} readiness request could not be constructed",
          phase=phase,
      ) from None

    try:
      _classify_http_status(response.status_code, phase=phase)
      if expected_report is not None:
        expected_headers = {
            "X-MultiVerse-Deployment-Id": expected_report.deployment_id,
            "X-MultiVerse-Profile-Hash": expected_report.profile_hash,
            "X-MultiVerse-Image-Digest": expected_report.image_digest,
            "X-MultiVerse-Policy-Version": expected_report.policy_version,
        }
        if any(
            response.headers.get(name) != value
            for name, value in expected_headers.items()
        ):
          raise _setup(
              "deployment_attestation_mismatch",
              "the hosted vLLM endpoint is not the smoke-certified deployment",
              phase=phase,
          )
      try:
        response_body = _read_response_body(response, phase=phase)
      except requests.Timeout:
        raise _transient(
            "endpoint_timeout",
            f"the {endpoint} readiness response timed out",
            phase=phase,
        ) from None
      except requests.RequestException:
        raise _transient(
            "endpoint_connection",
            f"the {endpoint} readiness response was interrupted",
            phase=phase,
        ) from None
      model_ids = _served_model_ids(response_body, phase=phase)
    finally:
      response.close()
  finally:
    session.close()

  model_matches = (
      model_ids == (expected_model,)
      if exact_model_identity
      else expected_model in model_ids
  )
  if not model_matches:
    raise _setup(
        "model_identity_mismatch",
        (
            "the local vLLM endpoint did not expose the configured model"
            if profile == "local"
            else (
                "the hosted vLLM endpoint did not expose exactly the approved"
                " model"
            )
        ),
        phase=phase,
    )
  return model_ids


def _frozen_key_pool_for_model(
    credential_snapshot: CredentialSnapshot,
    model_name: str,
    *,
    keyless_fallback: bool,
) -> tuple[str, ...]:
  """Return the selected model's immutable key pool without re-reading env."""
  keys = tuple(credential_snapshot.key_pool_for_model(model_name))
  if keys:
    return keys
  return ("not-needed",) if keyless_fallback else ()


def _probe_models_with_key_pool(
    *,
    api_base: str,
    api_keys: tuple[str, ...],
    profile: str,
    expected_model: str,
    expected_report: DeploymentReport | None,
    session_factory: SessionFactory,
    phase: str = "vllm_hosted_preflight",
    exact_model_identity: bool = True,
) -> tuple[str, ...]:
  """Probe with the same invalid/rate-limit key rotation policy as clients."""
  last_error: SetupInfrastructureError | TransientInfrastructureError | None = (
      None
  )
  for index, api_key in enumerate(api_keys):
    try:
      return _probe_models_endpoint(
          api_base=api_base,
          api_key=api_key,
          profile=profile,
          expected_model=expected_model,
          expected_report=expected_report,
          session_factory=session_factory,
          phase=phase,
          exact_model_identity=exact_model_identity,
      )
    except (SetupInfrastructureError, TransientInfrastructureError) as error:
      last_error = error
      has_replacement = index + 1 < len(api_keys)
      rotate_invalid = (
          isinstance(error, SetupInfrastructureError)
          and error.http_status == 401
      )
      rotate_overload = isinstance(
          error, TransientInfrastructureError
      ) and error.http_status in {429, 503, 529}
      if not has_replacement or not (rotate_invalid or rotate_overload):
        raise
  if last_error is not None:  # pragma: no cover - loop always returns/raises
    raise last_error
  raise AssertionError("vLLM preflight received an empty key pool")


def _validate_report_identity(
    report: DeploymentReport,
    *,
    expected_served_model: str,
    registry: ProfileRegistry,
) -> None:
  try:
    profile = registry.profiles[report.profile_id]
  except KeyError:
    raise _setup(
        "deployment_identity_mismatch",
        "the deployment report names an unknown profile",
    ) from None
  expected = {
      "profile_hash": registry.profile_hash(report.profile_id),
      "served_model_name": expected_served_model,
      "model_revision": profile.revision,
  }
  actual = {
      "profile_hash": report.profile_hash,
      "served_model_name": report.served_model_name,
      "model_revision": report.model_revision,
  }
  if profile.served_model_name != expected_served_model or actual != expected:
    raise _setup(
        "deployment_identity_mismatch",
        "the deployment report does not match the approved model profile",
    )


def _with_routing_fingerprint(record: dict[str, Any]) -> dict[str, Any]:
  """Attach a stable SHA-256 identity without retaining raw route secrets."""
  canonical = json.dumps(
      record, sort_keys=True, separators=(",", ":"), ensure_ascii=True
  ).encode("utf-8")
  return {**record, "fingerprint": hashlib.sha256(canonical).hexdigest()}


def preflight_selected_vllm(
    model_names: tuple[str, ...] | list[str],
    credential_snapshot: CredentialSnapshot,
    *,
    vllm_profile: str | None,
    report_path: str | os.PathLike[str] | None,
    harness: str | None = None,
    action_model_names: tuple[str, ...] | list[str] | None = None,
    registry_path: Path = DEFAULT_PROFILES_PATH,
    session_factory: SessionFactory = requests.Session,
) -> dict[str, Any] | None:
  """Gate the one explicit vLLM routing/trust profile selected for a run.

  Runs without a ``vllm/<model>`` reference return without touching a report,
  credential, or network. The returned record contains only stable non-secret
  evidence and a canonical fingerprint suitable for run/result identity.
  """
  selected_profile = validate_vllm_selection(tuple(model_names), vllm_profile)
  if selected_profile is None:
    return None
  phase = _phase(selected_profile)
  selected: list[tuple[str, Any]] = []
  for model_name in dict.fromkeys(model_names):
    configuration = get_model_configuration(
        model_name, vllm_profile=selected_profile
    )
    if getattr(configuration, "transport", "native") == "vllm":
      if getattr(configuration, "vllm_profile", None) != selected_profile:
        raise _setup(
            "profile_resolution_mismatch",
            "the resolved vLLM profile differs from the selected profile",
            phase=phase,
        )
      selected.append((model_name, configuration))
  if not selected:
    raise _setup(
        "model_resolution_mismatch",
        "the selected vLLM model did not resolve to the vLLM transport",
        phase=phase,
    )

  selected_model_names = {model_name for model_name, _ in selected}
  selected_action_route = action_model_names is None or any(
      model_name in selected_model_names for model_name in action_model_names
  )
  if (
      harness is not None
      and selected_action_route
      and harness
      not in {
          "hermes",
          "opencode",
          "openclaw",
          "openhands",
      }
  ):
    raise _setup(
        "unsupported_harness",
        f"{selected_profile} vLLM action route has no adapter for this harness",
        phase=phase,
    )

  configured_models = sorted({config.name for _, config in selected})
  if selected_profile == "hosted":
    frozen_routes: list[tuple[str, tuple[str, ...]]] = []
    for model_name, _configuration in selected:
      api_base = credential_snapshot.api_base_for_model(model_name)
      api_keys = _frozen_key_pool_for_model(
          credential_snapshot, model_name, keyless_fallback=False
      )
      if not api_keys:
        raise _setup(
            "missing_credential",
            "the hosted vLLM inference credential is required",
            phase=phase,
        )
      frozen_routes.append((api_base, api_keys))
    if report_path is None or not os.fspath(report_path):
      raise _setup(
          "deployment_report_missing",
          f"{DEPLOYMENT_REPORT_ENV} is required for a hosted vLLM run",
          phase=phase,
      )
    try:
      report = load_deployment_report(report_path)
    except (DeploymentReportError, ValueError):
      raise _setup(
          "deployment_report_invalid",
          "the hosted vLLM deployment report is missing or untrusted",
          phase=phase,
      ) from None
    try:
      registry = load_profile_registry(registry_path)
    except (OSError, ValueError) as error:
      raise _setup(
          "model_registry_invalid",
          f"the vLLM model registry could not be loaded: {error}",
          phase=phase,
      ) from None
    if len(configured_models) != 1:
      raise _setup(
          "multiple_deployments_unsupported",
          "one benchmark run cannot select multiple hosted vLLM deployments",
          phase=phase,
      )
    expected_model = configured_models[0]
    _validate_report_identity(
        report,
        expected_served_model=expected_model,
        registry=registry,
    )
    probed: set[tuple[str, tuple[str, ...], str]] = set()
    for api_base, api_keys in frozen_routes:
      identity = (api_base, api_keys, expected_model)
      if identity in probed:
        continue
      probed.add(identity)
      _probe_models_with_key_pool(
          api_base=api_base,
          api_keys=api_keys,
          profile="hosted",
          expected_model=expected_model,
          expected_report=report,
          session_factory=session_factory,
          phase=phase,
      )
    return _with_routing_fingerprint({
        "schema_version": 1,
        "provider": "vllm",
        "profile": "hosted",
        "trust": "smoke_certified_attested",
        "configured_models": configured_models,
        "deployment": report.provenance(),
    })

  endpoints: dict[tuple[str, tuple[str, ...]], set[str]] = {}
  for model_name, configuration in selected:
    api_base = credential_snapshot.api_base_for_model(model_name)
    api_keys = _frozen_key_pool_for_model(
        credential_snapshot, model_name, keyless_fallback=True
    )
    endpoints.setdefault((api_base, api_keys), set()).add(configuration.name)

  endpoint_records = []
  for (api_base, api_keys), expected_models in endpoints.items():
    endpoint_models = sorted(expected_models)
    reported_models = _probe_models_with_key_pool(
        api_base=api_base,
        api_keys=api_keys,
        profile="local",
        expected_model=endpoint_models[0],
        expected_report=None,
        session_factory=session_factory,
        phase=phase,
        exact_model_identity=False,
    )
    # Fetch once per endpoint. Besides avoiding redundant network traffic,
    # this prevents one preflight from comparing model lists captured at
    # different instants if a user-managed server is reloading models.
    if not expected_models.issubset(reported_models):
      raise _setup(
          "model_identity_mismatch",
          "the local vLLM endpoint did not expose every configured model",
          phase=phase,
      )
    endpoint_records.append({
        "api_base_sha256": hashlib.sha256(api_base.encode("utf-8")).hexdigest(),
        "configured_models": endpoint_models,
        # Model IDs are server-authored and therefore untrusted.  Persist the
        # configured identities whose membership was verified plus only a
        # non-sensitive count; never copy arbitrary endpoint strings into
        # retained run metadata.
        "reported_model_count": len(reported_models),
    })
  endpoint_records.sort(
      key=lambda record: (
          record["api_base_sha256"],
          tuple(record["configured_models"]),
      )
  )
  return _with_routing_fingerprint({
      "schema_version": 1,
      "provider": "vllm",
      "profile": "local",
      "trust": "user_managed_unattested",
      "configured_models": configured_models,
      "endpoints": endpoint_records,
  })
