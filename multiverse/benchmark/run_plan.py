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

"""Immutable identity selected for one benchmark invocation."""

from __future__ import annotations

import dataclasses
import os
from typing import Optional

from multiverse_cli.release import DEFAULT_VERIFIER_VOTES
from multiverse_cli.release import validate_verifier_votes

from multiverse.harnesses.common.registry import agent_type
from multiverse.model_registry.model_config import validate_vllm_selection


# A run is named by one path component (`debug-run`) or by two
# (`inkling-2-mini/ST`):
# a task setting of the released dataset is saved as `<eval_name>/<SETTING>`,
# inside the folder of its evaluation. Every downstream path.join(results/logs
# dir, eval_name, ...) trusts this value to name exactly that directory, one
# or two levels below. An explicit --eval_name skips the generator's own
# sanitization (generate_eval_name/_sanitize_eval_part in runner.py), so
# validation belongs here instead -- RunPlan is the one immutable construction
# point both the generated and explicit paths go through, and every consumer
# (result_path, scheduler, accounting, csv_report, ...) reads plan.eval_name,
# never a separately re-validated copy.
def _validate_eval_name(eval_name: str) -> None:
  components = eval_name.split("/")
  if os.path.isabs(eval_name) or "\\" in eval_name or len(components) > 2:
    raise ValueError(
        "RunPlan eval_name must be one or two path components, not"
        f" {eval_name!r} (at most one '/', no backslash, not absolute)"
    )
  # Each component is a directory name on its own. An empty one comes from a
  # leading, trailing or doubled '/'.
  if (
      any(
          not component.strip() or component in (".", "..")
          for component in components
      )
      or os.path.normpath(eval_name) != eval_name
  ):
    raise ValueError(
        f"RunPlan eval_name {eval_name!r} is not a safe directory name"
    )


@dataclasses.dataclass(frozen=True)
class RunPlan:
  """Normalized run identity shared by metadata and task construction.

  Operational controls such as retry/force flags intentionally remain with
  the scheduler. This value owns only fields whose identity must not drift
  between run metadata, credential selection, and scheduled task records.
  """

  eval_name: str
  input_path: str
  sample_selector: Optional[str]
  agent: str
  harness: Optional[str]
  action_models: tuple[str, ...]
  user_simulator_model: str
  verifier_model: str
  image_name: str
  tool_version: str
  vllm_profile: Optional[str] = None
  number_of_verifier_votes: int = DEFAULT_VERIFIER_VOTES

  def __post_init__(self) -> None:
    required_strings = {
        "eval_name": self.eval_name,
        "input_path": self.input_path,
        "agent": self.agent,
        "user_simulator_model": self.user_simulator_model,
        "verifier_model": self.verifier_model,
        "image_name": self.image_name,
        "tool_version": self.tool_version,
    }
    for name, value in required_strings.items():
      if not isinstance(value, str) or not value.strip():
        raise ValueError(f"RunPlan {name} must be a non-empty string")
    _validate_eval_name(self.eval_name)
    validate_verifier_votes(self.number_of_verifier_votes)
    if self.sample_selector is not None and (
        not isinstance(self.sample_selector, str)
        or not self.sample_selector.strip()
    ):
      raise ValueError(
          "RunPlan sample_selector must be None or a non-empty string"
      )
    if self.harness is not None and (
        not isinstance(self.harness, str) or not self.harness.strip()
    ):
      raise ValueError("RunPlan harness must be None or a non-empty string")
    # An evaluation is tied to one model: the result files of a run are saved
    # in one folder and are named by their sample alone.
    if (
        len(self.action_models) != 1
        or not isinstance(self.action_models[0], str)
        or not self.action_models[0].strip()
    ):
      raise ValueError("RunPlan action_models must be one non-empty string")
    normalized_profile = validate_vllm_selection(
        self.credential_models, self.vllm_profile
    )
    if normalized_profile != self.vllm_profile:
      raise ValueError("RunPlan vllm_profile must already be normalized")

  @classmethod
  def from_args(
      cls,
      args,
      *,
      input_path: str,
      sample_selector: Optional[str],
      tool_version: str,
  ) -> "RunPlan":
    return cls(
        eval_name=str(args.eval_name),
        input_path=str(input_path),
        sample_selector=(
            None if sample_selector is None else str(sample_selector)
        ),
        # The harness decides the agent; no command line names it.
        agent=agent_type(args.harness),
        harness=args.harness,
        action_models=(str(args.action_model),),
        user_simulator_model=str(args.user_simulator_model),
        verifier_model=str(args.verifier_model),
        number_of_verifier_votes=getattr(
            args, "verifier_votes", DEFAULT_VERIFIER_VOTES
        ),
        image_name=str(args.image_name),
        tool_version=str(tool_version),
        vllm_profile=getattr(args, "vllm_profile", None),
    )

  @property
  def credential_models(self) -> tuple[str, ...]:
    """Provider models whose credentials are selected for this run."""
    return tuple(
        dict.fromkeys((
            *self.action_models,
            self.user_simulator_model,
            self.verifier_model,
        ))
    )

  def metadata_identity(self) -> dict:
    identity = {
        "eval_name": self.eval_name,
        "input_path": self.input_path,
        "sample_selector": self.sample_selector,
        "agent": self.agent,
        "harness": self.harness,
        "action_models": list(self.action_models),
        "user_simulator_model": self.user_simulator_model,
        "verifier_model": self.verifier_model,
        "number_of_verifier_votes": self.number_of_verifier_votes,
        "image_name": self.image_name,
        "tool_version": self.tool_version,
        "vllm_profile": self.vllm_profile,
    }
    return identity
