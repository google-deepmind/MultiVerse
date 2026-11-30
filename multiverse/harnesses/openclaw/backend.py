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

"""OpenClaw backend setup for scored runs and manual debugging."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import List
from typing import Optional
from typing import TYPE_CHECKING
import uuid

from tqdm import tqdm

from multiverse.config import container_eval_env_args
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VERTEX_SCRUB_ENV_ARGS
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.credentials.environment import vllm_upstream_key_names
from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.common.docker_build_lock import exclusive_docker_build_lock
from multiverse.harnesses.common.docker_create_intent import begin_docker_create_intent
from multiverse.harnesses.common.docker_create_intent import complete_docker_create_intent
from multiverse.harnesses.common.docker_create_intent import observe_docker_create_intent
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace
from multiverse.harnesses.common.workspace_ownership import managed_workspace_kind
from multiverse.harnesses.common.workspace_ownership import remove_managed_workspace
from multiverse.harnesses.common.workspace_ownership import set_cleanup_image_id
from multiverse.harnesses.openclaw.isolation import docker_create_may_complete_after_error
from multiverse.harnesses.openclaw.policy import OPENCLAW_TOOL_RESULT_MAX_CHARS
from multiverse.model_registry.harness_options import merge_options
from multiverse.model_registry.harness_options import options_for
from multiverse.model_registry.model_config import allowed_thinking_efforts
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import get_wire_model_info
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import validate_model_thinking_effort
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.utils.model_utils import make_openclaw_retry_config
from multiverse.utils.model_utils import make_openrouter_provider_routing

if TYPE_CHECKING:
  from multiverse.credentials.views import CredentialSnapshot
  from multiverse.harnesses.openclaw.isolation import OpenClawIsolation

logger = logging.getLogger(__name__)

# Patched OpenClaw gateway built from v2026.4.20 with MultiVerse additions.
# The default is repository-owned: docker/openclaw.Dockerfile reconstructs the
# source from an immutable public commit plus a checksum-pinned local patch.
# MULTIVERSE_OPENCLAW_IMAGE remains an explicit prebuilt-image override, but overrides
# must carry the same source and security attestations as the default build.
#
# The runtime additions are:
#   1. `MULTIVERSE_OPENCLAW_RETRY_SETTINGS` configures native Pi retries per
#      pending generation, preserving the active agent state and completed
#      tool calls. The benchmark's single-profile setup does not add outer
#      same-profile retries that would resubmit the original user prompt.
#   2. Native Pi exponential backoff uses base 2 without jitter. The image
#      adds `maxBackoffMs`, separate from Pi's provider retry-delay ceiling.
#      Python supplies the shared attempt count, initial delay, and cap.
#   3. Gateway usage/abort endpoints. The embedded subscriber feeds a
#      process-wide usage counter as each LLM call completes; the gateway
#      exposes `GET /budget/usage` for reporting and `POST /budget/abort` to
#      cancel an in-flight chat completion via its AbortController.
#   4. `OPENCLAW_EXEC_IGNORE_ESCALATION_PARAMS=1` env gate:
#      the exec tool accepts model-supplied `elevated` / `ask` / `security`
#      params, and model requests WIN over host config (`maxAsk(configured,
#      params.ask)`; `params.elevated` forces "ask" mode or the
#      elevated-gate throw even with tools.elevated unset). In a headless
#      eval nobody can answer the resulting approval, so a model that
#      volunteers `elevated:true` / `ask:"always"` deadlocks itself and
#      returns "/approve <id> allow-once" instead of completing the task.
#      No config key clamps model-requested escalation; the gate drops those
#      params at the
#      exec tool's entry so the host-configured policy (security=full,
#      ask=off) is the only one in play.
#
# The v2026.4.20 base supports the simple
# `agents.defaults.llm.idleTimeoutSeconds` knob, which OpenClaw 2026.4.27
# deprecates.
#
# The image includes post-4.20 model support backported from upstream main:
# gemini-3.5-flash, gpt-5.5, gpt-5.6-{sol,terra,luna}, claude-sonnet-5,
# claude-fable-5 — plus a
# pnpm patch of @mariozechner/pi-ai so claude-{sonnet,fable,mythos}-5 send
# `thinking.type: "adaptive"` (their API rejects enabled/disabled).
# Runs retain the immutable image ID selected during setup.
_DEFAULT_OPENCLAW_IMAGE = "multiverse-openclaw:dev"
_OPENCLAW_DOCKERFILE = "docker/openclaw.Dockerfile"
_OPENCLAW_IMAGE_OVERRIDE = os.environ.get("MULTIVERSE_OPENCLAW_IMAGE")
OPENCLAW_IMAGE = (
    _OPENCLAW_IMAGE_OVERRIDE
    if _OPENCLAW_IMAGE_OVERRIDE is not None
    else _DEFAULT_OPENCLAW_IMAGE
)
OPENCLAW_IMAGE_IS_REPOSITORY_DEFAULT = _OPENCLAW_IMAGE_OVERRIDE is None
_DOCKER_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_DOCKER_OBJECT_ID = re.compile(r"^[0-9a-f]{64}$")
_OPENCLAW_DEFAULT_MAX_TOKENS = 8192
# Bounded whole-toolset discovery stays an audited opt-in, declared as
# `whole_toolset_discovery=True` on the model's ModelRegistration. The live
# decision reads that flag off the resolved record in `_openclaw_discovery_mode`
# (a model that does not declare it keeps exact-tool discovery, and models.json
# overrides can never set it), so no separate model list is maintained here.
_OPENCLAW_WHOLE_TOOLSET_MIN_CONTEXT_TOKENS = 2 * OPENCLAW_TOOL_RESULT_MAX_CHARS
_OPENCLAW_TOOL_RESULT_MAX_CHARS = OPENCLAW_TOOL_RESULT_MAX_CHARS
_OPENCLAW_COMPACTION_REASONING_CAPABLE_ENV = (
    "MULTIVERSE_OPENCLAW_COMPACTION_REASONING_CAPABLE"
)
# Providers whose catalog rows the pinned gateway owns (vLLM and OpenRouter
# rows are built from the registration in _build_config_set_commands).
_OPENCLAW_NATIVE_PROVIDERS = frozenset({"anthropic", "google", "openai"})
# Turns thinking on for a manual-budget Claude registration that declares no
# level; its budget comes from the registration (see _openclaw_selected_policy).
_MANUAL_BUDGET_THINKING_SWITCH = "high"
_REQUIRED_OPENCLAW_LABELS = {
    "org.opencontainers.image.revision": (
        "ea5c3043ee157e224633c78542d13e447211e641"
    ),
    "io.multiverse.openclaw.source-base-revision": (
        "115f05d5952adeaa8043311c24c4b8a3803481ba"
    ),
    "io.multiverse.openclaw.runtime-base-revision": (
        "9cec6640fe9d5c31f2f66dc7da57444eb2c47228"
    ),
    "io.multiverse.openclaw.runtime-tree": (
        "3a267352b82695b7b4cb193c7506172c6e093aa8"
    ),
    "io.multiverse.openclaw.runtime-base-patch-sha256": (
        "e9468d771f1ff0279f08424403bddd204740bf22931ee1f2cbdd3536e19ae453"
    ),
    "io.multiverse.openclaw.forced-sandbox-no-python-node-patch-sha256": (
        "e02475680138b01d903420280a0ced1e975ef5ca18e17466bdbb36456d87ea12"
    ),
    "io.multiverse.openclaw.terminal-patch-sha256": (
        "57ce772f2d7d2bd8349b03da03239f62a90ee65396b2a4a23e56c0d6e775bf8f"
    ),
    "io.multiverse.openclaw.google-reasoning-patch-sha256": (
        "bfab7acd0ce2c74a33344dee717c129ac76ad94064bdbfa85b78a5ba821fb645"
    ),
    "io.multiverse.openclaw.gemini-3-8-flash-patch-sha256": (
        "725c1199986b0706f24d6fd82c0dfdbe01fa134336891e37e4c2a189fafeff90"
    ),
    "io.multiverse.openclaw.timeout-guidance-patch-sha256": (
        "0ed45598a5e2f8b08fffcebb4bea1a66a54db3855654ec7cd4256eea03a19bb8"
    ),
    "io.multiverse.openclaw.compaction-reasoning-patch-sha256": (
        "61fe560fe36504c03b3036bde89d952056bbedef7220db6a51ee648b2b905e49"
    ),
    "io.multiverse.openclaw.compaction-routing-patch-sha256": (
        "c0b169bb264370e714c2d45cc020190dc7b161a1eb538bab43a52e6e17c6a926"
    ),
    "io.multiverse.openclaw.model-call-accounting-patch-sha256": (
        "af4f534bce731b9339d2f314ca3c4a21e30cbb574180657ef2934cfd10c8791d"
    ),
    "io.multiverse.openclaw.regional-openai-strict-patch-sha256": (
        "af35519e8584189363ffb2f37c9e4b6bac6abaf6378aaa58ea37b50b3c832eca"
    ),
    "io.multiverse.openclaw.no-vertex-providers-patch-sha256": (
        "ed2b8f5c46da785a3e8f2fb844d93eb8441c55e767f2adf4279ff166e38f4750"
    ),
    "io.multiverse.openclaw.structured-terminal-fix-patch-sha256": (
        "9ce6e4a214726003c2e04aaab5a71cfa88f8471125fd2ac42daf83f53033b1b9"
    ),
    "io.multiverse.openclaw.forced-sandbox-terminal-patch-sha256": (
        "2a19715e108a17d5cad05b4b5fdd2c8afffbe3a47dece08c819c64a5c1632811"
    ),
    "io.multiverse.openclaw.tool-call-ids-patch-sha256": (
        "01f56127151641f59b156f8c6de20f39a1e7e5b3b38a1eec7b5146a4a4c9ee30"
    ),
    "io.multiverse.openclaw.boundary-sidecar-patch-sha256": (
        "ccaa8615838eb19049db3cb1eb20ab65ec391f1ae38c9dca67cd8c6d0aa9fda8"
    ),
    "io.multiverse.openclaw.pi-coding-agent-patch-sha256": (
        "ea91e9ecbceae59859672fcdaab155b78792262d11fcdfaa04dbef40cfbb7cf4"
    ),
    "io.multiverse.openclaw.retry-continuation-patch-sha256": (
        "dfbd7bd53317c5a2b1c5e77d555865b48f88e571c96e36940855edd8b19b7520"
    ),
    "io.multiverse.openclaw.compaction-effort-patch-sha256": (
        "b5238765d3e271ba95b396561aadab0f2f5c01416d4b0cc695185bdf357088f0"
    ),
    "io.multiverse.openclaw.tool-call-timeout-patch-sha256": (
        "e4bfa42ab78e4c9ecc7d5160ea80229cc3eff67eeae66aea921095c86515d875"
    ),
    "io.multiverse.openclaw.malformed-function-call-patch-sha256": (
        "ce654806f2ac450b13da26215c79a9385dcc4b2509a98fd878143ae506b3369e"
    ),
    "io.multiverse.openclaw.pi-ai-anthropic-sha256": (
        "5672fd2e1384afa7b08109a613bacbea65104f3c2f15f6adf16f50994b705f91"
    ),
    "io.multiverse.openclaw.pi-ai-openai-completions-sha256": (
        "a4c6185537ba734afe757a00516c4abde93d1b36b687f89a7cf79a18ef1c9c59"
    ),
    "io.multiverse.openclaw.pi-ai-tool-call-ids-sha256": (
        "d61a73e04b9e3644f6b1e9fa307bba5e5962185ade764b1c815845ffc8ffd927"
    ),
    "io.multiverse.openclaw.compaction-reasoning-capability": "1",
    "io.multiverse.openclaw.google-reasoning-upstream-revision": (
        "b1bdc29d332f4ac91f0c448b8fdf44bd6ba941b1"
    ),
    "io.multiverse.openclaw.exec-force-sandbox": "1",
    "io.multiverse.openclaw.forced-sandbox-no-python-node": "1",
    "io.multiverse.openclaw.exec-call-correlation": "1",
    "io.multiverse.openclaw.exec-call-leases": "1",
    "io.multiverse.openclaw.structured-terminal": "1",
}


def _gateway_healthcheck_command(port: int) -> str:
  """Probe the per-run gateway port instead of the image's default 18789."""
  return (
      "node -e \"fetch('http://127.0.0.1:"
      f"{port}/healthz'"
      ").then((r)=>process.exit(r.ok?0:1))"
      '.catch(()=>process.exit(1))"'
  )


def _gateway_healthcheck_args(port: int) -> list[str]:
  """Override both the gateway probe target and inherited slow cadence."""
  return [
      "--health-cmd",
      _gateway_healthcheck_command(port),
      "--health-interval",
      "30s",
      "--health-timeout",
      "5s",
      "--health-start-period",
      "60s",
      "--health-start-interval",
      "5s",
      "--health-retries",
      "3",
  ]


def _require_image_id(value: str, *, source: str) -> str:
  image_id = (value or "").strip()
  if not _DOCKER_IMAGE_ID.fullmatch(image_id):
    raise RuntimeError(
        f"Docker did not provide an immutable OpenClaw image ID for {source}"
    )
  return image_id


def _require_object_id(value: str, *, source: str) -> str:
  object_id = (value or "").strip()
  if not _DOCKER_OBJECT_ID.fullmatch(object_id):
    raise RuntimeError(f"Docker did not provide a full object ID for {source}")
  return object_id


def _build_default_openclaw_image(image_ref: str) -> str:
  """Build the repository-owned gateway and return its exact image ID."""
  project_root = Path(__file__).resolve().parents[3]
  dockerfile = project_root / _OPENCLAW_DOCKERFILE
  patches = (
      project_root / "docker/patches/openclaw/openclaw-runtime-base.patch",
      project_root
      / "docker/patches/openclaw/openclaw-forced-sandbox-no-python-node.patch",
      project_root / "docker/patches/openclaw/openclaw-terminal-outcomes.patch",
      project_root
      / "docker/patches/openclaw/openclaw-google-native-reasoning.patch",
      project_root / "docker/patches/openclaw/openclaw-timeout-guidance.patch",
      project_root
      / "docker/patches/openclaw/openclaw-compaction-reasoning.patch",
      project_root
      / "docker/patches/openclaw/openclaw-model-call-accounting.patch",
      project_root
      / "docker/patches/openclaw/openclaw-regional-openai-strict.patch",
      project_root
      / "docker/patches/openclaw/openclaw-no-vertex-providers.patch",
      project_root
      / "docker/patches/openclaw/openclaw-structured-terminal-fix.patch",
      project_root
      / "docker/patches/openclaw/openclaw-forced-sandbox-terminal.patch",
      project_root / "docker/patches/openclaw/openclaw-drain-before-kill.patch",
      project_root / "docker/patches/openclaw/openclaw-tool-call-ids.patch",
      project_root / "docker/patches/openclaw/openclaw-boundary-sidecar.patch",
      project_root / "docker/patches/openclaw/openclaw-gemini-3-8-flash.patch",
      project_root
      / "docker/patches/openclaw/openclaw-compaction-routing.patch",
      project_root
      / "docker/patches/openclaw/openclaw-retry-continuation.patch",
      project_root / "docker/patches/openclaw/openclaw-compaction-effort.patch",
      project_root / "docker/patches/openclaw/openclaw-tool-call-timeout.patch",
      project_root
      / "docker/patches/openclaw/openclaw-malformed-function-call.patch",
  )
  if not dockerfile.is_file() or not all(path.is_file() for path in patches):
    raise RuntimeError(
        "repository-owned OpenClaw source recipe is incomplete; expected "
        f"{_OPENCLAW_DOCKERFILE} and its runtime patch"
    )
  with exclusive_docker_build_lock():
    with tempfile.TemporaryDirectory(prefix="openclaw-gateway-build-") as tmp:
      iidfile = os.path.join(tmp, "image.iid")
      build = subprocess.run(
          [
              "docker",
              "build",
              "--platform",
              "linux/amd64",
              "--iidfile",
              iidfile,
              "-t",
              image_ref,
              "-f",
              str(dockerfile),
              str(project_root / "docker"),
          ],
          cwd=project_root,
          capture_output=True,
          text=True,
          timeout=3600,
      )
      if build.returncode:
        detail = (build.stderr or build.stdout or "")[-2000:]
        raise RuntimeError(
            "failed to build the repository-owned OpenClaw gateway: " + detail
        )
      try:
        image_id = Path(iidfile).read_text(encoding="utf-8")
      except OSError as error:
        raise RuntimeError(
            "OpenClaw gateway build did not record an immutable image ID"
        ) from error
  return _require_image_id(image_id, source=_OPENCLAW_DOCKERFILE)


def _resolve_openclaw_image_id(
    image_ref: str, *, repository_owned_default: bool = False
) -> str:
  """Resolve/build and attest the configured image once by immutable ID."""
  if repository_owned_default:
    if image_ref != _DEFAULT_OPENCLAW_IMAGE:
      raise RuntimeError(
          "repository-owned OpenClaw builds must use the default image name"
      )
    inspected_ref = _build_default_openclaw_image(image_ref)
    pull = None
  else:
    pull = subprocess.run(
        ["docker", "pull", image_ref], capture_output=True, timeout=600
    )
    inspected_ref = image_ref
  inspect = subprocess.run(
      ["docker", "image", "inspect", inspected_ref],
      capture_output=True,
      text=True,
      timeout=60,
  )
  if inspect.returncode != 0:
    pull_error = (
        (pull.stderr or b"").decode(errors="replace")[-300:]
        if pull is not None
        else "repository-owned build output could not be inspected"
    )
    raise RuntimeError(
        f"OpenClaw image {image_ref!r} is unavailable after pull: {pull_error}"
    )
  try:
    inspected = json.loads(inspect.stdout)
    image = (
        inspected[0]
        if isinstance(inspected, list) and len(inspected) == 1
        else None
    )
    image_id = image.get("Id", "") if isinstance(image, dict) else ""
    labels = (
        image.get("Config", {}).get("Labels")
        if isinstance(image, dict) and isinstance(image.get("Config"), dict)
        else None
    )
    platform = (
        f"{image.get('Os')}/{image.get('Architecture')}"
        if isinstance(image, dict)
        else ""
    )
  except (AttributeError, json.JSONDecodeError, TypeError):
    image_id = ""
    labels = None
    platform = ""
  image_id = _require_image_id(image_id, source=image_ref)
  if platform != "linux/amd64":
    raise RuntimeError(
        "OpenClaw MultiVerse runtime must be linux/amd64; Docker reported "
        f"{platform or '<unknown>'}"
    )
  missing = [
      name
      for name, expected in _REQUIRED_OPENCLAW_LABELS.items()
      if not isinstance(labels, dict) or labels.get(name) != expected
  ]
  if missing:
    raise RuntimeError(
        "OpenClaw image is missing required MultiVerse provenance/security "
        "attestations: "
        + ", ".join(missing)
    )
  return image_id


def _docker_config_run(
    config_dir: str,
    image_id: str,
    args: List[str],
    *,
    model_info: ModelInfo | None = None,
) -> subprocess.CompletedProcess:
  proc = subprocess.run(
      [
          "docker",
          "run",
          "--rm",
          "--network",
          "none",
          "-e",
          f"MULTIVERSE_MODEL_POLICY={_model_policy_env(model_info)}",
          "-v",
          f"{config_dir}:/home/node/.openclaw",
          "--entrypoint",
          "node",
          image_id,
          "dist/index.js",
      ]
      + args,
      capture_output=True,
      # Allow for Docker daemon contention when concurrent workers create
      # containers and stream logs. This ceiling does not delay successful
      # setup commands.
      timeout=180,
  )
  if proc.returncode != 0:
    # A silent config-set failure surfaces much later as a gateway that
    # boots with an empty config on the wrong port and times out on
    # _wait_for_gateway — raise here instead so the real error (e.g.
    # EACCES on the mounted config dir) is the one reported.
    stderr = (proc.stderr or b"").decode(errors="replace").strip()
    raise RuntimeError(
        f"openclaw config command {args!r} failed"
        f" (rc={proc.returncode}): {stderr[-500:]}"
    )
  return proc


_SECRET_CONFIG_BATCH_SCRIPT = """\
set -eu
umask 077
batch_file="$(mktemp /home/node/.openclaw/.multiverse-secret-batch.XXXXXX)"
trap 'rm -f "$batch_file"' EXIT HUP INT TERM
cat > "$batch_file"
node dist/index.js config set --batch-file "$batch_file"
"""


def _redact_secret_diagnostic(text: str, secret: str) -> str:
  """Remove direct and JSON-escaped forms of one secret from CLI output."""
  candidates = {
      secret,
      json.dumps(secret),
      json.dumps(secret)[1:-1],
      repr(secret),
  }
  for candidate in sorted(candidates, key=len, reverse=True):
    if candidate:
      text = text.replace(candidate, "<redacted>")
  return text


def _build_openrouter_model_definition(
    model: str, model_info: ModelInfo | None
) -> dict[str, object] | None:
  """Describe one selected OpenRouter model from trusted catalog metadata.

  OpenClaw 2026.4.20 otherwise fabricates an unknown-model fallback with
  ``reasoning=False`` and a 200000-token context window. Emit a row only when
  MultiVerse has an explicit context boundary, so reasoning, compaction, and
  tool-result guards all use the selected model's trusted metadata.
  """
  if model_info is None or model_info.provider != "openrouter":
    return None
  if model != f"openrouter/{model_info.name}":
    return None
  capabilities = model_info.capabilities
  context_window = (
      capabilities.context_window
      if isinstance(capabilities, ModelCapabilities)
      else model_info.context_window
  )
  if (
      not isinstance(context_window, int)
      or isinstance(context_window, bool)
      or context_window <= 0
  ):
    return None
  max_tokens = _OPENCLAW_DEFAULT_MAX_TOKENS
  if model_info.supports_thinking and model_info.max_tokens:
    max_tokens = model_info.max_tokens
  return {
      "id": model_info.name,
      "name": model_info.name,
      "reasoning": bool(model_info.supports_thinking),
      "contextWindow": context_window,
      # Thinking models spend part of this limit on reasoning, so 8192 can
      # run out before the answer starts. Give them their declared limit.
      "maxTokens": min(max_tokens, context_window),
  }


def _openclaw_selected_policy(model_info: ModelInfo | None) -> dict:
  """Request facts the pinned gateway would otherwise infer from the id.

  * ``reasoning``: whether the registration thinks, for the gateway's native
    providers. The gateway's catalog flag decides whether any thinking
    configuration is sent; a registration that does not declare thinking must
    get none (no level, no off/minimal mapping), like the native clients.
  * A Google thinking model gets a Gemini ``thinkingLevel`` only when the
    gateway recognizes its id or its entry carries ``thinkingEfforts``; any
    other one got ``includeThoughts`` alone and ran at the provider's default
    effort. One that declares no ladder gets the registry's default Google
    ladder (``allowed_thinking_efforts``), so ``thinkingDefault`` (see
    ``_openclaw_thinking_default``) always reaches the wire as a level and
    the gateway's floor is that ladder's weakest rung.
  * ``thinkingLevel`` / ``requestTemperature``: the configured level of every
    thinking registration and the temperature sent on every request, so
    compaction summaries follow the registration like turns do.
  * ``thinkingBudgetTokens`` / ``requestMaxTokens`` / ``effortWithBudget``:
    a manual-budget Claude registration's declared budget, output cap, and
    whether its level rides along as an effort; the gateway's level-to-budget
    table (high = 16384) otherwise replaces the declared budget.
  * ``preserveThinking``: a Claude thinking registration with a declared
    thinking contract keeps prior-turn thinking blocks. The gateway's id
    pattern drops them for every ``claude-<family>-5*`` name.
  """
  if model_info is None:
    return {}
  additions: dict = {}
  if model_info.supports_thinking:
    # Compaction summaries call the model outside the turn's configuration;
    # the patched summarizer reads this level and temperature from here.
    additions["thinkingLevel"] = _openclaw_thinking_default(model_info)
  temperature = _openclaw_request_temperature(model_info)
  if temperature is not None:
    additions["requestTemperature"] = temperature
  if model_info.provider not in _OPENCLAW_NATIVE_PROVIDERS:
    return additions
  additions["reasoning"] = bool(model_info.supports_thinking)
  if (
      model_info.provider == "google"
      and model_info.supports_thinking
      and not model_info.thinking_efforts
  ):
    additions["thinkingEfforts"] = list(
        allowed_thinking_efforts(model_info.provider, None)
    )
  if model_info.supports_thinking and _openclaw_manual_budget(model_info):
    additions["thinkingBudgetTokens"] = model_info.thinking_budget_tokens
    if model_info.max_tokens is not None:
      additions["requestMaxTokens"] = model_info.max_tokens
    additions["effortWithBudget"] = bool(
        model_info.thinking_effort_with_manual_budget
    )
  if model_info.provider == "anthropic":
    additions["preserveThinking"] = bool(
        model_info.supports_thinking
        and model_info.thinking_contract is not None
    )
  return additions


def _model_policy_env(model_info: ModelInfo | None = None) -> str:
  """The selected run's request policy for the patched gateway sources.

  The shared projection, plus the selected model's OpenClaw-only facts from
  ``_openclaw_selected_policy``.
  """
  from multiverse.model_registry.harness_artifacts import setup_model_policy_env

  policy_env = setup_model_policy_env(
      model_info,
      error_kind="openclaw_model_policy_invalid",
      phase="openclaw_setup",
  )
  additions = _openclaw_selected_policy(model_info)
  if not additions:
    return policy_env
  policy = json.loads(policy_env)
  models = policy["models"]
  key = model_info.name.rsplit("/", 1)[-1].lower()
  entry = models.get(key)
  if entry is None:
    entry = {"provider": model_info.provider}
    if key != model_info.name:
      entry["wireId"] = model_info.name
  elif entry.get("provider") != model_info.provider:
    raise SetupInfrastructureError(
        error_kind="openclaw_model_policy_invalid",
        phase="openclaw_setup",
        detail=(
            f"{model_info.name}: policy lookup key {key!r} already describes"
            f" a {entry.get('provider')} model"
        ),
    )
  models[key] = {**entry, **additions}
  policy["models"] = {name: models[name] for name in sorted(models)}
  return json.dumps(policy, separators=(",", ":"))


def _openclaw_thinking_default(model_info: ModelInfo) -> str:
  """The selected registration's effort as OpenClaw's ``thinkingDefault``.

  A non-thinking registration runs with thinking off (and its policy entry
  makes the gateway send no thinking configuration at all). A thinking one
  runs at its declared ``thinking_level``; there is no default level, so a
  thinking registration without one is a launch error, as is a level outside
  its declared or provider-default ladder (the shared effort gate). Nothing
  is remapped.
  """
  if not model_info.supports_thinking:
    return "off"
  if _openclaw_manual_budget(model_info) and not model_info.thinking_level:
    # The registration's thinking is a budget, not a level. OpenClaw has no
    # budget-only switch, so this level only turns thinking on; the gateway's
    # request policy replaces the level's budget with the declared one.
    return _MANUAL_BUDGET_THINKING_SWITCH
  if not model_info.thinking_level:
    raise ValueError(
        f"{model_info.name!r}: a thinking model must declare thinking_level;"
        " OpenClaw assumes no default level"
    )
  return validate_model_thinking_effort(
      model_info, model_info.thinking_level, source="selected thinking_level"
  )


def _openclaw_manual_budget(model_info: ModelInfo) -> bool:
  """A Claude registration whose thinking is a declared token budget."""
  return (
      model_info.provider == "anthropic"
      and model_info.thinking_contract == "manual_budget"
      and model_info.thinking_budget_tokens is not None
  )


def _openclaw_request_temperature(model_info: ModelInfo | None):
  """The registration's temperature for every request it accepts one on.

  None when the model does not accept sampling, declares no temperature, or
  is Anthropic with thinking on (which rejects sampling parameters).
  """
  if (
      model_info is None
      or not model_info.supports_sampling
      or model_info.default_temperature is None
      or (model_info.provider == "anthropic" and model_info.supports_thinking)
  ):
    return None
  return model_info.default_temperature


def _openclaw_discovery_mode(model: str, model_info: ModelInfo | None) -> str:
  """Use whole catalogs only for models with that declared capability.

  OpenClaw's context guard can retain at most roughly half of the declared
  context-token count as raw tool-result text. Unknown OpenRouter
  models fall back to 200k and would turn the largest approved catalog into
  invalid, truncated JSON. Keep the exact-tool workflow for other
  models and require enough trusted context metadata for OpenRouter entries.
  """
  if model_info is None or model != f"{model_info.provider}/{model_info.name}":
    return "exact-tool"
  if not model_info.whole_toolset_discovery:
    return "exact-tool"
  if model_info.provider == "openrouter":
    capabilities = model_info.capabilities
    context_window = (
        capabilities.context_window
        if isinstance(capabilities, ModelCapabilities)
        else model_info.context_window
    )
    if (
        not isinstance(context_window, int)
        or isinstance(context_window, bool)
        or context_window < _OPENCLAW_WHOLE_TOOLSET_MIN_CONTEXT_TOKENS
    ):
      return "exact-tool"
  return "whole-toolset"


def _build_compaction_reasoning_environment(
    model_info: ModelInfo | None,
) -> dict[str, str]:
  """Translate trusted model capability metadata into an exact runtime flag."""
  return {
      _OPENCLAW_COMPACTION_REASONING_CAPABLE_ENV: (
          "1"
          if model_info is not None and model_info.supports_thinking
          else "0"
      )
  }


def _docker_config_set_secret(
    config_dir: str,
    image_id: str,
    *,
    path: str,
    value: str,
    model_info: ModelInfo | None = None,
) -> subprocess.CompletedProcess:
  """Set one OpenClaw secret without placing its value in Docker argv.

  OpenClaw's ``config set`` normally accepts the value as a positional
  argument. That makes the gateway credential visible to same-host process
  inspection and repeats it in failure diagnostics. Feed a batch document
  over stdin instead; a networkless one-shot container stores it in a
  mode-0600 temporary file, applies it, and removes it before exit.
  """
  payload = json.dumps(
      [{"path": path, "value": value}], separators=(",", ":")
  ).encode("utf-8")
  proc = subprocess.run(
      [
          "docker",
          "run",
          "--rm",
          "--network",
          "none",
          "-e",
          f"MULTIVERSE_MODEL_POLICY={_model_policy_env(model_info)}",
          "-i",
          "-v",
          f"{config_dir}:/home/node/.openclaw",
          "--entrypoint",
          "sh",
          image_id,
          "-c",
          _SECRET_CONFIG_BATCH_SCRIPT,
      ],
      input=payload,
      capture_output=True,
      timeout=180,
  )
  if proc.returncode != 0:
    stderr = (proc.stderr or b"").decode(errors="replace").strip()
    stderr = _redact_secret_diagnostic(stderr, value)
    raise RuntimeError(
        f"openclaw secret config command for {path!r} failed"
        f" (rc={proc.returncode}): {stderr[-500:]}"
    )
  return proc


def _build_config_set_commands(
    *,
    port: int,
    token: str,
    model: str,
    turn_deadline_seconds: int,
    ssh_sandbox: dict[str, str] | None = None,
    provider_environment: dict[str, str] | None = None,
    openrouter_base_url: str | None = None,
    model_info: ModelInfo | None = None,
    vllm_base_url: str | None = None,
) -> List[str | list[str]]:
  """Ordered OpenClaw config commands; user JSON is carried as argv arrays.

  Single source of truth for the lockdown, thinking level, approvals, retry
  policy, and gateway CORS settings. `turn_deadline_seconds` is the liveness
  backstop for a blocking gateway turn; it is required so every caller makes
  that infrastructure policy explicit.

  ``token`` is accepted as an explicit input, but its value is deliberately
  excluded here and applied through ``_docker_config_set_secret`` instead.

  `agents.defaults.timeoutSeconds` is OpenClaw's per-agent-turn liveness knob.
  It has known enforcement bugs (an internal HTTP/fetch timeout pre-empts it,
  ~60s on some provider paths), so the reliable backstop is the outer
  EndUserHarnessAgent request deadline. Expiration is retriable infrastructure, not a
  benchmark score.
  See openclaw issues #46049, #60636, #61487.
  """
  del token
  # The declared record drives the provider catalog and the input cap below.
  # Resolve it here when a caller did not, so a missing argument cannot
  # silently drop a model's Responses catalog or its working-context cap.
  if model_info is None:
    model_info = get_wire_model_info(model)
  retry = make_openclaw_retry_config()
  openai_base_url = (
      provider_environment.get("OPENAI_BASE_URL")
      if provider_environment is not None
      else os.environ.get("OPENAI_BASE_URL")
  )
  openrouter_model = _build_openrouter_model_definition(model, model_info)
  commands = [
      f"config set agents.defaults.timeoutSeconds {turn_deadline_seconds}",
      # Reasoning models can exceed the gateway's default LLM idle timeout
      # while the provider is still working. Use the benchmark-wide LLM call
      # timeout, the same window the other harnesses use for one provider
      # request (config.py LLM_CALL_TIMEOUT_SECONDS).
      (
          "config set agents.defaults.llm.idleTimeoutSeconds"
          f" {LLM_CALL_TIMEOUT_SECONDS}"
      ),
      # Benchmark turns are submitted directly; autonomous heartbeat sessions
      # must not consume provider calls or write into the task evidence ledger.
      "config set agents.defaults.heartbeat.every 0m",
      # Models with whole-toolset discovery enabled use bounded catalogs.
      # Other models retain exact-tool discovery because OpenClaw's
      # live-result and context guards can lower this configured 128K ceiling.
      (
          "config set agents.defaults.contextLimits.toolResultMaxChars"
          f" {_OPENCLAW_TOOL_RESULT_MAX_CHARS}"
      ),
      "config set gateway.mode local",
      "config set gateway.bind lan",
      f"config set gateway.port {port}",
      "config set gateway.auth.mode token",
      # gateway.auth.token is configured separately through protected stdin
      # by _docker_config_set_secret, never as a Docker argv value.
      "config set gateway.http.endpoints.chatCompletions.enabled true",
      f"config set agents.defaults.model {model}",
      # An unregistered model declares nothing, so nothing is asserted.
      *(
          [
              "config set agents.defaults.thinkingDefault"
              f" {_openclaw_thinking_default(model_info)}"
          ]
          if model_info is not None
          else []
      ),
      # Cap the native engine's working context from the record. Prefer
      # max_input_tokens (a provider input limit smaller than the combined
      # window); fall back to the declared context_window so a native model the
      # pinned gateway catalog does not yet know does not inherit the gateway's
      # generic unknown-model default (~200k) and compact ~5x early. Both are
      # declared on the registration, so a new family's window is enum-driven.
      *(
          [
              "config set agents.defaults.contextTokens"
              f" {model_info.effective_max_input_tokens()}"
          ]
          if model_info is not None
          and model_info.effective_max_input_tokens() is not None
          else []
      ),
      # OpenRouter quantization pins: agents.defaults.params flows into
      # extraParams, and wrapOpenRouterProviderStream injects
      # extraParams.provider as OpenRouter routing (compat.openRouterRouting).
      # COMPACT JSON — command strings are whitespace-split (see below).
      *(
          [
              "config set agents.defaults.params"
              f" {json.dumps({'provider': routing}, separators=(',', ':'))}"
              " --strict-json"
          ]
          if (
              routing := make_openrouter_provider_routing(
                  model, model_info=model_info
              )
          )
          and model.startswith("openrouter/")
          else []
      ),
      "config set approvals.exec.enabled false",
      "config set approvals.plugin.enabled false",
      "config set tools.exec.security full",
      "config set tools.exec.ask off",
      # Lock down to only `exec` (the multiverse SKILL.md instructs the model
      # to curl the harness REST endpoint, so exec is the one tool needed).
      # All other built-ins (apply_patch, web_fetch, web_search, subagents,
      # canvas, pdf, image*, tts, cron, sessions_*, etc.) are blocked. This
      # mirrors the OpenCode lockdown for fair comparison.
      #
      # agents.defaults.skills is the final skill allowlist inherited by the
      # main agent. OpenClaw normalizes an empty skills.allowBundled list to
      # "unrestricted", so that setting cannot express "no bundled skills".
      # Name the one generated workspace skill explicitly instead.
      #
      # NOTE: `agents.defaults.tools.*` is NOT a valid schema path — tool
      # restrictions live at the top level (`tools.*`) and apply globally.
      'config set tools.allow ["exec"] --strict-json',
      'config set agents.defaults.skills ["multiverse"] --strict-json',
      # Regional OpenAI endpoints: orgs with data-residency pinning reject
      # api.openai.com with "Attempted to access resource with incorrect
      # regional hostname. Please make your request to us.api.openai.com" —
      # the gateway then returns that error text AS the chat response with 0
      # tokens. The gateway's chat provider uses its built-in
      # constant, NOT the OPENAI_BASE_URL env var (only its embedding
      # provider honors that), so pass the override through the provider
      # config when the caller's environment sets it.
      # NOTE the whole-object form: the gateway validates the provider entry
      # atomically and a lone `.baseUrl` set is REJECTED ("models: Invalid
      # input: expected array"). Use the whole object to satisfy validation.
      # An empty custom `models` array does NOT hide the built-in catalog
      # (built-in model names still resolve).
      # COMPACT JSON (no spaces): these command strings are whitespace-split
      # before exec (same reason tools.allow uses ["exec"] with no spaces) —
      # a spaced JSON object shatters into extra argv and the CLI errors
      # with "too many arguments for 'set'".
      *(
          [
              "config set models.providers.openai "
              + json.dumps(
                  {
                      "baseUrl": openai_base_url.rstrip("/"),
                      "models": [],
                  },
                  separators=(",", ":"),
              )
              + " --strict-json"
          ]
          if openai_base_url
          else []
      ),
      *(
          [
              "config set models.providers.openrouter "
              + json.dumps(
                  {
                      "baseUrl": openrouter_base_url.rstrip("/"),
                      # Keep the transport explicit in the live config, not
                      # only in OpenClaw's generated models.json. Its
                      # compaction resolver accepts inline model metadata as
                      # authoritative only when an API transport is present.
                      "api": "openai-completions",
                      "models": [openrouter_model] if openrouter_model else [],
                      "request": {"allowPrivateNetwork": True},
                  },
                  separators=(",", ":"),
              )
              + " --strict-json"
          ]
          if openrouter_base_url and model.startswith("openrouter/")
          else []
      ),
      # Rate limit resilience: derived from unified retry policy.
      *retry["config set commands"],
      (
          "config set gateway.controlUi.allowedOrigins"
          f' ["http://localhost:{port}","http://127.0.0.1:{port}"]'
          " --strict-json"
      ),
  ]
  if model_info is not None and model_info.transport == "vllm":
    from multiverse.harnesses.common.vllm_route import VLLM_HARNESS_KEY_ENV

    if (
        not vllm_base_url
        or not model_info.context_window
        or not model_info.max_tokens
    ):
      raise ValueError(
          "OpenClaw requires the selected vLLM route and token limits"
      )
    commands.append([
        "config",
        "set",
        "models.providers.vllm",
        json.dumps(
            {
                "baseUrl": vllm_base_url.rstrip("/"),
                "api": "openai-completions",
                "apiKey": {
                    "source": "env",
                    "provider": "default",
                    "id": VLLM_HARNESS_KEY_ENV,
                },
                "request": {"allowPrivateNetwork": True},
                "models": [{
                    "id": model_info.name,
                    "name": model_info.name,
                    "reasoning": model_info.supports_thinking,
                    "input": ["text"],
                    "contextWindow": model_info.context_window,
                    "maxTokens": model_info.max_tokens,
                    "cost": {
                        "input": 0,
                        "output": 0,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                    },
                    "compat": {
                        "maxTokensField": "max_tokens",
                        "supportsTools": True,
                    },
                }],
            },
            separators=(",", ":"),
        ),
        "--strict-json",
    ])
  if ssh_sandbox is not None:
    required = {
        "target",
        "identity_file",
        "known_hosts_file",
        "workspace_root",
    }
    if set(ssh_sandbox) != required or any(
        not ssh_sandbox[key] or any(c.isspace() for c in ssh_sandbox[key])
        for key in required
    ):
      raise ValueError("OpenClaw SSH sandbox configuration is invalid")
    commands.extend([
        "config set agents.defaults.sandbox.mode all",
        "config set agents.defaults.sandbox.backend ssh",
        "config set agents.defaults.sandbox.scope session",
        "config set agents.defaults.sandbox.workspaceAccess none",
        (
            "config set agents.defaults.sandbox.ssh.target"
            f" {ssh_sandbox['target']}"
        ),
        (
            "config set agents.defaults.sandbox.ssh.workspaceRoot"
            f" {ssh_sandbox['workspace_root']}"
        ),
        "config set agents.defaults.sandbox.ssh.strictHostKeyChecking true",
        "config set agents.defaults.sandbox.ssh.updateHostKeys false",
        (
            "config set agents.defaults.sandbox.ssh.identityFile"
            f" {ssh_sandbox['identity_file']}"
        ),
        (
            "config set agents.defaults.sandbox.ssh.knownHostsFile"
            f" {ssh_sandbox['known_hosts_file']}"
        ),
    ])
  options = options_for(model_info, "openclaw")
  temperature = _openclaw_request_temperature(model_info)
  if temperature is not None:
    # The registration's temperature, for every provider that accepts
    # sampling; none otherwise (the gateway's request policy also strips any
    # sampling field when the model does not accept it). Pi reads sampling
    # settings from agent params, not the provider catalog. Preserve other
    # params while honoring zero instead of the server default.
    options = merge_options({"params": {"temperature": temperature}}, options)
  for key, value in options.items():
    if key == "params":
      routing = make_openrouter_provider_routing(model, model_info=model_info)
      if routing and model.startswith("openrouter/"):
        if not isinstance(value, dict):
          raise ValueError(
              "advanced.openclaw.options.params: must preserve provider routing"
          )
        value = merge_options({"provider": routing}, value)
    # Keep JSON as one argv element, including whitespace and quotes. These
    # values never pass through a shell or the whitespace split that plain
    # string commands receive.
    commands.append([
        "config",
        "set",
        f"agents.defaults.{key}",
        json.dumps(value, separators=(",", ":"), allow_nan=False),
        "--strict-json",
    ])
  return commands


def _generate_multiverse_skill(
    multiverse_base_url: str,
    skills_dir: str,
    repo_root: str,
    discovery_mode: str,
):
  subprocess.run(
      [
          sys.executable,
          os.path.join(
              repo_root,
              "multiverse",
              "harnesses",
              "openclaw",
              "generate_skills.py",
          ),
          "--harness-url",
          multiverse_base_url,
          "--output",
          skills_dir,
          "--discovery-mode",
          discovery_mode,
      ],
      check=True,
      capture_output=True,
  )


def _prepare_bound_session(config_dir: str) -> dict[str, str]:
  """Pre-bind one private gateway session to one exact transcript filename.

  OpenClaw otherwise creates the session ID lazily after the first request.
  Selecting a transcript by recency cannot establish task ownership. Seed the
  gateway's own session store before it starts so both sides know the exact
  session key, session ID, and transcript basename in advance.
  """
  # OpenClaw's startup migration canonicalizes otherwise-orphaned keys into
  # the agent namespace.  Seed the canonical form directly; if we seeded the
  # bare ``multiverse-task-*`` key, startup would move it and the HTTP client would
  # subsequently create a second session/transcript under the bare key.
  session_key = f"agent:main:multiverse-task-{secrets.token_hex(16)}"
  session_id = str(uuid.uuid4())
  transcript_filename = f"{session_id}.jsonl"
  sessions_dir = Path(config_dir) / "agents" / "main" / "sessions"
  store_path = sessions_dir / "sessions.json"
  transcript_path = Path("/home/node/.openclaw/agents/main/sessions") / (
      transcript_filename
  )

  if store_path.exists():
    try:
      store = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
      raise RuntimeError("OpenClaw session store is unreadable") from error
    if not isinstance(store, dict):
      raise RuntimeError("OpenClaw session store must be a JSON object")
  else:
    store = {}
  if session_key in store:
    raise RuntimeError("OpenClaw generated a duplicate session key")
  store[session_key] = {
      "sessionId": session_id,
      "sessionFile": str(transcript_path),
      "updatedAt": int(time.time() * 1000),
  }
  temporary_path = store_path.with_name(
      f".{store_path.name}.{secrets.token_hex(8)}"
  )
  try:
    temporary_path.write_text(
        json.dumps(store, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary_path, store_path)
  finally:
    try:
      temporary_path.unlink()
    except FileNotFoundError:
      pass
  return {
      "session_key": session_key,
      "session_id": session_id,
      "transcript_filename": transcript_filename,
  }


def _wait_for_gateway(
    port: int,
    attempts: int = 40,
    delay_s: float = 3.0,
    log_progress: bool = False,
) -> bool:
  if log_progress:
    _step(f"waiting for gateway on :{port}/healthz")
  for _ in range(attempts):
    try:
      r = subprocess.run(
          ["curl", "-sf", f"http://localhost:{port}/healthz"],
          capture_output=True,
          timeout=3,
      )
      if r.returncode == 0:
        return True
    except Exception:
      pass
    time.sleep(delay_s)
  return False


def _step(msg: str):
  """Progress log to stderr so stdout stays clean for machine-readable output."""
  print(f"[openclaw] {msg}", file=sys.stderr, flush=True)


def _workspace_chown_command(workspace: str, image_id: str) -> list[str]:
  """Build the least-privilege ownership repair used before gateway start."""
  return [
      "docker",
      "run",
      "--rm",
      "--network",
      "none",
      "--user",
      "0",
      "-v",
      f"{workspace}:/data",
      "--entrypoint",
      "/bin/chown",
      image_id,
      "-R",
      "1000:1000",
      "/data/config",
      "/data/skills",
      "/data/workspace",
  ]


def _durably_observe_gateway_container(
    lifecycle_state: dict | None,
    *,
    container_name: str,
    container_id: str,
) -> None:
  if lifecycle_state is None:
    return
  observed = observe_docker_create_intent(
      lifecycle_state, "container", container_name
  )
  if observed != container_id:
    raise RuntimeError(
        "OpenClaw gateway identity changed during durable recovery"
    )


def _read_gateway_container_id_after_success(
    cidfile: str, lifecycle_state: dict | None
) -> str:
  try:
    return _require_object_id(
        Path(cidfile).read_text(encoding="utf-8"),
        source="OpenClaw gateway container",
    )
  except (OSError, RuntimeError, UnicodeError) as error:
    if lifecycle_state is not None:
      lifecycle_state["creation_outcome_uncertain"] = True
    raise RuntimeError(
        "Docker did not record the OpenClaw gateway ID"
    ) from error
  except BaseException:
    if lifecycle_state is not None:
      lifecycle_state["creation_outcome_uncertain"] = True
    raise


def _raise_gateway_create_error_after_recovery(
    causal_error: BaseException,
    *,
    cidfile: str,
    container_name: str,
    lifecycle_state: dict | None,
    gateway_create_intent: str | None,
) -> None:
  """Reconcile a lost gateway create outcome, then raise its exact cause."""
  recovered_id = None
  recovery_control_error = None
  try:
    recovered_id = _require_object_id(
        Path(cidfile).read_text(encoding="utf-8"),
        source="OpenClaw gateway container",
    )
  except FileNotFoundError:
    # A missing cidfile is an ordinary negative recovery result. A
    # deterministic Docker rejection may still clear its intent below.
    pass
  except BaseException as error:
    # A control/unexpected failure while inspecting the cidfile is secondary;
    # preserve the Docker exception and keep the durable create quarantine.
    recovery_control_error = error
    logger.error(
        "OpenClaw gateway cidfile recovery failed while preserving causal %s:"
        " %s",
        type(causal_error).__name__,
        error,
    )

  should_complete = False
  if recovered_id is not None:
    try:
      _durably_observe_gateway_container(
          lifecycle_state,
          container_name=container_name,
          container_id=recovered_id,
      )
      should_complete = True
    except BaseException as error:
      logger.error(
          "OpenClaw gateway durable observation failed while preserving"
          " causal %s: %s",
          type(causal_error).__name__,
          error,
      )
  elif (
      recovery_control_error is None
      and not docker_create_may_complete_after_error(causal_error)
  ):
    should_complete = True

  if should_complete:
    try:
      complete_docker_create_intent(lifecycle_state, gateway_create_intent)
    except BaseException as error:
      logger.error(
          "OpenClaw gateway intent completion failed while preserving causal"
          " %s: %s",
          type(causal_error).__name__,
          error,
      )
      should_complete = False
  if not should_complete and lifecycle_state is not None:
    lifecycle_state["creation_outcome_uncertain"] = True
  raise causal_error


def setup_openclaw_container(
    *,
    container_name: str,
    port: int,
    rest_port: int,
    model: str,
    token: Optional[str] = None,
    workspace: Optional[str] = None,
    env_file: str = ".env",
    repo_root: Optional[str] = None,
    log_progress: bool = True,
    turn_deadline_seconds: int,
    image_ref: str | None = None,
    resolved_image_id: str | None = None,
    gateway_network_args: list[str] | None = None,
    gateway_label_args: list[str] | None = None,
    gateway_publish_args: list[str] | None = None,
    gateway_mounts: list[str] | None = None,
    gateway_environment: dict[str, str] | None = None,
    provider_environment: dict[str, str] | None = None,
    openrouter_base_url: str | None = None,
    model_info: ModelInfo | None = None,
    multiverse_base_url: str | None = None,
    ssh_sandbox: dict[str, str] | None = None,
    lifecycle_state: dict | None = None,
    vllm_base_url: str | None = None,
    vllm_api_key: str | None = None,
) -> dict:
  """Start an OpenClaw gateway container locked down to the multiverse skill.

  Returns a dict with keys: container_name, token, workspace, port.
  Caller is responsible for stopping the container (e.g. `docker rm -f`).
  """
  require_vertex_disabled_in_env_file(env_file)
  validate_vertex_disabled_for_model(model)
  required_gateway_environment = {
      "OPENCLAW_EXEC_FORCE_SANDBOX",
      "OPENCLAW_EXEC_MULTIVERSE_GATE_CONTROL_URL",
      "OPENCLAW_EXEC_MULTIVERSE_GATE_CONTROL_KEY_FILE",
      "OPENCLAW_EXEC_SANDBOX_CLEANUP_URL",
      "OPENCLAW_EXEC_SANDBOX_CLEANUP_KEY_FILE",
      "OPENCLAW_EXEC_MULTIVERSE_RUN_ID",
      "OPENCLAW_EXEC_MULTIVERSE_SAMPLE_ID",
  }
  boundary_values = (
      resolved_image_id,
      gateway_network_args,
      gateway_label_args,
      gateway_publish_args,
      gateway_mounts,
      gateway_environment,
      openrouter_base_url,
      vllm_base_url,
      vllm_api_key,
      multiverse_base_url,
      ssh_sandbox,
  )
  runner_owned_launch = any(value is not None for value in boundary_values)
  if runner_owned_launch:
    # A scored caller may not assemble only part of the boundary. Manual
    # debugging passes none of these runner-owned arguments and is explicitly
    # unscored; `multiverse eval` passes and validates the complete set.
    if (
        resolved_image_id is None
        or not gateway_network_args
        or not gateway_label_args
        or "host" in gateway_network_args
        or not gateway_mounts
        or not gateway_environment
        or gateway_environment.get("OPENCLAW_EXEC_FORCE_SANDBOX") != "1"
        or not required_gateway_environment.issubset(gateway_environment)
        or any(
            not gateway_environment.get(name)
            for name in required_gateway_environment
        )
        or multiverse_base_url != "http://multiverse-rest-gate:8080"
        or (model.startswith("openrouter/") and not openrouter_base_url)
        or not isinstance(ssh_sandbox, dict)
        or set(ssh_sandbox)
        != {
            "target",
            "workspace_root",
            "identity_file",
            "known_hosts_file",
        }
        or any(not value for value in ssh_sandbox.values())
    ):
      raise RuntimeError("incomplete runner-owned OpenClaw isolation boundary")

  if token is None:
    token = secrets.token_hex(32)
  if workspace is None:
    raise ValueError(
        "workspace is required; use start_openclaw_backend for a durable "
        "runner-owned workspace"
    )
  workspace_kind = managed_workspace_kind(workspace)
  if workspace_kind not in (None, "openclaw_workspace"):
    raise ValueError(
        "OpenClaw cannot use a managed workspace owned by another harness"
    )
  if repo_root is None:
    repo_root = os.getcwd()

  config_dir = os.path.join(workspace, "config")
  skills_dir = os.path.join(workspace, "skills")
  ws_dir = os.path.join(workspace, "workspace")
  # Pre-create the per-session transcript dir the gateway will write into.
  # If the gateway (uid 1000) creates it itself, it gets a default mode the
  # eval container's uid cannot LIST, and EndUserHarnessAgent's native-turn
  # reconstruction dies with "cannot list sessions dir ...: [Errno 13]
  # Permission denied". A pre-created
  # world-writable dir keeps its mode; the gateway just writes files into it.
  sessions_dir = os.path.join(config_dir, "agents", "main", "sessions")
  for d in (
      workspace,
      config_dir,
      skills_dir,
      ws_dir,
      os.path.join(config_dir, "agents"),
      os.path.join(config_dir, "agents", "main"),
      sessions_dir,
  ):
    os.makedirs(d, exist_ok=True)
    # The onboarding + config-set containers below run as `node` (uid 1000)
    # and write into these host dirs BEFORE the chown-to-1000 step at the
    # end of setup. On a host whose uid isn't 1000, dirs created here are
    # unwritable for the container. Failed writes can leave an empty config,
    # causing the gateway to start on the wrong port. World-
    # writable dirs keep both the container (uid 1000) and the host-side
    # skill generation working regardless of host uid; the final chown
    # still normalizes ownership for the gateway container.
    os.chmod(d, 0o777)

  log = _step if log_progress else (lambda _msg: None)
  configured_image_ref = OPENCLAW_IMAGE if image_ref is None else image_ref
  image_id = (
      _require_image_id(resolved_image_id, source="pre-resolved OpenClaw image")
      if resolved_image_id is not None
      else _resolve_openclaw_image_id(
          configured_image_ref,
          repository_owned_default=(
              image_ref is None and OPENCLAW_IMAGE_IS_REPOSITORY_DEFAULT
          ),
      )
  )
  # The high-level starter may have created the durable workspace before it
  # could resolve the default image.  Attach the exact cleanup capability for
  # every validated managed workspace, not only low-level workspace=None use.
  if workspace_kind == "openclaw_workspace":
    set_cleanup_image_id(workspace, image_id=image_id)

  # GEMINI_API_KEY is the canonical name in our .env but OpenClaw's gateway
  # (Vercel AI SDK convention) expects GOOGLE_GENERATIVE_AI_API_KEY for
  # Gemini models. Inject it explicitly — same as the OpenCode harness — so
  # .env doesn't have to duplicate the key under both names. An explicit -e
  # overrides any --env-file value, so a .env entry under that name is
  # harmless.
  from multiverse.credentials.environment import EnvConfig

  gemini_key = (
      provider_environment.get("GOOGLE_GENERATIVE_AI_API_KEY", "")
      if provider_environment is not None
      else EnvConfig.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY", "")
  )
  docker_environment = os.environ.copy()
  from multiverse.harnesses.common.vllm_route import resolve_vllm_harness_route
  from multiverse.harnesses.common.vllm_route import VLLM_HARNESS_KEY_ENV

  selected_info = model_info or get_model_configuration(model)
  vllm_route = resolve_vllm_harness_route(
      model, model_info=selected_info, provider_environment=provider_environment
  )
  if vllm_route is not None:
    if runner_owned_launch and not (vllm_base_url and vllm_api_key):
      raise RuntimeError("the isolated vLLM gateway requires its owned relay")
    vllm_base_url = vllm_base_url or vllm_route.api_base
    # Behind the relay the gateway holds only the relay's per-run token.
    docker_environment[VLLM_HARNESS_KEY_ENV] = (
        vllm_api_key or vllm_route.api_key
    )
  docker_environment["GOOGLE_GENERATIVE_AI_API_KEY"] = gemini_key
  docker_environment.update(gateway_environment or {})
  compaction_environment = _build_compaction_reasoning_environment(model_info)
  docker_environment.update(compaction_environment)
  upstream_scrub_args = ()
  if vllm_route is not None:
    # Docker's explicit blank -e values override --env-file, while the host
    # relay retains the selected upstream credential for forwarding.
    upstream_names = tuple(
        name
        for name in vllm_upstream_key_names(vllm_route.model.api_key_env)
        if name != VLLM_HARNESS_KEY_ENV
    )
    upstream_scrub_args = tuple(
        argument for name in upstream_names for argument in ("-e", f"{name}=")
    )
    for name in upstream_names:
      docker_environment.pop(name, None)
  gemini_env_args = ["-e", "GOOGLE_GENERATIVE_AI_API_KEY"]
  compaction_env_args = [
      argument for name in compaction_environment for argument in ("-e", name)
  ]

  log("onboarding")
  onboard = subprocess.run(
      [
          "docker",
          "run",
          "--rm",
          "--network",
          "none",
          "-v",
          f"{config_dir}:/home/node/.openclaw",
          *container_eval_env_args(),
          "--env-file",
          env_file,
          *upstream_scrub_args,
          "-e",
          f"MULTIVERSE_MODEL_POLICY={_model_policy_env(model_info)}",
          *VERTEX_SCRUB_ENV_ARGS,
          *gemini_env_args,
          "--entrypoint",
          "node",
          image_id,
          "dist/index.js",
          "onboard",
          "--mode",
          "local",
          "--no-install-daemon",
      ],
      capture_output=True,
      env=docker_environment,
      # See _docker_config_run for why 180s (daemon contention under fleet
      # load); the image itself is guaranteed present by the pull above.
      timeout=180,
  )
  if onboard.returncode != 0:
    # Non-fatal (re-onboarding an existing config can exit nonzero), but
    # surface it immediately so config-directory permission failures do not
    # appear later as gateway timeouts.
    stderr = (onboard.stderr or b"").decode(errors="replace").strip()
    log(f"onboard exited rc={onboard.returncode}: {stderr[-300:]}")

  log("applying config (gateway/lockdown/retry)")
  for cmd in _build_config_set_commands(
      port=port,
      token=token,
      model=model,
      turn_deadline_seconds=turn_deadline_seconds,
      ssh_sandbox=ssh_sandbox,
      provider_environment=provider_environment,
      openrouter_base_url=openrouter_base_url,
      model_info=model_info,
      vllm_base_url=vllm_base_url,
  ):
    _docker_config_run(
        config_dir,
        image_id,
        cmd.split() if isinstance(cmd, str) else cmd,
        model_info=model_info,
    )
  _docker_config_set_secret(
      config_dir,
      image_id,
      path="gateway.auth.token",
      value=token,
      model_info=model_info,
  )

  discovery_mode = _openclaw_discovery_mode(model, model_info)
  log(f"generating multiverse skill ({discovery_mode})")
  _generate_multiverse_skill(
      multiverse_base_url or f"http://localhost:{rest_port}",
      skills_dir,
      repo_root,
      discovery_mode,
  )

  log("pre-binding exact gateway session transcript")
  session_binding = _prepare_bound_session(config_dir)

  # OpenClaw runs as uid 1000 inside the container. Give it only the three
  # directories it actually writes; keep the runner-created workspace root
  # host-owned so runner-owned siblings cannot silently become agent-owned.
  log("fixing workspace permissions")
  subprocess.run(
      _workspace_chown_command(workspace, image_id),
      check=True,
      capture_output=True,
      timeout=120,
  )

  retry_env_args = [
      arg
      for k, v in make_openclaw_retry_config()["env vars"].items()
      for arg in ("-e", f"{k}={v}")
  ]
  # Per-model request shaping (sampling suppression, the reasoning-effort
  # ladder, and the contract for a model the pinned gateway catalog predates)
  # is projected from the JSON registrations for every startup command and
  # the gateway. The image requires this runtime policy, so a newly registered
  # model takes effect without rebuilding it.
  model_policy_env_args = [
      "-e",
      f"MULTIVERSE_MODEL_POLICY={_model_policy_env(model_info)}",
  ]
  # The benchmark never uses LAN advertising, and its mDNS probe can crash the
  # gateway on hosts with large probe packets ("exceeds the mtu size").
  bonjour_env_args = ["-e", "OPENCLAW_DISABLE_BONJOUR=1"]

  log(f"starting gateway container on :{port}")
  from multiverse.harnesses import get_multiverse_label_args

  cidfile = os.path.join(workspace, "gateway.cid")
  effective_label_args = gateway_label_args or get_multiverse_label_args()
  expected_labels = {}
  for index, argument in enumerate(effective_label_args[:-1]):
    if argument != "--label":
      continue
    label = effective_label_args[index + 1]
    name, separator, value = label.partition("=")
    if separator and name and value:
      expected_labels[name] = value
  gateway_create_intent = (
      begin_docker_create_intent(
          lifecycle_state,
          {
              "resource_type": "container",
              "name": container_name,
              "labels": expected_labels,
              "image_id": image_id,
          },
      )
      if lifecycle_state is not None
      else None
  )
  try:
    run_result = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--cidfile",
            cidfile,
            "--name",
            container_name,
            # The upstream image probes its default port 18789 only every 180s.
            # Override the target and full cadence: optional startup pricing and
            # warmup work can briefly occupy the event loop, and inheriting the
            # slow interval otherwise leaves a ready gateway in `starting` for
            # another three minutes after one transient probe failure.
            *_gateway_healthcheck_args(port),
            *effective_label_args,
            *(gateway_network_args or ["--network", "host"]),
            *(gateway_publish_args or []),
            "-v",
            f"{config_dir}:/home/node/.openclaw",
            "-v",
            f"{ws_dir}:/home/node/.openclaw/workspace",
            "-v",
            f"{skills_dir}:/home/node/.openclaw/workspace/skills",
            *[
                argument
                for mount in gateway_mounts or []
                for argument in ("-v", mount)
            ],
            *container_eval_env_args(),
            "--env-file",
            env_file,
            *upstream_scrub_args,
            *VERTEX_SCRUB_ENV_ARGS,
            *gemini_env_args,
            *compaction_env_args,
            *(["-e", VLLM_HARNESS_KEY_ENV] if vllm_route is not None else []),
            *retry_env_args,
            *model_policy_env_args,
            *bonjour_env_args,
            *[
                argument
                for name in gateway_environment or {}
                for argument in ("-e", name)
            ],
            # Neutralize model-supplied exec self-escalation (see patch note 4
            # on OPENCLAW_IMAGE). Otherwise the upstream escalation behavior
            # can block a headless task on an unanswerable approval request.
            "-e",
            "OPENCLAW_EXEC_IGNORE_ESCALATION_PARAMS=1",
            image_id,
        ],
        check=True,
        capture_output=True,
        env=docker_environment,
        timeout=300,
    )
  except BaseException as error:
    _raise_gateway_create_error_after_recovery(
        error,
        cidfile=cidfile,
        container_name=container_name,
        lifecycle_state=lifecycle_state,
        gateway_create_intent=gateway_create_intent,
    )
  container_id = _read_gateway_container_id_after_success(
      cidfile, lifecycle_state
  )
  if run_result.returncode != 0:
    raise RuntimeError("OpenClaw gateway failed to start")
  try:
    _durably_observe_gateway_container(
        lifecycle_state,
        container_name=container_name,
        container_id=container_id,
    )
    complete_docker_create_intent(lifecycle_state, gateway_create_intent)
  except BaseException:
    if lifecycle_state is not None:
      lifecycle_state["creation_outcome_uncertain"] = True
    raise

  return {
      "container_name": container_name,
      "token": token,
      "workspace": workspace,
      "port": port,
      "container_id": container_id,
      "image_id": image_id,
      **session_binding,
  }


def start_openclaw_backend(
    *,
    container_name: str,
    port: int,
    rest_port: int,
    action_model: str,
    token: str,
    turn_deadline_seconds: int,
    isolation: "OpenClawIsolation",
    sample_id: str,
    run_id: str,
    credential_snapshot: "CredentialSnapshot | None" = None,
    openrouter_base_url: str | None = None,
    resolved_image_id: str | None = None,
    lifecycle_state: dict | None = None,
    vllm_base_url: str | None = None,
    vllm_api_key: str | None = None,
) -> dict:
  """Start one runner-owned OpenClaw gateway inside its exact isolation."""
  validate_vertex_disabled_for_model(action_model)
  credential_view = (
      credential_snapshot.view_for_model(action_model)
      if credential_snapshot is not None
      else None
  )
  try:
    model_info = get_model_configuration(action_model)
    model = f"{model_info.provider}/{model_info.name}"
  except VertexRoutingUnsupportedError:
    raise
  except Exception:  # Already provider/name notation or an external model.
    model = action_model
    model_info = None
  discovery_mode = _openclaw_discovery_mode(model, model_info)
  if isolation.discovery_mode != discovery_mode:
    raise RuntimeError(
        "OpenClaw discovery mode changed after boundary policy creation"
    )

  tqdm.write(f"[Harness] Starting OpenClaw on :{port} with model {model}")
  workspace = create_managed_workspace(
      "openclaw_workspace", cleanup_image_id=resolved_image_id
  )
  try:
    logs_dir = os.path.join(workspace, "host-logs")
    os.makedirs(logs_dir, mode=0o700)
    if lifecycle_state is not None:
      lifecycle_state.update({
          "openclaw_workspace": workspace,
          "openclaw_workspace_image_id": resolved_image_id or "",
          "openclaw_workspace_cleanup_proven": False,
      })
  except BaseException:
    try:
      remove_managed_workspace(workspace, expected_kind="openclaw_workspace")
    except BaseException:
      pass
    raise
  info = None
  log_follower = None
  log_capture_attempted = False
  try:
    info = setup_openclaw_container(
        container_name=container_name,
        port=port,
        rest_port=rest_port,
        model=model,
        token=token,
        workspace=workspace,
        turn_deadline_seconds=turn_deadline_seconds,
        resolved_image_id=resolved_image_id,
        gateway_network_args=[
            "--network",
            isolation.trusted_network_id,
            "--network-alias",
            "openclaw-gateway",
        ],
        gateway_label_args=isolation.resource_label_args,
        gateway_publish_args=["-p", f"127.0.0.1:{port}:{port}"],
        gateway_mounts=[isolation.gateway_key_mount],
        gateway_environment=isolation.gateway_security_environment(
            run_id=run_id, sample_id=sample_id
        ),
        env_file=credential_view.env_file if credential_view else ".env",
        provider_environment=(
            dict(credential_view.environment) if credential_view else None
        ),
        openrouter_base_url=openrouter_base_url,
        vllm_base_url=vllm_base_url,
        vllm_api_key=vllm_api_key,
        model_info=model_info,
        multiverse_base_url=isolation.multiverse_base_url,
        ssh_sandbox={
            "target": isolation.ssh_target,
            "workspace_root": "/tmp/openclaw-sandboxes",
            "identity_file": "/run/openclaw-isolation/id_ed25519",
            "known_hosts_file": "/run/openclaw-isolation/known_hosts",
        },
        lifecycle_state=lifecycle_state,
    )
    if lifecycle_state is not None:
      lifecycle_state["openclaw_workspace_image_id"] = info["image_id"]
    if not _wait_for_gateway(port):
      raise RuntimeError(f"OpenClaw failed to start on :{port}")
    tqdm.write(f"[Harness] OpenClaw ready on :{port}")

    # Keep the diagnostic log outside OpenClaw's uid-1000 config tree. This
    # sibling remains runner-owned, so opening the tee cannot fail after the
    # gateway tightens config permissions. Failure is authoritative: a scored
    # run must not proceed without the per-sample diagnostics it promises.
    gateway_log = os.path.join(logs_dir, "gateway.log")
    log_capture_attempted = True
    log_handle = open(gateway_log, "wb")
    try:
      log_follower = subprocess.Popen(
          ["docker", "logs", "-f", info["container_id"]],
          stdout=log_handle,
          stderr=subprocess.STDOUT,
      )
    finally:
      # Popen duplicated the descriptor. The parent must not retain an open
      # writer that delays flush/EOF during teardown and publication scanning.
      log_handle.close()
  except BaseException as error:
    if log_follower is not None:
      try:
        log_follower.terminate()
        log_follower.wait(timeout=5)
      except BaseException:  # cleanup must never replace the startup cause
        pass
    workspace_cleanup_proven = False
    if isinstance(info, dict):
      container_id = info.get("container_id")
      gateway_absence_proven = not (
          isinstance(container_id, str) and container_id
      )
      if isinstance(container_id, str) and container_id:
        try:
          subprocess.run(
              ["docker", "rm", "-f", container_id],
              check=True,
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
              timeout=30,
          )
          gateway_absence_proven = True
        except BaseException as cleanup_error:
          # The outer lifecycle owns the authoritative retry/absence proof.
          # Keep the workspace intact while a gateway may still be using it,
          # and above all preserve ``error`` as the exception that escapes.
          try:
            tqdm.write(
                "[Harness] OpenClaw failed-start container cleanup failed: "
                f"{type(cleanup_error).__name__}"
            )
          except BaseException:
            pass
      image_id = info.get("image_id")
      if (
          gateway_absence_proven
          and isinstance(image_id, str)
          and _DOCKER_IMAGE_ID.fullmatch(image_id)
          and os.path.lexists(workspace)
      ):
        try:
          subprocess.run(
              [
                  "docker",
                  "run",
                  "--rm",
                  "--network",
                  "none",
                  "--user",
                  "0:0",
                  "--mount",
                  f"type=bind,src={workspace},dst=/multiverse-openclaw-cleanup",
                  "--entrypoint",
                  "/bin/chown",
                  image_id,
                  "-R",
                  f"{os.getuid()}:{os.getgid()}",
                  "/multiverse-openclaw-cleanup",
              ],
              check=True,
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
              timeout=120,
          )
        except BaseException as cleanup_error:
          try:
            tqdm.write(
                "[Harness] OpenClaw failed-start ownership cleanup failed: "
                f"{type(cleanup_error).__name__}"
            )
          except BaseException:
            pass
      if gateway_absence_proven:
        try:
          if not remove_managed_workspace(
              workspace, expected_kind="openclaw_workspace"
          ):
            shutil.rmtree(workspace)
        except FileNotFoundError:
          pass
        except BaseException as cleanup_error:
          try:
            tqdm.write(
                "[Harness] OpenClaw failed-start workspace cleanup failed: "
                f"{type(cleanup_error).__name__}"
            )
          except BaseException:
            pass
        try:
          workspace_cleanup_proven = not os.path.lexists(workspace)
        except BaseException as cleanup_error:
          try:
            tqdm.write(
                "[Harness] OpenClaw workspace cleanup proof failed: "
                f"{type(cleanup_error).__name__}"
            )
          except BaseException:
            pass
          workspace_cleanup_proven = False
    if lifecycle_state is not None:
      lifecycle_state["openclaw_workspace_cleanup_proven"] = (
          workspace_cleanup_proven
      )
    if isinstance(error, SetupInfrastructureError):
      raise
    if log_capture_attempted and isinstance(
        error, (OSError, subprocess.SubprocessError)
    ):
      raise SetupInfrastructureError(
          error_kind="gateway_log_capture",
          phase="openclaw_setup",
          detail="OpenClaw gateway log capture could not be started",
      ) from error
    raise

  if log_follower is None:
    # Defensive assertion: every successful scored startup owns a live follower
    # handle, even if a future refactor accidentally swallows Popen failures.
    raise SetupInfrastructureError(
        error_kind="gateway_log_capture",
        phase="openclaw_setup",
        detail="OpenClaw gateway log capture was not initialized",
    )

  return {
      "workspace": info["workspace"],
      "logs_dir": logs_dir,
      "log_follower": log_follower,
      "container_id": info["container_id"],
      "image_id": info["image_id"],
      "session_key": info["session_key"],
      "session_id": info["session_id"],
      "transcript_filename": info["transcript_filename"],
  }
