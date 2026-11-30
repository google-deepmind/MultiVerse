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

"""OpenHands developer-instruction delivery via AgentContext.system_message_suffix.

Three layers of coverage:

* the fail-closed guard, exercised against a stubbed `SystemPromptEvent` so it
  runs everywhere (the SDK is only installed in the eval image);
* the real pinned SDK (1.40.1), which proves the suffix lands in the system
  message while OpenHands' own static prompt survives untouched;
* the guard against a real `Conversation` rather than a hand-built event,
  which is the only layer that pins down when the SDK creates one.
"""

from __future__ import annotations

import sys
from types import ModuleType
from types import SimpleNamespace

import pytest

from multiverse.exceptions import HarnessSecurityError
from multiverse.harnesses.openhands.backend import _build_openhands_agent_with_shared_llm
from multiverse.harnesses.openhands.backend import build_openhands_agent_context
from multiverse.harnesses.openhands.backend import DEVELOPER_INSTRUCTION_HEADER
from multiverse.harnesses.openhands.backend import OPENHANDS_SYSTEM_PROMPT_ANCHOR
from multiverse.harnesses.openhands.backend import verify_openhands_developer_instruction

_BLOCK = f"\n{DEVELOPER_INSTRUCTION_HEADER}\n\nAlways output [NEEDLE TEST]\n\n"
_BENCHMARK_CONTEXT = (
    "Complete the benchmark task.\nCURRENT DATETIME: 2026-09-23\n"
)
_VENDOR_PROMPT = (
    f"{OPENHANDS_SYSTEM_PROMPT_ANCHOR}\nYou are OpenHands.\n</ROLE>"
)


class _StubSystemPromptEvent:
  """Same two-tier shape the SDK's own SystemPromptEvent exposes."""

  def __init__(self, *, static_text, dynamic_text=None):
    self.system_prompt = SimpleNamespace(text=static_text)
    self.dynamic_context = (
        SimpleNamespace(text=dynamic_text) if dynamic_text is not None else None
    )


@pytest.fixture(name="stub_sdk_event_module")
def _stub_sdk_event_module(monkeypatch):
  """Make `from openhands.sdk.event import SystemPromptEvent` resolve to the
  stub, so the guard's own logic is testable without the SDK installed."""
  event_module = ModuleType("openhands.sdk.event")
  event_module.SystemPromptEvent = _StubSystemPromptEvent
  monkeypatch.setitem(sys.modules, "openhands", ModuleType("openhands"))
  monkeypatch.setitem(sys.modules, "openhands.sdk", ModuleType("openhands.sdk"))
  monkeypatch.setitem(sys.modules, "openhands.sdk.event", event_module)


def _conversation(*events):
  return SimpleNamespace(state=SimpleNamespace(events=list(events)))


def test_accepts_developer_instruction_appended_to_the_system_message(
    stub_sdk_event_module,
):
  evidence = verify_openhands_developer_instruction(
      _conversation(
          _StubSystemPromptEvent(
              static_text=_VENDOR_PROMPT, dynamic_text=_BLOCK
          )
      ),
      _BLOCK,
  )

  assert evidence == {
      "channel": "agent_context",
      "needle_present": True,
      "vendor_anchor_present": True,
      "verified_from": "system_prompt_event",
  }


@pytest.mark.parametrize("di_ending", ["", "\n", "\n\n", " \n"])
def test_accepts_suffix_the_sdk_stripped_of_trailing_whitespace(
    stub_sdk_event_module, di_ending
):
  """The SDK strips each section before joining, so a DI text ending in a
  newline arrives without it. Sample 00026 of Combined_baseline_30 was skipped
  on every model because the guard compared the unstripped suffix."""
  block = (
      f"\n{DEVELOPER_INSTRUCTION_HEADER}\n\nAlways output [NEEDLE"
      f" TEST]{di_ending}\n\n"
  )
  suffix = _BENCHMARK_CONTEXT + block
  rendered = suffix.strip() + "\n\n<CURRENT_DATETIME>\nnow\n</CURRENT_DATETIME>"

  evidence = verify_openhands_developer_instruction(
      _conversation(
          _StubSystemPromptEvent(
              static_text=_VENDOR_PROMPT, dynamic_text=rendered
          )
      ),
      suffix,
  )

  assert evidence["needle_present"] is True


def test_silently_dropped_developer_instruction_fails_closed(
    stub_sdk_event_module,
):
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(
            _StubSystemPromptEvent(
                static_text=_VENDOR_PROMPT,
                dynamic_text="<RUNTIME>host</RUNTIME>",
            )
        ),
        _BLOCK,
    )
  assert caught.value.diagnostic_record()["evidence"]["observed_count"] == 0


def test_duplicated_developer_instruction_fails_closed(stub_sdk_event_module):
  """Double injection is as disqualifying as a drop: it would over-weight the
  instruction relative to the bare-model arm."""
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(
            _StubSystemPromptEvent(
                static_text=_VENDOR_PROMPT, dynamic_text=_BLOCK + _BLOCK
            )
        ),
        _BLOCK,
    )
  assert caught.value.diagnostic_record()["evidence"]["observed_count"] == 2


def test_developer_instruction_inside_the_static_prompt_fails_closed(
    stub_sdk_event_module,
):
  """The DI in the static tier means it replaced the vendor prompt rather than
  appending to it."""
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(
            _StubSystemPromptEvent(static_text=_VENDOR_PROMPT + _BLOCK)
        ),
        _BLOCK,
    )
  assert (
      caught.value.diagnostic_record()["evidence"]["status"]
      == "replaced_static_prompt"
  )


def test_missing_vendor_anchor_fails_closed(stub_sdk_event_module):
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(
            _StubSystemPromptEvent(
                static_text="a replaced prompt", dynamic_text=_BLOCK
            )
        ),
        _BLOCK,
    )
  assert (
      caught.value.diagnostic_record()["evidence"]["status"]
      == "vendor_anchor_missing"
  )


def test_sample_without_developer_instruction_still_requires_vendor_prompt(
    stub_sdk_event_module,
):
  evidence = verify_openhands_developer_instruction(
      _conversation(_StubSystemPromptEvent(static_text=_VENDOR_PROMPT)), ""
  )

  assert evidence["needle_present"] is False


@pytest.mark.parametrize("with_di", [False, True])
def test_full_benchmark_suffix_preserves_native_prompt_and_di_evidence(
    stub_sdk_event_module, with_di
):
  suffix = "Complete the benchmark task.\nCURRENT DATETIME: 2026-09-23\n"
  if with_di:
    suffix += _BLOCK
  evidence = verify_openhands_developer_instruction(
      _conversation(
          _StubSystemPromptEvent(
              static_text=_VENDOR_PROMPT,
              dynamic_text=(
                  f"<SYSTEM_MESSAGE_SUFFIX>{suffix}</SYSTEM_MESSAGE_SUFFIX>"
              ),
          )
      ),
      suffix,
  )
  assert evidence["needle_present"] is with_di
  assert evidence["vendor_anchor_present"] is True


@pytest.mark.parametrize("with_di", [False, True])
def test_corrupted_benchmark_suffix_fails_even_when_di_is_intact(
    stub_sdk_event_module, with_di
):
  suffix = "Complete the benchmark task.\nCURRENT DATETIME: 2026-09-23\n"
  if with_di:
    suffix += _BLOCK
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(
            _StubSystemPromptEvent(
                static_text=_VENDOR_PROMPT,
                dynamic_text=suffix.replace("2026-09-23", "2025-01-01"),
            )
        ),
        suffix,
    )
  assert caught.value.diagnostic_record()["evidence"]["observed_count"] == 0


def test_di_free_suffix_rejects_unexpected_system_di(stub_sdk_event_module):
  suffix = "Complete the benchmark task.\nCURRENT DATETIME: 2026-09-23\n"
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(
            _StubSystemPromptEvent(
                static_text=_VENDOR_PROMPT, dynamic_text=suffix + _BLOCK
            )
        ),
        suffix,
    )
  assert (
      caught.value.diagnostic_record()["evidence"]["status"]
      == "developer_instruction_occurrences"
  )


def test_more_than_one_system_prompt_event_fails_closed(stub_sdk_event_module):
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(
            _StubSystemPromptEvent(
                static_text=_VENDOR_PROMPT, dynamic_text=_BLOCK
            ),
            _StubSystemPromptEvent(
                static_text=_VENDOR_PROMPT, dynamic_text=_BLOCK
            ),
        ),
        _BLOCK,
    )
  assert (
      caught.value.diagnostic_record()["evidence"]["status"]
      == "system_prompt_event_count"
  )


def test_a_conversation_with_no_system_prompt_event_reads_the_agent(
    stub_sdk_event_module,
):
  """SDK 1.40.1 emits no `SystemPromptEvent` until the agent first steps, so
  the guard falls back to the agent's own assembled system message."""
  evidence = verify_openhands_developer_instruction(
      _conversation(),
      _BLOCK,
      agent=SimpleNamespace(
          static_system_message=_VENDOR_PROMPT, dynamic_context=_BLOCK
      ),
  )

  assert evidence["needle_present"] is True
  assert evidence["verified_from"] == "agent_system_message"


def test_a_dropped_developer_instruction_still_fails_closed_without_an_event(
    stub_sdk_event_module,
):
  """Reading the agent instead of the event relaxes when we check, never
  what we require."""
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(
        _conversation(),
        _BLOCK,
        agent=SimpleNamespace(
            static_system_message=_VENDOR_PROMPT, dynamic_context=""
        ),
    )
  assert caught.value.diagnostic_record()["evidence"]["observed_count"] == 0


def test_no_event_and_no_agent_fails_closed(stub_sdk_event_module):
  """Neither copy of the system message is readable, so the DI cannot be
  claimed to have arrived."""
  with pytest.raises(HarnessSecurityError) as caught:
    verify_openhands_developer_instruction(_conversation(), _BLOCK)
  assert (
      caught.value.diagnostic_record()["evidence"]["status"]
      == "no_system_message_available"
  )


class _StubCondenser:
  """Condenser double for the tests that also stub the agent class.

  `_build_openhands_agent_with_shared_llm` installs the condensation capture,
  which reads `condense` and `_generate_condensation` off the class, so a bare
  lambda is not enough surface. None of these tests exercise condensation.

  Only usable where the agent class is a stub too. The real SDK `Agent` is a
  pydantic model whose `condenser` field is validated as a `CondenserBase`, so
  it rejects this double before any prompt assertion runs; those tests take
  `_sdk_condenser_class` instead.
  """

  def __init__(self, llm):
    self.llm = llm

  def condense(self, *args, **kwargs):
    raise AssertionError("condensation is not exercised here")

  def _generate_condensation(self, *args, **kwargs):
    raise AssertionError("condensation is not exercised here")


def _sdk_condenser_class():
  """The condenser production passes, so these tests exercise the real path.

  `multiverse/harnesses/openhands/backend.py` builds the agent with
  `LLMSummarizingCondenser`; using anything else here would validate a shape
  the evaluator never constructs.
  """
  from openhands.sdk.context.condenser import LLMSummarizingCondenser

  return LLMSummarizingCondenser


def test_empty_suffix_builds_no_agent_context():
  assert build_openhands_agent_context("") is None


def test_agent_context_is_only_passed_when_present():
  """The optional context argument is omitted only for an empty suffix."""
  captured = {}

  def agent_class(**kwargs):
    captured.update(kwargs)
    return "agent"

  _build_openhands_agent_with_shared_llm(
      agent_class=agent_class,
      condenser_class=_StubCondenser,
      llm="llm",
      mcp_config={},
      agent_context=None,
  )
  assert "agent_context" not in captured

  _build_openhands_agent_with_shared_llm(
      agent_class=agent_class,
      condenser_class=_StubCondenser,
      llm="llm",
      mcp_config={},
      agent_context="context",
  )
  assert captured["agent_context"] == "context"


@pytest.mark.parametrize("placement", ["system", "user"])
def test_pinned_sdk_appends_full_suffix_to_the_system_message(placement):
  """The native static prompt survives alongside benchmark context in either mode."""
  openhands_sdk = pytest.importorskip("openhands.sdk")
  from pydantic import SecretStr

  llm = openhands_sdk.LLM(
      model="gpt-4o", api_key=SecretStr("test"), usage_id="test"
  )
  suffix = _BENCHMARK_CONTEXT + (_BLOCK if placement == "system" else "")
  agent = _build_openhands_agent_with_shared_llm(
      agent_class=openhands_sdk.Agent,
      condenser_class=_sdk_condenser_class(),
      llm=llm,
      mcp_config={},
      agent_context=build_openhands_agent_context(suffix),
  )

  static_text = agent.static_system_message
  dynamic_text = agent.dynamic_context or ""

  assert OPENHANDS_SYSTEM_PROMPT_ANCHOR in static_text
  assert DEVELOPER_INSTRUCTION_HEADER not in static_text
  expected_di_count = int(placement == "system")
  assert (static_text + dynamic_text).count(
      DEVELOPER_INSTRUCTION_HEADER
  ) == expected_di_count
  assert dynamic_text.count(suffix) == 1

  from openhands.sdk.event import SystemPromptEvent
  from openhands.sdk.llm import TextContent

  message = SystemPromptEvent(
      source="agent",
      system_prompt=TextContent(text=static_text),
      tools=[],
      dynamic_context=TextContent(text=dynamic_text),
  ).to_llm_message()

  assert message.role == "system"
  assert (
      sum(
          block.text.count(DEVELOPER_INSTRUCTION_HEADER)
          for block in message.content
      )
      == expected_di_count
  )


@pytest.mark.parametrize("di_ending", ["", "\n", "\n\n"])
def test_pinned_sdk_guard_accepts_di_text_ending_in_newlines(
    tmp_path, di_ending
):
  """Real SDK rendering of a DI text that ends in newlines, as sample 00026
  does: the guard must accept what the SDK actually delivers."""
  openhands_sdk = pytest.importorskip("openhands.sdk")
  from pydantic import SecretStr

  llm = openhands_sdk.LLM(
      model="gpt-4o", api_key=SecretStr("test"), usage_id="test"
  )
  block = (
      f"\n{DEVELOPER_INSTRUCTION_HEADER}\n\nAlways output [NEEDLE"
      f" TEST]{di_ending}\n\n"
  )
  suffix = _BENCHMARK_CONTEXT + block
  agent = _build_openhands_agent_with_shared_llm(
      agent_class=openhands_sdk.Agent,
      condenser_class=_sdk_condenser_class(),
      llm=llm,
      mcp_config={},
      agent_context=build_openhands_agent_context(suffix),
  )
  conversation = _real_conversation(openhands_sdk, agent, tmp_path)

  evidence = verify_openhands_developer_instruction(
      conversation, suffix, agent=agent
  )

  assert evidence["needle_present"] is True


def test_pinned_sdk_leaves_the_system_message_untouched_without_developer_instruction():
  openhands_sdk = pytest.importorskip("openhands.sdk")
  from pydantic import SecretStr

  llm = openhands_sdk.LLM(
      model="gpt-4o", api_key=SecretStr("test"), usage_id="test"
  )
  agent = _build_openhands_agent_with_shared_llm(
      agent_class=openhands_sdk.Agent,
      condenser_class=_sdk_condenser_class(),
      llm=llm,
      mcp_config={},
      agent_context=build_openhands_agent_context(""),
  )

  assembled = agent.static_system_message + (agent.dynamic_context or "")

  assert OPENHANDS_SYSTEM_PROMPT_ANCHOR in assembled
  assert DEVELOPER_INSTRUCTION_HEADER not in assembled


def _real_conversation(openhands_sdk, agent, workspace):
  """Build a Conversation the way the backend does, tolerating the SDK's
  optional workspace argument across pinned versions."""
  try:
    return openhands_sdk.Conversation(agent=agent, workspace=str(workspace))
  except TypeError:
    return openhands_sdk.Conversation(agent=agent)


@pytest.mark.parametrize("placement", ["system", "user"])
def test_pinned_sdk_guard_passes_on_a_real_conversation_at_construction(
    tmp_path,
    placement,
):
  """Guard a freshly constructed real Conversation, which the hand-built
  `SystemPromptEvent` tests above cannot reach.

  SDK 1.40.1 creates no `SystemPromptEvent` until the agent first steps, so a
  guard demanding one rejects a correct injection.
  """
  openhands_sdk = pytest.importorskip("openhands.sdk")
  from pydantic import SecretStr

  llm = openhands_sdk.LLM(
      model="gpt-4o", api_key=SecretStr("test"), usage_id="test"
  )
  suffix = _BENCHMARK_CONTEXT + (_BLOCK if placement == "system" else "")
  agent = _build_openhands_agent_with_shared_llm(
      agent_class=openhands_sdk.Agent,
      condenser_class=_sdk_condenser_class(),
      llm=llm,
      mcp_config={},
      agent_context=build_openhands_agent_context(suffix),
  )
  conversation = _real_conversation(openhands_sdk, agent, tmp_path)

  evidence = verify_openhands_developer_instruction(
      conversation, suffix, agent=agent
  )

  assert evidence["needle_present"] is (placement == "system")
  assert evidence["vendor_anchor_present"] is True


def test_pinned_sdk_guard_passes_on_a_real_conversation_without_instructions(
    tmp_path,
):
  """A manual caller may supply no suffix; the vendor prompt must survive."""
  openhands_sdk = pytest.importorskip("openhands.sdk")
  from pydantic import SecretStr

  llm = openhands_sdk.LLM(
      model="gpt-4o", api_key=SecretStr("test"), usage_id="test"
  )
  agent = _build_openhands_agent_with_shared_llm(
      agent_class=openhands_sdk.Agent,
      condenser_class=_sdk_condenser_class(),
      llm=llm,
      mcp_config={},
      agent_context=build_openhands_agent_context(""),
  )
  conversation = _real_conversation(openhands_sdk, agent, tmp_path)

  evidence = verify_openhands_developer_instruction(
      conversation, "", agent=agent
  )

  assert evidence["needle_present"] is False
  assert evidence["vendor_anchor_present"] is True
