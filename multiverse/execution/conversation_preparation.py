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

"""Prompt construction for action agents."""

from multiverse.execution.prompts import SINGLE_TURN_ACTION_USER_PROMPT
from multiverse.execution.prompts import SINGLE_TURN_ACTION_USER_PROMPT_WITH_ADDITIONAL_DATA


class ConversationPreparer:
  """Build action-agent prompt strings."""

  @staticmethod
  def prepare_query(
      query_text: str,
      additional_data: str = None,
  ) -> str:
    """Prepare the final query with optional additional data."""
    if not query_text:
      raise Exception("No query text found in the notebook.")

    if additional_data:
      return SINGLE_TURN_ACTION_USER_PROMPT_WITH_ADDITIONAL_DATA.format(
          query=query_text, additional_data=additional_data
      )
    else:
      return SINGLE_TURN_ACTION_USER_PROMPT.format(query=query_text)
