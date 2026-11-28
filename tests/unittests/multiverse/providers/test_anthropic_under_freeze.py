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

"""A real SDK response must parse while the sample clock is frozen."""

import os
import subprocess
import sys
import textwrap


def test_anthropic_beta_response_under_sample_freeze():
  env = dict(os.environ, LITELLM_LOCAL_MODEL_COST_MAP="True")
  env.pop("DEFER_PYDANTIC_BUILD", None)
  code = textwrap.dedent("""
      from multiverse.execution import worker
      import freezegun
      import httpx
      from anthropic import Anthropic
      from anthropic.types.beta import BetaMessage

      assert BetaMessage.model_config.get("defer_build") is False
      body = {
          "id": "msg_test", "type": "message", "role": "assistant",
          "model": "claude-sonnet-4-5-20250929",
          "content": [{"type": "text", "text": "OK"}],
          "stop_reason": "end_turn", "stop_sequence": None,
          "usage": {"input_tokens": 1, "output_tokens": 1},
      }
      transport = httpx.MockTransport(
          lambda request: httpx.Response(
              200, json=body, headers={"request-id": "offline-test"}
          )
      )
      client = Anthropic(
          api_key="offline-placeholder", http_client=httpx.Client(transport=transport)
      )
      with freezegun.freeze_time("2026-04-15T12:00:00Z"):
          response = client.beta.messages.create(
              model="claude-sonnet-4-5-20250929",
              betas=["context-1m-2025-08-07"], max_tokens=16,
              messages=[{"role": "user", "content": "Hello"}],
          )
          assert response.content[0].text == "OK"
      print("Beta message parsed under frozen time")
  """)
  result = subprocess.run(
      [sys.executable, "-c", code],
      env=env,
      capture_output=True,
      text=True,
      timeout=60,
      check=False,
  )
  assert result.returncode == 0, result.stdout + result.stderr
  assert "Beta message parsed under frozen time" in result.stdout
