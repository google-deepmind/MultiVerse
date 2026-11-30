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

"""Tests for multiverse.agents.bare_harness_agent."""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.agents.bare_harness_agent import BareHarnessAgent
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError


class TestBareHarnessAgentModuleResolution(unittest.TestCase):
  """Tests that BareHarnessAgent.step() correctly resolves module names via process_model_response."""

  def _create_agent(self, modules):
    """Create an BareHarnessAgent with a mock LLM and the given modules list."""
    mock_llm = MagicMock()
    config = {
        "model": "test_model",
        "model_obj": mock_llm,
    }
    return BareHarnessAgent(config, modules)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  @patch("multiverse.utils.model_utils.execute_func")
  def test_step_resolves_whatsup_not_messages(
      self, mock_execute_func, mock_invoke
  ):
    """When both 'messages' and 'whatsup' modules are present,
    whatsup_list_messages should resolve to whatsup module."""
    mock_execute_func.return_value = "Messages listed"
    mock_invoke.return_value = SimpleNamespace(
        content="",
        tool_calls=[{
            "id": "1",
            "name": "whatsup_list_messages",
            "args": {"chat_jid": "x"},
        }],
    )

    agent = self._create_agent(["messages", "whatsup"])
    _, response = agent.step([], call_type="action_agent")

    self.assertTrue(response["function_call"])
    self.assertEqual(response["function_responses"][0]["status"], "success")
    mock_execute_func.assert_called_once_with(
        "whatsup", "list_messages", {"chat_jid": "x"}
    )

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  @patch("multiverse.utils.model_utils.execute_func")
  def test_step_resolves_longer_prefix_module(
      self, mock_execute_func, mock_invoke
  ):
    """google_maps_live should match before google_maps for google_maps_live_* tools."""
    mock_execute_func.return_value = "Directions found"
    mock_invoke.return_value = SimpleNamespace(
        content="",
        tool_calls=[{
            "id": "1",
            "name": "google_maps_live_get_directions",
            "args": {"origin": "A"},
        }],
    )

    agent = self._create_agent(["google_maps", "google_maps_live"])
    _, response = agent.step([], call_type="action_agent")

    self.assertTrue(response["function_call"])
    mock_execute_func.assert_called_once_with(
        "google_maps_live", "get_directions", {"origin": "A"}
    )


class TestBareHarnessAgentUserSimulation(unittest.TestCase):
  """Tests tagged and plain-text user-simulation responses."""

  def _create_mt_agent(self):
    """Create an BareHarnessAgent with MT configuration."""
    mock_action_llm = MagicMock()
    mock_user_llm = MagicMock()
    config = {
        "agent_type": "bare_harness_agent",
        "model": "test_model",
        "MT_configuration": {
            "action_agent": mock_action_llm,
            "simulated_user_agent": mock_user_llm,
        },
    }
    agent = BareHarnessAgent(config, ["gridwell_mail"])
    return agent, mock_user_llm

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_july31_exact_user_simulator_google_429_keeps_phase(
      self, mock_invoke
  ):
    """The exact archived user-simulator disposition survives unchanged."""
    from concurrent.futures import Future

    from tenacity import RetryError

    archived_error = ProviderInfrastructureError(
        provider="google",
        error_kind="rate_limit",
        http_status=429,
        phase="user_simulation",
        disposition="transient_infra",
        detail="provider quota exhausted",
    )
    exhausted_attempt = Future()
    exhausted_attempt.set_exception(archived_error)
    mock_invoke.side_effect = RetryError(exhausted_attempt)
    agent, _ = self._create_mt_agent()

    with self.assertRaises(ProviderInfrastructureError) as raised:
      agent.step([], call_type="user_simulation")

    self.assertIs(raised.exception, archived_error)
    self.assertEqual(
        raised.exception.disposition_record(),
        {
            "disposition": "transient_infra",
            "error_kind": "rate_limit",
            "provider": "google",
            "http_status": 429,
            "phase": "user_simulation",
        },
    )

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_empty_tagged_output_retries(self, mock_invoke):
    agent, _ = self._create_mt_agent()
    mock_invoke.side_effect = [
        SimpleNamespace(content="<response></response>"),
        SimpleNamespace(content="<response>Try again</response>"),
    ]

    result, _ = agent.step([], call_type="user_simulation")

    self.assertEqual(result, "Try again")
    self.assertEqual(mock_invoke.call_count, 2)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_tagged_completion_marker_returns_none(self, mock_invoke):
    """A completion marker inside <response> tags ends the conversation."""
    agent, _ = self._create_mt_agent()
    mock_invoke.return_value = SimpleNamespace(
        content="<response></completed></response>"
    )
    result, _ = agent.step([], call_type="user_simulation")
    self.assertIsNone(result)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_plain_text_accepted(self, mock_invoke):
    """Plain text is accepted without retries."""
    agent, _ = self._create_mt_agent()
    mock_invoke.return_value = SimpleNamespace(content="Yes")
    result, _ = agent.step([], call_type="user_simulation")
    self.assertEqual(result, "Yes")
    mock_invoke.assert_called_once()

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_empty_plain_text_retries_instead_of_completing(self, mock_invoke):
    """Empty visible content is malformed; only </completed> ends the task."""
    agent, _ = self._create_mt_agent()
    mock_invoke.side_effect = [
        SimpleNamespace(content=""),
        SimpleNamespace(content="   "),
        SimpleNamespace(content="Here is the promised meeting link."),
    ]

    result, _ = agent.step([], call_type="user_simulation")

    self.assertEqual(result, "Here is the promised meeting link.")
    self.assertEqual(mock_invoke.call_count, 3)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_completion_marker_after_empty_retry_still_completes(
      self, mock_invoke
  ):
    agent, _ = self._create_mt_agent()
    mock_invoke.side_effect = [
        SimpleNamespace(content=""),
        SimpleNamespace(content="</completed>"),
    ]

    result, _ = agent.step([], call_type="user_simulation")

    self.assertIsNone(result)
    self.assertEqual(mock_invoke.call_count, 2)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_none_content_retries_instead_of_becoming_text(self, mock_invoke):
    agent, _ = self._create_mt_agent()
    mock_invoke.side_effect = [
        SimpleNamespace(content=None),
        SimpleNamespace(content="Recovered"),
    ]

    result, _ = agent.step([], call_type="user_simulation")

    self.assertEqual(result, "Recovered")
    self.assertEqual(mock_invoke.call_count, 2)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_empty_exhaustion_never_impersonates_completion(self, mock_invoke):
    agent, _ = self._create_mt_agent()
    mock_invoke.return_value = SimpleNamespace(content="  ")

    with self.assertRaises(HarnessInternalError) as raised:
      agent.step([], call_type="user_simulation")

    self.assertEqual(raised.exception.harness, "user_simulator")
    self.assertEqual(raised.exception.error_kind, "malformed_output")
    self.assertEqual(mock_invoke.call_count, 1 + agent.MAX_API_RETRIES)

  def test_missing_user_simulator_never_impersonates_completion(self):
    agent, _ = self._create_mt_agent()
    agent.llm = None

    with self.assertRaises(HarnessInternalError) as raised:
      agent.step([], call_type="user_simulation")

    self.assertEqual(raised.exception.harness, "user_simulator")
    self.assertEqual(raised.exception.error_kind, "model_unavailable")

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_completed_returns_none(self, mock_invoke):
    """A bare </completed> returns None (completed)."""
    agent, _ = self._create_mt_agent()
    mock_invoke.return_value = SimpleNamespace(content="</completed>")
    result, _ = agent.step([], call_type="user_simulation")
    self.assertIsNone(result)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_response_tags_still_work(self, mock_invoke):
    """<response> tags still work if the model happens to use them."""
    agent, _ = self._create_mt_agent()
    mock_invoke.return_value = SimpleNamespace(
        content="<response>Sure thing</response>"
    )
    result, _ = agent.step([], call_type="user_simulation")
    self.assertEqual(result, "Sure thing")


class TestUserSimInfraPropagation(unittest.TestCase):
  """A user-sim LLM that is still down after the unified retry policy must
  surface as an exception (→ OUTPUT_SKIPPED → re-runnable infra skip), never
  be conflated with a completed conversation."""

  def _create_mt_agent(self):
    config = {
        "agent_type": "bare_harness_agent",
        "model": "test_model",
        "MT_configuration": {
            "action_agent": MagicMock(),
            "simulated_user_agent": MagicMock(),
        },
    }
    return BareHarnessAgent(config, ["gridwell_mail"])

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_persistent_user_sim_failure_raises_original_exception(
      self, mock_invoke
  ):
    from concurrent.futures import Future

    from tenacity import RetryError

    attempt = Future()
    attempt.set_exception(
        TimeoutError("Gemini API call timed out after 240s for model x")
    )
    mock_invoke.side_effect = RetryError(attempt)

    agent = self._create_mt_agent()
    with self.assertRaises(TimeoutError):
      agent.step([], call_type="user_simulation")


if __name__ == "__main__":
  unittest.main()


class TestPromptTooLongClassification(unittest.TestCase):
  """A 'prompt is too long' failure must surface with the phrase embedded so
  termination_reason_from_error_text classifies it as context_window, not
  'malformed'."""

  def _agent(self):
    config = {"model": "test_model", "model_obj": MagicMock()}
    return BareHarnessAgent(config, ["gridwell_mail"])

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_prompt_too_long_classifies_as_context_window(self, mock_invoke):
    from concurrent.futures import Future

    from tenacity import RetryError

    from multiverse.execution.engine import termination_reason_from_error_text

    attempt = Future()
    attempt.set_exception(Exception("prompt is too long: 250000 tokens"))
    mock_invoke.side_effect = RetryError(attempt)

    agent = self._agent()
    with self.assertRaises(Exception) as ctx:
      agent.step([], call_type="action_agent")
    self.assertEqual(
        termination_reason_from_error_text(str(ctx.exception)),
        "context_window",
    )

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_typed_unscored_error_wins_over_text_phrase(self, mock_invoke):
    from concurrent.futures import Future

    from tenacity import RetryError

    classified = UnscoredExecutionError(
        error_kind="policy_block",
        phase="gemini_inference",
        detail="prompt is too long according to the provider safety filter",
    )
    attempt = Future()
    attempt.set_exception(classified)
    mock_invoke.side_effect = RetryError(attempt)

    with self.assertRaises(UnscoredExecutionError) as ctx:
      self._agent().step([], call_type="action_agent")
    self.assertIs(ctx.exception, classified)

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  def test_scoreable_error_wins_over_text_phrase(self, mock_invoke):
    from concurrent.futures import Future

    from tenacity import RetryError

    classified = ScoreableModelError(
        error_kind="malformed",
        detail="Invalid argument provided to Gemini by the model",
    )
    attempt = Future()
    attempt.set_exception(classified)
    mock_invoke.side_effect = RetryError(attempt)

    with self.assertRaises(ScoreableModelError) as ctx:
      self._agent().step([], call_type="action_agent")
    self.assertIs(ctx.exception, classified)


class TestToolResultCannotSelfSkip(unittest.TestCase):
  """Model-influenceable MultiVerse strings are never skip authority."""

  # Preserve the tool-error shape returned by execute_func.
  _EMBED_ERROR = (
      "An error occurred while executing the function: {'RuntimeError':"
      " 'RESOURCE_EXHAUSTED: embedding API failed after 5 retries for 100"
      " text(s): embedding API returned missing/None vector(s)'}."
  )

  def _agent(self):
    config = {"model": "test_model", "model_obj": MagicMock()}
    return BareHarnessAgent(config, ["generic_media"])

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  @patch("multiverse.utils.model_utils.execute_func")
  def test_tool_error_with_infra_words_remains_a_tool_result(
      self, mock_execute_func, mock_invoke
  ):
    mock_execute_func.return_value = self._EMBED_ERROR
    mock_invoke.return_value = SimpleNamespace(
        content="",
        tool_calls=[{
            "id": "1",
            "name": "generic_media_search",
            "args": {"search_query": "walkthrough"},
        }],
    )

    agent = self._agent()
    _, response = agent.step([], call_type="action_agent")
    self.assertTrue(response["function_call"])
    self.assertIn(
        "RESOURCE_EXHAUSTED", response["function_responses"][0]["response"]
    )

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  @patch("multiverse.utils.model_utils.execute_func")
  def test_non_infra_tool_error_not_gated(self, mock_execute_func, mock_invoke):
    # An ordinary tool error (bad args) keeps flowing back to the model.
    mock_execute_func.return_value = (
        "An error occurred while executing the function: {'ValueError':"
        " 'unknown media id'}."
    )
    mock_invoke.return_value = SimpleNamespace(
        content="",
        tool_calls=[{
            "id": "1",
            "name": "generic_media_search",
            "args": {"search_query": "x"},
        }],
    )

    agent = self._agent()
    _, response = agent.step([], call_type="action_agent")
    self.assertTrue(response["function_call"])

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  @patch("multiverse.utils.model_utils.execute_func")
  def test_valid_json_non_object_args_remain_a_scoreable_tool_error(
      self, mock_execute_func, mock_invoke
  ):
    """Boolean tool-call arguments must not become an infrastructure skip.
    JSON decoding can produce a Boolean; connector validation may reject it
    as ordinary model-visible feedback while the task remains scored."""
    mock_execute_func.return_value = (
        "An error occurred while executing the function: {'TypeError':"
        " 'tool arguments must be an object'}."
    )
    mock_invoke.return_value = SimpleNamespace(
        content="",
        tool_calls=[{
            "id": "bool-args",
            "name": "generic_media_search",
            "args": True,
        }],
    )

    _, response = self._agent().step([], call_type="action_agent")

    mock_execute_func.assert_called_once_with("generic_media", "search", True)
    self.assertTrue(response["function_call"])
    self.assertEqual(response["function_responses"][0]["status"], "success")
    self.assertIn(
        "tool arguments must be an object",
        response["function_responses"][0]["response"],
    )

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  @patch("multiverse.utils.model_utils.execute_func")
  def test_echoed_service_unavailable_argument_cannot_skip(
      self, mock_execute_func, mock_invoke
  ):
    mock_execute_func.return_value = (
        "An error occurred while executing the function: {'ValidationError':"
        " \"target_state must not be 'service unavailable'\"}"
    )
    mock_invoke.return_value = SimpleNamespace(
        content="",
        tool_calls=[{
            "id": "1",
            "name": "generic_media_update_status",
            "args": {"target_state": "service unavailable"},
        }],
    )
    _, response = self._agent().step([], call_type="action_agent")
    self.assertIn(
        "service unavailable", response["function_responses"][0]["response"]
    )

  @patch("multiverse.agents.bare_harness_agent.invoke_with_retry")
  @patch("multiverse.utils.model_utils.execute_func")
  def test_successful_result_mentioning_infra_phrase_not_gated(
      self, mock_execute_func, mock_invoke
  ):
    # A legitimate tool RESULT that merely mentions an infra phrase (a task
    # about rate limits) lacks the error prefix and must never skip the sample.
    mock_execute_func.return_value = (
        "Found 3 documents about RESOURCE_EXHAUSTED rate limit handling."
    )
    mock_invoke.return_value = SimpleNamespace(
        content="",
        tool_calls=[{
            "id": "1",
            "name": "generic_media_search",
            "args": {"search_query": "rate limit"},
        }],
    )

    agent = self._agent()
    _, response = agent.step([], call_type="action_agent")
    self.assertTrue(response["function_call"])
    self.assertEqual(response["function_responses"][0]["status"], "success")
