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

"""Single source of truth for composing the action agent's prompts.

Used by LLMAgent (via engine.py), HarnessAgent, and AdkAgent so all three
paths produce the same benchmark-controlled blocks for a given sample config.

Benchmark instructions and global context always belong in the system prompt.
The developer-instruction (DI) block follows them in the system prompt (default)
or precedes the task query in the first user turn. Harnesses deliver the same
system block through their native additive system-prompt channels.
"""

import hashlib
import os
from typing import Any
from typing import Dict
from typing import Optional

from multiverse.execution.prompts import CURSOR_ACTION_SYSTEM_PROMPT
from multiverse.execution.prompts import MULTI_TURN_ACTION_SYSTEM_PROMPT
from multiverse.execution.prompts import SINGLE_TURN_ACTION_SYSTEM_PROMPT
from multiverse.execution.task_preparation import prepare_task
from multiverse.utils.model_utils import get_model_name

# The integrity guards locate the DI inside a harness system prompt by this
# exact string, so it must stay stable.
DEVELOPER_INSTRUCTION_HEADER = "ADDITIONAL MANDATORY INSTRUCTIONS:"

# Set with `multiverse eval --developer_instruction_placement`. The runner forwards
# the resolved value into every container, so the worker and the evaluator
# cannot disagree about placement.
DEVELOPER_INSTRUCTION_PLACEMENT_ENV = (
    "MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT"
)
DEVELOPER_INSTRUCTION_PLACEMENT_SYSTEM = "system"
DEVELOPER_INSTRUCTION_PLACEMENT_USER = "user"
DEVELOPER_INSTRUCTION_PLACEMENTS = (
    DEVELOPER_INSTRUCTION_PLACEMENT_SYSTEM,
    DEVELOPER_INSTRUCTION_PLACEMENT_USER,
)


def developer_instruction_placement() -> str:
  """Resolve the configured DI placement: "system" or "user".

  Rejects unsupported values so the configured placement remains explicit
  and can be reconstructed from saved run metadata.
  """
  configured = os.environ.get(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, "")
  configured = configured.strip().lower()
  if configured:
    if configured not in DEVELOPER_INSTRUCTION_PLACEMENTS:
      raise ValueError(
          f"{DEVELOPER_INSTRUCTION_PLACEMENT_ENV} must be one of"
          f" {list(DEVELOPER_INSTRUCTION_PLACEMENTS)}; got {configured!r}"
      )
    return configured
  return DEVELOPER_INSTRUCTION_PLACEMENT_SYSTEM


def developer_instruction_in_system() -> bool:
  """True when the developer instructions belong in the system prompt."""
  return (
      developer_instruction_placement()
      == DEVELOPER_INSTRUCTION_PLACEMENT_SYSTEM
  )


def build_developer_instruction_block(
    developer_instruction_text: Optional[str],
) -> str:
  """Return the DI block exactly as it appears inside the action prompt.

  Empty when the sample carries no developer instruction. The bytes match what
  `build_action_system_prompt` appends inline, so moving the block to a harness
  channel changes delivery only, never wording.
  """
  if not developer_instruction_text:
    return ""
  return "\n".join([
      f"\n{DEVELOPER_INSTRUCTION_HEADER}\n",
      developer_instruction_text,
      "\n",
  ])


def build_user_prompt_with_developer_instruction(
    user_prompt: str,
    developer_instruction_text: Optional[str],
) -> str:
  """Prepend the DI block to a first-turn user prompt under "user" placement.

  Returns `user_prompt` unchanged under "system" placement, or when the sample
  has no developer instruction.
  """
  if developer_instruction_in_system():
    return user_prompt
  block = build_developer_instruction_block(developer_instruction_text)
  if not block:
    return user_prompt
  return f"{block}\n{user_prompt}"


def developer_instruction_digest(
    developer_instruction_text: Optional[str],
) -> str:
  """sha256 of the DI block, or "" when there is no developer instruction.

  Recorded as evidence of the DI wording. Setup-file delivery is checked using
  the digest of the complete action system prompt, not just this block.
  """
  block = build_developer_instruction_block(developer_instruction_text)
  if not block:
    return ""
  return hashlib.sha256(block.encode("utf-8")).hexdigest()


def extract_developer_instruction_text(sample: Dict[str, Any]) -> Optional[str]:
  """Read the sample's developer instruction text, or None.

  Same field `task_preparation.prepare_task` reads, so the worker-side and
  evaluator-side views of the DI agree by construction.
  """
  environment_config = sample.get("environment_config") or {}
  developer_instruction = environment_config.get("developer_instruction") or {}
  return developer_instruction.get("instruction_text") or None


def build_action_system_prompt(
    *,
    is_multiturn: bool,
    is_cursor: bool,
    model_name: str,
    developer_instruction_text: Optional[str] = None,
    global_context_variables: Optional[str] = None,
    include_developer_instruction: bool = True,
) -> str:
  """Compose the action agent's system prompt.

  Order: benchmark instructions, global context, then optional DI. Under
  "user" placement the caller omits DI here and prepends it to the task query.
  """
  parts = []

  if is_multiturn:
    parts.append(MULTI_TURN_ACTION_SYSTEM_PROMPT)
  else:
    if is_cursor:
      parts.append(
          CURSOR_ACTION_SYSTEM_PROMPT.format(model=get_model_name(model_name))
      )
    else:
      parts.append(SINGLE_TURN_ACTION_SYSTEM_PROMPT.format())

  if global_context_variables:
    parts.append(global_context_variables)

  if include_developer_instruction:
    parts.append(build_developer_instruction_block(developer_instruction_text))

  return "\n".join(filter(None, parts))


def build_action_system_prompt_from_sample(
    sample: Dict[str, Any],
    *,
    model_name: str,
    include_developer_instruction: bool,
) -> str:
  """Build the worker's system suffix from the evaluator's task preparation."""
  prepared = prepare_task(sample)
  return build_action_system_prompt(
      is_multiturn=prepared.is_multiturn_sample,
      is_cursor=prepared.is_cursor_sample,
      model_name=model_name,
      developer_instruction_text=prepared.developer_instruction_text,
      global_context_variables=prepared.global_context_variables,
      include_developer_instruction=include_developer_instruction,
  )


def action_system_prompt_digest(prompt: str) -> str:
  """Digest of the complete system suffix written by setup-file channels."""
  return hashlib.sha256(prompt.encode("utf-8")).hexdigest()
