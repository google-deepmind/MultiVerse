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

"""Cross-process provider-capacity admission tests."""

import errno
import fcntl
import multiprocessing
import os
from pathlib import Path
import time
from types import SimpleNamespace

from freezegun import freeze_time
import pytest

from multiverse.credentials.rotation import credential_pool_fingerprint
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.providers.provider_capacity import _CAPACITY_SANITY_CEILING
from multiverse.providers.provider_capacity import _open_shared_regular_file
from multiverse.providers.provider_capacity import _pool_key
from multiverse.providers.provider_capacity import _route_identity
from multiverse.providers.provider_capacity import _waiter_path
from multiverse.providers.provider_capacity import capacity_policy_environment
from multiverse.providers.provider_capacity import current_capacity
from multiverse.providers.provider_capacity import current_congestion_epoch
from multiverse.providers.provider_capacity import current_waiting_count
from multiverse.providers.provider_capacity import DEFAULT_BOOTSTRAP_CAPACITY
from multiverse.providers.provider_capacity import high_water_slot_index
from multiverse.providers.provider_capacity import MIN_CAPACITY
from multiverse.providers.provider_capacity import provider_capacity
from multiverse.providers.provider_capacity import provider_for_client
from multiverse.providers.provider_capacity import record_backoff
from multiverse.providers.provider_capacity import record_success
from multiverse.providers.provider_capacity import register_waiter
from multiverse.providers.provider_capacity import unregister_waiter
from multiverse.providers.provider_proxy import _capacity_identity

# ``spawn`` imports the complete test module and SDK dependency graph. Under
# concurrent Docker work that bootstrap can exceed five seconds; this timeout
# bounds process startup/cleanup, not the admission timing asserted below.
_SPAWN_PROCESS_TIMEOUT_SECONDS = 15


class _OpenAIClient:

  __module__ = "multiverse.providers.openai_client"


class _AnthropicClient:

  __module__ = "multiverse.providers.anthropic_client"


class _VLLMViaOpenAIAdapter:

  model_name = "openai/qwen3.6-35b-a3b"
  logical_provider = "vllm"


class _Response:

  def __init__(self, *, status_code, retry_after=None):
    self.status_code = status_code
    self.headers = {} if retry_after is None else {"Retry-After": retry_after}


class _StructuredProviderError(RuntimeError):

  def __init__(self, *, status_code, retry_after=None, text="provider failed"):
    super().__init__(text)
    self.status_code = status_code
    self.response = _Response(status_code=status_code, retry_after=retry_after)


def _openai_pool_key() -> str:
  return _pool_key(provider_for_client(_OpenAIClient()), _OpenAIClient())


def _openai_route_identity() -> str:
  provider = provider_for_client(_OpenAIClient())
  return _route_identity(provider, _OpenAIClient())


def _hold_openai_slot(directory, ready):
  os.environ["MULTIVERSE_PROVIDER_CAPACITY_DIR"] = directory
  with provider_capacity(_OpenAIClient(), capacity=1):
    ready.set()
    time.sleep(0.35)


def _hold_namespace_opaque_waiter(path, ready, release):
  """Emulate a live waiter whose PID metadata is meaningless to its peer."""
  descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
  try:
    os.write(descriptor, b'{"pid": "1", "starttime": "0"}\n')
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    ready.set()
    release.wait(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
  finally:
    fcntl.flock(descriptor, fcntl.LOCK_UN)
    os.close(descriptor)


def _hold_then_publish_cooldown(directory, acquired, release):
  os.environ["MULTIVERSE_PROVIDER_CAPACITY_DIR"] = directory
  os.environ["MULTIVERSE_PROVIDER_DEFAULT_COOLDOWN_SECONDS"] = "0.35"
  try:
    with provider_capacity(_OpenAIClient(), capacity=1):
      acquired.set()
      release.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
      raise ProviderInfrastructureError(
          provider="openai",
          error_kind="rate_limit",
          detail="bounded test failure",
          http_status=429,
      )
  except ProviderInfrastructureError:
    pass


def _wait_for_openai_slot(directory, started, elapsed):
  os.environ["MULTIVERSE_PROVIDER_CAPACITY_DIR"] = directory
  started.set()
  before = time.monotonic()
  with provider_capacity(_OpenAIClient(), capacity=1):
    elapsed.put(time.monotonic() - before)


def test_provider_namespace_comes_from_trusted_client_type():
  assert provider_for_client(_OpenAIClient()) == "openai"
  assert provider_for_client(_AnthropicClient()) == "anthropic"


def test_explicit_logical_provider_overrides_wire_adapter_prefix():
  assert provider_for_client(_VLLMViaOpenAIAdapter()) == "vllm"


def test_route_identity_distinguishes_routes_sharing_one_bare_provider():
  """Different GCP projects/endpoints under one bare provider must not
  collapse onto one adaptive-capacity/cooldown identity, since each
  typically has its own independent upstream quota."""

  class _ClientA:
    _vertex_project = "project-a"
    _vertex_location = "us-central1"

  class _ClientB:
    _vertex_project = "project-b"
    _vertex_location = "us-central1"

  identity_a = _route_identity("google", _ClientA())
  identity_b = _route_identity("google", _ClientB())
  assert identity_a != identity_b


def test_route_identity_ignores_model_name():
  """Many providers rate-limit one account across multiple models."""

  class _ClientA:
    model_name = "openai/gpt-5"

  class _ClientB:
    model_name = "openai/gpt-5-mini"

  assert _route_identity("openai", _ClientA()) == _route_identity(
      "openai", _ClientB()
  )


def test_only_capacity_policy_is_forwarded(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_GOOGLE_MAX_IN_FLIGHT", "2")
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_WAIT", "30")
  monkeypatch.setenv("MULTIVERSE_OPENAI_DEFAULT_COOLDOWN_SECONDS", "12")
  monkeypatch.setenv("MULTIVERSE_NOT_A_CAPACITY_SETTING", "do-not-forward")

  assert capacity_policy_environment() == {
      "MULTIVERSE_OPENAI_DEFAULT_COOLDOWN_SECONDS": "12",
      "MULTIVERSE_PROVIDER_CAPACITY_WAIT": "30",
  }


def test_capacity_policy_can_be_selected_from_an_explicit_mapping():
  # MAX_IN_FLIGHT/MAX_ACTIVE keys are deliberately included here to prove
  # they are filtered OUT -- concurrency is adaptive, not operator-
  # configurable (see is_capacity_policy_name's docstring).
  assert capacity_policy_environment({
      "MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS": "30",
      "MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS": "60",
      "MULTIVERSE_OPENCLAW_MAX_ACTIVE": "4",
      "MULTIVERSE_PROVIDER_MAX_IN_FLIGHT": "9",
      "MULTIVERSE_HARNESS_STARTUP_MAX_IN_FLIGHT": "7",
      "GEMINI_API_KEY": "must-not-be-forwarded",
  }) == {
      "MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS": "30",
      "MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS": "60",
  }


def test_existing_shared_slot_and_cooldown_open_without_create(
    tmp_path, monkeypatch
):
  """Existing cross-uid files must not trip Linux fs.protected_regular."""
  slot_path = tmp_path / f"{_openai_pool_key()}-slot-00.lock"
  cooldown_path = tmp_path / f"{_openai_route_identity()}-cooldown.lock"
  slot_path.touch(mode=0o644)
  cooldown_path.touch(mode=0o600)
  slot_path.chmod(0o644)
  cooldown_path.chmod(0o600)
  calls = []
  original_open = os.open

  def recording_open(path, flags, mode=0o777):
    if Path(path) in {slot_path, cooldown_path}:
      calls.append((Path(path), flags))
    return original_open(path, flags, mode)

  monkeypatch.setattr(os, "open", recording_open)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))

  with provider_capacity(_OpenAIClient(), capacity=1):
    pass

  assert any(path == slot_path for path, _ in calls)
  assert any(path == cooldown_path for path, _ in calls)
  assert all(not flags & os.O_CREAT for _, flags in calls)
  assert cooldown_path.stat().st_mode & 0o777 == 0o666


def test_shared_file_create_race_retries_with_ordinary_open(
    tmp_path, monkeypatch
):
  """A competing creator must never make us O_CREAT-open its existing file."""
  target = tmp_path / "race-slot.lock"
  original_open = os.open
  calls = []

  def racing_open(path, flags, mode=0o777):
    if Path(path) != target:
      return original_open(path, flags, mode)
    calls.append(flags)
    if len(calls) == 1:
      raise FileNotFoundError(
          errno.ENOENT, "simulated absent shared file", path
      )
    if len(calls) == 2:
      winner = original_open(path, os.O_RDONLY | os.O_CREAT | os.O_EXCL, 0o666)
      os.close(winner)
      raise FileExistsError(errno.EEXIST, "simulated create race", path)
    return original_open(path, flags, mode)

  monkeypatch.setattr(os, "open", racing_open)
  descriptor = _open_shared_regular_file(str(target), os.O_RDONLY)
  os.close(descriptor)

  assert not calls[0] & os.O_CREAT
  assert calls[1] & os.O_CREAT
  assert calls[1] & os.O_EXCL
  assert not calls[2] & os.O_CREAT


def test_shared_file_permission_race_retries_then_opens(tmp_path, monkeypatch):
  target = tmp_path / "permission-race.lock"
  target.touch(mode=0o666)
  original_open = os.open
  ordinary_opens = 0
  sleeps = []

  def racing_open(path, flags, mode=0o777):
    nonlocal ordinary_opens
    if Path(path) == target and not flags & os.O_CREAT:
      ordinary_opens += 1
      if ordinary_opens == 1:
        raise PermissionError(
            errno.EACCES, "creator has not chmodded yet", path
        )
    return original_open(path, flags, mode)

  monkeypatch.setattr(os, "open", racing_open)
  monkeypatch.setattr(time, "sleep", sleeps.append)
  descriptor = _open_shared_regular_file(str(target), os.O_RDONLY)
  os.close(descriptor)

  assert ordinary_opens == 2
  assert sleeps == [0.01]


def test_shared_file_permission_race_can_disappear_before_lstat(
    tmp_path, monkeypatch
):
  target = tmp_path / "disappearing-race.lock"
  original_open = os.open
  ordinary_opens = 0

  def racing_open(path, flags, mode=0o777):
    nonlocal ordinary_opens
    if Path(path) == target and not flags & os.O_CREAT:
      ordinary_opens += 1
      if ordinary_opens == 1:
        raise PermissionError(errno.EACCES, "creator is cleaning up", path)
    return original_open(path, flags, mode)

  monkeypatch.setattr(os, "open", racing_open)
  descriptor = _open_shared_regular_file(str(target), os.O_RDONLY)
  os.close(descriptor)

  assert ordinary_opens == 2
  assert target.exists()


@pytest.mark.parametrize("path_exists", [True, False])
def test_shared_file_permission_retry_is_bounded(
    tmp_path, monkeypatch, path_exists
):
  target = tmp_path / "permanently-denied.lock"
  if path_exists:
    target.touch(mode=0o666)
  clock = iter([10.0, 10.5, 11.0])
  open_attempts = 0

  def deny_open(path, _flags, _mode=0o777):
    nonlocal open_attempts
    open_attempts += 1
    raise PermissionError(errno.EACCES, "permanent denial", path)

  monkeypatch.setattr(os, "open", deny_open)
  monkeypatch.setattr(
      "multiverse.providers.provider_capacity._monotonic_clock",
      lambda: next(clock),
  )
  monkeypatch.setattr(time, "sleep", lambda _seconds: None)

  with pytest.raises(PermissionError, match="permanent denial"):
    _open_shared_regular_file(str(target), os.O_RDONLY)

  assert open_attempts == 2


def test_new_shared_file_chmod_failure_removes_file_and_closes_descriptor(
    tmp_path, monkeypatch
):
  target = tmp_path / "chmod-failure.lock"
  original_open = os.open
  original_close = os.close
  created_descriptor = None
  closed = []

  def recording_open(path, flags, mode=0o777):
    nonlocal created_descriptor
    descriptor = original_open(path, flags, mode)
    if flags & os.O_EXCL:
      created_descriptor = descriptor
    return descriptor

  def recording_close(descriptor):
    closed.append(descriptor)
    return original_close(descriptor)

  def deny_chmod(_descriptor, _mode):
    raise PermissionError(errno.EPERM, "simulated chmod denial")

  monkeypatch.setattr(os, "open", recording_open)
  monkeypatch.setattr(os, "close", recording_close)
  monkeypatch.setattr(os, "fchmod", deny_chmod)

  with pytest.raises(PermissionError, match="simulated chmod denial"):
    _open_shared_regular_file(str(target), os.O_RDONLY)

  assert not target.exists()
  assert created_descriptor in closed
  with pytest.raises(OSError) as error:
    os.fstat(created_descriptor)
  assert error.value.errno == errno.EBADF


def test_new_shared_file_unlink_failure_still_closes_descriptor(
    tmp_path, monkeypatch
):
  target = tmp_path / "unlink-failure.lock"
  original_close = os.close
  created_descriptor = None
  closed = []

  def deny_chmod(descriptor, _mode):
    nonlocal created_descriptor
    created_descriptor = descriptor
    raise PermissionError(errno.EPERM, "simulated chmod denial")

  def fail_unlink(_path):
    raise OSError(errno.EIO, "simulated unlink failure")

  def recording_close(descriptor):
    closed.append(descriptor)
    return original_close(descriptor)

  monkeypatch.setattr(os, "fchmod", deny_chmod)
  monkeypatch.setattr(os, "unlink", fail_unlink)
  monkeypatch.setattr(os, "close", recording_close)

  with pytest.raises(OSError, match="simulated unlink failure"):
    _open_shared_regular_file(str(target), os.O_RDONLY)

  assert created_descriptor in closed


@pytest.mark.parametrize("entry_kind", ["symlink", "fifo", "directory"])
def test_shared_file_rejects_non_regular_entries_and_closes_descriptors(
    tmp_path, monkeypatch, entry_kind
):
  target = tmp_path / f"planted-{entry_kind}.lock"
  if entry_kind == "symlink":
    regular_file = tmp_path / "regular-file"
    regular_file.touch()
    target.symlink_to(regular_file)
  elif entry_kind == "fifo":
    os.mkfifo(target)
  else:
    target.mkdir()

  original_open = os.open
  original_close = os.close
  opened = []
  closed = []

  def recording_open(path, flags, mode=0o777):
    descriptor = original_open(path, flags, mode)
    if Path(path) == target:
      opened.append(descriptor)
    return descriptor

  def recording_close(descriptor):
    closed.append(descriptor)
    return original_close(descriptor)

  monkeypatch.setattr(os, "open", recording_open)
  monkeypatch.setattr(os, "close", recording_close)

  with pytest.raises(OSError):
    _open_shared_regular_file(str(target), os.O_RDONLY)

  # Symlinks fail at open; FIFO and directory descriptors must be closed.
  assert all(descriptor in closed for descriptor in opened)


def test_new_shared_slot_and_cooldown_ignore_restrictive_umask(
    tmp_path, monkeypatch
):
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  old_umask = os.umask(0o077)
  try:
    with provider_capacity(_OpenAIClient(), capacity=1):
      pass
  finally:
    os.umask(old_umask)

  slot_path = tmp_path / f"{_openai_pool_key()}-slot-00.lock"
  cooldown_path = tmp_path / f"{_openai_route_identity()}-cooldown.lock"
  assert slot_path.stat().st_mode & 0o777 == 0o666
  assert cooldown_path.stat().st_mode & 0o777 == 0o666


def test_existing_cross_uid_file_tolerates_chmod_denial(tmp_path, monkeypatch):
  target = tmp_path / "foreign-slot.lock"
  target.touch(mode=0o644)
  original_fstat = os.fstat

  def foreign_fstat(descriptor):
    values = list(original_fstat(descriptor))
    values[4] = os.geteuid() + 1
    return os.stat_result(values)

  def deny_chmod(_descriptor, _mode):
    raise PermissionError(errno.EPERM, "simulated foreign owner")

  monkeypatch.setattr(os, "fstat", foreign_fstat)
  monkeypatch.setattr(os, "fchmod", deny_chmod)
  descriptor = _open_shared_regular_file(str(target), os.O_RDONLY)
  os.close(descriptor)


@pytest.mark.parametrize(
    "failure",
    [
        PermissionError(errno.EPERM, "same-owner permission failure"),
        OSError(errno.EIO, "filesystem failure"),
    ],
)
def test_shared_file_does_not_hide_same_owner_chmod_failures(
    tmp_path, monkeypatch, failure
):
  target = tmp_path / "broken-slot.lock"
  target.touch(mode=0o644)

  def fail_chmod(_descriptor, _mode):
    raise failure

  monkeypatch.setattr(os, "fchmod", fail_chmod)
  with pytest.raises(type(failure)) as error:
    _open_shared_regular_file(str(target), os.O_RDONLY)
  assert error.value is failure


def test_provider_capacity_coordinates_independent_processes(
    tmp_path, monkeypatch
):
  """A host verifier and an evaluator container use independent processes;
  the second process must wait on the same provider slot file."""
  context = multiprocessing.get_context("spawn")
  ready = context.Event()
  child = context.Process(target=_hold_openai_slot, args=(str(tmp_path), ready))
  child.start()
  try:
    assert ready.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
    started = time.monotonic()
    with provider_capacity(_OpenAIClient(), capacity=1):
      elapsed = time.monotonic() - started
    assert elapsed >= 0.20
  finally:
    child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    if child.is_alive():
      child.terminate()
      child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
  assert child.exitcode == 0


def test_owner_deadline_preempts_long_capacity_wait(tmp_path, monkeypatch):
  context = multiprocessing.get_context("spawn")
  ready = context.Event()
  child = context.Process(target=_hold_openai_slot, args=(str(tmp_path), ready))
  child.start()
  try:
    assert ready.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
    monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_WAIT", "1800")
    deadline = time.clock_gettime(time.CLOCK_MONOTONIC) + 0.1
    with pytest.raises(TransientInfrastructureError) as raised:
      with provider_capacity(_OpenAIClient(), deadline=deadline, capacity=1):
        pytest.fail("occupied slot must not be admitted")
    assert raised.value.error_kind == "provider_capacity_wait"
    assert raised.value.phase == "model_call"
  finally:
    child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    if child.is_alive():
      child.terminate()
      child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
  assert child.exitcode == 0


@pytest.mark.parametrize("elapsed_before_next_call", [0.0, 0.17, 0.25])
def test_retry_after_is_shared_between_independent_calls(
    tmp_path, monkeypatch, elapsed_before_next_call
):
  from multiverse.providers import provider_capacity as capacity_module

  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  clock = {"now": 1000.0}
  monkeypatch.setattr(capacity_module, "_wall_clock", lambda: clock["now"])
  monkeypatch.setattr(capacity_module, "_monotonic_clock", lambda: clock["now"])

  def advance_clock(seconds):
    clock["now"] += seconds

  monkeypatch.setattr(
      capacity_module, "time", SimpleNamespace(sleep=advance_clock)
  )
  failed_at = clock["now"]
  with pytest.raises(_StructuredProviderError):
    with provider_capacity(_OpenAIClient()):
      raise _StructuredProviderError(status_code=429, retry_after="0.20")

  # Cleanup or scheduling can consume part or all of the published cooldown.
  # The next call must wait only until its original expiry.
  advance_clock(elapsed_before_next_call)
  with provider_capacity(_OpenAIClient()):
    assert clock["now"] == pytest.approx(
        failed_at + max(0.20, elapsed_before_next_call)
    )


def test_untrusted_exception_prose_cannot_create_cooldown(
    tmp_path, monkeypatch
):
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  with pytest.raises(RuntimeError, match="429"):
    with provider_capacity(_OpenAIClient()):
      raise RuntimeError("429 Retry-After: 300 resource exhausted")

  started = time.monotonic()
  with provider_capacity(_OpenAIClient()):
    pass
  assert time.monotonic() - started < 0.10


def test_shared_cooldown_uses_real_time_inside_frozen_evaluation(
    tmp_path, monkeypatch
):
  """Task simulation time must not reinterpret host-owned cooldown state."""
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_WAIT", "1")
  cooldown_path = Path(tmp_path) / f"{_openai_route_identity()}-cooldown.lock"

  with freeze_time("2026-04-01T12:49:00Z"):
    real_wall_clock = time.clock_gettime(time.CLOCK_REALTIME)
    cooldown_path.write_text(
        f"{real_wall_clock + 0.15:.6f}\n", encoding="ascii"
    )
    started = time.clock_gettime(time.CLOCK_MONOTONIC)
    with provider_capacity(_OpenAIClient()):
      pass
    elapsed = time.clock_gettime(time.CLOCK_MONOTONIC) - started

  assert 0.08 <= elapsed < 1.0


def test_slot_waiter_rechecks_cooldown_after_failing_owner_releases(
    tmp_path,
):
  """The waiter starts before the 429, reproducing the hand-off race."""
  context = multiprocessing.get_context("spawn")
  acquired = context.Event()
  release = context.Event()
  waiter_started = context.Event()
  elapsed = context.Queue()
  owner = context.Process(
      target=_hold_then_publish_cooldown,
      args=(str(tmp_path), acquired, release),
  )
  waiter = context.Process(
      target=_wait_for_openai_slot,
      args=(str(tmp_path), waiter_started, elapsed),
  )
  owner.start()
  try:
    assert acquired.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    waiter.start()
    assert waiter_started.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    time.sleep(0.10)
    release.set()
    assert elapsed.get(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS) >= 0.25
  finally:
    release.set()
    for process in (owner, waiter):
      process.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
      if process.is_alive():
        process.terminate()
        process.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
  assert owner.exitcode == 0
  assert waiter.exitcode == 0


# --- Adaptive capacity: policy + integration tests ---


def test_fresh_route_starts_at_bootstrap_capacity(tmp_path):
  assert current_capacity(str(tmp_path), "pool") == DEFAULT_BOOTSTRAP_CAPACITY


def test_success_grows_only_when_saturated_with_a_waiter(tmp_path):
  directory = str(tmp_path)
  before = current_capacity(directory, "pool")
  grown = record_success(directory, "pool", live_in_flight=1000, waiting=1)
  assert grown["capacity"] == before + 1

  idle = record_success(directory, "pool", live_in_flight=1, waiting=1000)
  assert idle["capacity"] == grown["capacity"]

  no_waiter = record_success(directory, "pool", live_in_flight=1000, waiting=0)
  assert no_waiter["capacity"] == grown["capacity"]


def test_backoff_halves_and_advances_epoch(tmp_path):
  directory = str(tmp_path)
  for _ in range(5):
    record_success(directory, "pool", live_in_flight=1000, waiting=1000)
  before = current_capacity(directory, "pool")
  epoch = current_congestion_epoch(directory, "pool")

  state = record_backoff(directory, "pool", admitted_epoch=epoch)
  assert state["capacity"] == max(MIN_CAPACITY, before // 2)
  assert state["congestion_epoch"] == epoch + 1


def test_stale_epoch_backoff_does_not_halve_again(tmp_path):
  """Failure-storm coalescing: leases admitted under an already-superseded
  epoch must not halve capacity a second time."""
  directory = str(tmp_path)
  for _ in range(5):
    record_success(directory, "pool", live_in_flight=1000, waiting=1000)
  epoch = current_congestion_epoch(directory, "pool")

  record_backoff(directory, "pool", admitted_epoch=epoch)
  once_halved = current_capacity(directory, "pool")

  state = record_backoff(directory, "pool", admitted_epoch=epoch)
  assert state["capacity"] == once_halved


def test_backoff_never_drops_below_the_floor(tmp_path):
  directory = str(tmp_path)
  epoch = current_congestion_epoch(directory, "pool")
  for _ in range(20):
    state = record_backoff(directory, "pool", admitted_epoch=epoch)
    epoch = state["congestion_epoch"]
  assert state["capacity"] == MIN_CAPACITY


def test_success_during_cooldown_does_not_grow(tmp_path):
  directory = str(tmp_path)
  epoch = current_congestion_epoch(directory, "pool")
  record_backoff(directory, "pool", admitted_epoch=epoch)
  after_backoff = current_capacity(directory, "pool")

  state = record_success(directory, "pool", live_in_flight=1000, waiting=1000)
  assert state["capacity"] == after_backoff


def test_admission_grows_capacity_from_real_saturated_demand(
    tmp_path, monkeypatch
):
  """End-to-end through the real context manager (no `capacity=` pin): two
  callers saturate the bootstrap pool, a third genuinely queues behind
  them, and releasing one slot's successful completion grows capacity."""
  import threading

  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  directory = str(tmp_path)
  before = current_capacity(directory, _openai_route_identity())

  held = []
  for _ in range(before):
    ctx = provider_capacity(_OpenAIClient())
    ctx.__enter__()
    held.append(ctx)
  try:
    admitted = threading.Event()
    acquired = threading.Event()

    def waiter():
      admitted.set()
      with provider_capacity(_OpenAIClient()):
        acquired.set()

    thread = threading.Thread(target=waiter)
    thread.start()
    assert admitted.wait(timeout=1)
    time.sleep(0.1)

    held.pop().__exit__(None, None, None)

    assert acquired.wait(timeout=2)
    thread.join(timeout=2)
    assert not thread.is_alive()
  finally:
    for ctx in held:
      ctx.__exit__(None, None, None)

  assert current_capacity(directory, _openai_route_identity()) == before + 1


def test_capacity_pin_has_zero_adaptive_side_effects(tmp_path, monkeypatch):
  """A `capacity=` test pin must never touch adaptive state, even on a
  classified overload failure. Note: merely *reading*
  current_capacity()/etc. legitimately creates a fresh bootstrap state file
  (that is intended, normal behavior for those functions) -- so this test
  never calls them before the pinned block, only after, to isolate what the
  pin path itself did."""
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  pool_key = _openai_pool_key()
  route_identity = _openai_route_identity()

  with pytest.raises(ProviderInfrastructureError):
    with provider_capacity(_OpenAIClient(), capacity=3):
      raise ProviderInfrastructureError(
          provider="openai",
          error_kind="rate_limit",
          detail="bounded test failure",
          http_status=429,
      )

  assert current_waiting_count(str(tmp_path), pool_key) == 0
  route_state_path = Path(tmp_path) / f"{route_identity}-capacity-state.json"
  pool_state_path = Path(tmp_path) / f"{pool_key}-pool-state.json"
  assert not route_state_path.exists()
  assert not pool_state_path.exists()


def test_classified_failure_halves_adaptive_capacity(tmp_path, monkeypatch):
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  directory = str(tmp_path)
  route_identity = _openai_route_identity()
  for _ in range(5):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  before = current_capacity(directory, route_identity)

  with pytest.raises(ProviderInfrastructureError):
    with provider_capacity(_OpenAIClient()):
      raise ProviderInfrastructureError(
          provider="openai",
          error_kind="rate_limit",
          detail="bounded test failure",
          http_status=429,
      )

  assert current_capacity(directory, route_identity) == max(
      MIN_CAPACITY, before // 2
  )


def test_out_of_band_overload_evidence_also_backs_off_capacity(
    tmp_path, monkeypatch
):
  """publish_provider_http_cooldown's `lease` argument must apply the same
  epoch-coalesced backoff a raised, classified exception would."""
  from multiverse.providers.provider_capacity import publish_provider_http_cooldown

  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  directory = str(tmp_path)
  route_identity = _openai_route_identity()
  for _ in range(5):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  before = current_capacity(directory, route_identity)

  with provider_capacity(_OpenAIClient()) as lease:
    published = publish_provider_http_cooldown(
        _OpenAIClient(), status_code=429, lease=lease
    )

  assert published
  assert current_capacity(directory, route_identity) == max(
      MIN_CAPACITY, before // 2
  )


def test_high_water_mark_tracks_slot_usage(tmp_path):
  from multiverse.providers.provider_capacity import record_slot_used

  directory = str(tmp_path)
  assert high_water_slot_index(directory, "pool") == -1
  record_slot_used(directory, "pool", 5)
  assert high_water_slot_index(directory, "pool") == 5
  record_slot_used(directory, "pool", 2)
  assert high_water_slot_index(directory, "pool") == 5


def test_high_water_mark_prevents_overcommit_after_capacity_shrinks(
    tmp_path, monkeypatch
):
  """A capacity shrink while high-index slots are still held must not admit
  new low-index leases on top of them past the shrunk ceiling."""
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  directory = str(tmp_path)
  route_identity = _openai_route_identity()
  for _ in range(6):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  capacity_before_shrink = current_capacity(directory, route_identity)
  assert capacity_before_shrink >= 4

  held = []
  for _ in range(capacity_before_shrink):
    ctx = provider_capacity(_OpenAIClient())
    ctx.__enter__()
    held.append(ctx)
  try:
    epoch = current_congestion_epoch(directory, route_identity)
    record_backoff(directory, route_identity, admitted_epoch=epoch)
    shrunk = current_capacity(directory, route_identity)
    assert shrunk < capacity_before_shrink

    deadline = time.clock_gettime(time.CLOCK_MONOTONIC) + 0.2
    with pytest.raises(TransientInfrastructureError) as raised:
      with provider_capacity(_OpenAIClient(), deadline=deadline):
        pytest.fail("must not overcommit past the held high-index leases")
    assert raised.value.error_kind == "provider_capacity_wait"
  finally:
    for ctx in held:
      ctx.__exit__(None, None, None)


# --- Adaptive-capacity bounds, pool identity, backoff and waiter state ---


def test_capacity_can_grow_past_100(tmp_path):
  """Adaptive capacity has no static ceiling below the sanity backstop --
  growth must be able to cross 100 given sustained saturated demand,
  bounded only by the same generous, non-operator-tunable 512 backstop the
  other dynamic controllers use."""
  assert _CAPACITY_SANITY_CEILING == 512
  directory = str(tmp_path)
  for _ in range(200):
    record_success(directory, "route", live_in_flight=100000, waiting=100000)
  assert current_capacity(directory, "route") > 100


def test_credential_pool_distinguishes_two_key_pools_on_the_same_endpoint():
  """Two independent API-key pools hitting the same endpoint must not
  collapse into one quota identity."""

  class _ClientA:
    api_base = "https://api.example.com"
    credential_pool_id = credential_pool_fingerprint(["key-a"])

  class _ClientB:
    api_base = "https://api.example.com"
    credential_pool_id = credential_pool_fingerprint(["key-b"])

  assert _route_identity("openai", _ClientA()) != _route_identity(
      "openai", _ClientB()
  )


def test_rotated_replacement_key_is_not_blocked_by_pool_cooldown(
    tmp_path, monkeypatch
):
  """A 429 already isolated to a replaced key must not cool the whole pool."""
  from multiverse.credentials.rotation import KEY_REPLACEMENT_AVAILABLE_ATTR
  from multiverse.providers.provider_capacity import _shared_cooldown_remaining

  class _RotatingClient:
    model_name = "google/test"
    credential_pool_id = credential_pool_fingerprint(["key-a", "key-b"])

  client = _RotatingClient()
  directory = str(tmp_path)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", directory)
  route_identity = _route_identity(provider_for_client(client), client)
  before = current_capacity(directory, route_identity)

  error = RuntimeError("opaque provider response")
  error.status_code = 429
  setattr(error, KEY_REPLACEMENT_AVAILABLE_ATTR, True)
  with pytest.raises(RuntimeError, match="opaque provider response"):
    with provider_capacity(client):
      raise error

  assert _shared_cooldown_remaining(directory, route_identity) == 0
  assert current_capacity(directory, route_identity) == before


def test_harness_proxy_and_direct_client_share_credential_pool_identity(
    monkeypatch,
):
  """The OpenRouter harness proxy's fixed identity and a real direct
  OpenRouterClient configured with the SAME resolved key pool must
  fingerprint identically, so they keep sharing adaptive-capacity/cooldown
  evidence for the one real upstream account both draw from."""
  monkeypatch.setenv("OPENROUTER_API_KEY", "shared-test-key")
  monkeypatch.delenv("OPENROUTER_API_KEYS", raising=False)
  proxy_identity = _capacity_identity()

  assert proxy_identity.credential_pool_id == credential_pool_fingerprint(
      ["shared-test-key"]
  )

  class _DirectOpenRouterClient:
    model_name = "openrouter/some-real-model"
    credential_pool_id = credential_pool_fingerprint(["shared-test-key"])

  proxy_route = _route_identity(
      provider_for_client(proxy_identity), proxy_identity
  )
  direct_route = _route_identity(
      provider_for_client(_DirectOpenRouterClient()),
      _DirectOpenRouterClient(),
  )
  assert proxy_route == direct_route

  class _DifferentKeyClient:
    model_name = "openrouter/some-real-model"
    credential_pool_id = credential_pool_fingerprint(
        ["a-totally-different-key"]
    )

  different_route = _route_identity(
      provider_for_client(_DifferentKeyClient()),
      _DifferentKeyClient(),
  )
  assert different_route != proxy_route


def test_route_scoped_backoff_reduces_capacity(tmp_path, monkeypatch):
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  directory = str(tmp_path)
  route_identity = _openai_route_identity()
  for _ in range(6):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  before = current_capacity(directory, route_identity)
  assert before >= 4

  with pytest.raises(ProviderInfrastructureError):
    with provider_capacity(_OpenAIClient()):
      raise ProviderInfrastructureError(
          provider="openai",
          error_kind="rate_limit",
          detail="bounded test failure",
          http_status=429,
      )

  after = current_capacity(directory, route_identity)
  assert after == max(MIN_CAPACITY, before // 2)

  # An uncontended success must not itself grow capacity back up.
  with provider_capacity(_OpenAIClient()):
    pass
  assert current_capacity(directory, route_identity) == after


def _fail_via_pool(directory, status_code, epoch_barrier, results_queue):
  """One of several processes: wait for every sibling to be ready to fail,
  then all fail simultaneously under the same admitted epoch."""
  os.environ["MULTIVERSE_PROVIDER_CAPACITY_DIR"] = directory
  try:
    with provider_capacity(_OpenAIClient()):
      epoch_barrier.wait(timeout=30)
      raise ProviderInfrastructureError(
          provider="openai",
          error_kind="rate_limit",
          detail="bounded test failure",
          http_status=status_code,
      )
  except ProviderInfrastructureError:
    results_queue.put("failed")
  except Exception as error:  # pragma: no cover - diagnostic path only
    results_queue.put(f"unexpected:{error!r}")


def test_simultaneous_overload_halves_capacity_once(tmp_path):
  """Failures admitted under one epoch halve capacity exactly once."""
  directory = str(tmp_path)
  route_identity = _openai_route_identity()
  for _ in range(6):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  before = current_capacity(directory, route_identity)
  assert before >= 4

  context = multiprocessing.get_context("spawn")
  epoch_barrier = context.Barrier(2)
  results_queue = context.Queue()
  children = [
      context.Process(
          target=_fail_via_pool,
          args=(directory, 429, epoch_barrier, results_queue),
      )
      for _ in range(2)
  ]
  for child in children:
    child.start()
  try:
    outcomes = [
        results_queue.get(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
        for _ in children
    ]
    assert outcomes == ["failed", "failed"]
    for child in children:
      child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
      assert not child.is_alive()
  finally:
    for child in children:
      if child.is_alive():
        child.terminate()
        child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)

  after = current_capacity(directory, route_identity)
  assert after == max(MIN_CAPACITY, before // 2)

  # The route may not resume at the stale pre-overload capacity.
  with provider_capacity(_OpenAIClient()):
    pass
  assert current_capacity(directory, route_identity) == after


def test_simultaneous_429_503_529_on_one_route_halves_once(tmp_path):
  """Failure classification: 429/503/529 are all classified overload
  evidence (see `_SHARED_COOLDOWN_STATUS_CODES`); a simultaneous burst
  mixing all three status codes against one route must still halve
  capacity exactly once, not once per status code."""
  directory = str(tmp_path)
  route_identity = _openai_route_identity()
  for _ in range(6):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  before = current_capacity(directory, route_identity)
  assert before >= 8

  context = multiprocessing.get_context("spawn")
  status_codes = [429, 503, 529]
  epoch_barrier = context.Barrier(len(status_codes))
  results_queue = context.Queue()
  children = [
      context.Process(
          target=_fail_via_pool,
          args=(directory, code, epoch_barrier, results_queue),
      )
      for code in status_codes
  ]
  for child in children:
    child.start()
  try:
    outcomes = [
        results_queue.get(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
        for _ in children
    ]
    assert outcomes == ["failed"] * len(status_codes)
    for child in children:
      child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
      assert not child.is_alive()
  finally:
    for child in children:
      if child.is_alive():
        child.terminate()
        child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)

  assert current_capacity(directory, route_identity) == max(
      MIN_CAPACITY, before // 2
  )


def test_independent_routes_do_not_share_backoff_evidence(tmp_path):
  """Two distinct GCP-project-style routes under the same bare provider
  must never share capacity/backoff evidence."""
  directory = str(tmp_path)

  class _ProjectAClient:
    _vertex_project = "project-a"
    _vertex_location = "us-central1"

  class _ProjectBClient:
    _vertex_project = "project-b"
    _vertex_location = "us-central1"

  route_a = _route_identity("google", _ProjectAClient())
  route_b = _route_identity("google", _ProjectBClient())
  assert route_a != route_b
  for _ in range(6):
    record_success(directory, route_a, live_in_flight=1000, waiting=1000)
    record_success(directory, route_b, live_in_flight=1000, waiting=1000)
  before_a = current_capacity(directory, route_a)
  before_b = current_capacity(directory, route_b)

  epoch_a = current_congestion_epoch(directory, route_a)
  record_backoff(directory, route_a, admitted_epoch=epoch_a)

  assert current_capacity(directory, route_a) == max(
      MIN_CAPACITY, before_a // 2
  )
  assert current_capacity(directory, route_b) == before_b


def test_dead_waiter_process_is_reconciled_away(tmp_path):
  """A waiter marker left behind by a dead process must be reconciled away
  by the next live count, not counted as real demand forever."""
  import json

  directory = str(tmp_path)
  pool_key = "pool"
  path = _waiter_path(directory, pool_key, "fake")
  with open(path, "w", encoding="utf-8") as file:
    json.dump({"pid": "999999999", "starttime": "1"}, file)
  assert current_waiting_count(directory, pool_key) == 0
  assert not os.path.exists(path)


def test_lock_backed_waiter_is_counted_and_unregistered(tmp_path):
  directory = str(tmp_path)
  pool_key = "pool"
  waiter = register_waiter(directory, pool_key)
  try:
    assert current_waiting_count(directory, pool_key) == 1
  finally:
    unregister_waiter(directory, pool_key, waiter)
  assert current_waiting_count(directory, pool_key) == 0


def test_cross_namespace_waiter_is_counted_and_allows_growth(tmp_path):
  """A live waiter must count even when its PID metadata names another PID 1.

  Evaluator containers have private PID namespaces, so `/proc/1` in one
  container cannot validate PID 1 in another. The shared marker's flock is
  the cross-container liveness authority and is released after process death.
  """
  directory = str(tmp_path)
  pool_key = "pool"
  path = _waiter_path(directory, pool_key, "namespace-opaque")
  context = multiprocessing.get_context("spawn")
  ready = context.Event()
  release = context.Event()
  process = context.Process(
      target=_hold_namespace_opaque_waiter,
      args=(path, ready, release),
  )
  process.start()
  try:
    assert ready.wait(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
    waiting = current_waiting_count(directory, pool_key)
    assert waiting == 1
    route_identity = "route"
    before = current_capacity(directory, route_identity)
    record_success(
        directory,
        route_identity,
        live_in_flight=before,
        waiting=waiting,
    )
    assert current_capacity(directory, route_identity) == before + 1
  finally:
    process.terminate()
    process.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
  assert not process.is_alive()
  assert current_waiting_count(directory, pool_key) == 0
  assert not os.path.exists(path)


def test_deadline_timeout_leaves_no_waiter_marker(tmp_path, monkeypatch):
  """Cancellation/deadline exit must not leak a waiter marker for a
  genuinely queued (not merely pinned-and-idle) waiter."""
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  directory = str(tmp_path)
  pool_key = _openai_pool_key()
  capacity = current_capacity(directory, _openai_route_identity())

  held = []
  for _ in range(capacity):
    ctx = provider_capacity(_OpenAIClient())
    ctx.__enter__()
    held.append(ctx)
  try:
    deadline = time.clock_gettime(time.CLOCK_MONOTONIC) + 0.15
    with pytest.raises(TransientInfrastructureError):
      with provider_capacity(_OpenAIClient(), deadline=deadline):
        pytest.fail("must not be admitted while saturated")
    assert current_waiting_count(directory, pool_key) == 0
  finally:
    for ctx in held:
      ctx.__exit__(None, None, None)


def test_stale_route_state_resets_to_bootstrap(tmp_path, monkeypatch):
  """A route untouched for longer than the stale-reset window resets to
  bootstrap capacity and advances its congestion epoch, rather than
  trusting a value that may not reflect current upstream conditions."""
  from multiverse.providers import provider_capacity as provider_capacity_module

  directory = str(tmp_path)
  route_identity = "route"
  for _ in range(6):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  grown = current_capacity(directory, route_identity)
  assert grown > DEFAULT_BOOTSTRAP_CAPACITY

  clock = {"value": time.clock_gettime(time.CLOCK_REALTIME)}
  monkeypatch.setattr(
      provider_capacity_module, "_wall_clock", lambda: clock["value"]
  )
  before_epoch = current_congestion_epoch(directory, route_identity)
  clock["value"] += provider_capacity_module._CAPACITY_STALE_RESET_SECONDS + 1

  assert (
      current_capacity(directory, route_identity) == DEFAULT_BOOTSTRAP_CAPACITY
  )
  assert current_congestion_epoch(directory, route_identity) == before_epoch + 1


def test_capacity_resumes_growth_after_backoff_cooldown_expires(
    tmp_path, monkeypatch
):
  """Growth resumes once the post-backoff cooldown window has elapsed,
  given a fresh saturated success with real queued demand."""
  from multiverse.providers import provider_capacity as provider_capacity_module

  directory = str(tmp_path)
  route_identity = "route"
  for _ in range(6):
    record_success(directory, route_identity, live_in_flight=1000, waiting=1000)
  epoch = current_congestion_epoch(directory, route_identity)
  record_backoff(directory, route_identity, admitted_epoch=epoch)
  after_backoff = current_capacity(directory, route_identity)

  clock = {"value": time.clock_gettime(time.CLOCK_REALTIME)}
  monkeypatch.setattr(
      provider_capacity_module, "_wall_clock", lambda: clock["value"]
  )
  clock["value"] += provider_capacity_module._GROWTH_COOLDOWN_SECONDS + 1

  state = record_success(
      directory, route_identity, live_in_flight=1000, waiting=1000
  )
  assert state["capacity"] == after_backoff + 1


def test_waiter_id_is_immune_to_a_patched_secrets_module(tmp_path, monkeypatch):
  """The dataset's common_utils replaces sys.modules['secrets'] with a seeded
  RNG. Waiter IDs must use an independent source to avoid cross-container
  collisions on marker paths."""
  import sys
  import types

  fake_secrets = types.SimpleNamespace(token_hex=lambda n=32: "0" * (2 * n))
  monkeypatch.setitem(sys.modules, "secrets", fake_secrets)
  directory = str(tmp_path)
  pool_key = "pool"

  first = register_waiter(directory, pool_key)
  second = register_waiter(directory, pool_key)
  try:
    assert first[0] != second[0]
    assert current_waiting_count(directory, pool_key) == 2
  finally:
    unregister_waiter(directory, pool_key, first)
    unregister_waiter(directory, pool_key, second)


def test_colliding_waiter_id_is_redrawn(tmp_path, monkeypatch):
  from multiverse.providers import provider_capacity

  draws = iter(["0" * 16, "0" * 16, "1" * 16])
  monkeypatch.setattr(
      provider_capacity, "_fresh_waiter_id", lambda: next(draws)
  )
  directory = str(tmp_path)
  pool_key = "pool"

  first = register_waiter(directory, pool_key)
  second = register_waiter(directory, pool_key)  # first draw collides, redraws
  try:
    assert {first[0], second[0]} == {"0" * 16, "1" * 16}
    assert current_waiting_count(directory, pool_key) == 2
    # The live first marker was not replaced by the duplicate draw.
    assert os.path.exists(_waiter_path(directory, pool_key, "0" * 16))
  finally:
    unregister_waiter(directory, pool_key, first)
    unregister_waiter(directory, pool_key, second)


def test_waiter_registration_is_bounded_and_typed_transient(
    tmp_path, monkeypatch
):
  from multiverse.providers import provider_capacity

  monkeypatch.setattr(provider_capacity, "_fresh_waiter_id", lambda: "0" * 16)
  directory = str(tmp_path)
  pool_key = "pool"

  first = register_waiter(directory, pool_key)
  try:
    with pytest.raises(TransientInfrastructureError) as raised:
      register_waiter(directory, pool_key)
    assert raised.value.error_kind == "provider_capacity_waiter_registration"
    # No stray .registering files are left behind by the failed attempts.
    assert not [n for n in os.listdir(directory) if n.endswith(".registering")]
  finally:
    unregister_waiter(directory, pool_key, first)
