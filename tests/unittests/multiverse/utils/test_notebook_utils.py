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

"""Tests for multiverse.utils.notebook_utils."""

import signal
import threading
import time

import pytest

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.utils import notebook_utils
from multiverse.utils.notebook_utils import execute_assertion_code
from multiverse.utils.notebook_utils import execute_assertion_code_within_budget


def test_main_guarded_assertion_is_actually_executed():
  """Local assertion execution must match a top-level notebook cell."""
  code = (
      "def verify():\n"
      "  assert False, 'guarded verifier ran'\n"
      "\n"
      "if __name__ == '__main__':\n"
      "  verify()\n"
  )

  success, message, failing_line = execute_assertion_code(code)

  assert success is False
  assert message == "guarded verifier ran"
  assert failing_line == 2


def test_system_exit_is_a_scored_failure_not_a_process_exit():
  success, message, failing_line = execute_assertion_code(
      "raise SystemExit('verifier requested exit')"
  )

  assert success is False
  assert message == "SystemExit: verifier requested exit (line 1)"
  assert failing_line == 1


def test_assertion_read_timeout_is_unscored_transient_infra():
  code = (
      "import requests.exceptions as rx\n"
      "raise rx.ReadTimeout('provider read timed out')"
  )

  with pytest.raises(EvaluationDispositionError) as raised:
    execute_assertion_code(code)

  assert raised.value.disposition == "transient_infra"
  assert raised.value.error_kind == "assertion_transport"
  assert raised.value.phase == "assertion"


def test_structured_invalid_key_in_assertion_is_setup_infra():
  code = (
      "from google.genai import errors\n"
      "raise errors.ClientError(400, {'error': {'code': 400,"
      " 'status': 'API_KEY_INVALID', 'message': 'rejected'}})"
  )

  with pytest.raises(EvaluationDispositionError) as raised:
    execute_assertion_code(code)

  assert raised.value.disposition == "setup_infra"
  assert raised.value.error_kind == "authentication"
  assert raised.value.http_status == 400
  assert raised.value.phase == "assertion"


def test_unclassified_provider_assertion_error_is_unresolved():
  code = (
      "ProviderError = type('ProviderError', (Exception,),"
      " {'__module__': 'google.genai.errors'})\n"
      "error = ProviderError('untrusted prose')\n"
      "error.code = 400\n"
      "raise error"
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    execute_assertion_code(code)

  assert raised.value.error_kind == "assertion_provider_unclassified"
  assert raised.value.provider == "google"
  assert raised.value.http_status == 400
  assert raised.value.phase == "assertion"
  assert "unclassified provider exception" in (
      raised.value.unresolved_failure_record()["detail"]
  )


def test_raw_http_auth_status_in_assertion_is_unresolved_without_provider():
  code = (
      "HTTPStatusError = type('HTTPStatusError', (Exception,),"
      " {'__module__': 'httpx'})\n"
      "error = HTTPStatusError('local control endpoint rejected request')\n"
      "error.status_code = 401\n"
      "raise error"
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    execute_assertion_code(code)

  assert raised.value.error_kind == "assertion_http_status_unclassified"
  assert raised.value.provider is None
  assert raised.value.http_status is None
  assert raised.value.phase == "assertion"
  assert "ambiguous HTTP authentication status" in (
      raised.value.unresolved_failure_record()["detail"]
  )


def test_generic_provider_looking_prose_is_scored_not_infra():
  success, message, failing_line = execute_assertion_code(
      "raise RuntimeError('503 service unavailable')"
  )

  assert success is False
  assert message == "RuntimeError: 503 service unavailable (line 1)"
  assert failing_line == 1


@pytest.mark.parametrize("statement", ["{}['missing']", "len(None)"])
def test_verifier_program_errors_are_scored_failures(statement):
  success, message, failing_line = execute_assertion_code(statement)

  assert success is False
  assert message.startswith(("KeyError:", "TypeError:"))
  assert message.endswith("(line 1)")
  assert failing_line == 1


def test_execute_db_init_skips_locked_env_installs(monkeypatch):
  from multiverse.utils import notebook_utils

  invoked = []
  monkeypatch.setattr(
      notebook_utils.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )

  notebook_utils.execute_db_init(
      "!pip install uv\n"
      "!uv pip install -r /content/APIs/requirements.txt\n"
      "value = 1\n"
  )

  assert invoked == []


def test_execute_db_init_rejects_unexpected_install_commands(monkeypatch):
  from multiverse.utils import notebook_utils

  invoked = []
  monkeypatch.setattr(
      notebook_utils.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )

  with pytest.raises(RuntimeError, match="locked runtime"):
    notebook_utils.execute_db_init("!pip install requests\nvalue = 1\n")

  assert invoked == []


def test_execute_db_init_still_runs_ordinary_shell_commands(monkeypatch):
  from multiverse.utils import notebook_utils

  invoked = []
  monkeypatch.setattr(
      notebook_utils.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )

  notebook_utils.execute_db_init("!echo db-init-side-effect\nvalue = 1\n")

  assert len(invoked) == 1
  assert invoked[0][0][0] == "echo db-init-side-effect"


# --- shared final-assertion budget (native path) ---


def _assert_budget_exceeded(raised):
  assert raised.value.disposition_record() == {
      "disposition": "transient_infra",
      "error_kind": "assertion_budget_exceeded",
      "phase": "assertion",
  }


def test_budgeted_assertion_returns_verdict_and_disarms_timer():
  previous = signal.getsignal(signal.SIGALRM)

  assert execute_assertion_code_within_budget("assert 1 == 2, 'no'", 30) == (
      False,
      "no",
      1,
  )
  assert execute_assertion_code_within_budget("x = 1", 30) == (
      True,
      "success",
      None,
  )
  assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
  assert signal.getsignal(signal.SIGALRM) is previous


def test_slow_verifier_is_interrupted_as_transient_not_scored():
  started = time.monotonic()
  with pytest.raises(TransientInfrastructureError) as raised:
    execute_assertion_code_within_budget(
        "import time\nwhile True:\n  time.sleep(0.05)\n", 0.2
    )
  _assert_budget_exceeded(raised)
  assert time.monotonic() - started < 2
  assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_verifier_catching_exception_cannot_absorb_budget_interrupt():
  code = (
      "import time\n"
      "try:\n"
      "  time.sleep(5)\n"
      "except Exception:\n"
      "  pass\n"
      "assert True\n"
  )
  with pytest.raises(TransientInfrastructureError) as raised:
    execute_assertion_code_within_budget(code, 0.2)
  _assert_budget_exceeded(raised)


def test_bare_except_swallow_is_reinterrupted_and_late_verdict_discarded(
    monkeypatch,
):
  monkeypatch.setattr(notebook_utils, "_BUDGET_REINTERRUPT_SECONDS", 0.05)
  code = (
      "import time\n"
      "for _ in range(3):\n"
      "  try:\n"
      "    time.sleep(5)\n"
      "  except:\n"
      "    pass\n"
      "assert True\n"
  )
  with pytest.raises(TransientInfrastructureError) as raised:
    execute_assertion_code_within_budget(code, 0.1)
  _assert_budget_exceeded(raised)


def test_off_main_thread_late_verdict_is_not_scored():
  outcome = {}

  def run():
    try:
      outcome["result"] = execute_assertion_code_within_budget(
          "import time\ntime.sleep(0.3)\n", 0.05
      )
    except TransientInfrastructureError as error:
      outcome["error"] = error

  worker = threading.Thread(target=run)
  worker.start()
  worker.join(5)
  assert outcome["error"].error_kind == "assertion_budget_exceeded"
