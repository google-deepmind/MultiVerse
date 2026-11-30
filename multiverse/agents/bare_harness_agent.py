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

"""Agent that uses a language model to respond to queries."""

from typing import Any
from typing import Dict
from typing import List
from typing import Tuple

from tenacity import RetryError

from multiverse.agents.base import BaseAgent
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.providers.messages import BaseMessage
from multiverse.utils.misc_utils import get_text_from_response
from multiverse.utils.misc_utils import parse_user_response
from multiverse.utils.model_utils import invoke_with_retry
from multiverse.utils.model_utils import process_model_response


class BareHarnessAgent(BaseAgent):
  """A simple agent that uses a LLM to respond to queries."""

  def __init__(self, config: Dict[str, Any], tools: List[Any]):
    """Initializes the agent with its specific configuration and available tools.

    Args:
      config: A dictionary containing the agent's configuration.
      tools: A list of tool objects that the agent can use.
    Raises:
      ValueError: If the agent configuration is invalid.
    """
    super().__init__(config, tools)
    model_name = self.config.get("model")
    model_obj = self.config.get("model_obj")

    if model_obj:
      self.llm_with_tools = model_obj
      self.llm = model_obj
    else:
      st_config = self.config.get("ST_configuration")
      mt_config = self.config.get("MT_configuration")

      if mt_config:
        self.llm_with_tools = mt_config["action_agent"]
        self.llm = mt_config["simulated_user_agent"]
      elif st_config:
        self.llm_with_tools = st_config["agent"]
        self.llm = st_config["agent"]
      else:
        # This path indicates a configuration error from the caller.
        raise ValueError(
            "Bare harness agent configuration must include 'ST_configuration'"
            " or 'MT_configuration'."
        )

    self.MAX_API_RETRIES = 10

  def step(
      self, messages: List[Any], call_type: str = "default"
  ) -> Tuple[Any, Any]:
    """Step function for the agent.

    Args:
      messages: A list of messages in the conversation.
      call_type: The type of call to make.

    Returns:
      A tuple of the model response and a dictionary of execution context
      information.
    """

    try:
      if call_type == "user_simulation":
        if self.llm is None:
          raise HarnessInternalError(
              harness="user_simulator", error_kind="model_unavailable"
          )
        model_response = invoke_with_retry(self.llm, messages)
        response_str = get_text_from_response(model_response)
        response_type, response_content = parse_user_response(response_str)
        if response_type == "RESPONSE":
          return response_content, {}
        elif response_type == "COMPLETED":
          return None, {}
        else:
          for i in range(self.MAX_API_RETRIES):
            print(f"Retry no {i + 1}")
            print(
                BaseMessage(
                    content=model_response.content,
                    type="User Simulation Model Response",
                ).pretty_print()
            )
            model_response = invoke_with_retry(self.llm, messages)
            response_str = get_text_from_response(model_response)
            response_type, response_content = parse_user_response(response_str)
            if response_type == "RESPONSE":
              return response_content, {}
            elif response_type == "COMPLETED":
              return None, {}
          # ``None`` is reserved for the simulator's explicit completion
          # marker. Treating exhausted malformed/empty generations as the
          # same value silently ends a multi-turn task and can penalize the
          # action model without giving it another turn.
          raise HarnessInternalError(
              harness="user_simulator", error_kind="malformed_output"
          )
      elif (
          call_type == "action_agent"
          or call_type == "function_response"
          or call_type == "default"
      ):
        model_response = invoke_with_retry(self.llm_with_tools, messages)
        response = process_model_response(model_response, self.tools)
        # Tool results are model-visible data, not a trusted skip channel.
        # Validators may echo model-selected arguments such as "service
        # unavailable". The model may recover from an ordinary tool error;
        # if it does not, the run remains a scored model outcome.
        # Surface per-call token usage for result/cost reporting.
        usage = getattr(model_response, "usage_metadata", None)
        if usage:
          response["usage"] = usage
        return model_response, response
      else:
        raise ValueError(f"Unknown call type: {call_type}")
    except RetryError as e:
      original_exception = e.last_attempt.exception()
      # Terminal-outcome-aware clients already classified these failures from
      # trusted SDK evidence.  Never let a phrase inside their diagnostic
      # replace that authoritative type with the text classification below.
      if isinstance(
          original_exception,
          (
              EvaluationDispositionError,
              UnscoredExecutionError,
              ScoreableModelError,
          ),
      ):
        raise original_exception
      # `from original_exception` preserves the cause chain (traceback);
      # the message embeds the phrase the termination classifier matches
      # ("prompt too long" -> context_window).
      if "prompt is too long" in str(original_exception):
        raise Exception(  # pylint: disable=broad-exception-raised
            f"Prompt too long error: {original_exception}"
        ) from original_exception
      elif "Invalid argument provided to Gemini" in str(original_exception):
        raise Exception(  # pylint: disable=broad-exception-raised
            f"Invalid argument error: {original_exception}"
        ) from original_exception
      else:
        raise original_exception
    except Exception:
      raise
