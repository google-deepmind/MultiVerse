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

"""Registry-declared Gemini thinkingLevel on the pinned Hermes native wire.

Runs only inside the Hermes image, against the installed transport, native
client and .pth-installed gemini_thinking_level patch.
"""

import json

import pytest

pytest.importorskip("agent.gemini_native_adapter")


def _config(effort):
  return {"effort": effort, "enabled": True}


@pytest.mark.parametrize(
    "model,effort,levels,expected",
    [
        ("gemini-4-argon", "high", {"gemini-4-argon": "high"}, "high"),
        ("gemini-4-argon", "medium", {"gemini-4-argon": "medium"}, "medium"),
        ("gemini-4-argon", "low", {"gemini-4-argon": "low"}, "low"),
        ("gemini-9-test", "high", {"gemini-9-test": "high"}, "high"),
        ("gemini-3.8-flash", "high", {"gemini-3.8-flash": "high"}, "high"),
        (
            "gemini-3.8-flash",
            "medium",
            {"gemini-3.8-flash": "medium"},
            "medium",
        ),
        ("gemini-3.8-flash", "low", {"gemini-3.8-flash": "low"}, "low"),
        ("gemini-4-argon", "high", {}, "absent"),
        ("gemma-4-31b-it", "high", {"gemma-4-31b-it": "high"}, None),
    ],
)
def test_pinned_hermes_native_wire_carries_level(
    monkeypatch, model, effort, levels, expected
):
  gemini = pytest.importorskip("agent.gemini_native_adapter")
  from agent.transports.chat_completions import ChatCompletionsTransport
  import httpx
  from multiverse_hermes_patches import model_policy as installed_policy
  import multiverse_hermes_patches.gemini_thinking_level as installed_patch
  from providers import get_provider_profile

  installed_patch.install()
  monkeypatch.setattr(
      installed_policy,
      "_POLICY",
      {**installed_policy._POLICY, "google_thinking_levels": levels},
  )
  requests = []

  def handle(request):
    requests.append(json.loads(request.content))
    return httpx.Response(
        200,
        request=request,
        json={
            "candidates": [{
                "content": {"parts": [{"text": "done"}]},
                "finishReason": "STOP",
            }]
        },
    )

  client = gemini.GeminiNativeClient(
      api_key="test-only",
      http_client=httpx.Client(transport=httpx.MockTransport(handle)),
  )
  kwargs = ChatCompletionsTransport().build_kwargs(
      model,
      [{"role": "user", "content": "Hello"}],
      provider_name="gemini",
      provider_profile=get_provider_profile("gemini"),
      reasoning_config=_config(effort),
  )
  client.chat.completions.create(**kwargs)
  generation = requests[0].get("generationConfig", {})
  if expected is None:
    assert "thinkingConfig" not in generation
  elif expected == "absent":
    assert generation["thinkingConfig"] == {"includeThoughts": True}
  else:
    assert generation["thinkingConfig"] == {
        "includeThoughts": True,
        "thinkingLevel": expected,
    }
