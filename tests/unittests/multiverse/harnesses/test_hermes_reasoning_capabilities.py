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

"""Exercise reasoning policy against the pinned Hermes request builder."""

import os
import unittest
from unittest.mock import Mock
from unittest.mock import patch

try:
  from agent import agent_init
  from agent.transports.codex import ResponsesApiTransport
  from multiverse_hermes_patches import reasoning_effort
except ImportError:
  ResponsesApiTransport = None


@unittest.skipIf(ResponsesApiTransport is None, "requires the Hermes image")
class TestHermesReasoningCapabilities(unittest.TestCase):

  def request(self, mode, config=None):
    capture = Mock(side_effect=lambda **kwargs: kwargs["reasoning_config"])
    with (
        patch.dict(os.environ, {"MULTIVERSE_REASONING_EFFORT": mode}),
        patch.object(agent_init, "init_agent", capture),
        patch.object(
            agent_init, "_multiverse_reasoning_effort_installed", False
        ),
    ):
      reasoning_effort.install()
      resolved = agent_init.init_agent(reasoning_config=config)
    return ResponsesApiTransport().build_kwargs(
        "gpt-4.1",
        [{"role": "user", "content": "Hello"}],
        reasoning_config=resolved,
    )

  def test_non_reasoning_model_suppresses_native_responses_default(self):
    for config in (None, {"enabled": True, "effort": "high"}):
      with self.subTest(config=config):
        self.assertNotIn("reasoning", self.request("disabled", config))

  def test_passthrough_preserves_native_default(self):
    self.assertEqual(
        self.request("passthrough")["reasoning"]["effort"], "medium"
    )

  def test_supported_reasoning_preserves_selected_effort(self):
    self.assertEqual(self.request("high")["reasoning"]["effort"], "high")
    self.assertNotIn("reasoning", self.request("high", {"enabled": False}))


if __name__ == "__main__":
  unittest.main()
