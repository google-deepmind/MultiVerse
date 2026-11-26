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

"""Import-safe, fail-closed smoke client for the secured vLLM route."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
import time
from typing import Any
from typing import Literal
from urllib.parse import urlsplit
import uuid

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import field_validator
import requests

from multiverse.vllm_deployment.config import DEFAULT_PROFILES_PATH
from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.config import read_token_file
from multiverse.vllm_deployment.config import validate_profile_id
from multiverse.vllm_deployment.report import DeploymentReport

POLICY_VERSION = "1"
DEFAULT_TRIALS = 10
MAX_CONTROL_RESPONSE_BYTES = 64 * 1024
MAX_INFERENCE_RESPONSE_BYTES = 2 * 1024 * 1024
_INSTANCE_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_PROFILE_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
_REVISION_RE = re.compile(r"[0-9a-f]{40}\Z")
_IMAGE_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]+={0,}\Z")


class SmokeError(RuntimeError):
  """A stable smoke failure that never embeds response text or credentials."""

  def __init__(self, code: str) -> None:
    self.code = code
    super().__init__(code)


class _StrictModel(BaseModel):
  model_config = ConfigDict(
      extra="forbid", frozen=True, strict=True, validate_default=True
  )


class DeploymentResponse(_StrictModel):
  instance_id: str
  profile_id: str
  profile_hash: str
  served_model_name: str
  model_revision: str
  image_digest: str
  policy_version: Literal["1"]
  state: Literal["starting", "ready", "exited", "failed"]
  failure_code: str | None = None

  @field_validator("instance_id")
  @classmethod
  def _instance_is_generated_id(cls, value: str) -> str:
    if not _INSTANCE_ID_RE.fullmatch(value):
      raise ValueError("invalid instance ID")
    return value

  @field_validator("profile_id")
  @classmethod
  def _profile_is_safe(cls, value: str) -> str:
    return validate_profile_id(value)

  @field_validator("profile_hash")
  @classmethod
  def _profile_hash_is_digest(cls, value: str) -> str:
    if not _PROFILE_HASH_RE.fullmatch(value):
      raise ValueError("invalid profile hash")
    return value

  @field_validator("model_revision")
  @classmethod
  def _revision_is_full(cls, value: str) -> str:
    if not _REVISION_RE.fullmatch(value):
      raise ValueError("invalid model revision")
    return value

  @field_validator("image_digest")
  @classmethod
  def _image_is_digest(cls, value: str) -> str:
    if not _IMAGE_DIGEST_RE.fullmatch(value):
      raise ValueError("invalid image digest")
    return value

  @field_validator("failure_code")
  @classmethod
  def _failure_code_is_bounded(cls, value: str | None) -> str | None:
    if value is not None and not re.fullmatch(r"[a-z0-9_]{1,64}", value):
      raise ValueError("invalid failure code")
    return value


TrialRunner = Callable[
    [requests.Session, str, str, str, float],
    None,
]


@dataclass(frozen=True, slots=True)
class SmokeOutcome:
  """Operator-visible result; only ``report`` enters benchmark metadata."""

  report: DeploymentReport | None
  instance_id: str
  retained: bool


TOOLS: tuple[Mapping[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "get_current_temperature",
            "description": "Get current temperature at a location.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string"},
                    "unit": {
                        "type": "string",
                        "enum": ["celsius", "fahrenheit"],
                    },
                },
                "required": ["location"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_temperature_date",
            "description": "Get temperature at a location on a date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string"},
                    "date": {
                        "type": "string",
                        "description": "Date in YYYY-MM-DD format.",
                    },
                    "unit": {
                        "type": "string",
                        "enum": ["celsius", "fahrenheit"],
                    },
                },
                "required": ["location", "date"],
                "additionalProperties": False,
            },
        },
    },
)


def validate_loopback_origin(value: str) -> str:
  """Accept a literal loopback HTTP origin, never a hostname or URL path."""
  try:
    parsed = urlsplit(value)
    host = parsed.hostname
    address = ipaddress.ip_address(host or "")
    port = parsed.port
  except (ValueError, TypeError) as exc:
    raise SmokeError("invalid_loopback_url") from exc
  if (
      parsed.scheme != "http"
      or not address.is_loopback
      or parsed.username is not None
      or parsed.password is not None
      or port is None
      or not (1024 <= port <= 65535)
      or parsed.path not in ("", "/")
      or parsed.query
      or parsed.fragment
  ):
    raise SmokeError("invalid_loopback_url")
  host_text = (
      f"[{address.compressed}]" if address.version == 6 else address.compressed
  )
  return f"http://{host_text}:{port}"


def _validate_bearer_token(value: str) -> None:
  if (
      not isinstance(value, str)
      or len(value) < 43
      or not _TOKEN_RE.fullmatch(value)
  ):
    raise SmokeError("invalid_bearer_token")


def _bounded_json_response(
    response: requests.Response,
    *,
    expected_status: int,
    limit: int,
    error_code: str,
) -> Any:
  try:
    if response.status_code != expected_status:
      raise SmokeError(error_code)
    content_length = response.headers.get("Content-Length")
    if content_length is not None:
      try:
        length = int(content_length)
        if length < 0 or length > limit:
          raise SmokeError(error_code)
      except ValueError as exc:
        raise SmokeError(error_code) from exc
    raw = bytearray()
    for chunk in response.iter_content(chunk_size=8192):
      raw.extend(chunk)
      if len(raw) > limit:
        raise SmokeError(error_code)
    return json.loads(bytes(raw), object_pairs_hook=_reject_duplicate_pairs)
  except (json.JSONDecodeError, UnicodeError, ValueError) as exc:
    raise SmokeError(error_code) from exc
  finally:
    response.close()


def _request_json(
    session: requests.Session,
    method: str,
    url: str,
    token: str,
    *,
    timeout: float,
    expected_status: int,
    error_code: str,
    payload: Mapping[str, Any] | None = None,
) -> Any:
  try:
    response = session.request(
        method,
        url,
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
        timeout=(min(5.0, timeout), timeout),
        allow_redirects=False,
        stream=True,
    )
  except requests.RequestException as exc:
    raise SmokeError(error_code) from exc
  return _bounded_json_response(
      response,
      expected_status=expected_status,
      limit=MAX_CONTROL_RESPONSE_BYTES,
      error_code=error_code,
  )


def _reject_duplicate_pairs(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
  value: dict[str, Any] = {}
  for key, item in pairs:
    if key in value:
      raise ValueError("duplicate_field")
    value[key] = item
  return value


def _delete_deployment(
    session: requests.Session,
    controller_origin: str,
    token: str,
    instance_id: str,
    *,
    timeout: float,
) -> None:
  try:
    response = session.delete(
        f"{controller_origin}/v1/deployments/{instance_id}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=(min(5.0, timeout), timeout),
        allow_redirects=False,
        stream=True,
    )
  except requests.RequestException as exc:
    raise SmokeError("cleanup_failed") from exc
  try:
    if response.status_code != 204:
      raise SmokeError("cleanup_failed")
    # A successful DELETE has no meaningful response body.  Still consume a
    # small bound so a broken endpoint cannot leave a reusable connection in an
    # indeterminate state.
    for chunk in response.iter_content(chunk_size=1024):
      if chunk:
        raise SmokeError("cleanup_failed")
  finally:
    response.close()


def _validate_deployment_identity(
    deployment: DeploymentResponse,
    *,
    profile_id: str,
    registry: ProfileRegistry,
    instance_id: str | None = None,
) -> None:
  profile = registry.profiles[profile_id]
  if (
      deployment.profile_id != profile_id
      or not hmac.compare_digest(
          deployment.profile_hash, registry.profile_hash(profile_id)
      )
      or deployment.served_model_name != profile.served_model_name
      or deployment.model_revision != profile.revision
      or (instance_id is not None and deployment.instance_id != instance_id)
  ):
    raise SmokeError("deployment_identity_mismatch")


def _wait_until_ready(
    session: requests.Session,
    *,
    controller_origin: str,
    control_token: str,
    initial: DeploymentResponse,
    registry: ProfileRegistry,
    startup_timeout: float,
    request_timeout: float,
    poll_interval: float,
    monotonic: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> DeploymentResponse:
  started = monotonic()
  current = initial
  while True:
    _validate_deployment_identity(
        current,
        profile_id=initial.profile_id,
        registry=registry,
        instance_id=initial.instance_id,
    )
    if current.state == "ready":
      return current
    if current.state in {"failed", "exited"}:
      raise SmokeError(current.failure_code or "deployment_failed")
    if current.state != "starting":
      raise SmokeError("unknown_deployment_state")
    elapsed = monotonic() - started
    if elapsed >= startup_timeout:
      raise SmokeError("client_readiness_timeout")
    sleeper(min(poll_interval, max(0.0, startup_timeout - elapsed)))
    elapsed = monotonic() - started
    if elapsed >= startup_timeout:
      raise SmokeError("client_readiness_timeout")
    payload = _request_json(
        session,
        "GET",
        f"{controller_origin}/v1/deployments/{initial.instance_id}",
        control_token,
        timeout=min(request_timeout, startup_timeout - elapsed),
        expected_status=200,
        error_code="status_failed",
    )
    try:
      current = DeploymentResponse.model_validate(payload)
    except Exception as exc:
      raise SmokeError("invalid_controller_response") from exc


def _assert_exact_model_identity(
    session: requests.Session,
    inference_origin: str,
    inference_token: str,
    expected_deployment: DeploymentResponse,
    *,
    timeout: float,
) -> None:
  try:
    response = session.get(
        f"{inference_origin}/v1/models",
        headers={"Authorization": f"Bearer {inference_token}"},
        timeout=(min(5.0, timeout), timeout),
        allow_redirects=False,
        stream=True,
    )
  except requests.RequestException as exc:
    raise SmokeError("inference_readiness_failed") from exc
  expected_headers = {
      "X-MultiVerse-Deployment-Id": expected_deployment.instance_id,
      "X-MultiVerse-Profile-Hash": expected_deployment.profile_hash,
      "X-MultiVerse-Image-Digest": expected_deployment.image_digest,
      "X-MultiVerse-Policy-Version": expected_deployment.policy_version,
  }
  if any(
      response.headers.get(name) != value
      for name, value in expected_headers.items()
  ):
    response.close()
    raise SmokeError("inference_attestation_mismatch")
  payload = _bounded_json_response(
      response,
      expected_status=200,
      limit=MAX_CONTROL_RESPONSE_BYTES,
      error_code="inference_readiness_failed",
  )
  if type(payload) is not dict or type(payload.get("data")) is not list:
    raise SmokeError("inference_identity_mismatch")
  identities: list[str] = []
  for item in payload["data"]:
    if type(item) is not dict or type(item.get("id")) is not str:
      raise SmokeError("inference_identity_mismatch")
    identities.append(item["id"])
  if identities != [expected_deployment.served_model_name]:
    raise SmokeError("inference_identity_mismatch")


def run_tool_call_trial(
    session: requests.Session,
    inference_origin: str,
    inference_token: str,
    served_model_name: str,
    timeout: float,
) -> None:
  """Run and validate one real OpenAI-compatible tool-calling request."""
  payload = {
      "model": served_model_name,
      "messages": [{
          "role": "user",
          "content": (
              "What is the temperature in San Francisco now and tomorrow? "
              "The current date is 2024-09-30. Use the available tools."
          ),
      }],
      "tools": list(TOOLS),
      "tool_choice": "required",
      "temperature": 0.7,
      "top_p": 0.8,
      "max_tokens": 5120,
      "repetition_penalty": 1.05,
      "stream": False,
  }
  try:
    response = session.post(
        f"{inference_origin}/v1/chat/completions",
        headers={"Authorization": f"Bearer {inference_token}"},
        json=payload,
        timeout=(min(5.0, timeout), timeout),
        allow_redirects=False,
        stream=True,
    )
  except requests.RequestException as exc:
    raise SmokeError("trial_request_failed") from exc
  value = _bounded_json_response(
      response,
      expected_status=200,
      limit=MAX_INFERENCE_RESPONSE_BYTES,
      error_code="trial_request_failed",
  )
  _validate_tool_call_response(value)


def _validate_tool_call_response(payload: Any) -> None:
  if type(payload) is not dict or type(payload.get("choices")) is not list:
    raise SmokeError("trial_invalid_response")
  choices = payload["choices"]
  if not choices or type(choices[0]) is not dict:
    raise SmokeError("trial_invalid_response")
  choice = choices[0]
  if choice.get("finish_reason") != "tool_calls":
    raise SmokeError("trial_missing_tool_calls")
  message = choice.get("message")
  if type(message) is not dict or type(message.get("tool_calls")) is not list:
    raise SmokeError("trial_missing_tool_calls")
  calls = message["tool_calls"]
  if not calls:
    raise SmokeError("trial_missing_tool_calls")
  requirements = {
      "get_current_temperature": {"location"},
      "get_temperature_date": {"location", "date"},
  }
  for call in calls:
    if type(call) is not dict or type(call.get("function")) is not dict:
      raise SmokeError("trial_invalid_tool_call")
    function = call["function"]
    name = function.get("name")
    arguments = function.get("arguments")
    if name not in requirements or type(arguments) is not str:
      raise SmokeError("trial_invalid_tool_call")
    try:
      decoded = json.loads(arguments, object_pairs_hook=_reject_duplicate_pairs)
    except (json.JSONDecodeError, ValueError) as exc:
      raise SmokeError("trial_invalid_tool_arguments") from exc
    if type(decoded) is not dict or not requirements[name].issubset(decoded):
      raise SmokeError("trial_invalid_tool_arguments")
    if not all(
        type(decoded[key]) is str and decoded[key] for key in requirements[name]
    ):
      raise SmokeError("trial_invalid_tool_arguments")


def _validate_report_path(path: Path) -> Path:
  if not path.is_absolute() or path.name in {"", ".", ".."}:
    raise SmokeError("invalid_report_path")
  if path.exists() or path.is_symlink():
    # Requiring a fresh path prevents a failed rerun from leaving an older
    # passing attestation behind.
    raise SmokeError("report_already_exists")
  try:
    parent = path.parent.resolve(strict=True)
  except OSError as exc:
    raise SmokeError("invalid_report_path") from exc
  if parent != path.parent:
    raise SmokeError("invalid_report_path")
  return path


def write_report(path: Path, report: DeploymentReport) -> None:
  """Atomically create an owner-only report without replacing stale output."""
  path = _validate_report_path(path)
  payload = (
      json.dumps(
          report.model_dump(mode="json"),
          ensure_ascii=True,
          separators=(",", ":"),
          sort_keys=True,
      )
      + "\n"
  ).encode("ascii")
  temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
  flags = (
      os.O_WRONLY
      | os.O_CREAT
      | os.O_EXCL
      | getattr(os, "O_CLOEXEC", 0)
      | getattr(os, "O_NOFOLLOW", 0)
  )
  published = False
  try:
    fd = os.open(temporary, flags, 0o600)
    try:
      offset = 0
      while offset < len(payload):
        written = os.write(fd, payload[offset:])
        if written <= 0:
          raise SmokeError("report_write_failed")
        offset += written
      os.fsync(fd)
    finally:
      os.close(fd)
    try:
      os.link(temporary, path, follow_symlinks=False)
      published = True
    except OSError as exc:
      raise SmokeError("report_write_failed") from exc
    directory_fd = os.open(
        path.parent,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0),
    )
    try:
      os.fsync(directory_fd)
    finally:
      os.close(directory_fd)
  except OSError as exc:
    if published:
      try:
        path.unlink()
      except OSError:
        pass
    raise SmokeError("report_write_failed") from exc
  finally:
    try:
      temporary.unlink()
    except FileNotFoundError:
      pass
  try:
    metadata = path.stat(follow_symlinks=False)
  except OSError as exc:
    if published:
      try:
        path.unlink()
      except OSError:
        pass
    raise SmokeError("report_write_failed") from exc
  if (
      not stat.S_ISREG(metadata.st_mode)
      or metadata.st_uid != os.geteuid()
      or stat.S_IMODE(metadata.st_mode) != 0o600
  ):
    try:
      path.unlink()
    except OSError:
      pass
    raise SmokeError("report_write_failed")


def run_smoke(
    *,
    profile_id: str,
    registry: ProfileRegistry,
    controller_url: str,
    inference_url: str,
    control_token: str,
    inference_token: str,
    report_path: Path | None,
    trials: int = DEFAULT_TRIALS,
    startup_timeout: float = 3600.0,
    request_timeout: float = 300.0,
    cleanup_timeout: float = 60.0,
    poll_interval: float = 5.0,
    session: requests.Session | None = None,
    trial_runner: TrialRunner = run_tool_call_trial,
    retain_on_success: bool = False,
) -> SmokeOutcome:
  """Start, verify, exercise, clean up, and attest one immutable profile."""
  validate_profile_id(profile_id)
  if profile_id not in registry.profiles:
    raise SmokeError("unknown_profile")
  if (
      type(trials) is not int
      or not (DEFAULT_TRIALS <= trials <= 100)
      or type(retain_on_success) is not bool
      or not all(
          isinstance(value, (int, float))
          and not isinstance(value, bool)
          and math.isfinite(value)
          and 0 < value <= 7200
          for value in (
              startup_timeout,
              request_timeout,
              cleanup_timeout,
              poll_interval,
          )
      )
  ):
    raise SmokeError("invalid_smoke_configuration")
  if hmac.compare_digest(control_token, inference_token):
    raise SmokeError("tokens_must_be_distinct")
  _validate_bearer_token(control_token)
  _validate_bearer_token(inference_token)
  controller_origin = validate_loopback_origin(controller_url)
  inference_origin = validate_loopback_origin(inference_url)
  if retain_on_success:
    if report_path is None:
      raise SmokeError("deployment_report_required")
    _validate_report_path(report_path)
  elif report_path is not None:
    raise SmokeError("report_requires_retained_deployment")
  client = session or requests.Session()
  client.trust_env = False

  instance_id: str | None = None
  primary_error: SmokeError | None = None
  ready: DeploymentResponse | None = None
  report: DeploymentReport | None = None
  report_written = False
  try:
    payload = _request_json(
        client,
        "POST",
        f"{controller_origin}/v1/deployments",
        control_token,
        timeout=request_timeout,
        expected_status=201,
        error_code="start_failed",
        payload={"profile_id": profile_id},
    )
    try:
      initial = DeploymentResponse.model_validate(payload)
    except Exception as exc:
      raise SmokeError("invalid_controller_response") from exc
    instance_id = initial.instance_id
    _validate_deployment_identity(
        initial, profile_id=profile_id, registry=registry
    )
    ready = _wait_until_ready(
        client,
        controller_origin=controller_origin,
        control_token=control_token,
        initial=initial,
        registry=registry,
        startup_timeout=startup_timeout,
        request_timeout=request_timeout,
        poll_interval=poll_interval,
    )
    _assert_exact_model_identity(
        client,
        inference_origin,
        inference_token,
        ready,
        timeout=request_timeout,
    )
    failures = 0
    for _ in range(trials):
      try:
        trial_runner(
            client,
            inference_origin,
            inference_token,
            ready.served_model_name,
            request_timeout,
        )
      except Exception:
        failures += 1
    if failures:
      raise SmokeError("tool_call_trials_failed")
    if retain_on_success:
      # A retained deployment is attested before this function elects not to
      # clean it up.  Report failure therefore still takes the exact-instance
      # cleanup path below.
      report = DeploymentReport(
          schema_version=1,
          policy_version=POLICY_VERSION,
          deployment_id=ready.instance_id,
          profile_id=ready.profile_id,
          profile_hash=ready.profile_hash,
          served_model_name=ready.served_model_name,
          model_revision=ready.model_revision,
          image_digest=ready.image_digest,
          status="passed",
      )
      assert report_path is not None
      write_report(report_path, report)
      report_written = True
  except SmokeError as exc:
    primary_error = exc
  except Exception:
    primary_error = SmokeError("unexpected_smoke_failure")
  finally:
    should_cleanup = instance_id is not None and not (
        retain_on_success and primary_error is None and report_written
    )
    if should_cleanup:
      try:
        _delete_deployment(
            client,
            controller_origin,
            control_token,
            instance_id,
            timeout=cleanup_timeout,
        )
      except SmokeError as exc:
        primary_error = exc

  if primary_error is not None:
    raise primary_error
  if ready is None or instance_id is None:
    raise SmokeError("smoke_failed")
  return SmokeOutcome(
      report=report,
      instance_id=instance_id,
      retained=retain_on_success,
  )


def _positive_float(value: str) -> float:
  try:
    parsed = float(value)
  except ValueError as exc:
    raise argparse.ArgumentTypeError("must be a positive number") from exc
  if not (0 < parsed <= 7200):
    raise argparse.ArgumentTypeError("must be in (0, 7200]")
  return parsed


def _trial_count(value: str) -> int:
  try:
    parsed = int(value)
  except ValueError as exc:
    raise argparse.ArgumentTypeError("must be an integer") from exc
  if not (DEFAULT_TRIALS <= parsed <= 100):
    raise argparse.ArgumentTypeError("must be between 10 and 100")
  return parsed


def _build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      description="Run the secured MultiVerse vLLM GPU smoke gate."
  )
  parser.add_argument("--profile", required=True)
  parser.add_argument("--controller_url", required=True)
  parser.add_argument("--inference_url", required=True)
  parser.add_argument("--control_token_file", type=Path, required=True)
  parser.add_argument("--inference_token_file", type=Path, required=True)
  parser.add_argument("--report", type=Path)
  parser.add_argument("--profiles", type=Path, default=DEFAULT_PROFILES_PATH)
  parser.add_argument("--trials", type=_trial_count, default=DEFAULT_TRIALS)
  parser.add_argument("--startup_timeout", type=_positive_float, default=3600.0)
  parser.add_argument("--request_timeout", type=_positive_float, default=300.0)
  parser.add_argument("--cleanup_timeout", type=_positive_float, default=60.0)
  parser.add_argument("--poll_interval", type=_positive_float, default=5.0)
  parser.add_argument(
      "--retain_on_success",
      action="store_true",
      help=(
          "Leave the exact verified deployment running after publishing its "
          "report; every failure still cleans it up."
      ),
  )
  return parser


def main(argv: list[str] | None = None) -> int:
  args = _build_parser().parse_args(argv)
  try:
    registry = load_profile_registry(args.profiles)
    control = read_token_file(args.control_token_file).get_secret_value()
    inference = read_token_file(args.inference_token_file).get_secret_value()
    outcome = run_smoke(
        profile_id=args.profile,
        registry=registry,
        controller_url=args.controller_url,
        inference_url=args.inference_url,
        control_token=control,
        inference_token=inference,
        report_path=args.report,
        trials=args.trials,
        startup_timeout=args.startup_timeout,
        request_timeout=args.request_timeout,
        cleanup_timeout=args.cleanup_timeout,
        poll_interval=args.poll_interval,
        retain_on_success=args.retain_on_success,
    )
  except Exception as exc:
    code = exc.code if isinstance(exc, SmokeError) else "smoke_setup_failed"
    print(json.dumps({"status": "failed", "code": code}, sort_keys=True))
    return 1
  print(
      json.dumps(
          {
              "status": "passed",
              "instance_id": outcome.instance_id,
              "retained": outcome.retained,
          },
          sort_keys=True,
      )
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
