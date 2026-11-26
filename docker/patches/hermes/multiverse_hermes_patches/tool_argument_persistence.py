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

"""Keep Hermes's private native tool-call evidence exact.

Hermes 0.15.1 executes tools from the provider's raw response, but applies
``redact_sensitive_text`` to the serialized arguments before it writes the
assistant tool-call message to ``state.db``.  That display-oriented redactor
is intentionally lossy: unrelated strings can collapse to the same ``***``
or partially masked value.  MultiVerse uses ``state.db`` to prove how native
calls were grouped, so a lossy copy cannot support exact reconciliation with
the trusted MultiVerse request log.

This benchmark-image patch leaves Hermes's ordinary assistant-content and
logging redaction untouched.  It wraps the single persistence builder and
restores only ``tool_calls[].function.arguments`` from the raw provider object
after upstream has built the message.  The private Hermes profile is removed
at task teardown, and executed MultiVerse calls already retain these exact
arguments in MultiVerse's trusted call log.

Pinned to hermes-agent commit ``023149f6``.  Installed at Python startup via
``multiverse_hermes_patches.pth``; any upstream shape drift fails closed instead of
silently returning ambiguous native evidence.
"""

from __future__ import annotations

from functools import wraps
import sys


def _restore_exact_tool_arguments(persisted: dict, assistant_message) -> dict:
  """Restore raw provider arguments into one persisted assistant message."""
  raw_calls = getattr(assistant_message, "tool_calls", None) or []
  if not raw_calls:
    return persisted

  persisted_calls = persisted.get("tool_calls")
  if not isinstance(persisted_calls, list) or len(persisted_calls) != len(
      raw_calls
  ):
    raise RuntimeError(
        "Hermes tool-call persistence shape changed: raw and persisted call"
        " counts differ"
    )

  for index, (raw_call, persisted_call) in enumerate(
      zip(raw_calls, persisted_calls)
  ):
    raw_function = getattr(raw_call, "function", None)
    raw_name = getattr(raw_function, "name", None)
    raw_arguments = getattr(raw_function, "arguments", None)
    persisted_function = (
        persisted_call.get("function")
        if isinstance(persisted_call, dict)
        else None
    )
    if (
        not isinstance(raw_name, str)
        or not isinstance(raw_arguments, str)
        or not isinstance(persisted_function, dict)
        or persisted_function.get("name") != raw_name
    ):
      raise RuntimeError(
          f"Hermes tool-call persistence shape changed at call index {index}"
      )
    persisted_function["arguments"] = raw_arguments

  return persisted


def install() -> None:
  """Wrap Hermes's assistant-message persistence builder. Idempotent."""
  try:
    import agent.chat_completion_helpers as helpers
  except ImportError:
    return

  if getattr(helpers, "_multiverse_exact_tool_arguments_installed", False):
    return

  original = helpers.build_assistant_message

  @wraps(original)
  def _build_assistant_message(agent, assistant_message, finish_reason):
    persisted = original(agent, assistant_message, finish_reason)
    if not isinstance(persisted, dict):
      raise RuntimeError(
          "Hermes assistant-message persistence returned non-dict"
      )
    return _restore_exact_tool_arguments(persisted, assistant_message)

  helpers.build_assistant_message = _build_assistant_message
  helpers._multiverse_exact_tool_arguments_installed = True
  print(
      "[hermes-patch] exact structured tool-call arguments preserved in"
      " private state",
      file=sys.stderr,
      flush=True,
  )


install()
