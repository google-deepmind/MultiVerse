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

"""Runs the setup and assertion code of a task."""

import signal
import subprocess
import threading
import traceback as tb_mod
from typing import List
from typing import Optional
from typing import Tuple
from typing import Union

from multiverse.config import CONTENT_DIR
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import provider_unresolved_failure_from_exception
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.tool_server.infra import classify_infra_exception
from multiverse.tool_server.infra import has_provider_exception
from multiverse.tool_server.infra import http_status_from_exception
from multiverse.utils.db_init_filter import classify_db_init_shell_command
from multiverse.utils.exception_log import log_exception
from multiverse.utils.timing import real_clock

# Set global variable
ROOT_FOLDER = str(CONTENT_DIR)


# Execute/run Notebook Cells
def execute_code(code_blocks: Union[str, List[str]], code_type: str) -> None:
  """Execute code blocks with per-cell error reporting."""
  # Normalize input to a list
  if isinstance(code_blocks, str):
    code_blocks = [code_blocks]

  env = {"__builtins__": __builtins__}
  for index, code in enumerate(code_blocks):
    cell_num = index + 1
    print(f"*** Executing '{code_type}' cell no {cell_num} ***")
    try:
      exec(code, env, env)
    except Exception as e:
      log_exception(
          e, "code_execution", {"code_type": code_type, "cell_num": cell_num}
      )
      # Re-raise with cell context. Using `raise type(e)(msg)` would call
      # the original exception class's __init__ with a single string —
      # which doesn't work for pydantic.ValidationError (requires
      # `line_errors`) and similar classes with custom signatures, where
      # the reconstruction itself errors out and masks the real cause.
      # `from e` chains the original so its message and traceback remain
      # visible.
      raise RuntimeError(f"Cell {cell_num}: {e}") from e


def execute_assertion_code(
    code_blocks: Union[str, List[str]],
    *,
    raise_program_errors: bool = False,
) -> Tuple[bool, str, Optional[int]]:
  """Execute assertion code blocks and return structured result with failing line.

  Returns:
    Tuple of (success, error_message, failing_line_number).
    On success: (True, "success", None).
    On failure: (False, error_message, line_number_or_None).

  Gold replay may set raise_program_errors to distinguish a failed assertion
  from a defective assertion program. Existing scoring callers are unchanged.
  """
  if isinstance(code_blocks, str):
    code_blocks = [code_blocks]

  # Final-assertion notebook cells execute as the top-level program. Leaving
  # ``__name__`` out makes Python fall back to ``builtins.__name__``
  # ("builtins"), so a canonical ``if __name__ == "__main__":`` guard skips
  # the entire verifier and is then falsely reported as passing.
  env = {"__builtins__": __builtins__, "__name__": "__main__"}
  for index, code in enumerate(code_blocks):
    cell_num = index + 1
    print(f"*** Executing 'Final Assertion' cell no {cell_num} ***")
    try:
      exec(code, env, env)
    except (EvaluationDispositionError, UnscoredExecutionError):
      # Assertion helpers may call typed MultiVerse/provider boundaries.
      # Their outcome is not an assertion verdict and must survive unchanged.
      raise
    except (Exception, SystemExit) as e:
      if has_provider_exception(e):
        provider_disposition = provider_infra_disposition_from_exception(e)
        if provider_disposition is not None:
          provider_disposition = {
              **provider_disposition,
              "phase": "assertion",
          }
          raise EvaluationDispositionError(
              "provider infrastructure during final assertion execution",
              **provider_disposition,
          ) from e
        unresolved = provider_unresolved_failure_from_exception(
            e,
            error_kind="assertion_provider_unclassified",
            phase="assertion",
        )
        raise UnscoredExecutionError(
            error_kind=unresolved["error_kind"],
            provider=unresolved.get("provider"),
            http_status=unresolved.get("http_status"),
            phase=unresolved["phase"],
            detail=(
                f"final assertion cell {cell_num} raised an unclassified"
                " provider exception"
            ),
            persist_detail=True,
        ) from e
      if classify_infra_exception(e) is not None:
        raise TransientInfrastructureError(
            error_kind="assertion_transport",
            phase="assertion",
            detail=f"final assertion cell {cell_num} raised {type(e).__name__}",
        ) from e
      if http_status_from_exception(e) in {401, 403}:
        # A raw HTTP auth status proves that no assertion verdict exists, but
        # not which local/provider component owned the request.
        raise UnscoredExecutionError(
            error_kind="assertion_http_status_unclassified",
            phase="assertion",
            detail=(
                f"final assertion cell {cell_num} raised an ambiguous HTTP"
                " authentication status"
            ),
            persist_detail=True,
        ) from e
      if raise_program_errors and not isinstance(e, AssertionError):
        raise
      # Extract the failing line number from the traceback
      failing_line = None
      tb = tb_mod.extract_tb(e.__traceback__)
      for frame in reversed(tb):
        if frame.filename == "<string>":
          failing_line = frame.lineno
          break
      print(f"\n### Error executing final assertion code ###\n")
      print(f"Traceback:\n{tb_mod.format_exc()}")
      message = str(e)
      if not isinstance(e, AssertionError):
        message = f"{type(e).__name__}: {message}"
        if failing_line is not None:
          message += f" (line {failing_line})"
      return False, message, failing_line

  print("\n### Final assertions passed ###\n")
  return True, "success", None


# After the budget expires, SIGALRM re-fires at this interval so code that
# swallows one interrupt (bare ``except:``) is interrupted again.
_BUDGET_REINTERRUPT_SECONDS = 5.0


class _BudgetInterrupt(BaseException):
  """Raised by SIGALRM; BaseException so ``except Exception`` cannot eat it."""


def run_within_wall_clock_budget(
    call, budget_seconds: float, *, error_kind: str, phase: str, subject: str
):
  """Run ``call()`` in this process under one wall-clock budget.

  On the main thread a SIGALRM interval timer interrupts the call at the
  budget. Off the main thread nothing can interrupt it, but the elapsed check
  below still discards a late result. Any run past the budget raises
  transient_infra with ``error_kind``; it is never scored.
  """
  started = real_clock()
  armed = threading.current_thread() is threading.main_thread() and hasattr(
      signal, "setitimer"
  )
  active = True
  fired = False

  def _interrupt(signum, frame):
    nonlocal fired
    if not active:
      return
    fired = True
    raise _BudgetInterrupt()

  previous_handler = None
  if armed:
    previous_handler = signal.signal(signal.SIGALRM, _interrupt)
    signal.setitimer(
        signal.ITIMER_REAL, budget_seconds, _BUDGET_REINTERRUPT_SECONDS
    )
  result = None
  cause = None
  try:
    result = call()
  except _BudgetInterrupt:
    fired = True
  except Exception as error:
    if not fired:
      raise
    cause = error
  finally:
    # First statement: makes any still-pending SIGALRM a no-op before disarm.
    active = False
    if armed:
      signal.setitimer(signal.ITIMER_REAL, 0)
      # None means a non-Python handler was installed; SIG_DFL is the closest
      # restorable value (signal.signal rejects None).
      signal.signal(
          signal.SIGALRM,
          signal.SIG_DFL if previous_handler is None else previous_handler,
      )
  elapsed = real_clock() - started
  if fired or elapsed > budget_seconds:
    raise TransientInfrastructureError(
        error_kind=error_kind,
        phase=phase,
        detail=(
            f"{subject} ran {elapsed:.0f}s, over the {budget_seconds:g}s budget"
        ),
    ) from cause
  return result


def execute_assertion_code_within_budget(
    code_blocks: Union[str, List[str]], budget_seconds: float
) -> Tuple[bool, str, Optional[int]]:
  """Run execute_assertion_code under one wall-clock budget.

  Assertions exec in this process against its in-memory connector state, so
  a subprocess cannot run them. A run past the budget raises
  transient_infra/assertion_budget_exceeded, the same outcome as the harness
  control-plane wait; it is never scored.
  """
  return run_within_wall_clock_budget(
      lambda: execute_assertion_code(code_blocks),
      budget_seconds,
      error_kind="assertion_budget_exceeded",
      phase="assertion",
      subject="final assertions",
  )


# Execute DB init
def execute_db_init(db_init):
  print("Executing 'Install Dependencies and Clone Repositories' cell")
  # PROTECTED_DIRS = {
  #     "APIs", "DBs", "sample_data", "Scripts",
  #     "Schemas", "relevant_files_versions", "workspace"
  # }
  # for item_name in os.listdir(ROOT_FOLDER):
  #     full_path = os.path.join(ROOT_FOLDER, item_name)
  #     if os.path.isdir(full_path) and item_name not in PROTECTED_DIRS:
  #         try:
  #             shutil.rmtree(full_path)
  #         except OSError as e:
  #             print(f"Error deleting {full_path}: {e}")

  lines = db_init.splitlines()
  for ln in lines:
    ln = ln.strip()
    if ln.startswith("!"):
      command = ln[1:].strip()
      classification = classify_db_init_shell_command(command)
      if classification == "skip_bundled":
        print(
            "Skipping bundled API requirements install; the locked runtime"
            " already provides these dependencies."
        )
        continue
      if classification == "skip_uv_bootstrap":
        print("Skipping uv bootstrap install against the locked runtime.")
        continue
      if classification == "forbidden_install":
        # The runtime environment is locked; silently attempting (and
        # failing) an install hid a behavioral-fidelity risk for ~3,600
        # sample runs. Unknown install commands must surface as a setup
        # failure instead.
        raise RuntimeError(
            "db_init attempted to install packages into the locked runtime"
            f" environment: {command!r}"
        )
      print(f"Running shell command: {command}")
      try:
        subprocess.run(command, shell=True, check=True)
      except subprocess.CalledProcessError as e:
        print(f"Command failed: {e}")

  db_init_clean = "\n".join(
      ln for ln in lines if not ln.strip().startswith("!")
  )
  execute_code(db_init_clean, "DB Initialization")
