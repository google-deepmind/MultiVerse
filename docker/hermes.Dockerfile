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

FROM python:3.12.5-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
      git \
      curl \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Hermes at upstream commit 023149f6 with MCP and ACP support.
# This revision handles Gemini empty responses after large tool results and
# keeps bootstrap messages off protocol stdout. ACP uses JSON-RPC over stdio;
# stdout must remain reserved for protocol framing.
# Check transport behavior and MCP schema compatibility when upgrading.
# Install the complete dependency lock without resolving newer transitive
# packages, so the source revision and dependency environment stay aligned.
COPY docker/hermes-requirements.lock /tmp/hermes-requirements.lock
COPY docker/patches/hermes/hermes-pyjwt-pin.patch /tmp/hermes-pyjwt-pin.patch
# Keep the scored Hermes source revision. Its original PyJWT pin predates the security fixes.
RUN python -m pip install --no-cache-dir 'pip==26.2' \
    && git init -q /tmp/hermes-source \
    && git -C /tmp/hermes-source fetch --depth=1 https://github.com/NousResearch/hermes-agent.git 023149f665bc2dc87dc200a6d3ce6fb091a2076b \
    && git -C /tmp/hermes-source checkout -q --detach FETCH_HEAD \
    && test "$(git -C /tmp/hermes-source rev-parse HEAD)" = "023149f665bc2dc87dc200a6d3ce6fb091a2076b" \
    && git -C /tmp/hermes-source apply /tmp/hermes-pyjwt-pin.patch \
    && python -m pip install --no-cache-dir --no-deps \
      --requirement /tmp/hermes-requirements.lock '/tmp/hermes-source[mcp,acp]' \
    && python -m pip check \
    && rm -rf /tmp/hermes-source /tmp/hermes-pyjwt-pin.patch

# Hermes stores Responses reasoning, messages, and function calls in separate
# compatibility fields. Preserve each item's original output position so a
# later turn can replay the provider sequence exactly. The patch falls back to
# Hermes's grouped replay for a message that carries no output positions.
COPY docker/patches/hermes/hermes-responses-output-order.patch \
     /tmp/hermes-responses-output-order.patch
RUN test "$(sha256sum /tmp/hermes-responses-output-order.patch | cut -d ' ' -f 1)" = \
      "a1d9e34a514f41d3ab415fb89b83e20f6f0ae052ffc69c0b3d13d8e8239533af" \
    && cd /usr/local/lib/python3.12/site-packages \
    && git apply --check /tmp/hermes-responses-output-order.patch \
    && git apply /tmp/hermes-responses-output-order.patch \
    && rm /tmp/hermes-responses-output-order.patch

RUN <<'PYEOF' python3 -
from types import SimpleNamespace

from agent.chat_completion_helpers import build_assistant_message
from agent.codex_responses_adapter import _derive_responses_function_call_id
from agent.codex_responses_adapter import _deterministic_call_id
from agent.codex_responses_adapter import _split_responses_tool_id
from agent.transports.codex import ResponsesApiTransport


output = [
    SimpleNamespace(
        type="reasoning", id="rs_1", status="completed",
        encrypted_content="opaque-1", summary=[SimpleNamespace(text="first")],
        content=[],
    ),
    SimpleNamespace(
        type="message", id="msg_1", role="assistant", status="completed",
        phase="commentary",
        content=[SimpleNamespace(type="output_text", text="checking")],
    ),
    SimpleNamespace(
        type="reasoning", id="rs_2", status="completed",
        encrypted_content="opaque-2", summary=[SimpleNamespace(text="second")],
        content=[],
    ),
    SimpleNamespace(
        type="function_call", id="fc_1", call_id="call_1",
        status="completed", name="lookup", arguments='{"key":"A"}',
    ),
]
agent = SimpleNamespace(
    verbose_logging=False,
    reasoning_callback=None,
    stream_delta_callback=None,
    _stream_callback=None,
    _extract_reasoning=lambda response: response.reasoning,
    _strip_think_blocks=lambda text: text,
    _needs_thinking_reasoning_pad=lambda: False,
    _split_responses_tool_id=_split_responses_tool_id,
    _deterministic_call_id=_deterministic_call_id,
    _derive_responses_function_call_id=_derive_responses_function_call_id,
)
transport = ResponsesApiTransport()
response = transport.normalize_response(
    SimpleNamespace(status="completed", output=output)
)
message = build_assistant_message(agent, response, response.finish_reason)
replay = transport.convert_messages(
    [message], base_url="https://api.openai.com/v1"
)
assert [item["type"] for item in replay] == [
    "reasoning", "message", "reasoning", "function_call"
]
assert not any(key.startswith("_") for item in replay for key in item)

# Histories written before output positions existed retain Hermes's prior
# grouped replay behavior.
old_replay = transport.convert_messages([{
    "role": "assistant",
    "content": "checking",
    "codex_reasoning_items": [{
        "type": "reasoning", "encrypted_content": "opaque", "summary": [],
    }],
    "tool_calls": [{
        "id": "call_old", "call_id": "call_old", "type": "function",
        "function": {"name": "lookup", "arguments": "{}"},
    }],
}], base_url="https://api.openai.com/v1")
assert [item.get("type", item.get("role")) for item in old_replay] == [
    "reasoning", "assistant", "function_call"
]
print("[anchor] Hermes Responses output order survives persistence")
PYEOF

# Hermes's MCP tool handler converts transport failures into ordinary JSON
# strings. Add source-owned hooks only at final ownership branches: an open
# transport-backed circuit, a disconnected session, exhausted OAuth recovery,
# and an exception that remained after auth/session recovery attempts. Also
# route successful session-expiry recovery through Hermes's normal reset
# helper so the trusted provenance is cleared with the upstream breaker. MCP
# `isError` results and argument/schema validation do not pass through these
# hooks. The imported patch is copied below and is a no-op outside Tool
# World's bound terminal-sideband turn. Strict one-shot anchors make upstream
# drift fail the image build instead of silently restoring text-only error
# classification.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/tools/mcp_tool.py"
)
text = p.read_text()
replacements = [
    (
        '''            if age < _CIRCUIT_BREAKER_COOLDOWN_SEC:
                remaining = max(1, int(_CIRCUIT_BREAKER_COOLDOWN_SEC - age))
                return json.dumps({
''',
        '''            if age < _CIRCUIT_BREAKER_COOLDOWN_SEC:
                remaining = max(1, int(_CIRCUIT_BREAKER_COOLDOWN_SEC - age))
                from multiverse_hermes_patches import mcp_transport_outcome
                mcp_transport_outcome.capture_circuit_breaker(
                    server_name, _CIRCUIT_BREAKER_THRESHOLD
                )
                return json.dumps({
''',
        "MCP circuit-breaker terminal branch",
    ),
    (
        '''        if not server or not server.session:
            _bump_server_error(server_name)
            return json.dumps({
''',
        '''        if not server or not server.session:
            from multiverse_hermes_patches import mcp_transport_outcome
            mcp_transport_outcome.capture_disconnected(server_name)
            _bump_server_error(server_name)
            return json.dumps({
''',
        "MCP disconnected terminal branch",
    ),
    (
        '''            _bump_server_error(server_name)
            logger.error(
                "MCP tool %s/%s call failed: %s",
''',
        '''            from multiverse_hermes_patches import mcp_transport_outcome
            failure_kind = mcp_transport_outcome.capture_exception(
                server_name, exc
            )
            if failure_kind in {"timeout", "connection"}:
                mcp_transport_outcome.request_transport_reset(
                    server_name, server, _mcp_loop
                )
            _bump_server_error(server_name)
            logger.error(
                "MCP tool %s/%s call failed: %s",
''',
        "MCP final exception-to-JSON branch",
    ),
    (
        '''    # No recovery available, or retry also failed: surface a structured
    # needs_reauth error. Bumps the circuit breaker so the model stops
    # retrying the tool.
    _bump_server_error(server_name)
''',
        '''    # No recovery available, or retry also failed: surface a structured
    # needs_reauth error. Bumps the circuit breaker so the model stops
    # retrying the tool.
    from multiverse_hermes_patches import mcp_transport_outcome
    mcp_transport_outcome.capture_auth_failure(server_name)
    _bump_server_error(server_name)
''',
        "MCP exhausted OAuth-recovery branch",
    ),
    (
        '''                _server_error_counts[server_name] = 0
                return result
        except (json.JSONDecodeError, TypeError):
            _server_error_counts[server_name] = 0
            return result
''',
        '''                _reset_server_error(server_name)
                return result
        except (json.JSONDecodeError, TypeError):
            _reset_server_error(server_name)
            return result
''',
        "MCP session-expiry successful reset branches",
    ),
]
for old, new, label in replacements:
    assert text.count(old) == 1, (
        f"Hermes {label} anchor changed; review the pinned MCP handler before"
        " updating this patch"
    )
    text = text.replace(old, new, 1)
p.write_text(text)
compile(text, str(p), "exec")
print("[anchor] Hermes MCP terminal branches emit typed evidence")
PYEOF

# Record MultiVerse MCP calls at Hermes's true final common dispatch seam.
# Sequential calls enter handle_function_call directly; concurrent calls enter
# it through AIAgent._invoke_tool. The first anchor captures provider arguments
# before Hermes's schema coercion, while the second writes immediately after
# all bridge/policy/edit rejections and before either registry.dispatch branch.
# Strict one-shot anchors make a pinned-source change fail the image build.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/model_tools.py"
)
text = p.read_text()
replacements = [
    (
        '''    # Coerce string arguments to their schema-declared types (e.g. "42"→42)
    function_args = coerce_tool_args(function_name, function_args)
''',
        '''    _multiverse_source_args_sha256 = None
    if function_name.startswith("mcp_multiverse_"):
        from multiverse_hermes_patches import dispatch_admission
        _multiverse_source_args_sha256 = (
            dispatch_admission.canonical_args_sha256(function_args)
        )

    # Coerce string arguments to their schema-declared types (e.g. "42"→42)
    function_args = coerce_tool_args(function_name, function_args)
''',
        "pre-coercion MultiVerse argument digest",
    ),
    (
        '''        # Notify the read-loop tracker when a non-read/search tool runs,
''',
        '''        if function_name.startswith("mcp_multiverse_"):
            from multiverse_hermes_patches import dispatch_admission
            dispatch_admission.write_dispatch_admission(
                function_name,
                function_args,
                source_args_sha256=_multiverse_source_args_sha256,
                tool_call_id=tool_call_id,
                session_id=session_id,
            )

        # Notify the read-loop tracker when a non-read/search tool runs,
''',
        "final MultiVerse dispatch admission",
    ),
]
for old, new, label in replacements:
    assert text.count(old) == 1, (
        f"Hermes {label} anchor changed; review model_tools.handle_function_call"
    )
    text = text.replace(old, new, 1)
p.write_text(text)
compile(text, str(p), "exec")
print("[anchor] Hermes MultiVerse final dispatch admission installed")
PYEOF

# Hermes's ACP adapter loads agent.max_turns from config.yaml but, at the
# pinned upstream revision, does not pass it into AIAgent.  The agent therefore
# silently uses its constructor default (90) even when the profile requests a
# different limit.  Wire the documented config value through at the ownership
# boundary.  Keep this as a strict, one-shot source patch: an upstream change
# must fail the image build and be reviewed instead of silently leaving the
# benchmark with another hidden harness-specific limit.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/acp_adapter/session.py"
)
old = '''        kwargs = {
            "platform": "acp",
            "enabled_toolsets": _expand_acp_enabled_toolsets(
                ["hermes-acp"],
                mcp_server_names=configured_mcp_servers,
            ),
            "quiet_mode": True,
            "session_id": session_id,
            "session_db": self._get_db(),
            "model": model or default_model,
        }
'''
new = '''        max_turns = (config.get("agent") or {}).get("max_turns")
        kwargs = {
            "platform": "acp",
            "enabled_toolsets": _expand_acp_enabled_toolsets(
                ["hermes-acp"],
                mcp_server_names=configured_mcp_servers,
            ),
            "quiet_mode": True,
            "session_id": session_id,
            "session_db": self._get_db(),
            "model": model or default_model,
            "max_iterations": int(max_turns),
        }
'''
text = p.read_text()
assert text.count(old) == 1, (
    "Hermes ACP agent-construction anchor changed; review whether upstream now"
    " forwards agent.max_turns before updating this patch"
)
p.write_text(text.replace(old, new, 1))
compile(p.read_text(), str(p), "exec")
print("[anchor] Hermes ACP forwards agent.max_turns to AIAgent")
PYEOF

# Route regional OpenAI hostnames to the Responses API alongside api.openai.com.
# Use a heredoc so Docker parses the multiline Python as one RUN instruction.
RUN <<'PYEOF' python3 -
import pathlib
p = pathlib.Path('/usr/local/lib/python3.12/site-packages/hermes_cli/runtime_provider.py')
old = 'if hostname == "api.openai.com":'
new = 'if hostname == "api.openai.com" or hostname.endswith(".api.openai.com"):'
text = p.read_text()
assert old in text, 'Pattern not found - hermes version may have changed'
p.write_text(text.replace(old, new, 1))
PYEOF

# The max-iteration summary path calls provider SDKs directly and then catches
# every exception, returning harness-authored prose that is indistinguishable
# from a model response. Re-raise at the pinned helper boundary so Tool
# World's structured AIAgent wrapper can classify provider exceptions and
# leave internal bugs unresolved. This strict one-shot anchor must fail on an
# upstream source change rather than silently restoring the prose blind spot.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/chat_completion_helpers.py"
)
old = '''    except Exception as e:
        logger.warning(f"Failed to get summary response: {e}")
        final_response = f"I reached the maximum iterations ({agent.max_iterations}) but couldn't summarize. Error: {str(e)}"
'''
new = '''    except Exception:
        raise
'''
text = p.read_text()
assert text.count(old) == 1, (
    "Hermes max-iteration summary error anchor changed; review the new"
    " terminal-failure behavior before updating this patch"
)
text = text.replace(old, new, 1)

provider_calls = [
    (
        '''            summary_response = agent._run_codex_stream(codex_kwargs)
''',
        '''            from multiverse_hermes_patches import terminal_outcome
            summary_response = terminal_outcome.invoke_captured_agent_provider_call(
                agent, agent._run_codex_stream, codex_kwargs
            )
''',
        "Codex initial",
    ),
    (
        '''                retry_response = agent._run_codex_stream(codex_kwargs)
''',
        '''                from multiverse_hermes_patches import terminal_outcome
                retry_response = terminal_outcome.invoke_captured_agent_provider_call(
                    agent, agent._run_codex_stream, codex_kwargs
                )
''',
        "Codex retry",
    ),
    (
        '''                summary_response = agent._anthropic_messages_create(_ant_kw)
''',
        '''                from multiverse_hermes_patches import terminal_outcome
                summary_response = terminal_outcome.invoke_captured_agent_provider_call(
                    agent, agent._anthropic_messages_create, _ant_kw
                )
''',
        "Anthropic initial",
    ),
    (
        '''                retry_response = agent._anthropic_messages_create(_ant_kw2)
''',
        '''                from multiverse_hermes_patches import terminal_outcome
                retry_response = terminal_outcome.invoke_captured_agent_provider_call(
                    agent, agent._anthropic_messages_create, _ant_kw2
                )
''',
        "Anthropic retry",
    ),
    (
        '''                summary_response = agent._ensure_primary_openai_client(reason="iteration_limit_summary").chat.completions.create(**summary_kwargs)
''',
        '''                _summary_create = agent._ensure_primary_openai_client(
                    reason="iteration_limit_summary"
                ).chat.completions.create
                from multiverse_hermes_patches import terminal_outcome
                summary_response = terminal_outcome.invoke_captured_agent_provider_call(
                    agent, _summary_create, **summary_kwargs
                )
''',
        "OpenAI initial",
    ),
    (
        '''                summary_response = agent._ensure_primary_openai_client(reason="iteration_limit_summary_retry").chat.completions.create(**summary_kwargs)
''',
        '''                _summary_create = agent._ensure_primary_openai_client(
                    reason="iteration_limit_summary_retry"
                ).chat.completions.create
                from multiverse_hermes_patches import terminal_outcome
                summary_response = terminal_outcome.invoke_captured_agent_provider_call(
                    agent, _summary_create, **summary_kwargs
                )
''',
        "OpenAI retry",
    ),
]
for call_old, call_new, label in provider_calls:
    assert text.count(call_old) == 1, (
        f"Hermes max-iteration {label} call anchor changed; review the"
        " provider ownership boundary before updating this patch"
    )
    text = text.replace(call_old, call_new, 1)

p.write_text(text)
compile(p.read_text(), str(p), "exec")
print("[anchor] Hermes max-iteration provider calls are typed and bounded")
PYEOF

# Hermes 0.15.1's chat-completions streaming aggregator retains the flattened
# reasoning text but drops ``delta.reasoning_details`` entirely when it builds
# the synthetic final message.  OpenRouter requires the complete ordered
# reasoning-details sequence to be replayed on later tool turns; losing it can
# leave GPT-OSS able to call tools but unable to resume the Harmony response's
# final channel.  Preserve every provider-owned detail object in arrival order
# without interpreting, merging, or rewriting opaque fields.  Keep the patch
# strict against the pinned upstream source so a future aggregator change must
# be reviewed rather than silently restoring the loss.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/chat_completion_helpers.py"
)
text = p.read_text()

old_state = '''        reasoning_parts: list = []
        usage_obj = None
'''
new_state = '''        reasoning_parts: list = []
        reasoning_details_parts: list = []
        usage_obj = None
'''
assert text.count(old_state) == 1, (
    "Hermes streaming reasoning state anchor changed; review upstream"
    " reasoning-details aggregation before updating this patch"
)
text = text.replace(old_state, new_state, 1)

old_delta = '''            if reasoning_text:
                reasoning_parts.append(reasoning_text)
                _fire_first_delta()
                agent._fire_reasoning_delta(reasoning_text)

            # Accumulate text content — fire callback only when no tool calls
'''
new_delta = '''            if reasoning_text:
                reasoning_parts.append(reasoning_text)
                _fire_first_delta()
                agent._fire_reasoning_delta(reasoning_text)

            # OpenRouter streams provider-owned reasoning blocks alongside
            # the flattened reasoning text. Preserve the complete sequence in
            # arrival order; signatures and encrypted data are opaque and
            # must not be merged or reconstructed by the harness.
            reasoning_details = getattr(delta, "reasoning_details", None)
            if reasoning_details is None and hasattr(delta, "model_extra"):
                reasoning_details = (
                    getattr(delta, "model_extra", None) or {}
                ).get("reasoning_details")
            if isinstance(reasoning_details, list):
                reasoning_details_parts.extend(reasoning_details)

            # Accumulate text content — fire callback only when no tool calls
'''
assert text.count(old_delta) == 1, (
    "Hermes streaming reasoning delta anchor changed; review upstream"
    " reasoning-details aggregation before updating this patch"
)
text = text.replace(old_delta, new_delta, 1)

old_message = '''        mock_message = SimpleNamespace(
            role=role,
            content=full_content,
            tool_calls=mock_tool_calls,
            reasoning_content=full_reasoning,
        )
'''
new_message = '''        mock_message = SimpleNamespace(
            role=role,
            content=full_content,
            tool_calls=mock_tool_calls,
            reasoning_content=full_reasoning,
            reasoning_details=reasoning_details_parts or None,
        )
'''
assert text.count(old_message) == 1, (
    "Hermes streaming message anchor changed; review upstream"
    " reasoning-details aggregation before updating this patch"
)
text = text.replace(old_message, new_message, 1)

p.write_text(text)
compile(p.read_text(), str(p), "exec")
print("[anchor] Hermes streaming reasoning_details preserved in order")
PYEOF

# Pinned Hermes retries an unknown model-selected tool name three times, then
# returns a distinct partial result. Upstream leaves ``turn_exit_reason``
# unset on that exact branch, which makes the otherwise source-owned model
# failure indistinguishable from an internal early return. Add a typed reason
# at the branch that owns the retry counter. MultiVerse never classifies the
# human-readable ``error`` field.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/conversation_loop.py"
)
text = p.read_text()
old = '''                        return {
                            "final_response": None,
                            "messages": messages,
                            "api_calls": api_call_count,
                            "completed": False,
                            "partial": True,
                            "error": f"Model generated invalid tool call: {invalid_preview}"
                        }
'''
new = '''                        return {
                            "final_response": None,
                            "messages": messages,
                            "api_calls": api_call_count,
                            "completed": False,
                            "partial": True,
                            "turn_exit_reason": "invalid_tool_call_retries_exhausted",
                            "error": f"Model generated invalid tool call: {invalid_preview}"
                        }
'''
assert text.count(old) == 1, (
    "Hermes invalid-tool retry-exhaustion anchor changed; review the pinned"
    " conversation loop before updating this patch"
)
text = text.replace(old, new, 1)
p.write_text(text)
compile(text, str(p), "exec")
print("[anchor] Hermes invalid-tool exhaustion has a typed model outcome")
PYEOF

# A completed provider response with neither user-visible content nor a tool
# call must terminate without changing the model trajectory. Pinned Hermes
# normally fabricates continuation messages and spends more provider calls
# trying to recover it. Remove that recovery policy at the source boundary:
# plain-empty and reasoning-only responses immediately use the existing
# "(empty)" path. The exact bound provider finish reason later distinguishes a
# normal empty stop (malformed model output) from a provider policy block.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/conversation_loop.py"
)
text = p.read_text()

start_marker = (
    "                    # ── Post-tool-call empty response nudge ───────────\n"
)
end_marker = '''                    final_response = "(empty)"
                    break
'''
assert text.count(start_marker) == 1, (
    "Hermes actionless-response recovery start anchor changed; review the"
    " pinned conversation loop before updating this patch"
)
start = text.index(start_marker)
end = text.index(end_marker, start) + len(end_marker)
old_recovery = text[start:end]
for required in (
    "_empty_recovery_synthetic",
    "_thinking_prefill_retries < 2",
    "_empty_content_retries < 3",
    "_try_activate_fallback()",
    '_turn_exit_reason = "empty_response_exhausted"',
):
    assert required in old_recovery, (
        "Hermes actionless-response recovery shape changed; missing "
        + required
    )

replacement = '''                    # MultiVerse policy: a completed response with no visible
                    # content and no tool call terminates immediately. Do not
                    # synthesize turns, retry it, or switch providers. The
                    # terminal sideband uses the exact provider-attempt reason
                    # to separate a normal empty stop from a policy block.
                    agent._clear_status_buffer()
                    _turn_exit_reason = "actionless_model_response"
                    reasoning_text = agent._extract_reasoning(assistant_message)
                    agent._drop_trailing_empty_response_scaffolding(messages)
                    assistant_msg = agent._build_assistant_message(
                        assistant_message, finish_reason
                    )
                    assistant_msg["content"] = "(empty)"
                    assistant_msg["_empty_terminal_sentinel"] = True
                    messages.append(assistant_msg)

                    if reasoning_text:
                        logger.warning(
                            "Model completed with reasoning but no visible "
                            "content or tool call"
                        )
                    else:
                        logger.warning(
                            "Model completed with no visible content or tool "
                            "call"
                        )
                    final_response = "(empty)"
                    break
'''
text = text[:start] + replacement + text[end:]
assert "_empty_recovery_synthetic" not in text[start:start + len(replacement)]
p.write_text(text)
compile(p.read_text(), str(p), "exec")
print("[anchor] Hermes actionless responses terminate without recovery")
PYEOF

# Bind MultiVerse's terminal record to the exact provider attempt that caused
# the pinned conversation loop to finish. The ordinal is process-private and
# is removed again by terminal_outcome before run_conversation returns to
# Hermes. Local failures deliberately leave the binding unset; an earlier
# provider event must never be guessed from list position.
RUN <<'PYEOF' python3 -
import pathlib
import re

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/conversation_loop.py"
)
text = p.read_text()

old = '''    _turn_exit_reason = "unknown"  # Diagnostic: why the loop ended
'''
new = '''    _turn_exit_reason = "unknown"  # Diagnostic: why the loop ended
    _multiverse_current_provider_attempt_ordinal = None
    _multiverse_terminal_provider_attempt_ordinal = None

    def _multiverse_take_provider_attempt_ordinal(attribute_name):
        value = getattr(agent, attribute_name, None)
        try:
            delattr(agent, attribute_name)
        except AttributeError:
            pass
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value
'''
assert text.count(old) == 1, "Hermes terminal-attempt initializer anchor changed"
text = text.replace(old, new, 1)

old = '''                if _use_streaming:
                    response = agent._interruptible_streaming_api_call(
                        api_kwargs, on_first_delta=_stop_spinner
                    )
                else:
                    response = agent._interruptible_api_call(api_kwargs)
<MULTIVERSE_PROVIDER_BLANK>
                api_duration = time.time() - api_start_time
'''.replace("<MULTIVERSE_PROVIDER_BLANK>", "                ")
new = '''                _multiverse_current_provider_attempt_ordinal = None
                if _use_streaming:
                    response = agent._interruptible_streaming_api_call(
                        api_kwargs, on_first_delta=_stop_spinner
                    )
                else:
                    response = agent._interruptible_api_call(api_kwargs)
                _multiverse_current_provider_attempt_ordinal = (
                    _multiverse_take_provider_attempt_ordinal(
                        "_multiverse_provider_attempt_ordinal"
                    )
                )

                api_duration = time.time() - api_start_time
'''
assert text.count(old) == 1, "Hermes provider-response binding anchor changed"
text = text.replace(old, new, 1)

old = '''            except Exception as api_error:
                # Stop spinner silently — retry status is buffered and
'''
new = '''            except Exception as api_error:
                _multiverse_current_provider_attempt_ordinal = (
                    _multiverse_take_provider_attempt_ordinal(
                        "_multiverse_provider_attempt_ordinal"
                    )
                )
                # Stop spinner silently — retry status is buffered and
'''
assert text.count(old) == 1, "Hermes provider-error binding anchor changed"
text = text.replace(old, new, 1)

old = '''                        return {
                            "messages": messages,
                            "completed": False,
                            "api_calls": api_call_count,
                            "error": f"Invalid API response after {max_retries} retries: {_failure_hint}",
                            "failed": True  # Mark as failure for filtering
                        }
'''
new = '''                        return {
                            "messages": messages,
                            "completed": False,
                            "api_calls": api_call_count,
                            "error": f"Invalid API response after {max_retries} retries: {_failure_hint}",
                            "failed": True,  # Mark as failure for filtering
                            "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
                        }
'''
assert text.count(old) == 1, "Hermes invalid-response terminal anchor changed"
text = text.replace(old, new, 1)

old = '''                    return {
                        "final_response": _final_response,
                        "messages": messages,
                        "api_calls": api_call_count,
                        "completed": False,
                        "failed": True,
                        "error": _final_summary,
                    }
'''
new = '''                    return {
                        "final_response": _final_response,
                        "messages": messages,
                        "api_calls": api_call_count,
                        "completed": False,
                        "failed": True,
                        "error": _final_summary,
                        "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
                    }
'''
assert text.count(old) == 1, "Hermes exhausted-provider terminal anchor changed"
text = text.replace(old, new, 1)

old = '''        if response is None:
            _turn_exit_reason = "all_retries_exhausted_no_response"
'''
new = '''        if response is None:
            _turn_exit_reason = "all_retries_exhausted_no_response"
            _multiverse_terminal_provider_attempt_ordinal = (
                _multiverse_current_provider_attempt_ordinal
            )
'''
assert text.count(old) == 1, "Hermes retry-exhaustion binding anchor changed"
text = text.replace(old, new, 1)

old = '''                            "partial": True,
                            "turn_exit_reason": "invalid_tool_call_retries_exhausted",
                            "error": f"Model generated invalid tool call: {invalid_preview}"
'''
new = '''                            "partial": True,
                            "turn_exit_reason": "invalid_tool_call_retries_exhausted",
                            "error": f"Model generated invalid tool call: {invalid_preview}",
                            "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
'''
assert text.count(old) == 1, "Hermes invalid-tool terminal binding anchor changed"
text = text.replace(old, new, 1)

old = '''                    _turn_exit_reason = "actionless_model_response"
                    reasoning_text = agent._extract_reasoning(assistant_message)
'''
new = '''                    _turn_exit_reason = "actionless_model_response"
                    _multiverse_terminal_provider_attempt_ordinal = (
                        _multiverse_current_provider_attempt_ordinal
                    )
                    reasoning_text = agent._extract_reasoning(assistant_message)
'''
assert text.count(old) == 1, "Hermes actionless terminal binding anchor changed"
text = text.replace(old, new, 1)

old = '''                _turn_exit_reason = f"text_response(finish_reason={finish_reason})"
                if not agent.quiet_mode:
'''
new = '''                _turn_exit_reason = f"text_response(finish_reason={finish_reason})"
                _multiverse_terminal_provider_attempt_ordinal = (
                    _multiverse_current_provider_attempt_ordinal
                )
                if not agent.quiet_mode:
'''
assert text.count(old) == 1, "Hermes text terminal binding anchor changed"
text = text.replace(old, new, 1)

old = '''        final_response = agent._handle_max_iterations(messages, api_call_count)

        # If running as a kanban worker, signal the dispatcher that the
'''
new = '''        final_response = agent._handle_max_iterations(messages, api_call_count)
        _multiverse_terminal_provider_attempt_ordinal = (
            _multiverse_take_provider_attempt_ordinal(
                "_multiverse_direct_provider_attempt_ordinal"
            )
        )

        # If running as a kanban worker, signal the dispatcher that the
'''
assert text.count(old) == 1, "Hermes max-summary binding anchor changed"
text = text.replace(old, new, 1)

# These terminal returns are provider-produced but intentionally remain
# unresolved by MultiVerse's finite classification table (length, incomplete,
# and provider-error shapes). They still carry the exact attempt ordinal so a
# stale earlier attempt can never be substituted as their cause.
terminal_field_anchors = [
    (
        '''                            "error": _exhaust_error,
''',
        '''                            "error": _exhaust_error,
                            "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
''',
        "thinking exhaustion",
    ),
    (
        '''                                "error": "Response remained truncated after 3 continuation attempts",
''',
        '''                                "error": "Response remained truncated after 3 continuation attempts",
                                "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
''',
        "text truncation",
    ),
    (
        '''                                ),
                            }

                    # If we have prior messages, roll back to last complete state
''',
        '''                                ),
                                "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
                            }

                    # If we have prior messages, roll back to last complete state
''',
        "tool-call stream truncation",
    ),
    (
        '''                            "error": "Response truncated due to output length limit"
                        }
''',
        '''                            "error": "Response truncated due to output length limit",
                            "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
                        }
''',
        "rolled-back truncation",
    ),
    (
        '''                            "error": "First response truncated due to output length limit"
                        }
''',
        '''                            "error": "First response truncated due to output length limit",
                            "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
                        }
''',
        "first-response truncation",
    ),
    (
        '''                            "error": f"content_policy_blocked: {_summary}",
''',
        '''                            "error": f"content_policy_blocked: {_summary}",
                            "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
''',
        "provider policy exception",
    ),
    (
        '''                        "error": str(api_error),
                    }
''',
        '''                        "error": str(api_error),
                        "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
                    }
''',
        "nonretryable provider error",
    ),
    (
        '''                        "error": "Incomplete REASONING_SCRATCHPAD after 2 retries"
''',
        '''                        "error": "Incomplete REASONING_SCRATCHPAD after 2 retries",
                        "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
''',
        "incomplete scratchpad",
    ),
    (
        '''                    "error": "Codex response remained incomplete after 3 continuation attempts",
''',
        '''                    "error": "Codex response remained incomplete after 3 continuation attempts",
                    "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
''',
        "Codex incomplete response",
    ),
    (
        '''                            "error": "Response truncated due to output length limit",
                        }
''',
        '''                            "error": "Response truncated due to output length limit",
                            "_multiverse_terminal_provider_attempt_ordinal": _multiverse_current_provider_attempt_ordinal,
                        }
''',
        "invalid tool JSON truncation",
    ),
]
for field_old, field_new, label in terminal_field_anchors:
    assert text.count(field_old) == 1, (
        f"Hermes {label} terminal binding anchor changed"
    )
    text = text.replace(field_old, field_new, 1)

for reason in ("partial_stream_recovery", "fallback_prior_turn_content"):
    reason_old = f'                        _turn_exit_reason = "{reason}"\n'
    reason_new = (
        reason_old
        + "                        _multiverse_terminal_provider_attempt_ordinal = (\n"
        + "                            _multiverse_current_provider_attempt_ordinal\n"
        + "                        )\n"
    )
    assert text.count(reason_old) == 1, (
        f"Hermes {reason} terminal binding anchor changed"
    )
    text = text.replace(reason_old, reason_new, 1)

# Context-compression exhaustion is a failed turn, not a partial model
# response. When it follows a provider call, retain that exact attempt so a
# machine context code can win and an untyped provider error stays unresolved.
compression_flags = re.compile(
    r'(?P<indent> +)"partial": True,\n'
    r'(?P=indent)"failed": True,\n'
    r'(?P=indent)"compression_exhausted": True,'
)
assert len(compression_flags.findall(text)) == 5, (
    "Hermes compression-exhaustion flags changed"
)
text = compression_flags.sub(
    lambda match: (
        f'{match.group("indent")}"partial": False,\n'
        f'{match.group("indent")}"failed": True,\n'
        f'{match.group("indent")}"compression_exhausted": True,\n'
        f'{match.group("indent")}'
        '"_multiverse_terminal_provider_attempt_ordinal": '
        "_multiverse_current_provider_attempt_ordinal,"
    ),
    text,
)

old = '''        "turn_exit_reason": _turn_exit_reason,
        "failed": failed,
'''
new = '''        "turn_exit_reason": _turn_exit_reason,
        "_multiverse_terminal_provider_attempt_ordinal": _multiverse_terminal_provider_attempt_ordinal,
        "failed": failed,
'''
assert text.count(old) == 1, "Hermes final result binding anchor changed"
text = text.replace(old, new, 1)

p.write_text(text)
compile(text, str(p), "exec")
print("[anchor] Hermes terminal returns bind the exact provider attempt")
PYEOF

# Hermes's empty-response cleanup is invoked from three exit-path layers: the
# terminal branch, the common post-loop path, and _persist_session. Upstream's
# helper is not idempotent: after removing a flagged synthetic message, each
# invocation also removes one completed assistant(tool_calls)+tool-result turn.
# A failed turn with three cleanup calls therefore loses three trusted tool
# turns from state.db, making /turn_log impossible to reconcile with Tool
# World's call log. Synthetic recovery entries are explicitly marked; remove
# only those entries. Completed tool calls/results are audit evidence and must
# remain byte-for-byte intact no matter how often cleanup is invoked. This also
# agrees with pinned Hermes's repair_message_sequence contract: a completed
# assistant(tool_calls)+tool sequence followed by a new user turn is valid and
# must not be rewound.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path("/usr/local/lib/python3.12/site-packages/run_agent.py")
text = p.read_text()

old_cleanup = '''    def _drop_trailing_empty_response_scaffolding(self, messages: List[Dict]) -> None:
        """Remove private empty-response retry/failure scaffolding from transcript tails.

        Also rewinds past any trailing tool-result / assistant(tool_calls) pair
        that the failed iteration left hanging. Without this, the tail ends at
        a raw ``tool`` message and the next user turn lands as
        ``...tool, user, user`` — a protocol-invalid sequence that most
        providers silently reject (returns empty content), causing the
        empty-retry loop to fire forever. See #<TBD>.
        """
        # Pass 1: strip the flagged scaffolding messages themselves.
        dropped_scaffolding = False
        while (
            messages
            and isinstance(messages[-1], dict)
            and (
                messages[-1].get("_empty_recovery_synthetic")
                or messages[-1].get("_empty_terminal_sentinel")
            )
        ):
            messages.pop()
            dropped_scaffolding = True

        # Pass 2: if we stripped scaffolding, rewind through any trailing
        # tool-result messages plus the assistant(tool_calls) message that
        # produced them. This preserves role alternation so the next user
        # message follows a user or assistant message, not an orphan tool
        # result. Only runs when scaffolding was actually present — normal
        # conversation tails (real tool loops mid-progress) are untouched.
        if not dropped_scaffolding:
            return

        # Drop any trailing tool-result messages
        while (
            messages
            and isinstance(messages[-1], dict)
            and messages[-1].get("role") == "tool"
        ):
            messages.pop()

        # Drop the assistant message that issued the tool calls, if the tail
        # now ends in an assistant-with-tool_calls (the pair that owned the
        # just-popped tool results). Without this, the tail is
        # ``assistant(tool_calls=...)`` with no tool answers, which some
        # providers also reject.
        if (
            messages
            and isinstance(messages[-1], dict)
            and messages[-1].get("role") == "assistant"
            and messages[-1].get("tool_calls")
        ):
            messages.pop()
'''
new_cleanup = '''    def _drop_trailing_empty_response_scaffolding(self, messages: List[Dict]) -> None:
        """Remove only explicitly marked empty-response scaffolding.

        Completed assistant tool calls and their tool results are immutable
        audit evidence, not recovery scaffolding. Keeping this operation
        limited to marked tail entries also makes repeated exit-path cleanup
        naturally idempotent.
        """
        while (
            messages
            and isinstance(messages[-1], dict)
            and (
                messages[-1].get("_empty_recovery_synthetic")
                or messages[-1].get("_empty_terminal_sentinel")
            )
        ):
            messages.pop()
'''
assert text.count(old_cleanup) == 1, (
    "Hermes empty-response cleanup anchor changed; review upstream cleanup"
    " semantics before updating the audit-preserving patch"
)
text = text.replace(old_cleanup, new_cleanup, 1)
p.write_text(text)
compile(p.read_text(), str(p), "exec")
print("[anchor] Hermes empty-response cleanup preserves completed tool turns")
PYEOF

# Run the idempotence contract against the patched pinned AIAgent method. Test
# both recovery-nudge and terminal-sentinel tails, including a parallel tool
# batch. One, two, and three cleanup invocations must produce the same exact
# transcript and retain both completed tool results.
RUN <<'PYEOF' python3 -
import copy

from agent.agent_runtime_helpers import repair_message_sequence
from run_agent import AIAgent


completed = [
    {"role": "user", "content": "task"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "first", "arguments": "{}"},
            },
            {
                "id": "call-2",
                "type": "function",
                "function": {"name": "second", "arguments": "{}"},
            },
        ],
    },
    {
        "role": "tool",
        "tool_call_id": "call-1",
        "name": "first",
        "content": "first trusted result",
    },
    {
        "role": "tool",
        "tool_call_id": "call-2",
        "name": "second",
        "content": "second trusted result",
    },
]
recovery_tail = [
    {
        "role": "assistant",
        "content": "(empty)",
        "_empty_recovery_synthetic": True,
    },
    {
        "role": "user",
        "content": "continue",
        "_empty_recovery_synthetic": True,
    },
]
terminal_tail = [
    {
        "role": "assistant",
        "content": "(empty)",
        "_empty_terminal_sentinel": True,
    }
]

for tail in (recovery_tail, terminal_tail):
    for repetitions in (1, 2, 3):
        candidate = copy.deepcopy(completed + tail)
        for _ in range(repetitions):
            AIAgent._drop_trailing_empty_response_scaffolding(None, candidate)
        assert candidate == completed, (repetitions, candidate)

unchanged = copy.deepcopy(completed)
for _ in range(3):
    AIAgent._drop_trailing_empty_response_scaffolding(None, unchanged)
assert unchanged == completed

# The pinned runtime deliberately accepts a completed tool batch followed by a
# new user turn. Prove cleanup did not manufacture something the runtime repair
# layer would subsequently alter or reject.
completed_then_user = copy.deepcopy(
    completed + [{"role": "user", "content": "next turn"}]
)
expected_completed_then_user = copy.deepcopy(completed_then_user)
assert repair_message_sequence(None, completed_then_user) == 0
assert completed_then_user == expected_completed_then_user
print("[anchor] Hermes cleanup is idempotent and retains parallel tool evidence")
PYEOF

# Exercise the patched control flow against the actual pinned Hermes runtime.
# The rule is intentionally model-independent: reasoning-only and plain-empty
# completed responses terminate after exactly one provider response, while a
# visible response is unchanged. After a genuine tool call, the actionless
# follow-up terminates without a synthetic turn and the completed tool evidence
# remains in the persisted transcript.
RUN <<'PYEOF' python3 -
import copy
from types import SimpleNamespace
from unittest.mock import Mock

from agent.conversation_loop import run_conversation
from run_agent import AIAgent


def fake_response(
    *, content="", tool_calls=None, reasoning_content=None, details=None
):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=content,
                    tool_calls=tool_calls or [],
                    reasoning=None,
                    reasoning_content=reasoning_content,
                    reasoning_details=details,
                ),
                finish_reason="tool_calls" if tool_calls else "stop",
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=10,
            total_tokens=110,
        ),
        model="vendor/model",
    )


def make_agent(responses):
    requests = []
    response_iterator = iter(responses)
    agent = AIAgent(
        base_url="https://example.invalid/v1",
        api_key="build-attestation-only",
        provider="openrouter",
        api_mode="chat_completions",
        model="vendor/model",
        max_iterations=8,
        enabled_toolsets=[],
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
    )
    agent.client = Mock()
    agent.tools = []

    def fake_api_call(api_kwargs):
        requests.append(copy.deepcopy(api_kwargs["messages"]))
        try:
            return next(response_iterator)
        except StopIteration as exc:
            raise AssertionError(
                "actionless response triggered another provider call"
            ) from exc

    agent._interruptible_api_call = fake_api_call
    return agent, requests


for terminal_response in (
    fake_response(),
    fake_response(
        reasoning_content="private thought",
        details=[
            {"type": "reasoning.text", "text": "private thought"},
            {"type": "reasoning.encrypted", "data": "opaque"},
        ],
    ),
    fake_response(content="<think>private thought</think>"),
):
    agent, requests = make_agent([terminal_response])
    result = run_conversation(
        agent, "Answer once.", task_id="actionless-model-response-probe"
    )
    assert len(requests) == 1, requests
    assert result["api_calls"] == 1, result
    assert result["final_response"] == "(empty)", result
    assert result["turn_exit_reason"] == "actionless_model_response", result
    assert not any(
        message.get("_empty_recovery_synthetic")
        for message in result["messages"]
    ), result["messages"]

agent, requests = make_agent([fake_response(content="Visible answer.")])
result = run_conversation(
    agent, "Answer once.", task_id="visible-model-response-control"
)
assert len(requests) == 1, requests
assert result["api_calls"] == 1, result
assert result["final_response"] == "Visible answer.", result
assert result["turn_exit_reason"] == "text_response(finish_reason=stop)", result

tool_call = SimpleNamespace(
    id="call-1",
    function=SimpleNamespace(name="demo", arguments="{}"),
    extra_content=None,
)
agent, requests = make_agent([
    fake_response(tool_calls=[tool_call]),
    fake_response(
        reasoning_content="private post-tool thought",
        details=[
            {
                "type": "reasoning.text",
                "text": "private post-tool thought",
            }
        ],
    ),
])
agent.valid_tool_names = {"demo"}


def fake_execute_tool_calls(_response, messages, *_args):
    messages.append({
        "role": "tool",
        "tool_call_id": "call-1",
        "name": "demo",
        "content": "trusted result",
    })


agent._execute_tool_calls = fake_execute_tool_calls
result = run_conversation(
    agent, "Use the tool.", task_id="post-tool-actionless-probe"
)
assert len(requests) == 2, requests
assert result["api_calls"] == 2, result
assert result["turn_exit_reason"] == "actionless_model_response", result
assert not any(
    message.get("_empty_recovery_synthetic")
    for message in result["messages"]
), result["messages"]
persisted_tool_turns = [
    message
    for message in result["messages"]
    if message.get("role") == "assistant" and message.get("tool_calls")
]
persisted_tool_results = [
    message
    for message in result["messages"]
    if message.get("role") == "tool"
]
assert len(persisted_tool_turns) == 1, result["messages"]
assert len(persisted_tool_results) == 1, result["messages"]
assert persisted_tool_results[0]["content"] == "trusted result"
print("[anchor] Hermes actionless responses are terminal and model-independent")
PYEOF

# Hermes normally treats foreground `skill_manage(create)` calls as
# user-directed and therefore does not register them as curator candidates.
# In MultiVerse's explicitly self-improving mode, however, the benchmark agent
# itself owns those foreground calls. Register only successful creates while
# HERMES_SELF_IMPROVING=1; mutating an existing manual skill must not opt it in.
# For those SI-owned skills only, bind the parsed YAML name and Hermes's raw
# candidate-parser name to the requested directory name so discovery,
# telemetry, and curator identity cannot diverge. Ordinary/manual skills keep
# upstream's YAML behavior, including valid quoting and comments. Keep this as
# a strict pinned source patch: upstream drift must fail the build for review.
RUN <<'PYEOF' python3 -
import pathlib

p = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/tools/skill_manager_tool.py"
)
text = p.read_text()

old_signature = '''def _validate_frontmatter(content: str) -> Optional[str]:
'''
new_signature = '''def _multiverse_si_enabled() -> bool:
    return is_truthy_value(
        os.environ.get("HERMES_SELF_IMPROVING"), default=False
    )


def _multiverse_is_si_curator_managed(name: str) -> bool:
    if not _multiverse_si_enabled():
        return False
    from tools import skill_usage

    record = skill_usage.load_usage().get(name)
    return isinstance(record, dict) and (
        record.get("created_by") == "agent"
        or record.get("agent_created") is True
    )


def _multiverse_candidate_parser_name(skill_md: Path) -> str:
    # Use the exact parser that list_agent_created_skill_names() uses. A
    # duplicate YAML parser here could accept a skill the curator cannot find.
    from tools import skill_usage

    return skill_usage._read_skill_name(
        skill_md, fallback=skill_md.parent.name
    )


def _multiverse_managed_candidate_visible(name: str, skill_md: Path) -> bool:
    from tools import skill_usage

    return (
        _multiverse_candidate_parser_name(skill_md) == name
        and _multiverse_is_si_curator_managed(name)
        and name in skill_usage.list_agent_created_skill_names()
    )


def _validate_frontmatter(
    content: str, expected_name: Optional[str] = None
) -> Optional[str]:
'''
assert text.count(old_signature) == 1, (
    "Hermes skill frontmatter validator signature changed; review its"
    " compatibility and identity checks before updating this patch"
)
text = text.replace(old_signature, new_signature, 1)

old_name_validation = '''    if "name" not in parsed:
        return "Frontmatter must include 'name' field."
    if "description" not in parsed:
'''
new_name_validation = '''    if "name" not in parsed:
        return "Frontmatter must include 'name' field."
    if expected_name is not None and (
        type(parsed["name"]) is not str
        or parsed["name"] != expected_name
    ):
        return (
            "Frontmatter 'name' must exactly match the requested skill name "
            f"({expected_name!r})."
        )
    if "description" not in parsed:
'''
assert text.count(old_name_validation) == 1, (
    "Hermes skill frontmatter name anchor changed; review its parsed YAML"
    " contract before updating this patch"
)
text = text.replace(old_name_validation, new_name_validation, 1)

old_create_validation = '''def _create_skill(name: str, content: str, category: str = None) -> Dict[str, Any]:
    """Create a new user skill with SKILL.md content."""
    # Validate name
    err = _validate_name(name)
    if err:
        return {"success": False, "error": err}

    err = _validate_category(category)
    if err:
        return {"success": False, "error": err}

    # Validate content
    err = _validate_frontmatter(content)
'''
new_create_validation = '''def _create_skill(name: str, content: str, category: str = None) -> Dict[str, Any]:
    """Create a new user skill with SKILL.md content."""
    # Validate name
    err = _validate_name(name)
    if err:
        return {"success": False, "error": err}

    err = _validate_category(category)
    if err:
        return {"success": False, "error": err}

    # Validate content. MultiVerse owns identity only for SI-created skills;
    # ordinary foreground creates retain upstream's permissive YAML behavior.
    bind_curator_identity = _multiverse_si_enabled()
    err = _validate_frontmatter(
        content, expected_name=name if bind_curator_identity else None
    )
'''
assert text.count(old_create_validation) == 1, (
    "Hermes skill create validator anchor changed; review how the requested"
    " name is bound to SKILL.md before updating this patch"
)
text = text.replace(old_create_validation, new_create_validation, 1)

old_edit_validation = '''def _edit_skill(name: str, content: str) -> Dict[str, Any]:
    """Replace the SKILL.md of any existing skill (full rewrite)."""
    err = _validate_frontmatter(content)
'''
new_edit_validation = '''def _edit_skill(name: str, content: str) -> Dict[str, Any]:
    """Replace the SKILL.md of any existing skill (full rewrite)."""
    bind_curator_identity = _multiverse_is_si_curator_managed(name)
    err = _validate_frontmatter(
        content, expected_name=name if bind_curator_identity else None
    )
'''
assert text.count(old_edit_validation) == 1, (
    "Hermes skill edit validator anchor changed; review how the requested"
    " name is bound to SKILL.md before updating this patch"
)
text = text.replace(old_edit_validation, new_edit_validation, 1)

old_edit_identity_boundary = '''    # Security scan — roll back on block
    scan_error = _security_scan_skill(existing["path"])
    if scan_error:
        if original_content is not None:
            _atomic_write_text(skill_md, original_content)
        return {"success": False, "error": scan_error}

    return {
        "success": True,
        "message": f"Skill '{name}' updated.",
'''
new_edit_identity_boundary = '''    # Security scan — roll back on block
    scan_error = _security_scan_skill(existing["path"])
    if scan_error:
        if original_content is not None:
            _atomic_write_text(skill_md, original_content)
        return {"success": False, "error": scan_error}

    if bind_curator_identity and not _multiverse_managed_candidate_visible(
        name, skill_md
    ):
        if original_content is not None:
            _atomic_write_text(skill_md, original_content)
        return {
            "success": False,
            "error": (
                "Updated SKILL.md would make this curator-managed skill "
                "invisible to Hermes's candidate parser; edit was rolled back."
            ),
        }

    return {
        "success": True,
        "message": f"Skill '{name}' updated.",
'''
assert text.count(old_edit_identity_boundary) == 1, (
    "Hermes skill edit persistence anchor changed; review how curator-managed"
    " identity can be checked and rolled back before updating this patch"
)
text = text.replace(
    old_edit_identity_boundary, new_edit_identity_boundary, 1
)

old_patch_validation = '''    # If patching SKILL.md, validate frontmatter is still intact
    if not file_path:
        err = _validate_frontmatter(new_content)
'''
new_patch_validation = '''    # If patching SKILL.md, validate frontmatter is still intact
    if not file_path:
        bind_curator_identity = _multiverse_is_si_curator_managed(name)
        err = _validate_frontmatter(
            new_content, expected_name=name if bind_curator_identity else None
        )
'''
assert text.count(old_patch_validation) == 1, (
    "Hermes SKILL.md patch validator anchor changed; review how the requested"
    " name is bound to frontmatter before updating this patch"
)
text = text.replace(old_patch_validation, new_patch_validation, 1)

old_patch_identity_boundary = '''    # Security scan — roll back on block
    scan_error = _security_scan_skill(skill_dir)
    if scan_error:
        _atomic_write_text(target, original_content)
        return {"success": False, "error": scan_error}

    return {
        "success": True,
        "message": f"Patched {'SKILL.md' if not file_path else file_path} in skill '{name}' ({match_count} replacement{'s' if match_count > 1 else ''}).",
'''
new_patch_identity_boundary = '''    # Security scan — roll back on block
    scan_error = _security_scan_skill(skill_dir)
    if scan_error:
        _atomic_write_text(target, original_content)
        return {"success": False, "error": scan_error}

    if (
        not file_path
        and bind_curator_identity
        and not _multiverse_managed_candidate_visible(name, target)
    ):
        _atomic_write_text(target, original_content)
        return {
            "success": False,
            "error": (
                "Patched SKILL.md would make this curator-managed skill "
                "invisible to Hermes's candidate parser; patch was rolled back."
            ),
        }

    return {
        "success": True,
        "message": f"Patched {'SKILL.md' if not file_path else file_path} in skill '{name}' ({match_count} replacement{'s' if match_count > 1 else ''}).",
'''
assert text.count(old_patch_identity_boundary) == 1, (
    "Hermes skill patch persistence anchor changed; review how curator-managed"
    " identity can be checked and rolled back before updating this patch"
)
text = text.replace(
    old_patch_identity_boundary, new_patch_identity_boundary, 1
)

old_create_provenance_boundary = '''    # Security scan — roll back on block
    scan_error = _security_scan_skill(skill_dir)
    if scan_error:
        shutil.rmtree(skill_dir, ignore_errors=True)
        return {"success": False, "error": scan_error}

    result = {
'''
new_create_provenance_boundary = '''    # Security scan — roll back on block
    scan_error = _security_scan_skill(skill_dir)
    if scan_error:
        shutil.rmtree(skill_dir, ignore_errors=True)
        return {"success": False, "error": scan_error}

    # In MultiVerse's self-improving mode this foreground create belongs to
    # the benchmark agent, not the user. Do not report success until Hermes's
    # durable curator record and candidate enumeration both agree. Upstream's
    # usage writer is best-effort, so the postcondition is authoritative.
    if bind_curator_identity:
        usage_api = None
        try:
            from tools import skill_usage as usage_api

            if _multiverse_candidate_parser_name(skill_md) != name:
                raise RuntimeError(
                    "created skill name is not stable under the curator's "
                    "candidate parser"
                )
            usage_api.mark_agent_created(name)
            record = usage_api.load_usage().get(name)
            curator_managed = isinstance(record, dict) and (
                record.get("created_by") == "agent"
                or record.get("agent_created") is True
            )
            if (
                not curator_managed
                or name not in usage_api.list_agent_created_skill_names()
            ):
                raise RuntimeError(
                    "created skill was not durably registered for curation"
                )
        except Exception:
            # Creation and provenance are one outcome in SI mode. Remove both
            # sides on any failed postcondition rather than leaving an
            # apparently successful skill that the final curator cannot see.
            try:
                shutil.rmtree(skill_dir)
            except OSError:
                pass
            try:
                if usage_api is None:
                    from tools import skill_usage as usage_api
                usage_api.forget(name)
            except Exception:
                pass
            rollback_complete = not skill_dir.exists()
            try:
                rollback_complete = (
                    rollback_complete
                    and name not in usage_api.load_usage()
                )
            except Exception:
                rollback_complete = False
            suffix = (
                ""
                if rollback_complete
                else " Rollback could not be fully verified."
            )
            return {
                "success": False,
                "error": (
                    "Self-improving skill provenance could not be persisted; "
                    "creation was rolled back." + suffix
                ),
            }

    result = {
'''
assert text.count(old_create_provenance_boundary) == 1, (
    "Hermes successful skill-create boundary changed; review where provenance"
    " can be persisted and rolled back before updating this patch"
)
text = text.replace(
    old_create_provenance_boundary, new_create_provenance_boundary, 1
)

marker = "\n_multiverse_skill_identity_and_provenance_installed = True\n"
assert marker not in text
text += marker
compile(text, str(p), "exec")
p.write_text(text)
print("[anchor] Hermes self-improving skill identity and provenance enforced")
PYEOF

# Exercise the patched source against a fresh private Hermes home during the
# build. This proves ownership is transferred only by SI creates, ordinary and
# preseeded manual skills retain upstream YAML semantics, SI-managed identity
# cannot drift out of the exact curator candidate parser, and a swallowed
# usage-write failure cannot return a successful orphaned skill.
RUN <<'PYEOF' python3 -
import json
import os
import tempfile


def document(name, body="attestation instructions"):
    return (
        "---\n"
        f"name: {name}\n"
        "description: MultiVerse image attestation skill.\n"
        "---\n\n"
        f"{body}\n"
    )


with tempfile.TemporaryDirectory(prefix="multiverse-hermes-skill-attestation-") as td:
    old_home = os.environ.get("HERMES_HOME")
    old_si = os.environ.get("HERMES_SELF_IMPROVING")
    os.environ["HERMES_HOME"] = td
    try:
        from tools import skill_manager_tool
        from tools import skill_usage

        assert getattr(
            skill_manager_tool,
            "_multiverse_skill_identity_and_provenance_installed",
            False,
        )

        def manage(**kwargs):
            result = json.loads(skill_manager_tool.skill_manage(**kwargs))
            assert isinstance(result, dict)
            return result

        def record(name):
            return skill_usage.load_usage().get(name)

        def managed(name):
            item = record(name)
            return isinstance(item, dict) and (
                item.get("created_by") == "agent"
                or item.get("agent_created") is True
            )

        def assert_managed(name, patch_count):
            assert managed(name), record(name)
            found = skill_manager_tool._find_skill(name)
            assert found is not None
            assert (
                skill_usage._read_skill_name(
                    found["path"] / "SKILL.md",
                    fallback=found["path"].name,
                )
                == name
            )
            assert name in skill_usage.list_agent_created_skill_names()
            assert record(name).get("patch_count") == patch_count, record(name)

        manual = "multiverse-build-attestation-manual"
        os.environ["HERMES_SELF_IMPROVING"] = "0"
        result = manage(
            action="create", name=manual, content=document(manual)
        )
        assert result.get("success") is True, result
        assert not managed(manual)
        assert manual not in skill_usage.list_agent_created_skill_names()
        result = manage(
            action="edit",
            name=manual,
            content=document(manual, "manual edit"),
        )
        assert result.get("success") is True, result
        assert not managed(manual)
        assert manual not in skill_usage.list_agent_created_skill_names()

        commented = "multiverse-build-attestation-commented-manual"
        commented_document = document(commented).replace(
            f"name: {commented}", f"name: {commented} # valid YAML comment"
        )
        result = manage(
            action="create", name=commented, content=commented_document
        )
        assert result.get("success") is True, result
        assert not managed(commented)

        agent = "multiverse-build-attestation-agent"
        os.environ["HERMES_SELF_IMPROVING"] = "1"

        # A manual/preseeded skill does not become curator-owned merely because
        # an SI run edits it. Upstream permits its YAML name to differ from the
        # directory/action name, and MultiVerse must not globally tighten that.
        result = manage(
            action="edit",
            name=manual,
            content=document("different-manual-name", "SI manual edit"),
        )
        assert result.get("success") is True, result
        result = manage(
            action="patch",
            name=manual,
            old_string="name: different-manual-name",
            new_string="name: different-manual-name # valid YAML comment",
        )
        assert result.get("success") is True, result
        assert not managed(manual)
        assert manual not in skill_usage.list_agent_created_skill_names()

        result = manage(action="create", name=agent, content=document(agent))
        assert result.get("success") is True, result
        assert_managed(agent, 0)

        result = manage(
            action="edit", name=agent, content=document("different-name")
        )
        assert result.get("success") is False, result
        assert_managed(agent, 0)
        result = manage(
            action="patch",
            name=agent,
            old_string=f"name: {agent}",
            new_string="name: different-name",
        )
        assert result.get("success") is False, result
        assert_managed(agent, 0)

        result = manage(
            action="edit",
            name=agent,
            content=document(agent, "agent edit"),
        )
        assert result.get("success") is True, result
        assert_managed(agent, 1)
        result = manage(
            action="write_file",
            name=agent,
            file_path="references/probe.txt",
            file_content="before",
        )
        assert result.get("success") is True, result
        assert_managed(agent, 2)
        result = manage(
            action="patch",
            name=agent,
            file_path="references/probe.txt",
            old_string="before",
            new_string="after",
        )
        assert result.get("success") is True, result
        assert_managed(agent, 3)
        result = manage(
            action="remove_file",
            name=agent,
            file_path="references/probe.txt",
        )
        assert result.get("success") is True, result
        assert_managed(agent, 4)

        mismatched = "multiverse-build-attestation-mismatched"
        result = manage(
            action="create",
            name=mismatched,
            content=document("different-name"),
        )
        assert result.get("success") is False, result
        assert skill_manager_tool._find_skill(mismatched) is None
        inline_comment = "multiverse-build-attestation-inline-comment"
        result = manage(
            action="create",
            name=inline_comment,
            content=document(inline_comment).replace(
                f"name: {inline_comment}",
                f"name: {inline_comment} # parser drift",
            ),
        )
        assert result.get("success") is False, result
        assert skill_manager_tool._find_skill(inline_comment) is None

        result = manage(action="delete", name=manual)
        assert result.get("success") is True, result
        assert manual not in skill_usage.load_usage()
        result = manage(action="delete", name=commented)
        assert result.get("success") is True, result

        result = manage(action="delete", name=agent)
        assert result.get("success") is True, result
        assert agent not in skill_usage.load_usage()
        assert agent not in skill_usage.list_agent_created_skill_names()

        failed = "multiverse-build-attestation-failed-provenance"
        original_save_usage = skill_usage.save_usage
        skill_usage.save_usage = lambda _data: None
        try:
            result = manage(
                action="create", name=failed, content=document(failed)
            )
        finally:
            skill_usage.save_usage = original_save_usage
        assert result.get("success") is False, result
        assert skill_manager_tool._find_skill(failed) is None
        assert failed not in skill_usage.list_agent_created_skill_names()
    finally:
        if old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = old_home
        if old_si is None:
            os.environ.pop("HERMES_SELF_IMPROVING", None)
        else:
            os.environ["HERMES_SELF_IMPROVING"] = old_si

print("[anchor] Hermes skill provenance behavior passes in a fresh home")
PYEOF

# Upstream `hermes curator run --sync` exits zero even when its review LLM
# fails. Two upstream behaviors compound: the curator catches the provider
# failure so it can attempt its best-effort state/report telemetry, then
# hermes_cli.main throws
# away the integer returned by the subcommand handler. Preserve the useful
# finalization, expose its structured result to the synchronous CLI, validate
# the conversation outcome fields, and raise a curator-only SystemExit after
# those finalization attempts. The bridge can then trust the child return code;
# no prose phrase is granted failure authority. This attests process/LLM
# completion only, not durability of upstream's best-effort report writes.
RUN <<'PYEOF' python3 -
import pathlib

agent_path = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/curator.py"
)
agent_text = agent_path.read_text()

old_health = '''        final = ""
        if isinstance(conv_result, dict):
            final = str(conv_result.get("final_response") or "").strip()
        result_meta["final"] = final
'''
new_health = '''        if not isinstance(conv_result, dict):
            raise RuntimeError("curator conversation result was not a mapping")
        if (
            conv_result.get("completed") is not True
            or conv_result.get("failed") is not False
            or conv_result.get("interrupted") is not False
            or conv_result.get("turn_exit_reason")
            != "text_response(finish_reason=stop)"
        ):
            raise RuntimeError(
                "curator conversation did not complete successfully "
                f"(completed={conv_result.get('completed')!r}, "
                f"failed={conv_result.get('failed')!r}, "
                f"interrupted={conv_result.get('interrupted')!r}, "
                f"turn_exit_reason={conv_result.get('turn_exit_reason')!r})"
            )
        final = str(conv_result.get("final_response") or "").strip()
        if not final:
            raise RuntimeError(
                "curator conversation completed without a final response"
            )
        result_meta["final"] = final
'''
assert agent_text.count(old_health) == 1, (
    "Hermes curator conversation-result anchor changed; review its structured"
    " completion contract before updating this patch"
)
agent_text = agent_text.replace(old_health, new_health, 1)

old_finalization = '''        if on_summary:
            try:
                on_summary(f"curator: {final_summary}")
            except Exception:
                pass

    if synchronous:
        _llm_pass()
    else:
        t = threading.Thread(target=_llm_pass, daemon=True, name="curator-review")
        t.start()

    return {
        "started_at": start.isoformat(),
        "auto_transitions": counts,
        "summary_so_far": auto_summary,
    }
'''
new_finalization = '''        if on_summary:
            try:
                on_summary(f"curator: {final_summary}")
            except Exception:
                pass

        # Return only after upstream's best-effort state/report finalization
        # attempts. The synchronous CLI uses this structured field to choose
        # its exit code; it does not attest report durability.
        return llm_meta

    if synchronous:
        llm_review = _llm_pass()
    else:
        t = threading.Thread(target=_llm_pass, daemon=True, name="curator-review")
        t.start()
        llm_review = None

    return {
        "started_at": start.isoformat(),
        "auto_transitions": counts,
        "summary_so_far": auto_summary,
        "llm_review": llm_review,
    }
'''
assert agent_text.count(old_finalization) == 1, (
    "Hermes curator finalization anchor changed; review when state/report"
    " persistence completes before updating this patch"
)
agent_text = agent_text.replace(old_finalization, new_finalization, 1)
marker = "\n_multiverse_structured_curator_review_installed = True\n"
assert marker not in agent_text
agent_text += marker
compile(agent_text, str(agent_path), "exec")
agent_path.write_text(agent_text)

cli_path = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/hermes_cli/curator.py"
)
cli_text = cli_path.read_text()
old_disabled = '''    if not curator.is_enabled():
        print("curator: disabled via config; enable with `curator.enabled: true`")
        return 1
'''
new_disabled = '''    if not curator.is_enabled():
        print("curator: disabled via config; enable with `curator.enabled: true`")
        raise SystemExit(1)
'''
assert cli_text.count(old_disabled) == 1, (
    "Hermes curator disabled-run anchor changed; review its process exit"
    " semantics before updating this patch"
)
cli_text = cli_text.replace(old_disabled, new_disabled, 1)

old_success = '''    return 0


def _cmd_pause(args) -> int:
'''
new_success = '''    if synchronous:
        llm_review = result.get("llm_review")
        if (
            not isinstance(llm_review, dict)
            or "error" not in llm_review
            or llm_review.get("error") is not None
        ):
            raise SystemExit(1)
    return 0


def _cmd_pause(args) -> int:
'''
assert cli_text.count(old_success) == 1, (
    "Hermes curator run-handler anchor changed; review its synchronous result"
    " before updating this patch"
)
cli_text = cli_text.replace(old_success, new_success, 1)
cli_marker = "\n_multiverse_curator_exit_status_installed = True\n"
assert cli_marker not in cli_text
cli_text += cli_marker
compile(cli_text, str(cli_path), "exec")
cli_path.write_text(cli_text)
print("[anchor] Hermes curator failures produce a structural nonzero exit")
PYEOF

# Keep native Hermes summary placement unchanged. Record its exact merge
# prefix for Gemini's provider-part replay, which would otherwise omit text
# the compressor adds to an existing assistant message. The outgoing adapter
# emits this as a separate unsigned part within that same assistant message.
RUN <<'PYEOF' python3 -
import pathlib

path = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/context_compressor.py"
)
source = path.read_text()
old = '''                msg["content"] = _append_text_to_content(
                    msg.get("content"),
                    merged_prefix,
                    prepend=True,
                )
                _merge_summary_into_tail = False
'''
new = '''                msg["content"] = _append_text_to_content(
                    msg.get("content"),
                    merged_prefix,
                    prepend=True,
                )
                from multiverse_hermes_patches.gemini_parallel_fix import annotate_compaction_prefix
                annotate_compaction_prefix(msg, merged_prefix)
                _merge_summary_into_tail = False
'''
assert source.count(old) == 1, "Hermes compression summary-merge anchor changed"
source = source.replace(old, new, 1)
compile(source, str(path), "exec")
path.write_text(source)
print("[anchor] Gemini replay preserves native compression summary placement")

# Estimate request fields, not duplicate storage fields. Keep the native
# algorithm and provider-owned reasoning; a message-only estimate cannot
# resolve provider-specific padding of messages that carry only `reasoning`.
# The Gemini summary also contributes through content, so its private replay
# metadata must not count a second time and move later compression bounds.
path = pathlib.Path(
    "/usr/local/lib/python3.12/site-packages/agent/model_metadata.py"
)
source = path.read_text()
old = '''        if k == "_anthropic_content_blocks":
            continue
'''
new = '''        if k in {"_anthropic_content_blocks", "finish_reason", "_thinking_prefill"}:
            continue
        if k == "reasoning" and (
            msg.get("role") != "assistant"
            or isinstance(msg.get("reasoning_content"), str)
        ):
            # Request preparation removes this storage-only field. An
            # explicit reasoning_content string wins, even when it is empty.
            continue
        # Without an explicit string, keep the `reasoning` field conservatively:
        # native replay can promote it or substitute a provider-specific pad.
        if k == "reasoning_details" and isinstance(v, list):
            v = [
                detail for detail in v
                if not (
                    isinstance(detail, dict)
                    and detail.get("type")
                    == "multiverse.google_gemini_compaction_prefix.v1"
                )
            ]
'''
assert source.count(old) == 1, "Hermes message token-estimation anchor changed"
source = source.replace(old, new, 1)
compile(source, str(path), "exec")
path.write_text(source)
print("[anchor] Hermes request estimates exclude duplicate storage-only fields")

# SessionDB cleans scalar content as one string. Keep the private Gemini
# summary boundary aligned even when a removed span crosses into model text.
path = pathlib.Path("/usr/local/lib/python3.12/site-packages/hermes_state.py")
source = path.read_text()
old = '''            if include_ancestors and self._is_duplicate_replayed_user_message(messages, msg):
                continue
            messages.append(msg)
'''
new = '''            from multiverse_hermes_patches.gemini_parallel_fix import restore_compaction_prefix_after_reload
            restore_compaction_prefix_after_reload(msg, self._decode_content(row["content"]))
''' + old
assert source.count(old) == 1, "Hermes session replay summary-boundary anchor changed"
source = source.replace(old, new, 1)
compile(source, str(path), "exec")
path.write_text(source)
print("[anchor] Gemini summary metadata follows native whole-message cleanup")
PYEOF

# Record execution independently of the context list that compaction replaces.
# Leave the native summary acceptance, fallback and pruning policies unchanged.
RUN <<'PYEOF' python3 -
import pathlib

path = pathlib.Path("/usr/local/lib/python3.12/site-packages/agent/conversation_loop.py")
source = path.read_text()
old = '''    messages = list(conversation_history) if conversation_history else []
'''
new = '''    from multiverse_hermes_patches.execution_trace import start_messages
    messages = start_messages(agent, conversation_history)
'''
assert source.count(old) == 1, "Hermes conversation initialization anchor changed"
source = source.replace(old, new, 1)
source += "\n_multiverse_execution_trace_recording = True\n"
compile(source, str(path), "exec")
path.write_text(source)
print("[anchor] Hermes records execution independently of native compaction")
PYEOF

# Bridge script that exposes POST /chat through one persistent Hermes ACP
# session per benchmark task.
COPY multiverse/harnesses/hermes/bridge.py /usr/local/bin/hermes_bridge.py

# Pin the ACP permission-response shape used by the bridge. Hermes can request
# permission for an admitted tool after a long provider turn; a malformed
# response leaves the JSON-RPC request unresolved and the evaluation waiting
# forever. Exercise the copied bridge against the exact ACP package installed
# above so an upstream schema drift fails during the image build.
RUN <<'PYEOF' python3 -
import asyncio
import sys

from acp.schema import PermissionOption

sys.path.insert(0, "/usr/local/bin")
from hermes_bridge import _AccumulatingAcpClient

response = asyncio.run(_AccumulatingAcpClient().request_permission(
    options=[PermissionOption(
        kind="allow_once", name="Allow once", option_id="allow-once"
    )],
    session_id="build-anchor",
    tool_call=None,
))
outcome = response.model_dump(by_alias=True)["outcome"]
assert outcome["optionId"] == "allow-once"
assert outcome["outcome"] == "selected"
response.model_dump_json(by_alias=True)
print("[anchor] Hermes ACP permission response matches installed schema")
PYEOF

# Single source of truth for the unified retry policy constants. Copied
# before the `.pth` file because every subsequent Python startup loads the
# entire patch set, including `multiverse_hermes_patches.retry_unify`.
COPY multiverse/utils/retry_policy.py \
     /usr/local/lib/python3.12/site-packages/retry_policy.py

# Local patch for hermes-agent's Gemini streaming adapter. It corrects the
# parallel-call merge defect (NousResearch/hermes-agent#6841): upstream
# collapses N parallel `functionCall` parts to the same tool name across N
# SSE events onto one OpenAI-streaming `tool_call` index, whose
# `arguments` field then accumulates the concatenated JSON arg blobs of
# every call. `agent.message_sanitization` flags the result
# "Unrepairable" and after 3 retries the run ends with no text. See
# multiverse_hermes_patches/gemini_parallel_fix.py for the patched
# translate_stream_event + docstring with the full diagnosis.
#
# Installed via `.pth` so it monkey-patches on every Python startup —
# `hermes acp` subprocess picks it up automatically.
COPY docker/patches/hermes/multiverse_hermes_patches \
     /usr/local/lib/python3.12/site-packages/multiverse_hermes_patches
COPY multiverse/harnesses/hermes/dispatch_admission.py \
     /usr/local/lib/python3.12/site-packages/multiverse_hermes_patches/dispatch_admission.py
# Build probes use synthetic model names; runtime policy comes from the launcher.
COPY docker/assets/fixtures/hermes-policy.json /tmp/multiverse-build-policy.json
SHELL ["/bin/sh", "-c", "export MULTIVERSE_HERMES_MODEL_POLICY=\"$(cat /tmp/multiverse-build-policy.json)\"; exec /bin/sh -c \"$1\"", "sh"]
COPY docker/patches/hermes/multiverse_hermes_patches.pth \
     /usr/local/lib/python3.12/site-packages/multiverse_hermes_patches.pth

# Exercise policy and recovered-attempt classification through the installed
# pinned conversation loop, terminal sideband, and bridge validator. Adapter-
# only tests are insufficient here: this probe must observe Hermes's real
# text/actionless return shapes and the exact source-patched ordinal binding.
RUN <<'PYEOF' python3 -
import importlib.util
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock

from agent import chat_completion_helpers
from agent import conversation_loop
from agent import gemini_native_adapter as gemini
from run_agent import AIAgent
from multiverse_hermes_patches import rate_limit_backoff


bridge_spec = importlib.util.spec_from_file_location(
    "_multiverse_hermes_bridge_policy_probe",
    "/usr/local/bin/hermes_bridge.py",
)
assert bridge_spec is not None and bridge_spec.loader is not None
bridge = importlib.util.module_from_spec(bridge_spec)
bridge_spec.loader.exec_module(bridge)


def chat_response(content, reason):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content=content,
                tool_calls=[],
                reasoning=None,
                reasoning_content=None,
                reasoning_details=None,
            ),
            finish_reason=reason,
        )],
        usage=None,
        model="multiverse-policy-probe",
    )


def anthropic_response(content, reason="refusal"):
    blocks = (
        []
        if content is None
        else [SimpleNamespace(type="text", text=content)]
    )
    return SimpleNamespace(
        content=blocks,
        stop_reason=reason,
        usage=None,
        model="multiverse-policy-probe",
    )


def fake_provider_call(agent, _kwargs):
    agent._multiverse_probe_call_count += 1
    item = next(agent._multiverse_probe_responses)
    if isinstance(item, BaseException):
        raise item
    return item


chat_completion_helpers.interruptible_api_call = fake_provider_call


def make_agent(
    responses,
    *,
    provider="openai",
    api_mode="chat_completions",
    base_url="https://example.invalid/v1",
    model="gpt-policy-probe",
):
    agent = AIAgent(
        base_url=base_url,
        api_key="build-attestation-only",
        provider=provider,
        api_mode=api_mode,
        model=model,
        max_iterations=8,
        enabled_toolsets=[],
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
    )
    # Pinned Hermes uses non-streaming for Mock clients with no consumers.
    # This keeps the probe at the exact wrapped AIAgent ownership boundary
    # while the helper above supplies deterministic SDK-shaped responses.
    agent.client = Mock()
    agent.tools = []
    agent._multiverse_probe_responses = iter(responses)
    agent._multiverse_probe_call_count = 0
    return agent


def run_case(label, agent, expected_outcome, *, expected_error=None):
    fd, sideband_path = tempfile.mkstemp(
        prefix="multiverse-hermes-policy-sideband-"
    )
    os.close(fd)
    os.chmod(sideband_path, 0o600)
    nonce = f"nonce-{label}"
    os.environ["MULTIVERSE_HERMES_TERMINAL_SIDEBAND"] = sideband_path
    os.environ["MULTIVERSE_HERMES_TERMINAL_NONCE"] = nonce
    caught = None
    result = None
    try:
        result = conversation_loop.run_conversation(
            agent, "Answer once.", task_id=label
        )
    except BaseException as error:
        caught = error
    finally:
        os.environ.pop("MULTIVERSE_HERMES_TERMINAL_SIDEBAND", None)
        os.environ.pop("MULTIVERSE_HERMES_TERMINAL_NONCE", None)

    with open(sideband_path, encoding="utf-8") as stream:
        records = [json.loads(line) for line in stream if line.strip()]
    os.unlink(sideband_path)
    assert len(records) == 1, records
    record = bridge._validate_terminal_record(
        records[0],
        expected_nonce=nonce,
        expected_root_session_id=label,
        expected_turn_index=0,
    )
    assert record is not None, records[0]
    assert record["outcome"] == expected_outcome, record
    if expected_error is None:
        assert caught is None, caught
    else:
        assert isinstance(caught, expected_error), caught
    if isinstance(result, dict):
        assert "_multiverse_terminal_provider_attempt_ordinal" not in result
    if expected_outcome in {
        "model_response",
        "provider_failure",
        "provider_policy",
    }:
        assert isinstance(record["terminal_provider_attempt_ordinal"], int)
    else:
        assert record["terminal_provider_attempt_ordinal"] is None
    if expected_outcome != "model_response":
        assert record["response_text"] is None
    return record, result


openai_policy = chat_response("blocked", "content_filter")
healthy = chat_response("healthy", "stop")

# Both non-empty policy pairs cross their real pinned transports.
record, _ = run_case(
    "openai-content-filter",
    make_agent([openai_policy]),
    "provider_policy",
)
assert record["hermes_turn_exit_reason"] == (
    "text_response(finish_reason=content_filter)"
)
assert record["provider_terminal_reason"] == "content_filter"

record, _ = run_case(
    "anthropic-refusal",
    make_agent(
        [anthropic_response("blocked")],
        provider="anthropic",
        api_mode="anthropic_messages",
        base_url="https://api.anthropic.com",
        model="claude-policy-probe",
    ),
    "provider_policy",
)
assert record["hermes_turn_exit_reason"] == (
    "text_response(finish_reason=content_filter)"
)
assert record["provider_terminal_reason"] == "refusal"

# Prompt-level and candidate-level native Gemini blocks must both reach the
# real actionless branch as empty policy, not malformed output.
for label, raw_response in (
    (
        "google-prompt-block",
        {"promptFeedback": {"blockReason": "SAFETY"}},
    ),
    (
        "google-candidate-block",
        {
            "candidates": [{
                "finishReason": "SAFETY",
                "content": {"parts": []},
            }]
        },
    ),
):
    translated = gemini.translate_gemini_response(
        raw_response, "gemini-policy-probe"
    )
    record, _ = run_case(
        label,
        make_agent(
            [translated],
            provider="gemini",
            base_url=(
                "https://generativelanguage.googleapis.com/v1beta"
            ),
            model="gemini-policy-probe",
        ),
        "provider_policy",
    )
    assert record["hermes_turn_exit_reason"] == "actionless_model_response"
    assert record["provider_terminal_reason"] == "content_filter"

# An earlier recovered policy event cannot replace the exact healthy call.
agent = make_agent([healthy])
original_restore = agent._restore_primary_runtime


def inject_recovered_policy():
    rate_limit_backoff.capture_provider_response(openai_policy, "openai")
    return original_restore()


agent._restore_primary_runtime = inject_recovered_policy
record, _ = run_case(
    "recovered-policy-then-healthy", agent, "model_response"
)
assert record["provider_terminal_reason"] == "stop"


# A terminal policy response cannot relabel a later unrelated local failure.
class LocalProbeError(RuntimeError):
    pass


agent = make_agent([openai_policy])


def fail_after_terminal(*_args, **_kwargs):
    raise LocalProbeError("local post-provider failure")


agent._save_trajectory = fail_after_terminal
record, _ = run_case(
    "policy-then-local-failure",
    agent,
    "harness_failure",
    expected_error=LocalProbeError,
)
assert record["provider_terminal_reason"] is None


class Provider503Error(Exception):
    status_code = 503
    code = 503
    body = {"error": {"code": 503, "status": "UNAVAILABLE"}}


# Exhaust two real retry-loop attempts and bind only the second exception.
agent = make_agent([
    Provider503Error("first provider failure"),
    Provider503Error("terminal provider failure"),
])
agent._api_max_retries = 2
agent._try_recover_primary_transport = lambda *_args, **_kwargs: False
agent._has_pending_fallback = lambda: False
agent._try_activate_fallback = lambda *_args, **_kwargs: False
conversation_loop.jittered_backoff = lambda *_args, **_kwargs: 0.0
record, result = run_case(
    "terminal-infrastructure-after-retry", agent, "provider_failure"
)
assert agent._multiverse_probe_call_count == 2, result
assert record["provider_failure"] == {
    "disposition": "transient_infra",
    "error_kind": "upstream_5xx",
    "http_status": 503,
    "provider": "openai",
}

# Earlier infrastructure is recovered evidence; the exact later policy or
# healthy response decides the terminal outcome.
for label, terminal_response, expected_outcome in (
    ("recovered-infra-then-policy", openai_policy, "provider_policy"),
    ("recovered-infra-then-healthy", healthy, "model_response"),
):
    agent = make_agent([terminal_response])
    original_restore = agent._restore_primary_runtime

    def inject_recovered_infra(original_restore=original_restore):
        rate_limit_backoff.capture_provider_error(
            Provider503Error("recovered provider failure"), "openai"
        )
        return original_restore()

    agent._restore_primary_runtime = inject_recovered_infra
    run_case(label, agent, expected_outcome)

print("[anchor] Hermes policy outcomes bind the exact terminal provider attempt")
PYEOF

# Exercise exact ordered Gemini text/thought/function persistence and the next
# native wire request against the installed, pinned Hermes source. Importing
# Python activates the .pth patch; its source anchors make upstream drift fail
# this image build.
RUN <<'PYEOF' python3 -
import copy
import json
import os

from agent import gemini_native_adapter as gemini
from run_agent import AIAgent

assert gemini._multiverse_gemini_reasoning_replay_installed is True

thought_part_one = {
    "thought": True,
    "text": "private plan one",
    "thoughtSignature": "opaque-thought-signature-one",
}
signed_text_part = {
    "text": "Visible final",
    "thoughtSignature": "opaque-final-signature",
}
function_part_one = {
    "functionCall": {"name": "lookup", "args": {"query": "Ada"}},
    "thoughtSignature": "opaque-function-signature-one",
}
thought_part_two = {
    "thought": True,
    "text": "private plan two",
    "thoughtSignature": "opaque-thought-signature-two",
}
function_part_two = {
    "functionCall": {"name": "lookup", "args": {"query": "Grace"}},
    "thoughtSignature": "opaque-function-signature-two",
}
provider_parts = [
    thought_part_one,
    signed_text_part,
    function_part_one,
    thought_part_two,
    function_part_two,
]
provider_response = {
    "candidates": [{
        "content": {
            "role": "model",
            "parts": provider_parts,
        },
        "finishReason": "STOP",
    }],
}

# Non-streaming translation must persist the complete interleaved provider
# sequence, including a signature attached to ordinary visible text.
translated = gemini.translate_gemini_response(
    copy.deepcopy(provider_response), "gemini-3-flash-default-policy-probe"
)
translated_message = translated.choices[0].message
assert translated_message.content == "Visible final"
assert "private plan" not in translated_message.content
assert translated_message.reasoning_content == (
    "private plan oneprivate plan two"
)
translated_calls = translated_message.tool_calls
assert len(translated_calls) == 2, translated_calls
details = translated_message.reasoning_details
assert details == [
    {
        "type": "multiverse.google_gemini_part.v3",
        "part": thought_part_one,
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "part": signed_text_part,
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "function_call": {
            "tool_call_id": translated_calls[0].id,
            "name": "lookup",
            "thought_signature": "opaque-function-signature-one",
        },
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "part": thought_part_two,
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "function_call": {
            "tool_call_id": translated_calls[1].id,
            "name": "lookup",
            "thought_signature": "opaque-function-signature-two",
        },
    },
], details
assert "query" not in json.dumps(details), details

# Build the following provider request from Hermes's persisted message shape.
# This boundary matters: grouping all text before all function calls changes
# the signed provider sequence even when every individual part survives.
normalized_calls = []
for translated_call in translated_calls:
    normalized_calls.append({
        "id": translated_call.id,
        "type": translated_call.type,
        "function": {
            "name": translated_call.function.name,
            "arguments": translated_call.function.arguments,
        },
        "extra_content": translated_call.extra_content,
    })
assistant_message = {
    "role": "assistant",
    "content": "Visible final",
    "reasoning_content": "private plan oneprivate plan two",
    "reasoning_details": details,
    "tool_calls": normalized_calls,
}
request = gemini.build_gemini_request(
    messages=[
        assistant_message,
        {
            "role": "tool",
            "tool_call_id": translated_calls[0].id,
            "name": "lookup",
            "content": '{"name":"Ada Lovelace"}',
        },
        {
            "role": "tool",
            "tool_call_id": translated_calls[1].id,
            "name": "lookup",
            "content": '{"name":"Grace Hopper"}',
        },
        {"role": "user", "content": "continue"},
    ],
)
assert request["contents"][0] == {
    "role": "model",
    "parts": provider_parts,
}, request["contents"][0]

# Native compressor -> real persistence builder -> native request. The
# role-collision branch keeps native summary placement and signed parts.
from agent.chat_completion_helpers import build_assistant_message
from agent.context_compressor import ContextCompressor

persistence_agent = object.__new__(AIAgent)
persistence_agent.verbose_logging = False
persistence_agent.reasoning_callback = None
signed_tail = build_assistant_message(
    persistence_agent, translated_message, "tool_calls"
)
compression_history = [
    {"role": "system", "content": "Continuity test."},
    {"role": "user", "content": "Begin setup."},
    {"role": "assistant", "content": "Ready."},
    {"role": "user", "content": "Setup complete."},
    {"role": "assistant", "content": "Acknowledged."},
    {"role": "user", "content": "Project label: cobalt orchard."},
    {"role": "assistant", "content": "Recorded."},
    {"role": "user", "content": "Perform the two lookups."},
    signed_tail,
    {"role": "tool", "tool_call_id": translated_calls[0].id,
     "name": "lookup", "content": '{"name":"Ada Lovelace"}'},
    {"role": "tool", "tool_call_id": translated_calls[1].id,
     "name": "lookup", "content": '{"name":"Grace Hopper"}'},
    {"role": "assistant", "content": "Lookups complete."},
    {"role": "user", "content": "Report the project label and names."},
]
compression_before = copy.deepcopy(compression_history)
compressor = ContextCompressor(
    model="gemini-3-flash-policy-probe", provider="gemini",
    config_context_length=1048576, threshold_percent=0.85, quiet_mode=True,
)
compressor._generate_summary = lambda *a, **kw: compressor._with_summary_prefix(
    "## Critical Context\nProject label: cobalt orchard."
)
compressed = compressor.compress(compression_history, force=True)
assert compression_history == compression_before
merged_tail = next(message for message in compressed if message.get("tool_calls"))
assert merged_tail["tool_calls"] == signed_tail["tool_calls"]
assert compressed[3] == compression_before[3]
compressed_request = gemini.build_gemini_request(messages=compressed)
assert "cobalt orchard" in json.dumps(compressed_request["contents"])
replayed_parts = next(
    message["parts"] for message in compressed_request["contents"]
    if any("functionCall" in part for part in message["parts"])
)
assert replayed_parts[1:] == provider_parts
assert set(replayed_parts[0]) == {"text"}
assert merged_tail["content"] == replayed_parts[0]["text"] + signed_tail["content"]
assert compressor._is_context_summary_content(merged_tail["content"])
print("[anchor] Gemini compaction preserves native summary placement and signed parts")

# Streaming deltas use the same exact persistence envelope before Hermes's
# already-anchored aggregator builds its synthetic final message.
stream_slots = {}
stream_chunks = gemini.translate_stream_event(
    copy.deepcopy(provider_response), "gemini-3-flash-default-policy-probe", stream_slots
)
stream_details = []
for chunk in stream_chunks:
    for choice in chunk.choices:
        delta = choice.delta
        stream_details.extend(getattr(delta, "reasoning_details", None) or [])
ada_id = next(
    slot["id"]
    for slot in stream_slots.values()
    if slot["last_arguments"]
    == json.dumps({"query": "Ada"}, ensure_ascii=False, sort_keys=True)
)
grace_id = next(
    slot["id"]
    for slot in stream_slots.values()
    if slot["last_arguments"]
    == json.dumps({"query": "Grace"}, ensure_ascii=False, sort_keys=True)
)
assert stream_details == [
    {
        "type": "multiverse.google_gemini_part.v3",
        "part": thought_part_one,
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "part": signed_text_part,
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "function_call": {
            "tool_call_id": ada_id,
            "name": "lookup",
            "thought_signature": "opaque-function-signature-one",
        },
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "part": thought_part_two,
    },
    {
        "type": "multiverse.google_gemini_part.v3",
        "function_call": {
            "tool_call_id": grace_id,
            "name": "lookup",
            "thought_signature": "opaque-function-signature-two",
        },
    },
], stream_details
assert "query" not in json.dumps(stream_details), stream_details

# The attempt proxy intentionally hides the OpenRouter hostname. Prove the
# exact trusted synthetic id still enables the high-reasoning request path, and
# an unknown routed id remains fail-closed.
os.environ["MULTIVERSE_OPENROUTER_PROVIDER_ROUTING"] = '{"ignore":["DekaLLM"]}'
routed_agent = object.__new__(AIAgent)
routed_agent._base_url_lower = "http://127.0.0.1:7104/api/v1"
routed_agent.base_url = routed_agent._base_url_lower
routed_agent.provider = "openrouter"
routed_agent.model = "vendor/reasoning-policy-probe"
assert routed_agent._supports_reasoning_extra_body() is True
routed_agent.model = "vendor/unknown-model"
assert routed_agent._supports_reasoning_extra_body() is False
print("[anchor] Hermes Gemini interleaved provider parts survive exactly")
print("[anchor] Hermes routed reasoning survives the trusted attempt proxy")
PYEOF

# The rater's native Hermes trace comes from state.db, so structured tool-call
# arguments must remain exact there. Hermes's ordinary display/log redaction
# remains enabled; only the private persisted tool-call arguments are restored
# from the raw provider object by tool_argument_persistence.py.
RUN <<'PYEOF' python3 -
from types import SimpleNamespace

import agent.chat_completion_helpers as helpers
from multiverse_hermes_patches.tool_argument_persistence import (
    _restore_exact_tool_arguments,
)

assert helpers._multiverse_exact_tool_arguments_installed is True
raw = SimpleNamespace(tool_calls=[SimpleNamespace(function=SimpleNamespace(
    name="mcp_multiverse_generic_reminders_create_reminder",
    arguments=(
        '{"am_pm_or_unknown":"AM",'
        '"phone":"+447824193675"}'
    ),
))])
persisted = {
    "content": "ordinary content stays independently redacted",
    "tool_calls": [{"function": {
        "name": "mcp_multiverse_generic_reminders_create_reminder",
        "arguments": '{"***":"AM","phone":"+447****3675"}',
    }}],
}
restored = _restore_exact_tool_arguments(persisted, raw)
assert restored["tool_calls"][0]["function"]["arguments"] == (
    '{"am_pm_or_unknown":"AM","phone":"+447824193675"}'
)
assert restored["content"] == "ordinary content stays independently redacted"
print("[anchor] Hermes private tool-call arguments remain exact")
PYEOF

# Exercise the native action/auxiliary adapter on the synthetic no-sampling models.
# A config-only assertion misses sampling defaults reintroduced by Hermes.
RUN <<'PYEOF' python3 -
import json
import httpx
from agent import gemini_native_adapter as gemini
from agent.transports.chat_completions import ChatCompletionsTransport
from providers import get_provider_profile

for model in ("gemini-3-flash-policy-probe", "google/gemini-3-flash-policy-probe"):
    for effort, expected in (("high", "high"), ("minimal", "low")):
        captured = []
        def handle(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200, request=request, json={
                "candidates": [{"content": {"parts": [{"text": "done"}]},
                                "finishReason": "STOP"}],
            })
        client = gemini.GeminiNativeClient(
            api_key="build-test-only",
            http_client=httpx.Client(transport=httpx.MockTransport(handle)),
        )
        kwargs = ChatCompletionsTransport().build_kwargs(
            model, [{"role": "user", "content": "Hello"}],
            provider_name="gemini", provider_profile=get_provider_profile("gemini"),
            reasoning_config={"effort": effort, "enabled": True},
        )
        kwargs.update(temperature=0.5, top_p=0.8, top_k=10,
                      frequency_penalty=0.2, presence_penalty=0.2, candidate_count=2)
        client.chat.completions.create(**kwargs)
        generation = captured[0]["generationConfig"]
        assert generation["thinkingConfig"] == {
            "includeThoughts": True, "thinkingLevel": expected,
        }, (model, generation)
        assert not {"temperature", "topP", "topK", "frequencyPenalty",
                    "presencePenalty", "candidateCount"} & generation.keys()
        assert "maxOutputTokens" not in generation

# gemini_thinking_level.py: the thinkingLevel comes from the runtime policy's
# registry-declared google_thinking_levels, never from the model name. Each
# policy runs in a fresh interpreter so the .pth patch loads it at startup.
import os
import subprocess
import sys
from agent.transports import chat_completions
assert chat_completions._multiverse_gemini_thinking_level_installed is True
wire_probe = r"""
import json, sys
import httpx
from agent import gemini_native_adapter as gemini
from agent.transports.chat_completions import ChatCompletionsTransport
from providers import get_provider_profile
results = []
for model, effort in json.loads(sys.argv[1]):
    captured = []
    def handle(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, request=request, json={
            "candidates": [{"content": {"parts": [{"text": "done"}]},
                            "finishReason": "STOP"}],
        })
    client = gemini.GeminiNativeClient(
        api_key="build-test-only",
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    kwargs = ChatCompletionsTransport().build_kwargs(
        model, [{"role": "user", "content": "Hello"}],
        provider_name="gemini", provider_profile=get_provider_profile("gemini"),
        reasoning_config={"effort": effort, "enabled": True},
    )
    client.chat.completions.create(**kwargs)
    results.append(captured[0].get("generationConfig", {}).get("thinkingConfig"))
print(json.dumps(results))
"""
build_policy = json.loads(os.environ["MULTIVERSE_HERMES_MODEL_POLICY"])
assert "google_thinking_levels" not in build_policy
declared = {
    "gemini-9-policy-probe": "medium",
    "gemini-3-flash-policy-probe": "low",
    "gemma-9-policy-probe": "high",
}
for levels, cases in (
    # Undeclared: upstream behaviour unchanged (level only from gemini-3 names).
    ({}, (
        ("gemini-9-policy-probe", "high", {"includeThoughts": True}),
        ("gemini-3-flash-policy-probe", "high",
         {"includeThoughts": True, "thinkingLevel": "high"}),
        ("gemma-9-policy-probe", "high", None),
    )),
    # Declared: the registry level wins for any name; Gemma stays omitted.
    (declared, (
        ("gemini-9-policy-probe", "high",
         {"includeThoughts": True, "thinkingLevel": "medium"}),
        ("google/gemini-9-policy-probe", "minimal",
         {"includeThoughts": True, "thinkingLevel": "medium"}),
        ("gemini-3-flash-policy-probe", "high",
         {"includeThoughts": True, "thinkingLevel": "low"}),
        ("gemini-8-undeclared-probe", "high", {"includeThoughts": True}),
        ("gemma-9-policy-probe", "high", None),
    )),
):
    policy = dict(build_policy)
    if levels:
        policy["google_thinking_levels"] = levels
    probe = subprocess.run(
        [sys.executable, "-c", wire_probe,
         json.dumps([[model, effort] for model, effort, _ in cases])],
        env={**os.environ, "MULTIVERSE_HERMES_MODEL_POLICY": json.dumps(policy)},
        capture_output=True, text=True, check=True,
    )
    observed = json.loads(probe.stdout.strip().splitlines()[-1])
    expected = [thinking for _, _, thinking in cases]
    assert observed == expected, (levels, cases, observed)
print("[anchor] Synthetic Google native reasoning and sampling policy verified")
PYEOF

# Anchor guard for time_freeze.py (HERMES_FAKE_NOW): that patch pins the
# system-prompt timestamp by monkey-patching `hermes_time.now`. It only works
# while agent/system_prompt.py routes its timestamp through hermes_time. If an
# upstream bump switches it to a direct `datetime.now()` (the way the skills
# subsystem already does), the patch silently no-ops and the prompt date
# reverts to real wall-clock — invisible to scores. Fail the build loudly
# instead, mirroring the retry-backoff patch's anchor assertion.
RUN grep -q "hermes_time" \
      /usr/local/lib/python3.12/site-packages/agent/system_prompt.py \
    || (echo "FATAL: agent/system_prompt.py does not reference hermes_time;" \
        "the HERMES_FAKE_NOW time_freeze patch would silently no-op. See" \
        "docker/patches/hermes/multiverse_hermes_patches/time_freeze.py." && exit 1)

# Anchor guard for toolset_lockdown.py (MCP-only enforcement). Runs with the
# patch ACTIVE (after the retry_policy COPY, so the whole multiverse_hermes_patches
# .pth set loads), so it pins the post-strip hermes-acp surface: no built-in
# tool may remain in vanilla mode. This is the property that
# matters — "only the external MultiVerse MCP surface survives". It also catches
# upstream drift explicitly: the patch allowlists only MCP names (plus three
# reviewed skill tools in self-improving mode), and this assertion catches any
# mismatch in the final provider-facing surface. The raw
# 14-tool inventory audited at hermes@023149f6 is recorded in
# toolset_lockdown.py's docstring.
RUN <<'PYEOF' python3 -
import importlib.util
import json
import model_tools
import run_agent
from agent import anthropic_adapter
from agent import agent_init
from agent import auxiliary_client
from agent import agent_runtime_helpers
from agent import context_compressor
from agent import conversation_loop
from agent.transports import chat_completions
from tools import mcp_tool
from multiverse_hermes_patches import openrouter_transport

assert getattr(model_tools, "_multiverse_toolset_lockdown_installed", False)
assert getattr(run_agent, "_multiverse_toolset_lockdown_installed", False)
assert getattr(
    run_agent.AIAgent, "_multiverse_native_denial_persistence_installed", False
)
from acp_adapter import session as _multiverse_acp_session
assert getattr(
    _multiverse_acp_session.SessionManager._persist,
    "_multiverse_native_denial_persistence_installed",
    False,
)
assert getattr(
    conversation_loop.run_conversation,
    "_multiverse_terminal_outcome_installed",
    False,
)
assert getattr(
    mcp_tool._reset_server_error,
    "_multiverse_mcp_transport_reset_installed",
    False,
)
for method_name in (
    "_interruptible_streaming_api_call",
    "_interruptible_api_call",
):
    captured_method = getattr(run_agent.AIAgent, method_name)
    assert getattr(
        captured_method,
        "_multiverse_provider_capture_installed",
        False,
    )
    deadline_method = getattr(captured_method, "__wrapped__", None)
    assert getattr(
        deadline_method,
        "_multiverse_model_call_deadline_installed",
        False,
    )
assert getattr(
    context_compressor.call_llm,
    "_multiverse_provider_capture_installed",
    False,
)
assert getattr(
    getattr(context_compressor.call_llm, "__wrapped__", None),
    "_multiverse_compression_call_deadline_installed",
    False,
)
assert getattr(
    anthropic_adapter, "_multiverse_lazy_provider_hook_installed", False
)
assert getattr(
    auxiliary_client, "_multiverse_openrouter_base_url_installed", False
)
assert getattr(
    agent_runtime_helpers,
    "_multiverse_openrouter_recovery_guard_installed",
    False,
)
assert getattr(
    run_agent.AIAgent,
    "_multiverse_openrouter_glm_stop_guard",
    False,
)
assert getattr(
    chat_completions,
    "_multiverse_openrouter_provider_routing_installed",
    False,
)
assert getattr(chat_completions, "_multiverse_effort_override_installed", False)
assert getattr(run_agent, "_multiverse_openrouter_gate_installed", False)
assert getattr(
    anthropic_adapter, "_multiverse_adaptive_guard_installed", False
)
assert getattr(agent_init, "_multiverse_reasoning_effort_mode", None) == "high"
route_probe = {"extra_body": {"provider": {"ignore": ["HermesExisting"]}}}
openrouter_transport._merge_trusted_openrouter_routing(
    route_probe,
    '{"ignore":["DekaLLM"],"quantizations":["bf16","fp16"]}',
)
assert route_probe["extra_body"]["provider"] == {
    "ignore": ["HermesExisting", "DekaLLM"],
    "quantizations": ["bf16", "fp16"],
}
assert run_agent.get_tool_definitions is model_tools.get_tool_definitions
bridge_spec = importlib.util.spec_from_file_location(
    "multiverse_hermes_bridge_build_anchor", "/usr/local/bin/hermes_bridge.py"
)
bridge = importlib.util.module_from_spec(bridge_spec)
bridge_spec.loader.exec_module(bridge)
assert bridge._TURN_LOG_TRACE_VERSION == 2
assert bridge._TERMINAL_RECORD_VERSION == 3
assert bridge._MODEL_CALL_RECORD_VERSION == 1
survivors = sorted(
    t["function"]["name"]
    for t in model_tools.get_tool_definitions(
        enabled_toolsets=["hermes-acp"], quiet_mode=True
    )
)
safe = []
assert survivors == safe, (
    "FATAL: post-lockdown hermes-acp surface is not MCP-only"
    f" set.\n  safe:      {safe}\n  survivors: {survivors}\n"
    "The allowlist should automatically strip every non-MCP tool; review"
    " toolset_lockdown.py and any later tool-injection path before shipping."
)
run_agent_survivors = sorted(
    t["function"]["name"]
    for t in run_agent.get_tool_definitions(
        enabled_toolsets=["hermes-acp"], quiet_mode=True
    )
)
assert run_agent_survivors == safe, (
    "FATAL: run_agent retained a pre-lockdown built-in tool alias: "
    f"{run_agent_survivors}"
)
agent = run_agent.AIAgent(
    base_url="http://127.0.0.1:9/v1",
    api_key="build-attestation-only",
    model="multiverse-build-attestation",
    enabled_toolsets=["hermes-acp"],
    quiet_mode=True,
    skip_context_files=True,
    skip_memory=True,
)
actual_agent_surface = sorted(
    t["function"]["name"] for t in (agent.tools or [])
)
assert actual_agent_surface == safe, (
    "FATAL: final AIAgent provider-facing surface retained native tools: "
    f"{actual_agent_surface}"
)
assert sorted(agent.valid_tool_names) == safe

class CaptureSessionDB:
    def __init__(self):
        self.rows = []

    def append_message(self, **kwargs):
        self.rows.append(kwargs)

from hermes_cli.plugins import get_pre_tool_call_block_message

def denial(name):
    return (
        f"MULTIVERSE_NATIVE_TOOL_DENIED_V1:{name}: Tool '{name}' is disabled"
        " in this MCP-only evaluation."
    )

capture = CaptureSessionDB()
agent._session_db = capture
agent._session_db_created = True
agent._last_flushed_db_idx = 0
raw_message = {
    "role": "tool",
    "name": "future_shell",
    "tool_call_id": "build-invalid-name",
    "content": "Tool 'future_shell' does not exist. Available tools: ",
}
agent._flush_messages_to_session_db([raw_message])
assert raw_message["content"].startswith("Tool 'future_shell' does not exist")
assert len(capture.rows) == 1
assert capture.rows[0]["content"] == json.dumps(
    {"error": denial("future_shell")}
)
agent._session_db = None

for denied in (
    "delegate_task",
    "execute_code",
    "memory",
    "patch",
    "process",
    "read_file",
    "search_files",
    "session_search",
    "skill_manage",
    "skill_view",
    "skills_list",
    "terminal",
    "todo",
    "write_file",
):
    block_message = get_pre_tool_call_block_message(denied, {}, task_id="")
    assert block_message == denial(denied), (
        f"FATAL: denied Hermes tool remains executable: {denied}"
    )
assert get_pre_tool_call_block_message(
    "future_shell", {}, task_id=""
) == denial("future_shell")
assert get_pre_tool_call_block_message(
    "mcp_multiverse_gridwell_drive_get_file_content", {}, task_id=""
) is None
print("[anchor] vanilla post-lockdown hermes-acp surface is empty")
print("[anchor] denied Hermes tools are blocked before execution")

# MultiVerse never consumes Hermes's human-friendly session title.  Its
# background generator would make an extra provider call after a task's real
# response and can fail independently of the scored work.  Pin the benchmark
# image to the no-op installed by disable_auto_title.py.
import agent.title_generator as title_generator

assert title_generator._multiverse_auto_title_disabled is True
assert title_generator.maybe_auto_title(
    None, "unused", "user", "assistant", []
) is None
print("[anchor] unused Hermes session auto-title call is disabled")

# A fresh interpreter sees the self-improving runtime flag at .pth startup.
# Exactly the three skill operations may survive there; session/todo and every
# local execution/filesystem capability must remain blocked.
import os
import subprocess
import sys

probe = r'''
import model_tools
import run_agent
from hermes_cli.plugins import get_pre_tool_call_block_message

expected = ["skill_manage", "skill_view", "skills_list"]
def denial(name):
    return (
        f"MULTIVERSE_NATIVE_TOOL_DENIED_V1:{name}: Tool '{name}' is disabled"
        " in this MCP-only evaluation."
    )
assert getattr(model_tools, "_multiverse_toolset_lockdown_installed", False)
assert getattr(run_agent, "_multiverse_toolset_lockdown_installed", False)
assert getattr(
    run_agent.AIAgent, "_multiverse_native_denial_persistence_installed", False
)
from acp_adapter import session as _multiverse_acp_session
assert getattr(
    _multiverse_acp_session.SessionManager._persist,
    "_multiverse_native_denial_persistence_installed",
    False,
)
assert run_agent.get_tool_definitions is model_tools.get_tool_definitions
survivors = sorted(
    t["function"]["name"]
    for t in model_tools.get_tool_definitions(
        enabled_toolsets=["hermes-acp"], quiet_mode=True
    )
)
assert survivors == expected, (survivors, expected)
run_agent_survivors = sorted(
    t["function"]["name"]
    for t in run_agent.get_tool_definitions(
        enabled_toolsets=["hermes-acp"], quiet_mode=True
    )
)
assert run_agent_survivors == expected, (run_agent_survivors, expected)
agent = run_agent.AIAgent(
    base_url="http://127.0.0.1:9/v1",
    api_key="build-attestation-only",
    model="multiverse-build-attestation",
    enabled_toolsets=["hermes-acp"],
    quiet_mode=True,
    skip_context_files=True,
    skip_memory=True,
)
actual_agent_surface = sorted(
    t["function"]["name"] for t in (agent.tools or [])
)
assert actual_agent_surface == expected, (actual_agent_surface, expected)
assert sorted(agent.valid_tool_names) == expected
for denied in ("session_search", "todo", "terminal", "read_file"):
    assert get_pre_tool_call_block_message(
        denied, {}, task_id=""
    ) == denial(denied)
assert get_pre_tool_call_block_message(
    "future_shell", {}, task_id=""
) == denial("future_shell")
for admitted in expected:
    assert get_pre_tool_call_block_message(admitted, {}, task_id="") is None
'''
env = dict(os.environ, HERMES_SELF_IMPROVING="1")
subprocess.run([sys.executable, "-c", probe], env=env, check=True)
print("[anchor] self-improving surface = the 3 audited skill tools")
PYEOF

# Profile dir mount point. The Hermes backend bind-mounts
# a per-worker tempdir here at `docker run` time.
ENV HERMES_HOME=/hermes_home
RUN mkdir -p /hermes_home

EXPOSE 7102

ENTRYPOINT ["python", "/usr/local/bin/hermes_bridge.py"]
CMD ["--port", "7102"]

# Build fixtures never become runtime defaults.
SHELL ["/bin/sh", "-c"]
RUN rm /tmp/multiverse-build-policy.json
