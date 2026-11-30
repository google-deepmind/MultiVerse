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

"""Tests for multiverse.execution.task_preparation."""

from multiverse.execution.task_preparation import prepare_task
from multiverse.execution.task_preparation import transform_rubrics_from_sample


def _dataset(user_simulation_metadata):
  return {
      "user_simulation_metadata": user_simulation_metadata,
      "environment_config": {
          "available_services": [
              {"connector": "Slick"},
              {"connector": "Test_Tool"},
          ],
          "initialization": {
              "install_dependencies_and_clone_repos_code": "install",
              "setup_code": "initialize",
          },
          "developer_instruction": {
              "instruction_text": "developer text",
              "developer_instruction_chunks": [{
                  "applicable": True,
                  "rubrics": [{
                      "rubric": "Use the requested channel",
                      "rubric_verifier": "TRACE",
                      "applicable": True,
                  }],
              }],
          },
      },
      "verification": {
          "assertion_code": "assert final",
      },
      "initial_conversation_history": [{"role": "user", "content": "old"}],
      "replay_only": True,
  }


def test_prepare_task_without_executing_setup():
  dataset = _dataset({
      "query": "Send the update",
      "global_context_variables": "Timezone: UTC",
      "user_goals": [
          {"goal": "Ask for the channel"},
          {"goal": "Confirm the message"},
      ],
  })

  prepared = prepare_task(dataset)

  assert prepared.query_text == "Send the update"
  assert prepared.global_context_variables == "Timezone: UTC"
  assert prepared.multiturn_information == (
      "Ask for the channel\nConfirm the message"
  )
  assert prepared.is_multiturn_sample is True
  assert prepared.modules == ["slick", "test_tool"]
  assert prepared.developer_instruction_text == "developer text"
  assert prepared.rubrics == {
      "DB": [],
      "TRACE": ["Use the requested channel : TRACE"],
      "FINAL_RESPONSE": [],
  }
  assert prepared.setup_cells == ["install", "initialize"]
  assert prepared.final_assertion_cells == ["assert final"]
  assert prepared.initial_conversation_history == [
      {"role": "user", "content": "old"}
  ]
  assert prepared.replay_only is True


def test_prepare_v3_user_goals_preserves_goal_and_hidden_information_order():
  dataset = _dataset({
      "query": "Initial request",
      "user_goals": [
          {
              "goal": "Send an update",
              "hidden_information": {
                  "channel": "general",
                  "empty": "",
              },
          },
          {
              "goal": "Then archive it",
              "hidden_information": {},
          },
      ],
  })

  prepared = prepare_task(dataset)

  assert prepared.multiturn_information == (
      "Send an update\nchannel: general\nThen archive it"
  )
  assert prepared.is_multiturn_sample is True
  assert prepared.global_context_variables is None


def test_prepare_task_never_uses_gold_trajectory_to_filter_runtime_modules():
  dataset = _dataset({"query": "Send an update"})
  dataset["gold_trajectories"] = [
      {"steps": [{"function_call": {"name": "slick_send_message"}}]}
  ]

  prepared = prepare_task(dataset)

  assert prepared.modules == ["slick", "test_tool"]
  assert prepared.is_multiturn_sample is False
