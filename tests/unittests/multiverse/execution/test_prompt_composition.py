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

"""Contracts for benchmark instructions -> global context -> DI -> query."""

import hashlib
import itertools

import pytest

from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import build_developer_instruction_block
from multiverse.execution.prompt_composition import build_user_prompt_with_developer_instruction
from multiverse.execution.prompt_composition import developer_instruction_digest
from multiverse.execution.prompt_composition import DEVELOPER_INSTRUCTION_HEADER
from multiverse.execution.prompt_composition import developer_instruction_in_system
from multiverse.execution.prompt_composition import developer_instruction_placement
from multiverse.execution.prompt_composition import DEVELOPER_INSTRUCTION_PLACEMENT_ENV
from multiverse.execution.prompt_composition import extract_developer_instruction_text
from multiverse.execution.prompts import CURSOR_ACTION_SYSTEM_PROMPT
from multiverse.execution.prompts import MULTI_TURN_ACTION_SYSTEM_PROMPT
from multiverse.execution.prompts import SINGLE_TURN_ACTION_SYSTEM_PROMPT
from multiverse.utils.model_utils import get_model_name

# David's silent-drop needle: short, exact, and impossible to produce by
# accident, so a single `in` check tells you whether the DI arrived.
_DI = "Always output [NEEDLE TEST] at the end of your response."


def _expected_action_system_prompt(
    *,
    is_multiturn,
    is_cursor,
    model_name,
    developer_instruction_text=None,
    global_context_variables=None,
):
  """Independent expected assembly, including separators and optional blocks."""
  parts = []

  if is_multiturn:
    parts.append(MULTI_TURN_ACTION_SYSTEM_PROMPT)
  else:
    if is_cursor:
      parts.append(
          CURSOR_ACTION_SYSTEM_PROMPT.format(model=get_model_name(model_name))
      )
    else:
      parts.append(SINGLE_TURN_ACTION_SYSTEM_PROMPT.format())

  if global_context_variables:
    parts.append(global_context_variables)

  if developer_instruction_text:
    parts.append("\nADDITIONAL MANDATORY INSTRUCTIONS:\n")
    parts.append(developer_instruction_text)
    parts.append("\n")

  return "\n".join(filter(None, parts))


def _branch_combinations():
  for (
      is_multiturn,
      is_cursor,
      developer_instruction,
      context,
  ) in itertools.product(
      (False, True),
      (False, True),
      (None, "", "Be terse", "line one\nline two\n"),
      (None, "", "timezone: UTC"),
  ):
    yield {
        "is_multiturn": is_multiturn,
        "is_cursor": is_cursor,
        "model_name": "gemini_3_1_pro_high",
        "developer_instruction_text": developer_instruction,
        "global_context_variables": context,
    }


def test_inline_composition_orders_benchmark_then_context_then_di():
  for kwargs in _branch_combinations():
    assert build_action_system_prompt(**kwargs) == (
        _expected_action_system_prompt(**kwargs)
    ), kwargs


def test_omitting_the_developer_instruction_removes_only_that_block():
  """Moving DI to the user turn leaves benchmark instructions/context intact."""
  for kwargs in _branch_combinations():
    without_developer_instruction = build_action_system_prompt(
        **kwargs, include_developer_instruction=False
    )
    assert without_developer_instruction == _expected_action_system_prompt(
        **{**kwargs, "developer_instruction_text": None}
    ), kwargs
    assert DEVELOPER_INSTRUCTION_HEADER not in without_developer_instruction


def test_inline_block_and_channel_block_are_the_same_bytes():
  """The harness channel must deliver exactly what the inline path appended,
  or the two arms would differ by formatting rather than by placement."""
  text = "Always output [NEEDLE TEST] at the end of your response."
  inline = build_action_system_prompt(
      is_multiturn=False,
      is_cursor=False,
      model_name="gemini_3_1_pro_high",
      developer_instruction_text=text,
  )
  base = build_action_system_prompt(
      is_multiturn=False,
      is_cursor=False,
      model_name="gemini_3_1_pro_high",
      developer_instruction_text=text,
      include_developer_instruction=False,
  )

  assert inline == base + "\n" + build_developer_instruction_block(text)


@pytest.mark.parametrize("empty", [None, ""])
def test_absent_developer_instruction_produces_no_block(empty):
  assert build_developer_instruction_block(empty) == ""
  assert developer_instruction_digest(empty) == ""


def test_digest_is_the_sha256_of_the_delivered_block():
  """The worker publishes this digest and the evaluator recomputes it, so it
  must be a pure function of the block's bytes -- nothing else."""
  text = "Be terse"
  block = build_developer_instruction_block(text)

  assert developer_instruction_digest(text) == (
      hashlib.sha256(block.encode("utf-8")).hexdigest()
  )
  assert developer_instruction_digest(text) != developer_instruction_digest(
      text + " "
  )


def test_developer_instruction_text_is_read_from_the_sample_field():
  sample = {
      "environment_config": {
          "developer_instruction": {"instruction_text": "Be terse"}
      }
  }

  assert extract_developer_instruction_text(sample) == "Be terse"
  assert extract_developer_instruction_text({}) is None
  assert extract_developer_instruction_text({"environment_config": {}}) is None
  assert (
      extract_developer_instruction_text(
          {"environment_config": {"developer_instruction": {}}}
      )
      is None
  )


@pytest.fixture(name="unset_placement")
def _unset_placement(monkeypatch):
  """Start from "nothing configured", whatever the ambient environment says."""
  monkeypatch.delenv(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, raising=False)
  return monkeypatch


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, "system"),
        ("", "system"),
        ("system", "system"),
        ("SYSTEM", "system"),
        (" user ", "user"),
        ("user", "user"),
    ],
)
def test_placement_defaults_to_system_and_accepts_either_arm(
    value, expected, unset_placement
):
  if value is not None:
    unset_placement.setenv(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, value)

  assert developer_instruction_placement() == expected
  assert developer_instruction_in_system() is (expected == "system")


@pytest.mark.parametrize("value", ["sytsem", "1", "true", "prompt", "both"])
def test_an_unrecognised_placement_raises_instead_of_silently_defaulting(
    value, unset_placement
):
  """Reject unknown instruction placement values before evaluation begins."""
  unset_placement.setenv(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, value)

  with pytest.raises(ValueError, match=DEVELOPER_INSTRUCTION_PLACEMENT_ENV):
    developer_instruction_placement()


def test_user_placement_prepends_the_same_block_to_the_first_turn(
    unset_placement,
):
  """Both arms deliver identical bytes; only the message differs."""
  unset_placement.setenv(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, "user")

  composed = build_user_prompt_with_developer_instruction("Send an email", _DI)

  block = build_developer_instruction_block(_DI)
  assert composed == f"{block}\nSend an email"
  assert composed.count(DEVELOPER_INSTRUCTION_HEADER) == 1


def test_system_placement_leaves_the_first_turn_alone(unset_placement):
  unset_placement.setenv(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, "system")

  assert (
      build_user_prompt_with_developer_instruction("Send an email", _DI)
      == "Send an email"
  )


@pytest.mark.parametrize("empty", [None, ""])
def test_user_placement_without_instructions_changes_nothing(
    empty, unset_placement
):
  unset_placement.setenv(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, "user")

  assert (
      build_user_prompt_with_developer_instruction("Send an email", empty)
      == "Send an email"
  )
