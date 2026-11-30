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

"""Small operator CLI for the secured vLLM deployment workflow.

The server configuration is always loaded from a local, trusted file.  Client
overrides exist only for loopback SSH forwards and protected token-file paths;
model, image, container, GPU, mount, and vLLM arguments are never accepted from
the command line or HTTP.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
from typing import Sequence

import requests

from multiverse.vllm_deployment.config import DEFAULT_PROFILES_PATH
from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.config import load_server_config
from multiverse.vllm_deployment.config import read_token_file
from multiverse.vllm_deployment.config import require_managed_profile
from multiverse.vllm_deployment.config import ServerConfig
from multiverse.vllm_deployment.smoke import SmokeError
from multiverse.vllm_deployment.smoke import validate_loopback_origin

_INSTANCE_ID_RE = re.compile(r"[0-9a-f]{32}\Z")


def _client_origin(explicit: str | None, *, host: str, port: int) -> str:
  """Resolve a local or SSH-forwarded endpoint and require loopback."""
  return validate_loopback_origin(explicit or f"http://{host}:{port}")


def cleanup_deployment(
    *,
    controller_url: str,
    control_token_file: Path,
    instance_id: str,
    timeout: float = 60.0,
    session: requests.Session | None = None,
) -> None:
  """Delete one exact controller-owned instance through the secured API."""
  if not _INSTANCE_ID_RE.fullmatch(instance_id):
    raise SmokeError("invalid_instance_id")
  if (
      not isinstance(timeout, (int, float))
      or isinstance(timeout, bool)
      or not math.isfinite(timeout)
      or not (0 < timeout <= 7200)
  ):
    raise SmokeError("invalid_cleanup_timeout")
  origin = validate_loopback_origin(controller_url)
  token = read_token_file(control_token_file).get_secret_value()
  client = session or requests.Session()
  client.trust_env = False
  try:
    response = client.delete(
        f"{origin}/v1/deployments/{instance_id}",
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
    for chunk in response.iter_content(chunk_size=1024):
      if chunk:
        raise SmokeError("cleanup_failed")
  finally:
    response.close()


def _add_client_options(parser: argparse.ArgumentParser) -> None:
  parser.add_argument(
      "--controller_url",
      help="literal loopback origin; use the local end of an SSH forward",
  )
  parser.add_argument(
      "--control_token_file",
      type=Path,
      help="protected local copy of the control token for remote operation",
  )


def _build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      description="Operate the secured MultiVerse vLLM deployment boundary."
  )
  parser.add_argument("--server_config", type=Path, required=True)
  parser.add_argument("--profiles", type=Path, default=DEFAULT_PROFILES_PATH)
  commands = parser.add_subparsers(dest="command", required=True)

  prefetch = commands.add_parser("prefetch")
  prefetch.add_argument("--profile_id", required=True)

  commands.add_parser("controller")

  smoke = commands.add_parser("smoke")
  smoke.add_argument("--profile_id", required=True)
  _add_client_options(smoke)
  smoke.add_argument(
      "--inference_url",
      help="literal loopback origin; use the local end of an SSH forward",
  )
  smoke.add_argument(
      "--inference_token_file",
      type=Path,
      help="protected local copy of the inference token for remote operation",
  )

  deploy = commands.add_parser("deploy")
  deploy.add_argument("--profile_id", required=True)
  deploy.add_argument("--report", type=Path, required=True)
  _add_client_options(deploy)
  deploy.add_argument(
      "--inference_url",
      help="literal loopback origin; use the local end of an SSH forward",
  )
  deploy.add_argument(
      "--inference_token_file",
      type=Path,
      help="protected local copy of the inference token for remote operation",
  )

  stop = commands.add_parser("stop")
  stop.add_argument("instance_id")
  _add_client_options(stop)
  return parser


def _smoke_arguments(
    args: argparse.Namespace, config: ServerConfig
) -> list[str]:
  controller_url = _client_origin(
      args.controller_url,
      host=config.controller_host,
      port=config.controller_port,
  )
  inference_url = _client_origin(
      args.inference_url,
      host=config.inference_host,
      port=config.inference_port,
  )
  control_token_file = args.control_token_file or config.control_token_file
  inference_token_file = (
      args.inference_token_file or config.inference_token_file
  )
  result = [
      "--profile",
      args.profile_id,
      "--controller_url",
      controller_url,
      "--inference_url",
      inference_url,
      "--control_token_file",
      str(control_token_file),
      "--inference_token_file",
      str(inference_token_file),
      "--profiles",
      str(args.profiles),
  ]
  if args.command == "deploy":
    result.extend(("--report", str(args.report), "--retain_on_success"))
  return result


def main(argv: Sequence[str] | None = None) -> int:
  parser = _build_parser()
  args = parser.parse_args(argv)
  registry = load_profile_registry(args.profiles)
  profile_id = getattr(args, "profile_id", None)
  if profile_id is not None:
    # The operator acts on a managed profile by its ID. A model file with a
    # deployment section and no profile_id is a self-hosted recipe, so say
    # what is missing before any other step.
    try:
      require_managed_profile(profile_id, registry, args.profiles)
    except ValueError as error:
      parser.error(str(error))
  config = load_server_config(args.server_config, registry)

  if args.command == "prefetch":
    from multiverse.vllm_deployment.prefetch import main as prefetch_main

    return prefetch_main([
        "--profile_id",
        args.profile_id,
        "--profiles",
        str(args.profiles),
        "--server_config",
        str(args.server_config),
    ])

  if args.command == "controller":
    from multiverse.vllm_deployment.controller import main as controller_main

    return controller_main([
        "--profiles",
        str(args.profiles),
        "--server_config",
        str(args.server_config),
    ])

  if args.command in {"smoke", "deploy"}:
    from multiverse.vllm_deployment.smoke import main as smoke_main

    return smoke_main(_smoke_arguments(args, config))

  controller_url = _client_origin(
      args.controller_url,
      host=config.controller_host,
      port=config.controller_port,
  )
  control_token_file = args.control_token_file or config.control_token_file
  try:
    cleanup_deployment(
        controller_url=controller_url,
        control_token_file=control_token_file,
        instance_id=args.instance_id,
    )
  except Exception as exc:
    code = exc.code if isinstance(exc, SmokeError) else "cleanup_failed"
    print(json.dumps({"code": code, "status": "failed"}, sort_keys=True))
    return 1
  print(
      json.dumps(
          {"instance_id": args.instance_id, "status": "stopped"},
          sort_keys=True,
      )
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
