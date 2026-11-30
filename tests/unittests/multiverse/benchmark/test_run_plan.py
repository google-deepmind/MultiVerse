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
import os
from types import SimpleNamespace

import pytest

from multiverse.benchmark.run_plan import RunPlan


def _args(**updates):
  values = {
      "eval_name": "eval",
      "harness": "opencode",
      "action_model": "action",
      "user_simulator_model": "user-simulator",
      "verifier_model": "verifier",
      "image_name": "eval-image",
  }
  values.update(updates)
  return SimpleNamespace(**values)


def test_the_harness_decides_the_agent():
  """No argument names the agent of a run."""

  def agent(harness):
    return RunPlan.from_args(
        _args(harness=harness),
        input_path="datasets/tasks.parquet",
        sample_selector=None,
        tool_version="v1.0.0",
    ).agent

  # An end-user harness is driven by the end-user harness agent.
  for harness in ("opencode", "openclaw", "openhands", "hermes"):
    assert agent(harness) == "end_user_harness_agent"
  # Without one, the run is under the bare harness: the bare harness agent.
  assert agent(None) == "bare_harness_agent"


def test_from_args_normalizes_immutable_identity():
  args = _args()
  plan = RunPlan.from_args(
      args,
      input_path="datasets/tasks.parquet",
      sample_selector="sample-a",
      tool_version="v1.0.0",
  )
  args.action_model = "late-mutation"

  # The one action model of the run, as the list of one that the runner uses.
  assert plan.action_models == ("action",)
  assert plan.verifier_model == "verifier"
  assert plan.credential_models == ("action", "user-simulator", "verifier")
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
          action_model="user-simulator",
          verifier_model="verifier",
      ),
      input_path="datasets/tasks.parquet",
      sample_selector=None,
      tool_version="v1.0.0",
  )

  assert plan.credential_models == ("user-simulator", "verifier")


def test_metadata_identity_contains_the_same_normalized_values():
  plan = RunPlan.from_args(
      _args(verifier_model="verifier", verifier_votes=1),
      input_path="datasets/tasks.parquet",
      sample_selector="task-a,task-b",
      tool_version="v1.0.0",
  )

  assert plan.metadata_identity() == {
      "eval_name": "eval",
      "input_path": "datasets/tasks.parquet",
      "sample_selector": "task-a,task-b",
      "agent": "end_user_harness_agent",
      "harness": "opencode",
      "action_models": ["action"],
      "user_simulator_model": "user-simulator",
      "verifier_model": "verifier",
      "number_of_verifier_votes": 1,
      "image_name": "eval-image",
      "tool_version": "v1.0.0",
      "vllm_profile": None,
  }


def test_vllm_profile_is_frozen_and_applies_to_every_model_role():
  plan = RunPlan.from_args(
      _args(
          action_model="action",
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
      "agent": "bare_harness_agent",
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
        ("action_models", ("",)),
        # An evaluation is tied to one model.
        ("action_models", ("action", "another-action")),
    ),
)
def test_invalid_identity_is_rejected(field, value):
  values = {
      "eval_name": "eval",
      "input_path": "datasets/tasks.parquet",
      "sample_selector": None,
      "agent": "bare_harness_agent",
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
        "nested/deeper/traversal",
        "nested\\traversal",
        # Two components at most, each a directory name on its own.
        "a/b/c",
        "a//b",
        "a/..",
        "../a",
        "a/.",
        "./a",
        "/a",
        "a/",
        "/",
        "a/ ",
        " /a",
        "a\\b",
        "a/b\\c",
        "my-model/ST/",
        "my-model/ST/..",
    ),
)
def test_eval_name_rejects_path_escape_attempts(eval_name):
  """An explicit --eval_name bypasses generate_eval_name's own
  sanitization entirely, so RunPlan -- the one construction point every
  path-joining consumer (result_path, scheduler, accounting, csv_report)
  reads from -- must reject anything that isn't one safe directory name, or
  two for a run in the folder of its evaluation, before it can escape
  RESULTS_DIR/LOGS_DIR.
  """
  values = {
      "eval_name": eval_name,
      "input_path": "datasets/tasks.parquet",
      "sample_selector": None,
      "agent": "bare_harness_agent",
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


@pytest.mark.parametrize(
    "eval_name",
    (
        "my-model",
        "my-model/ST",
        "my-model/MTIF",
        "debug-run/ST",
        "a/b",
        "a.b_c-1/IF",
        "..a/b..",
        " leading/space ",
    ),
)
def test_eval_name_accepts_one_or_two_safe_components(eval_name):
  """A task setting of the released dataset is saved in the folder of its
  evaluation, so its run is named `<eval_name>/<SETTING>`."""
  plan = RunPlan.from_args(
      _args(eval_name=eval_name),
      input_path="datasets/tasks.parquet",
      sample_selector=None,
      tool_version="v1.0.0",
  )

  assert plan.eval_name == eval_name
  assert plan.metadata_identity()["eval_name"] == eval_name
  # The name is the folder of the run below the results directory, as it is.
  results_dir = os.path.abspath("results")
  run_dir = os.path.normpath(os.path.join(results_dir, eval_name))
  assert run_dir == os.path.join(results_dir, eval_name)
  assert os.path.commonpath((results_dir, run_dir)) == results_dir
  assert run_dir != results_dir


def test_eval_name_messages_say_what_a_name_may_be():
  from multiverse.benchmark.run_plan import _validate_eval_name

  for eval_name in ("a/b/c", "a//b", "a\\b", "/a"):
    with pytest.raises(ValueError, match="one or two path components"):
      _validate_eval_name(eval_name)
  for eval_name in ("a/", "a/..", "./a", "..", " "):
    with pytest.raises(ValueError, match="not a safe directory name"):
      _validate_eval_name(eval_name)
  for eval_name in ("my-model", "my-model/ST"):
    _validate_eval_name(eval_name)
