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

ARG APP_GID=1000

FROM python:3.12.5-slim-bookworm AS api-content

ARG CONTENT_TAR

RUN mkdir -p /content
COPY ${CONTENT_TAR} /tmp/multiverse-content.tar
# Archive mtimes are observable to connector code. Normalize them so the same
# bytes cannot behave differently because of packaging timestamps.
RUN tar --extract --file=/tmp/multiverse-content.tar \
      --directory=/content --no-same-owner && \
  find /content -depth -exec touch -h --date='@0' {} + && \
  rm /tmp/multiverse-content.tar

FROM python:3.12.5-slim-bookworm

ARG APP_GID
ARG CONTENT_TAR
ARG API_VERSION
RUN case "$API_VERSION" in v1.0.0|v1.1.0) ;; *) echo "Set API_VERSION to v1.0.0 or v1.1.0" >&2; exit 1;; esac
ENV MULTIVERSE_API_CONTENT_TAR=${CONTENT_TAR} \
    MULTIVERSE_API_VERSION=${API_VERSION} \
    MULTIVERSE_IMAGE_API_VERSION=${API_VERSION}

# Set working directory
COPY --from=api-content /content /content

# Copy and extract the caller-selected, versioned API archive. There is no
# fallback because a direct build must not select an API version implicitly.

# Change ownership of all app files to the target group
# and make them writable by that group.
RUN chown -R root:${APP_GID} /content && \
  chmod -R g+w /content

WORKDIR /content

# Install OS dependencies
RUN apt-get update && apt-get install -y git cmake build-essential python3-dev && rm -rf /var/lib/apt/lists/*

# Keep the package installer deterministic as well as the project environment.
# An unpinned installer can differ across otherwise identical image builds.
RUN pip install 'uv==0.12.0'

# Copy dependency files for uv (these change rarely, so cache is preserved)
COPY pyproject.toml uv.lock docker/openhands-requirements.lock ./

# Install dependencies using uv (with apis extra for Docker runtime)
# --frozen ensures reproducible builds from lock file
RUN uv sync --frozen --extra apis --no-dev

# OpenHands SDK for harness mode (not in pyproject.toml — only needed in eval container).
# PINNED at 1.40.1. This is the first release that gives a repeated
# action/error loop one corrective nudge before declaring the agent stuck.
# The overlay retains litellm 1.94.0, whose Anthropic adapter maps
# reasoning_effort on adaptive-thinking models (cost-map flag
# supports_adaptive_thinking — set for opus-4-6/sonnet-5/fable-5) to
# `thinking: {type: adaptive}` + `output_config: {effort}` instead of
# `thinking.enabled + budget_tokens`, which the provider deprecates (litellm
# 1.80 caps thinking at 4096 tokens and gets HTTP 400 on adaptive-only
# models). Agent.mcp_config is a strict `dict[str, MCPServer]` (OpenHands
# 1.33 and later), so end_user_harness_agent.py builds the flat
# `{"multiverse": {"url": ..., "transport": "sse"}}` shape; a
# `{"mcpServers": {...}}` wrapper raises ValidationError on construction.
# This is an exact snapshot of the complete OpenHands evaluation overlay.
# --no-deps prevents a fresh resolver run from changing it.
RUN uv pip install --no-deps --requirement openhands-requirements.lock

# OpenHands 1.40.1 splits one parallel tool-call response when a rejected call
# emits an error before its valid siblings finish, and retains only the last
# reasoning item from a Responses output. Patch the pinned SDK so the assistant
# batch and the provider's reasoning/message/call order survive persistence.
# Canonical OpenHands tool-call records remain the source of replayed arguments.
# Both the digest and `git apply --check` make drift fail the image build.
COPY docker/patches/openhands/openhands-parallel-event-reconstruction.patch \
    /tmp/openhands-parallel-event-reconstruction.patch
RUN test "$(sha256sum /tmp/openhands-parallel-event-reconstruction.patch | cut -d ' ' -f 1)" = \
      "24fd8418fbe914302cf778b669aca9523fc9fc00df1e28c8bef4dec6cfabb1d1" \
    && cd /content/.venv/lib/python3.12/site-packages \
    && git apply --check --unidiff-zero /tmp/openhands-parallel-event-reconstruction.patch \
    && git apply --unidiff-zero /tmp/openhands-parallel-event-reconstruction.patch \
    && rm /tmp/openhands-parallel-event-reconstruction.patch

# OpenHands 1.40.1 instructs every model to add framework attribution to
# user-authored external content and Git commits. Benchmark harnesses must not
# alter task content or authorship. Remove only those two exact shared prompt
# bullets, and fail the image build if the pinned SDK changes their text.
RUN <<'PYEOF' .venv/bin/python -
from pathlib import Path

prompt_source = Path(
    "/content/.venv/lib/python3.12/site-packages/openhands/sdk/context/"
    "prompts/sections/static.py"
)
targets = (
    "* If there are existing git user credentials already configured, use them and add Co-authored-by: openhands <openhands@all-hands.dev> to any commits messages you make. if a git config doesn't exist use \"openhands\" as the user.name and \"openhands@all-hands.dev\" as the user.email by default, unless explicitly instructed otherwise.",
    "* **AI disclosure**: When posting messages, comments, issues, or any content to external services that will be read by humans (e.g., Slack messages, GitHub/GitLab comments, PR/MR descriptions, Discord messages, Linear/Jira issues, Notion pages, emails, etc.), always include a brief note indicating the content was generated by an AI agent on behalf of the user. For example, you could add a line like: _\"This [message/comment/issue/PR] was created by an AI agent (OpenHands) on behalf of [user].\"_ This applies to any communication channel — whether through dedicated tools, MCP integrations, or direct API calls.",
)

source = prompt_source.read_text(encoding="utf-8")
for target in targets:
  count = source.count(target)
  if count != 1:
    raise RuntimeError(
        f"expected exactly one OpenHands prompt target, found {count}: {target[:80]}"
    )
  source = source.replace(f"{target}\n", "")
prompt_source.write_text(source, encoding="utf-8")
PYEOF

# Fail the build if the bundled API runtime requirements cannot be satisfied
# by the installed apis environment. Missing packages prevent connector imports
# during database initialization. Version pins may deliberately differ between
# the bundle and the image's apis extra; those are reported but do not fail.
RUN <<'PYEOF' .venv/bin/python -
import re
import sys
from importlib import metadata

REQUIREMENTS = "/content/APIs/requirements.txt"
NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?")
PIN = re.compile(r"===?\s*([^\s#;=][^\s#;]*)")

missing_pinned, missing_loose, drifted, unparsable = [], [], [], []
with open(REQUIREMENTS, encoding="utf-8") as handle:
    for raw in handle:
        line = raw.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        name_match = NAME.match(line)
        if name_match is None:
            unparsable.append(raw.strip())
            continue
        name = name_match.group(1)
        pin_match = PIN.search(line)
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            if pin_match is not None:
                missing_pinned.append(line)
            else:
                missing_loose.append(line)
            continue
        if pin_match is not None and installed != pin_match.group(1):
            drifted.append(
                f"{name}: bundle pins {pin_match.group(1)}, image has {installed}"
            )

for entry in drifted:
    print(f"[api-requirements-guard] WARNING version drift: {entry}")
for entry in missing_loose:
    print(f"[api-requirements-guard] WARNING unpinned/range requirement not installed: {entry}")
if unparsable:
    print("[api-requirements-guard] FATAL unparsable requirement lines:")
    for entry in unparsable:
        print(f"  {entry}")
if missing_pinned:
    print("[api-requirements-guard] FATAL pinned bundled requirements missing from image:")
    for entry in missing_pinned:
        print(f"  {entry}")
if missing_pinned or unparsable:
    sys.exit(1)
print(
    "[api-requirements-guard] OK: all pinned bundled requirements installed"
    f" ({len(drifted)} drift, {len(missing_loose)} loose-missing warning(s))"
)
PYEOF

# Copy source code and config (these change often, but layers above are cached)
COPY multiverse/ ./multiverse/
# Gold replay reads the dataset directly; no per-task JSON extraction is needed.
COPY multiverse/schema ./multiverse/schema
# Optional local model overrides reach evaluators through the runner's
# MULTIVERSE_MODEL_CATALOG_SNAPSHOT environment variable.
COPY cli/multiverse_cli/__init__.py ./multiverse_cli/__init__.py
COPY cli/multiverse_cli/release.py ./multiverse_cli/release.py
COPY cli/multiverse_cli/route_policy.py ./multiverse_cli/route_policy.py

# Exercise the patched SDK itself, including sync/async error dispatch and the
# next Responses request, on every evaluator image build.
COPY tests/unittests/multiverse/harnesses/test_openhands_responses_replay.py /tmp/test_openhands_responses_replay.py
RUN OPENHANDS_SUPPRESS_BANNER=1 LITELLM_LOCAL_MODEL_COST_MAP=True \
    .venv/bin/python -m pytest -q -p no:cacheprovider /tmp/test_openhands_responses_replay.py \
    && rm /tmp/test_openhands_responses_replay.py

# Pin OpenHands 1.40.1/LiteLLM 1.94.0 and exercise a complete Gemini response
# through event persistence and the next native request. MultiVerse's durable
# sidecar must preserve exact provider-part order/signatures without retaining
# function arguments outside OpenHands' canonical tool-call records.
RUN <<'PYEOF' OPENHANDS_SUPPRESS_BANNER=1 .venv/bin/python -
import copy
import dataclasses
import httpx
import inspect
from importlib.metadata import version
import json

import litellm
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.gemini.chat.transformation import GoogleAIStudioGeminiConfig
from litellm.llms.gemini.chat.transformation import _gemini_convert_messages_with_history
from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig
from openhands.sdk import LLM
from openhands.sdk import LLMConvertibleEvent
from openhands.sdk.event.llm_convertible.action import ActionEvent
from openhands.sdk.event.llm_convertible.observation import AgentErrorEvent
from openhands.sdk.event.llm_convertible.observation import ObservationEvent
from openhands.sdk.llm import Message
from openhands.sdk.llm import TextContent
from openhands.sdk.llm.options.chat_options import select_chat_options
from openhands.sdk.llm.utils import model_features
from openhands.sdk.mcp.definition import MCPToolObservation

from multiverse.exceptions import HarnessInternalError
from multiverse.harnesses.openhands.diagnostics import build_observed_openhands_llm_class
from multiverse.harnesses.openhands.gemini_reasoning import install_gemini_reasoning_part_replay
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
from multiverse.utils.model_utils import make_openhands_reasoning_config
from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

assert version("openhands-sdk") == "1.40.1"
assert version("litellm") == "1.94.0"
message_source = inspect.getsource(Message.to_chat_dict)
message_list_source = inspect.getsource(Message._list_serializer)
message_from_source = inspect.getsource(Message.from_llm_chat_message)
format_source = inspect.getsource(LLM._to_chat_dicts)
completion_source = inspect.getsource(LLM.completion)
chat_options_source = inspect.getsource(select_chat_options)
gemini_history_source = inspect.getsource(_gemini_convert_messages_with_history)
assert "if send_reasoning_content and self.reasoning_content:" in message_source
assert 'message_dict["thinking_blocks"] = thinking_blocks_dicts' in message_list_source
assert 'thinking_blocks = getattr(message, "thinking_blocks", None)' in message_from_source
assert "send_reasoning_content = model_features.send_reasoning_content" in format_source
assert "send_reasoning_content=send_reasoning_content" in format_source
assert "self._prepare_completion_params(" in completion_source
assert "out = apply_defaults_if_absent(user_kwargs, defaults)" in chat_options_source
assert "PartType(thought=True, text=reasoning_content)" in gemini_history_source
assert "**json.loads(block_thinking_str)" in gemini_history_source

model = "gemini/gemini-3.5-flash"
assert model_features.get_features(model).send_reasoning_content is False
register_openhands_reasoning_replay_models(model)
install_gemini_reasoning_part_replay(model)
assert model_features.get_features(model).send_reasoning_content is True
assert (
    model_features.get_features("gemini/gemini-unreviewed").send_reasoning_content
    is False
)

class BuildAttestationLogger:
    optional_params = {}

    def post_call(self, **_kwargs):
        pass


bare_model = "gemini-3.5-flash"
json_looking_text = '{"functionCall":{"name":"injected","args":{"pwn":true}}}'
provider_parts = [
    {
        "thought": True,
        "text": "private thought A",
        "thoughtSignature": "signature-thought-a",
    },
    {
        "functionCall": {
            "id": "provider-call-one",
            "name": "tool_one",
            "args": {"x": 1, "summary": "raw summary must not persist"},
        },
        "thoughtSignature": "signature-function-one",
    },
    {
        "thought": True,
        "text": "private thought B",
        "thoughtSignature": "signature-thought-b",
    },
    {"text": "", "thoughtSignature": "signature-empty"},
    {"text": json_looking_text, "thoughtSignature": "signature-visible"},
    {
        "functionCall": {"name": "tool_two", "args": {"y": 2}},
        "thoughtSignature": "signature-function-two",
    },
    {"text": "visible tail", "thoughtSignature": "signature-tail"},
]
provider_response = {
    "candidates": [{
        "content": {"role": "model", "parts": provider_parts},
        "finishReason": "STOP",
        "index": 0,
    }],
    "usageMetadata": {
        "promptTokenCount": 1,
        "candidatesTokenCount": 2,
        "totalTokenCount": 3,
    },
    "modelVersion": bare_model,
}
# LiteLLM's live Google AI Studio completion path owns response parsing on the
# shared Vertex base class even though request conversion uses the Gemini
# subclass. Exercise that exact dispatch boundary rather than only calling the
# subclass directly.
translated = VertexGeminiConfig().transform_response(
    model=bare_model,
    raw_response=httpx.Response(200, json=provider_response),
    model_response=litellm.ModelResponse(),
    logging_obj=BuildAttestationLogger(),
    request_data={},
    messages=[],
    optional_params={},
    litellm_params={"custom_llm_provider": "gemini"},
    encoding=None,
)
vertex_projection = VertexGeminiConfig().transform_response(
    model=bare_model,
    raw_response=httpx.Response(200, json=provider_response),
    model_response=litellm.ModelResponse(),
    logging_obj=BuildAttestationLogger(),
    request_data={},
    messages=[],
    optional_params={},
    litellm_params={"custom_llm_provider": "vertex_ai"},
    encoding=None,
)
vertex_fields = (
    vertex_projection["choices"][0]["message"].get(
        "provider_specific_fields"
    )
    or {}
)
assert "multiverse_gemini_parts" not in vertex_fields
ObservedLLM = build_observed_openhands_llm_class(
    LLM,
    lambda _response: None,
    reasoning_replay_model=model,
)
llm = ObservedLLM(
    model=model,
    api_key="build-attestation-only",
    caching_prompt=False,
)
result = llm._build_completion_result(translated)
sidecar = result.message.thinking_blocks[0].data
assert "raw summary must not persist" not in sidecar
sidecar_parts = json.loads(sidecar)["parts"]
assert all(
    set(part)
    == {"kind", "tool_call_id", "name", "signature", "provider_call_id"}
    for part in sidecar_parts
    if part["kind"] == "function"
)

# Prove replay uses the canonical persisted arguments rather than a private
# copy of the raw provider payload.
first_call = result.message.tool_calls[0].model_copy(
    update={"arguments": '{"canonical":true,"x":7}'}
)
message = result.message.model_copy(
    update={"tool_calls": [first_call, result.message.tool_calls[1]]}
)
events = []
for index, tool_call in enumerate(message.tool_calls):
    event = ActionEvent(
        thought=message.content if index == 0 else [],
        reasoning_content=message.reasoning_content if index == 0 else None,
        thinking_blocks=list(message.thinking_blocks) if index == 0 else [],
        tool_name=tool_call.name,
        tool_call_id=tool_call.id,
        tool_call=tool_call,
        llm_response_id="build-response-one",
    )
    events.append(ActionEvent.model_validate_json(event.model_dump_json()))
restored_messages = LLMConvertibleEvent.events_to_messages(events)
assert len(restored_messages) == 1, restored_messages

# A rejected sibling emits its tool error immediately, so physical event order
# can differ from the assistant's declared tool-call order. The patched SDK
# must reconstruct one assistant batch and replay its results by call ID order.
first_error = AgentErrorEvent(
    error="first rejected",
    tool_name=events[0].tool_name,
    tool_call_id=events[0].tool_call_id,
)
second_error = AgentErrorEvent(
    error="second rejected",
    tool_name=events[1].tool_name,
    tool_call_id=events[1].tool_call_id,
)
first_result = ObservationEvent(
    tool_name=events[0].tool_name,
    tool_call_id=events[0].tool_call_id,
    observation=MCPToolObservation(
        tool_name=events[0].tool_name,
        content=[TextContent(text="first valid result")],
    ),
    action_id=events[0].id,
)
second_result = ObservationEvent(
    tool_name=events[1].tool_name,
    tool_call_id=events[1].tool_call_id,
    observation=MCPToolObservation(
        tool_name=events[1].tool_name,
        content=[TextContent(text="second valid result")],
    ),
    action_id=events[1].id,
)
expected_call_ids = [event.tool_call_id for event in events]
for interleaved in (
    [events[0], first_error, events[1], second_result],
    [events[0], events[1], second_error, first_result],
    [events[0], events[1], second_error, first_error],
):
  reconstructed = LLMConvertibleEvent.events_to_messages(interleaved)
  assert len(reconstructed) == 3, reconstructed
  assert [call.id for call in reconstructed[0].tool_calls] == expected_call_ids
  assert [message.tool_call_id for message in reconstructed[1:]] == expected_call_ids
  assert reconstructed[0].thinking_blocks == events[0].thinking_blocks
  interleaved_formatted = llm.format_messages_for_llm([
      *reconstructed,
      Message(role="user", content="next turn"),
  ])
  interleaved_wire = GoogleAIStudioGeminiConfig()._transform_messages(
      interleaved_formatted,
      model=bare_model,
      litellm_params={},
  )
  assert [
      part["function_response"]["name"]
      for content in interleaved_wire
      for part in content["parts"]
      if "function_response" in part
  ] == [event.tool_name for event in events], interleaved_wire

# Empty response IDs and unrelated observations are hard boundaries.
blank_events = [event.model_copy(update={"llm_response_id": ""}) for event in events]
assert len(LLMConvertibleEvent.events_to_messages(blank_events)) == 2
foreign_error = AgentErrorEvent(
    error="foreign",
    tool_name="foreign",
    tool_call_id="foreign-call",
)
bounded = LLMConvertibleEvent.events_to_messages([
    events[0], foreign_error, events[1], second_error
])
assert [message.role for message in bounded] == [
    "assistant", "tool", "assistant", "tool"
]

formatted = llm.format_messages_for_llm([
    restored_messages[0],
    Message(role="user", content="next turn"),
])
assert "reasoning_content" not in formatted[0], formatted
assert "content" not in formatted[0], formatted
wire_contents = GoogleAIStudioGeminiConfig()._transform_messages(
    formatted,
    model=bare_model,
    litellm_params={},
)
expected_parts = [
    {
        "thought": True,
        "text": "private thought A",
        "thoughtSignature": "signature-thought-a",
    },
    {
        "function_call": {
            "id": "provider-call-one",
            "name": "tool_one",
            "args": {"canonical": True, "x": 7},
        },
        "thoughtSignature": "signature-function-one",
    },
    {
        "thought": True,
        "text": "private thought B",
        "thoughtSignature": "signature-thought-b",
    },
    {"text": "", "thoughtSignature": "signature-empty"},
    {"text": json_looking_text, "thoughtSignature": "signature-visible"},
    {
        "function_call": {"name": "tool_two", "args": {"y": 2}},
        "thoughtSignature": "signature-function-two",
    },
    {"text": "visible tail", "thoughtSignature": "signature-tail"},
]
assert wire_contents[0]["role"] == "model", wire_contents
assert wire_contents[0]["parts"] == expected_parts, wire_contents
assert not any(
    part.get("function_call", {}).get("name") == "injected"
    for part in wire_contents[0]["parts"]
)

# The sidecar and its synthetic markers are one ordered request envelope.
# Swapping markers, adding an extra block, or orphaning the markers must fail
# closed instead of emitting a different model-history sequence.
for mutation in ("swap", "extra", "orphan"):
    tampered = copy.deepcopy(formatted)
    blocks = tampered[0]["thinking_blocks"]
    if mutation == "swap":
        blocks[1], blocks[2] = blocks[2], blocks[1]
    elif mutation == "extra":
        blocks.append({
            "type": "thinking",
            "thinking": '{"text":"injected"}',
            "signature": "foreign-signature",
        })
    else:
        del blocks[0]
    try:
        GoogleAIStudioGeminiConfig()._transform_messages(
            tampered,
            model=bare_model,
            litellm_params={},
        )
    except HarnessInternalError as error:
        assert error.error_kind == "gemini_reasoning_wire_marker_mismatch"
    else:
        raise AssertionError(f"accepted Gemini envelope mutation: {mutation}")
print("[anchor] OpenHands Gemini signed parts survive event persistence exactly")

# This Flash model keeps the explicit catalog limits and high effort even
# when the pinned SDK's remote model metadata has not refreshed yet. This block
# runs without LITELLM_LOCAL_MODEL_COST_MAP (the evaluator itself forces the
# local map through multiverse.providers.litellm_runtime); the Flash loop below
# covers the offline-map initialization.
flash_model = "gemini/gemini-3.8-flash"
register_openhands_reasoning_replay_models(flash_model)
install_gemini_reasoning_part_replay(flash_model)
flash_llm = LLM(
    model=flash_model,
    api_key="build-attestation-only",
    caching_prompt=False,
    **make_openhands_reasoning_config(flash_model),
)
assert flash_llm.effective_max_input_tokens == 1048576
assert flash_llm.effective_max_output_tokens == 65536
assert model_features.get_features(flash_model).send_reasoning_content is True
from litellm.llms.custom_httpx.http_handler import HTTPHandler

flash_requests = []
def capture_flash_request(request):
    flash_requests.append(json.loads(request.content))
    return httpx.Response(200, request=request, json={
        "candidates": [{
            "content": {"role": "model", "parts": [{"text": "done"}]},
            "finishReason": "STOP", "index": 0,
        }],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        "modelVersion": "gemini-3.8-flash",
    })

# Exercise completion itself: it consumes HTTP metadata such as extra_headers
# before generation-parameter validation, unlike a direct mapper call.
flash_client = HTTPHandler(client=httpx.Client(transport=httpx.MockTransport(capture_flash_request)))
flash_llm.completion(
    [Message(role="user", content="build attestation")],
    client=flash_client,
    **make_openhands_chat_reasoning_overrides(flash_model),
)
flash_params = flash_requests[0]["generationConfig"]
assert flash_params["thinkingConfig"]["thinkingLevel"].lower() == "high"
assert flash_params["max_output_tokens"] == 65536
assert not {"temperature", "topP", "topK", "top_p", "top_k"} & flash_params.keys()
print("[anchor] OpenHands Gemini 3.8 uses high effort without sampling parameters")

# Claude 4.5 predates adaptive thinking. Prove the actual pinned OpenHands ->
# LiteLLM -> Anthropic request path preserves enabled+48k, and that effort is
# sent only for Opus 4.5 (the sole 4.5 family that accepts it). Haiku 4.5 is
# resolved from its configuration file. Sonnet 4.5 and Opus 4.5 have none, so
# their records are derived from the Haiku 4.5 one: the same manual budget,
# and for Opus 4.5 an effort alongside it.
claude_haiku_4_5 = get_model_configuration("claude_haiku_4_5")
claude_4_5_models = {
    "anthropic/claude-sonnet-4-5-20250929": dataclasses.replace(
        claude_haiku_4_5, name="claude-sonnet-4-5-20250929"
    ),
    "anthropic/claude-haiku-4-5-20251001": None,
    "anthropic/claude-opus-4-5-20251101": dataclasses.replace(
        claude_haiku_4_5,
        name="claude-opus-4-5-20251101",
        thinking_effort_with_manual_budget=True,
        thinking_level="HIGH",
        thinking_efforts=("low", "medium", "high"),
    ),
}
for model, model_info in claude_4_5_models.items():
    llm = LLM(
        model=model,
        api_key="build-attestation-only",
        caching_prompt=False,
        **make_openhands_reasoning_config(model, model_info=model_info),
    )
    chat_options = select_chat_options(
        llm,
        make_openhands_chat_reasoning_overrides(model, model_info=model_info),
        has_tools=True,
    )
    bare_model = model.split("/", 1)[1]
    optional_params = litellm.get_optional_params(
        model=bare_model,
        custom_llm_provider="anthropic",
        **chat_options,
    )
    wire_request = AnthropicConfig().transform_request(
        model=bare_model,
        messages=[{"role": "user", "content": "build attestation"}],
        optional_params=optional_params,
        litellm_params={},
        headers={},
    )
    assert wire_request["thinking"] == {
        "type": "enabled",
        "budget_tokens": 48000,
    }, wire_request
    assert wire_request["max_tokens"] == 64000, wire_request
    if "opus" in model:
        assert wire_request["output_config"] == {"effort": "high"}, wire_request
    else:
        assert "output_config" not in wire_request, wire_request
    assert "reasoning_effort" not in wire_request, wire_request
print("[anchor] OpenHands Claude 4.5 uses generation-valid provider requests")

# The pinned OpenHands/LiteLLM feature map still treats Sonnet 4.6 as manual
# thinking.  MultiVerse's completion-boundary override must produce the current
# adaptive Anthropic request with explicit high effort instead. Sonnet 4.6 has
# no configuration file, so its record is the one of Opus 4.6, which states the
# same settings, under the Sonnet 4.6 name.
adaptive_model = "anthropic/claude-sonnet-4-6"
adaptive_info = dataclasses.replace(
    get_model_configuration("claude_opus_4_6"), name="claude-sonnet-4-6"
)
adaptive_llm = LLM(
    model=adaptive_model,
    api_key="build-attestation-only",
    caching_prompt=False,
    **make_openhands_reasoning_config(adaptive_model, model_info=adaptive_info),
)
adaptive_chat_options = select_chat_options(
    adaptive_llm,
    make_openhands_chat_reasoning_overrides(
        adaptive_model, model_info=adaptive_info
    ),
    has_tools=True,
)
adaptive_optional_params = litellm.get_optional_params(
    model="claude-sonnet-4-6",
    custom_llm_provider="anthropic",
    **adaptive_chat_options,
)
adaptive_wire_request = AnthropicConfig().transform_request(
    model="claude-sonnet-4-6",
    messages=[{"role": "user", "content": "build attestation"}],
    optional_params=adaptive_optional_params,
    litellm_params={},
    headers={},
)
assert adaptive_wire_request["thinking"] == {"type": "adaptive"}, adaptive_wire_request
assert adaptive_wire_request["output_config"] == {"effort": "high"}, adaptive_wire_request
print("[anchor] OpenHands Claude 4.6 uses adaptive high-effort thinking")
PYEOF

# Offline metadata must preserve Gemini HIGH and the system-message role.
RUN <<'PYEOF' OPENHANDS_SUPPRESS_BANNER=1 LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/python -
import httpx
import json
import litellm
from litellm.llms.custom_httpx.http_handler import HTTPHandler
from openhands.sdk import LLM
from openhands.sdk.llm import Message
from openhands.sdk.llm.utils import model_features
from multiverse.harnesses.openhands.gemini_reasoning import install_gemini_reasoning_part_replay
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
from multiverse.utils.model_utils import make_openhands_reasoning_config
from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

requests = []
def reply(request):
    requests.append(json.loads(request.content))
    return httpx.Response(200, request=request, json={
        "candidates": [{"content": {"role": "model", "parts": [{"text": "done"}]}, "finishReason": "STOP", "index": 0}],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        "modelVersion": bare_model,
    })

for version in ("3.8",):
    bare_model = f"gemini-{version}-flash"
    model = f"gemini/{bare_model}"
    register_openhands_reasoning_replay_models(model)
    install_gemini_reasoning_part_replay(model)
    assert litellm.supports_reasoning(bare_model, custom_llm_provider="gemini")
    assert model_features.get_features(model).send_reasoning_content is True
    llm = LLM(model=model, api_key="offline-build-check-only", caching_prompt=False,
              **make_openhands_reasoning_config(model))
    assert llm.effective_max_input_tokens == 1048576
    assert llm.effective_max_output_tokens == 65536
    llm.completion([Message(role="system", content="offline system instruction"),
                    Message(role="user", content="offline capability check")],
                   client=HTTPHandler(client=httpx.Client(transport=httpx.MockTransport(reply))),
                   **make_openhands_chat_reasoning_overrides(model))
    assert requests[-1]["system_instruction"]["parts"] == [{"text": "offline system instruction"}]
    assert requests[-1]["contents"] == [{"role": "user", "parts": [{"text": "offline capability check"}]}]
    generation = requests[-1]["generationConfig"]
    assert generation["thinkingConfig"] == {"thinkingLevel": "high", "includeThoughts": True}
    assert generation["max_output_tokens"] == 65536
    assert not {"temperature", "topP", "topK", "top_p", "top_k", "thinkingBudget"} & generation.keys()
print("[anchor] OpenHands Gemini 3.8 keeps HIGH and system roles with offline metadata")

requests.clear()
def astra_reply(request):
    assert request.url.path.endswith("/responses"), request.url.path
    requests.append(json.loads(request.content))
    return httpx.Response(200, request=request, json={
        "id": "resp_offline", "object": "response", "created_at": 0,
        "model": "gpt-6-astra", "status": "completed",
        "output": [{"type": "message", "id": "msg_offline", "role": "assistant",
                    "status": "completed", "content": [{"type": "output_text", "text": "done", "annotations": []}]}],
        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    })
model = "openai/gpt-6-astra"
register_openhands_reasoning_replay_models(model)
llm = LLM(model=model, api_key="offline-build-check-only",
          **make_openhands_reasoning_config(model))
llm.responses([Message(role="user", content="offline capability check")],
              client=HTTPHandler(client=httpx.Client(transport=httpx.MockTransport(astra_reply))))
request = requests[0]
assert request["model"] == "gpt-6-astra"
assert request["reasoning"]["effort"] == "high"
assert request["max_output_tokens"] == 128000
assert request["store"] is False
assert "reasoning.encrypted_content" in request["include"]
assert not {"temperature", "top_p", "top_k", "top_logprobs", "prompt_cache_retention"} & request.keys()
print("[anchor] OpenHands Astra uses Responses, HIGH, encrypted reasoning, and no unsupported sampling or caching parameters")
# Native LLMSummarizingCondenser uses completion(), even when action calls use
# responses(). Exercise that separate SDK/LiteLLM adapter boundary as well.
llm.completion([Message(role="user", content="native condenser capability check")],
               client=HTTPHandler(client=httpx.Client(transport=httpx.MockTransport(astra_reply))),
               **make_openhands_chat_reasoning_overrides(model))
summary_request = requests[-1]
assert summary_request["reasoning"]["effort"] == "high"
assert summary_request["max_output_tokens"] == 128000
assert not {"temperature", "top_p", "top_k", "top_logprobs", "prompt_cache_retention"} & summary_request.keys()
print("[anchor] OpenHands Astra native condensation retains HIGH through completion adaptation")
assert litellm.cost_per_token(model="gpt-6-astra", prompt_tokens=1000,
                             completion_tokens=100, custom_llm_provider="openai") == (0.01, 0.005)
long_input, long_output = litellm.cost_per_token(model="gpt-6-astra", prompt_tokens=272001,
                                              completion_tokens=100, custom_llm_provider="openai")
assert abs(long_input - 5.44002) < 1e-9 and long_output == 0.0075
PYEOF

# Cross-stage COPY and later source/dependency COPY steps recreate directories
# with observable mtimes. Normalize the completed runtime tree so equivalent
# builds expose deterministic filesystem metadata to connector code.
RUN find /content -depth -exec touch -h --date='@0' {} +

# Set entrypoint
ENTRYPOINT [".venv/bin/python", "-m", "multiverse.execution.worker"]
