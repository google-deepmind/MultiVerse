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

"""Tests for multiverse.benchmark.run_plan."""

from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from multiverse.benchmark.run_plan import RunPlan


def _args(**updates):
  values = {
      "eval_name": "eval",
      "agent": "harness_agent",
      "harness": "opencode",
      "action_models": ["action-a", "action-b"],
      "user_simulator_model": "user-simulator",
      "verifier_model": "verifier",
      "image_name": "eval-image",
  }
  values.update(updates)
  return SimpleNamespace(**values)


def test_from_args_normalizes_immutable_identity():
  args = _args()
  plan = RunPlan.from_args(
      args,
      input_path="datasets/tasks.parquet",
      sample_selector="sample-a",
      tool_version="v1.0.0",
  )
  args.action_models.append("late-mutation")

  assert plan.action_models == ("action-a", "action-b")
  assert plan.verifier_model == "verifier"
  assert plan.credential_models == (
      "action-a",
      "action-b",
      "user-simulator",
      "verifier",
  )
  with pytest.raises(FrozenInstanceError):
    plan.eval_name = "changed"


def test_openclaw_run_plan_has_no_trace_mode_switch():
  plan = RunPlan.from_args(
      _args(harness="openclaw"),
      input_path="datasets/tasks.parquet",
      sample_selector="sample-a",
      tool_version="v1.0.0",
  )

  assert not hasattr(plan, "openclaw_projection_mode")
  assert "openclaw_projection_mode" not in plan.metadata_identity()


def test_credential_models_preserve_order_and_remove_role_duplicates():
  plan = RunPlan.from_args(
      _args(
          action_models=["user-simulator", "action"],
          verifier_model="verifier",
      ),
      input_path="datasets/tasks.parquet",
      sample_selector=None,
      tool_version="v1.0.0",
  )

  assert plan.credential_models == ("user-simulator", "action", "verifier")


def test_metadata_identity_contains_the_same_normalized_values():
  plan = RunPlan.from_args(
      _args(verifier_model="verifier"),
      input_path="datasets/tasks.parquet",
      sample_selector="task-a,task-b",
      tool_version="v1.0.0",
  )

  assert plan.metadata_identity() == {
      "eval_name": "eval",
      "input_path": "datasets/tasks.parquet",
      "sample_selector": "task-a,task-b",
      "agent": "harness_agent",
      "harness": "opencode",
      "action_models": ["action-a", "action-b"],
      "user_simulator_model": "user-simulator",
      "verifier_model": "verifier",
      "image_name": "eval-image",
      "tool_version": "v1.0.0",
      "vllm_profile": None,
  }


def test_vllm_profile_is_frozen_and_applies_to_every_model_role():
  plan = RunPlan.from_args(
      _args(
          action_models=["action"],
          user_simulator_model="vllm/user-simulator-model",
          verifier_model="verifier",
          vllm_profile="local",
      ),
      input_path="datasets/tasks.parquet",
      sample_selector=None,
      tool_version="v1.0.0",
  )

  assert plan.vllm_profile == "local"
  assert plan.metadata_identity()["vllm_profile"] == "local"


@pytest.mark.parametrize(
    ("models", "profile", "message"),
    (
        # A plan records the resolved profile. The runner resolves the
        # default (local) before it builds the plan, so a vLLM run can never
        # be recorded without one.
        (("vllm/model",), None, "already be normalized"),
        (("model",), "hosted", "requires at least one"),
        (("local_vllm/model",), None, "unsupported vLLM prefix"),
        (("hosted_vllm/model",), "hosted", "unsupported vLLM prefix"),
    ),
)
def test_vllm_selection_is_part_of_run_plan_validation(
    models, profile, message
):
  values = {
      "eval_name": "eval",
      "input_path": "datasets/tasks.parquet",
      "sample_selector": None,
      "agent": "llm_agent",
      "harness": None,
      "action_models": models,
      "user_simulator_model": "user-simulator",
      "verifier_model": "verifier",
      "image_name": "eval-image",
      "tool_version": "v1.0.0",
      "vllm_profile": profile,
  }

  with pytest.raises(ValueError, match=message):
    RunPlan(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("eval_name", ""),
        ("input_path", ""),
        ("sample_selector", ""),
        ("agent", ""),
        ("user_simulator_model", ""),
        ("verifier_model", ""),
        ("image_name", ""),
        ("tool_version", ""),
        ("action_models", ()),
    ),
)
def test_invalid_identity_is_rejected(field, value):
  values = {
      "eval_name": "eval",
      "input_path": "datasets/tasks.parquet",
      "sample_selector": None,
      "agent": "llm_agent",
      "harness": None,
      "action_models": ("action",),
      "user_simulator_model": "user-simulator",
      "verifier_model": "verifier",
      "image_name": "eval-image",
      "tool_version": "v1.0.0",
  }
  values[field] = value

  with pytest.raises(ValueError):
    RunPlan(**values)


@pytest.mark.parametrize(
    "eval_name",
    (
        "../../escaped",
        "..",
        ".",
        "/etc/passwd",
        "nested/traversal",
        "nested\\traversal",
    ),
)
def test_eval_name_rejects_path_escape_attempts(eval_name):
  """An explicit --eval_name bypasses generate_eval_name's own
  sanitization entirely, so RunPlan -- the one construction point every
  path-joining consumer (result_path, scheduler, accounting, csv_report)
  reads from -- must reject anything that isn't a single safe directory
  name before it can escape RESULTS_DIR/LOGS_DIR.
  """
  values = {
      "eval_name": eval_name,
      "input_path": "datasets/tasks.parquet",
      "sample_selector": None,
      "agent": "llm_agent",
      "harness": None,
      "action_models": ("action",),
      "user_simulator_model": "user-simulator",
      "verifier_model": "verifier",
      "image_name": "eval-image",
      "tool_version": "v1.0.0",
  }

  with pytest.raises(ValueError, match="eval_name"):
    RunPlan(**values)


def test_eval_name_accepts_ordinary_generated_names():
  # generate_eval_name's own output shape must keep working unmodified.
  plan = RunPlan.from_args(
      _args(eval_name="260807-IF-validation-gpt_5_4-opencode"),
      input_path="datasets/tasks.parquet",
      sample_selector=None,
      tool_version="v1.0.0",
  )
  assert plan.eval_name == "260807-IF-validation-gpt_5_4-opencode"
