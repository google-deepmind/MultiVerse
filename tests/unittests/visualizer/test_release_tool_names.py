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

"""Gold trajectories name a tool as service.function or service_function."""

from visualizer.backend import env_worker


def test_replay_resolves_dotted_and_underscore_names_to_the_same_tool():
  calls = []

  def echo(value):
    calls.append(value)
    return value

  registry = env_worker.build_registry({
      "test_service": {
          "echo": {
              "func": echo,
              "spec": {
                  "parameters": {
                      "type": "object",
                      "properties": {"value": {"type": "string"}},
                      "required": ["value"],
                  }
              },
          }
      }
  })
  steps = []
  for name in ("test_service.echo", "test_service_echo"):
    steps.extend([
        {"function_call": {"name": name, "arguments": {"value": name}}},
        {
            "function_call_response": {
                "name": name,
                "arguments": {"result": name},
            }
        },
    ])
  result = env_worker.replay_gold_trajectory({"steps": steps}, registry)
  assert [record["status"] for record in result] == ["match", "match"]
  assert calls == ["test_service.echo", "test_service_echo"]
