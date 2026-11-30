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

"""Port-block allocation handles PID reuse and searches across the full range.

Reservations bind an owner PID to its process start time and token so a
recycled PID cannot retain a stale reservation. The search wraps around
the worker seed to find free blocks below it.

Coverage includes:
- Live owners are honored; dead and recycled owners are reclaimed.
- Unverifiable live identity is preserved.
- Every consumed offset is probed and collisions skip the block.
- Failed publication rolls back and never returns an uncoordinated block.
- Durable guards are bound to their record identity and active slot.
- Release removes only reservations carrying the matching owner token."""

import fcntl
import multiprocessing
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common import ports as runner


def _hold_cross_process_reservation(lock_directory, connection):
  """Reserve one mocked-free block until the parent permits release."""
  runner._PORT_LOCK_DIR = lock_directory
  runner._PORT_GLOBAL_LOCK = os.path.join(lock_directory, "alloc.lock")
  runner._RESERVED_PORT_BLOCKS = set()
  runner._RESERVATION_TOKENS = {}
  runner._PORT_BLOCK_LOCK = threading.Lock()
  runner._port_free = lambda _port: True
  base = runner.allocate_port_block(7100)
  connection.send(base)
  connection.recv()
  runner.release_port_block(base)
  connection.close()


def _hold_allocator_lock_then_reservation(lock_directory, connection):
  """Publish one reservation under the allocator lock, then stay alive."""
  os.makedirs(lock_directory, mode=0o700, exist_ok=True)
  lock_path = os.path.join(lock_directory, "alloc.lock")
  reservation_path = os.path.join(lock_directory, "block-7100.pid")
  with open(lock_path, "w") as global_lock:
    fcntl.flock(global_lock, fcntl.LOCK_EX)
    with open(reservation_path, "w") as reservation:
      reservation.write(
          _reservation(os.getpid(), runner._proc_starttime(os.getpid()))
      )
    connection.send("locked")
    connection.recv()
    fcntl.flock(global_lock, fcntl.LOCK_UN)
  # Stay alive after dropping the allocator lock. The allocator under test
  # must honor the live reservation rather than reclaiming it.
  connection.send("unlocked")
  connection.recv()
  try:
    os.unlink(reservation_path)
  except FileNotFoundError:
    pass
  connection.close()


def _reservation(pid, starttime, token="f" * 32):
  """Return the content of a live reservation for one owner."""
  return f"{pid}:{starttime}:{token}"


class PortAllocationTestCase(unittest.TestCase):

  def setUp(self):
    self._tmp = tempfile.TemporaryDirectory()
    self._patches = [
        mock.patch.object(runner, "_PORT_LOCK_DIR", self._tmp.name),
        mock.patch.object(
            runner,
            "_PORT_GLOBAL_LOCK",
            os.path.join(self._tmp.name, "alloc.lock"),
        ),
        mock.patch.object(runner, "_RESERVED_PORT_BLOCKS", set()),
        mock.patch.object(runner, "_RESERVATION_TOKENS", {}),
        mock.patch.object(runner, "_PORT_BLOCK_LOCK", threading.Lock()),
    ]
    for p in self._patches:
      p.start()
    self.addCleanup(self._tmp.cleanup)
    for p in self._patches:
      self.addCleanup(p.stop)

  def _resv_path(self, base):
    return os.path.join(runner._PORT_LOCK_DIR, f"block-{base}.pid")

  def _write_resv(self, base, content):
    with open(self._resv_path(base), "w") as f:
      f.write(content)


class ReservationIdTest(PortAllocationTestCase):

  def test_own_reservation_id_carries_live_starttime(self):
    rid = runner._reservation_id()
    pid_s, _, start_s = rid.partition(":")
    self.assertEqual(int(pid_s), os.getpid())
    # On Linux /proc is available, so the starttime part must be present and
    # must match a fresh read.
    self.assertTrue(start_s)
    self.assertEqual(int(start_s), runner._proc_starttime(os.getpid()))

  def test_starttime_of_dead_pid_is_none(self):
    # PID 2**22+5 is far above kernel.pid_max defaults; /proc lookup fails.
    self.assertIsNone(runner._proc_starttime(2**22 + 5))

  def test_missing_own_starttime_is_typed_infra(self):
    with mock.patch.object(runner, "_proc_starttime", return_value=None):
      with self.assertRaises(TransientInfrastructureError) as ctx:
        runner._reservation_id()
    self.assertEqual(
        ctx.exception.error_kind, "harness_port_reservation_unavailable"
    )
    self.assertEqual(ctx.exception.phase, "harness_setup")


class BlockReservedTest(PortAllocationTestCase):

  BASE = 7100

  def test_no_file_means_free(self):
    self.assertFalse(runner._block_reserved_by_live_pid(self.BASE))

  def test_live_other_owner_is_honored(self):
    # PID 1 (init/systemd) is always alive and is not us.
    self._write_resv(self.BASE, _reservation(1, runner._proc_starttime(1)))
    self.assertTrue(runner._block_reserved_by_live_pid(self.BASE))
    self.assertTrue(os.path.exists(self._resv_path(self.BASE)))

  def test_dead_owner_is_reclaimed(self):
    self._write_resv(self.BASE, _reservation(2**22 + 5, 12345))
    self.assertFalse(runner._block_reserved_by_live_pid(self.BASE))
    self.assertFalse(os.path.exists(self._resv_path(self.BASE)))

  def test_recycled_pid_is_reclaimed(self):
    # Live PID 1, but a starttime that cannot be its real one: models a dead
    # owner whose PID was recycled. Without the starttime check this would be
    # a permanent phantom reservation.
    real = runner._proc_starttime(1)
    self._write_resv(self.BASE, _reservation(1, real + 1))
    self.assertFalse(runner._block_reserved_by_live_pid(self.BASE))
    self.assertFalse(os.path.exists(self._resv_path(self.BASE)))

  def test_record_without_start_time_is_reclaimed(self):
    # A record that names only a PID cannot prove which process wrote it,
    # even while a process with that PID is alive.
    self._write_resv(self.BASE, "1")
    self.assertFalse(runner._block_reserved_by_live_pid(self.BASE))
    self.assertFalse(os.path.exists(self._resv_path(self.BASE)))

  def test_zombie_owner_is_reclaimed(self):
    read_fd, write_fd = os.pipe()
    child_pid = os.fork()
    if child_pid == 0:  # pragma: no cover - child communicates its evidence
      try:
        os.close(read_fd)
        starttime = runner._proc_starttime(os.getpid())
        os.write(write_fd, str(starttime).encode("ascii"))
      finally:
        os._exit(0)
    os.close(write_fd)
    try:
      starttime = int(os.read(read_fd, 128).decode("ascii"))
      # Reading the pipe happens before child exit is guaranteed. waitid with
      # WNOWAIT proves termination while intentionally leaving it a zombie.
      os.waitid(os.P_PID, child_pid, os.WEXITED | os.WNOWAIT)
      state, observed_starttime = runner._proc_process_identity(child_pid)
      self.assertEqual(state, "Z")
      self.assertEqual(observed_starttime, starttime)
      self._write_resv(self.BASE, _reservation(child_pid, starttime))
      self.assertFalse(runner._block_reserved_by_live_pid(self.BASE))
      self.assertFalse(os.path.exists(self._resv_path(self.BASE)))
    finally:
      os.close(read_fd)
      os.waitpid(child_pid, 0)

  def test_same_process_live_file_is_honored(self):
    self._write_resv(self.BASE, f"{runner._reservation_id()}:{'f' * 32}")
    self.assertTrue(runner._block_reserved_by_live_pid(self.BASE))
    self.assertTrue(os.path.exists(self._resv_path(self.BASE)))

  def test_durable_guards_are_honored_without_any_live_process(self):
    for content in (
        runner._pending_create_reservation_content("a" * 32, 3),
        runner._cleanup_quarantine_reservation_content(3, "b" * 32),
    ):
      with self.subTest(content=content):
        self._write_resv(self.BASE, content)
        with mock.patch.object(
            runner, "_proc_process_identity", return_value=None
        ):
          self.assertTrue(runner._block_reserved_by_live_pid(self.BASE))
        self.assertTrue(os.path.exists(self._resv_path(self.BASE)))

  def test_live_owner_with_unreadable_starttime_fails_closed(self):
    self._write_resv(self.BASE, _reservation(1, runner._proc_starttime(1)))
    with mock.patch.object(
        runner, "_proc_process_identity", return_value=("?", None)
    ):
      with self.assertRaises(TransientInfrastructureError) as ctx:
        runner._block_reserved_by_live_pid(self.BASE)
    self.assertEqual(
        ctx.exception.error_kind, "harness_port_reservation_unavailable"
    )
    self.assertTrue(os.path.exists(self._resv_path(self.BASE)))

  def test_garbage_file_is_reclaimed(self):
    self._write_resv(self.BASE, "not-a-pid")
    self.assertFalse(runner._block_reserved_by_live_pid(self.BASE))
    self.assertFalse(os.path.exists(self._resv_path(self.BASE)))


class AllocateWrapAroundTest(PortAllocationTestCase):

  def test_blank_config_uses_private_default_never_current_directory(self):
    self.assertEqual(
        runner._configured_lock_directory(""),
        runner._normalize_lock_directory(runner._DEFAULT_PORT_LOCK_DIR),
    )
    self.assertEqual(
        runner._configured_lock_directory("   "),
        runner._normalize_lock_directory(runner._DEFAULT_PORT_LOCK_DIR),
    )
    with self.assertRaises(ValueError):
      runner._normalize_lock_directory("")

  def test_operator_directory_is_used_as_configured(self):
    operator_directory = os.path.join(self._tmp.name, "operator-locks")
    self.assertEqual(
        runner._configured_lock_directory(operator_directory + os.sep),
        operator_directory,
    )

  def test_guards_are_bound_to_their_record_identity_and_slot(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    path = self._resv_path(base)
    with open(path) as record:
      self.assertEqual(
          record.read(),
          f"{runner._reservation_id()}:{runner._RESERVATION_TOKENS[base]}",
      )

    intent_a = "a" * 32
    intent_b = "b" * 32
    runner.guard_port_block_for_docker_create(base, intent_a, 4)
    with open(path) as record:
      self.assertEqual(
          record.read(), f"multiverse-pending-create-v2:4:{intent_a}"
      )
    self.assertTrue(
        runner.port_block_create_guard_is_published(base, intent_a, 4)
    )
    self.assertFalse(
        runner.port_block_create_guard_is_published(base, intent_b, 4)
    )
    self.assertFalse(
        runner.port_block_create_guard_is_published(base, intent_a, 5)
    )
    with self.assertRaises(TransientInfrastructureError):
      runner.clear_port_block_create_guard(base, intent_b, 4)
    self.assertTrue(os.path.exists(path))

    runner.restore_port_block_after_docker_create(base, intent_a, 4)

    quarantine_a = "c" * 32
    quarantine_b = "d" * 32
    runner.guard_port_block_for_cleanup_quarantine(base, 7, quarantine_a)
    with open(path) as record:
      self.assertEqual(
          record.read(), f"multiverse-cleanup-quarantine-v1:7:{quarantine_a}"
      )
    self.assertTrue(
        runner.port_block_cleanup_guard_is_published(base, 7, quarantine_a)
    )
    with self.assertRaises(TransientInfrastructureError):
      runner.clear_port_block_cleanup_guard(base, 7, quarantine_b)
    self.assertTrue(os.path.exists(path))
    runner.clear_port_block_cleanup_guard(base, 7, quarantine_a)
    self.assertFalse(os.path.exists(path))
    runner.release_port_block(base)
    runner.release_port_block(base)
    self.assertFalse(os.path.exists(path))

  def test_allocates_at_seed_when_free(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7130)
    self.assertEqual(base, 7130)
    self.assertIn(7130, runner._RESERVED_PORT_BLOCKS)
    with open(self._resv_path(7130)) as f:
      identity, token = f.read().rsplit(":", 1)
    self.assertEqual(identity, runner._reservation_id())
    self.assertEqual(token, runner._RESERVATION_TOKENS[7130])

  def test_cleanup_guard_retires_only_with_matching_owner_capability(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    quarantine_id = "a" * 32
    capability = runner.port_block_cleanup_owner_capability(
        base, 3, quarantine_id
    )
    runner.guard_port_block_for_cleanup_quarantine(
        base, 3, quarantine_id, owner_capability=capability
    )
    path = self._resv_path(base)

    with self.assertRaises(TransientInfrastructureError):
      runner.clear_port_block_cleanup_guard(base, 3, "b" * 32)
    with self.assertRaises(TransientInfrastructureError):
      runner.retire_local_port_block_cleanup_guard(
          base, 3, "b" * 32, capability
      )
    self.assertTrue(os.path.exists(path))
    self.assertIn(base, runner._RESERVATION_TOKENS)

    runner.retire_local_port_block_cleanup_guard(
        base, 3, quarantine_id, capability
    )
    self.assertFalse(os.path.exists(path))
    self.assertNotIn(base, runner._RESERVATION_TOKENS)
    runner.release_port_block(base)

  def test_failed_guard_publication_leaves_a_releasable_reservation(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    intent_id = "c" * 32
    fault = TransientInfrastructureError(
        error_kind="harness_port_reservation_unavailable",
        phase="harness_setup",
        detail="injected replacement fault",
    )
    with mock.patch.object(
        runner, "_replace_reservation_content", side_effect=fault
    ):
      with self.assertRaises(TransientInfrastructureError):
        runner.guard_port_block_for_docker_create(base, intent_id, 4)
    self.assertTrue(
        runner.port_block_create_guard_is_absent(base, intent_id, 4)
    )
    # No guard exists, so no record identity can clear the live reservation.
    for supplied_id in (intent_id, "d" * 32):
      with self.assertRaises(TransientInfrastructureError):
        runner.clear_port_block_create_guard(base, supplied_id, 4)
    self.assertTrue(os.path.exists(self._resv_path(base)))
    runner.release_port_block(base)
    self.assertFalse(os.path.exists(self._resv_path(base)))

  def test_create_guard_blocks_only_its_bound_slot(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    intent_id = "e" * 32
    runner.guard_port_block_for_docker_create(base, intent_id, 6)
    self.assertTrue(runner.port_block_cleanup_guard_blocks_slot(6))
    self.assertFalse(runner.port_block_cleanup_guard_blocks_slot(5))
    self.assertEqual(runner.port_block_cleanup_guard_snapshot(), frozenset({6}))
    runner.restore_port_block_after_docker_create(base, intent_id, 6)
    self.assertEqual(runner.port_block_cleanup_guard_snapshot(), frozenset())
    runner.release_port_block(base)

  def test_record_backed_retirement_preserves_a_later_owner(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    intent_id = "9" * 32
    path = self._resv_path(base)
    # A live reservation in place of the guard belongs to a later owner.
    runner.retire_record_backed_port_block_create_guard(base, intent_id, 2)
    self.assertTrue(os.path.exists(path))

    runner.guard_port_block_for_docker_create(base, intent_id, 2)
    with self.assertRaises(TransientInfrastructureError):
      runner.retire_record_backed_port_block_create_guard(base, "8" * 32, 2)
    self.assertTrue(os.path.exists(path))
    runner.retire_record_backed_port_block_create_guard(base, intent_id, 2)
    self.assertFalse(os.path.exists(path))
    # A repeated retirement of an absent guard is a no-op.
    runner.retire_record_backed_port_block_create_guard(base, intent_id, 2)
    runner.release_port_block(base)

  def test_unresolved_create_guard_forces_other_harness_to_next_block(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      first = runner.allocate_port_block(7100)
      runner.guard_port_block_for_docker_create(first, "c" * 32, 0)
      # Model runner death: only the durable files remain. A later generic
      # harness allocator must not reclaim this block from the dead PID.
      runner._RESERVED_PORT_BLOCKS.clear()
      runner._RESERVATION_TOKENS.clear()
      replacement = runner.allocate_port_block(7100, max_attempts=2)
    self.assertEqual(replacement, 7110)

  def test_terminal_create_restores_normal_releasable_reservation(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    intent_id = "d" * 32
    runner.guard_port_block_for_docker_create(base, intent_id, 0)
    with open(self._resv_path(base), encoding="ascii") as reservation:
      self.assertEqual(
          runner._pending_create_intent_id(reservation.read()), intent_id
      )
    runner.restore_port_block_after_docker_create(base, intent_id, 0)
    with open(self._resv_path(base), encoding="ascii") as reservation:
      self.assertIsNone(runner._pending_create_intent_id(reservation.read()))
    runner.release_port_block(base)
    self.assertFalse(os.path.exists(self._resv_path(base)))

  def test_wrong_intent_cannot_restore_or_clear_guard(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    runner.guard_port_block_for_docker_create(base, "e" * 32, 0)
    with self.assertRaises(TransientInfrastructureError):
      runner.restore_port_block_after_docker_create(base, "f" * 32, 0)
    with self.assertRaises(TransientInfrastructureError):
      runner.clear_port_block_create_guard(base, "f" * 32, 0)
    with self.assertRaises(TransientInfrastructureError):
      runner.restore_port_block_after_docker_create(base, "e" * 32, 1)
    with open(self._resv_path(base), encoding="ascii") as reservation:
      self.assertEqual(
          runner._pending_create_intent_id(reservation.read()), "e" * 32
      )

  def test_probes_every_consumed_offset(self):
    probed = []

    def fake_port_free(port):
      probed.append(port)
      return True

    with mock.patch.object(runner, "_port_free", side_effect=fake_port_free):
      base = runner.allocate_port_block(7100)

    self.assertEqual(base, 7100)
    self.assertEqual(probed, [7100 + off for off in runner.PORT_OFFSETS])

  def test_gate_and_cleanup_control_collisions_skip_block(self):
    for collision_offset in (5, 6):
      with self.subTest(collision_offset=collision_offset):
        runner._RESERVED_PORT_BLOCKS.clear()

        def fake_port_free(port):
          return port != 7100 + collision_offset

        with mock.patch.object(
            runner, "_port_free", side_effect=fake_port_free
        ):
          base = runner.allocate_port_block(7100)

        self.assertEqual(base, 7110)
        runner.release_port_block(base)

  def test_wraps_below_seed(self):
    # Everything at/above the seed is OS-busy; only a block BELOW the seed is
    # free. An upward-only search would fail here; wrap-around must succeed.
    seed = 7200
    free_base = 7110

    def fake_port_free(port):
      return free_base <= port < free_base + runner.PORT_BLOCK_SIZE

    with mock.patch.object(runner, "_port_free", side_effect=fake_port_free):
      base = runner.allocate_port_block(seed)
    self.assertEqual(base, free_base)

  def test_high_seed_reaches_high_configured_range(self):
    # The modulo is over range_blocks (2090). A modulo over a smaller attempt
    # count would map :27100 back to :7100 and make the last blocks unreachable.
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(27100)
    self.assertEqual(base, 27100)

  def test_two_allocators_fail_closed_when_own_starttime_is_unavailable(self):
    with (
        mock.patch.object(runner, "_port_free", return_value=True),
        mock.patch.object(runner, "_proc_starttime", return_value=None),
    ):
      for _ in range(2):
        with self.assertRaises(TransientInfrastructureError) as ctx:
          runner.allocate_port_block(7100)
        self.assertEqual(
            ctx.exception.error_kind, "harness_port_reservation_unavailable"
        )
    self.assertFalse(os.path.lexists(self._resv_path(7100)))
    self.assertEqual(runner._RESERVED_PORT_BLOCKS, set())
    self.assertEqual(runner._RESERVATION_TOKENS, {})

  def test_unavailable_self_identity_preserves_foreign_reservation(self):
    self._write_resv(7100, _reservation(123, 456))
    with (
        mock.patch.object(runner, "_port_free", return_value=True),
        mock.patch.object(runner, "_proc_starttime", return_value=None),
    ):
      with self.assertRaises(TransientInfrastructureError) as ctx:
        runner.allocate_port_block(7100)
    self.assertEqual(
        ctx.exception.error_kind, "harness_port_reservation_unavailable"
    )
    self.assertTrue(os.path.lexists(self._resv_path(7100)))
    with open(self._resv_path(7100), encoding="ascii") as reservation:
      self.assertEqual(reservation.read(), _reservation(123, 456))

  def test_ceiling_bounds_probed_ports(self):
    probed = []

    def fake_port_free(port):
      probed.append(port)
      return False

    with mock.patch.object(runner, "_port_free", side_effect=fake_port_free):
      with self.assertRaises(RuntimeError):
        runner.allocate_port_block(7100, max_attempts=10**6)
    self.assertLess(max(probed), runner._PORT_RANGE_CEILING)
    self.assertGreaterEqual(min(probed), runner._PORT_RANGE_START)

  def test_failure_message_tallies_reasons(self):
    # 3 blocks reserved in-process, everything else OS-busy.
    runner._RESERVED_PORT_BLOCKS.update({7100, 7110, 7120})
    with mock.patch.object(runner, "_port_free", return_value=False):
      with self.assertRaises(TransientInfrastructureError) as ctx:
        runner.allocate_port_block(7100, max_attempts=10)
    msg = str(ctx.exception)
    self.assertIn("3 reserved by this run's workers", msg)
    self.assertIn("7 with OS-busy ports", msg)
    self.assertIn("0 reserved by other live runs", msg)
    self.assertEqual(ctx.exception.error_kind, "harness_port_capacity")
    self.assertEqual(ctx.exception.phase, "harness_setup")

  def test_skips_other_live_runs_reservation(self):
    other = 7110
    self._write_resv(other, _reservation(1, runner._proc_starttime(1)))
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(other)
    self.assertEqual(base, 7120)  # seed block held by "another run" → next

  def test_release_frees_memory_and_file(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    runner.release_port_block(base)
    self.assertNotIn(base, runner._RESERVED_PORT_BLOCKS)
    self.assertFalse(os.path.exists(self._resv_path(base)))
    # Reallocatable immediately.
    with mock.patch.object(runner, "_port_free", return_value=True):
      self.assertEqual(runner.allocate_port_block(7100), base)

  def test_reservation_write_failure_never_admits_block(self):
    with (
        mock.patch.object(runner, "_port_free", return_value=True),
        mock.patch.object(
            runner.os, "write", side_effect=OSError("read-only filesystem")
        ),
    ):
      with self.assertRaises(TransientInfrastructureError) as ctx:
        runner.allocate_port_block(7100)
    self.assertEqual(
        ctx.exception.error_kind, "harness_port_reservation_unavailable"
    )
    self.assertNotIn(7100, runner._RESERVED_PORT_BLOCKS)
    self.assertNotIn(7100, runner._RESERVATION_TOKENS)
    self.assertFalse(os.path.lexists(self._resv_path(7100)))

  def test_zero_byte_reservation_write_rolls_back_as_typed_infra(self):
    with (
        mock.patch.object(runner, "_port_free", return_value=True),
        mock.patch.object(runner.os, "write", return_value=0),
    ):
      with self.assertRaises(TransientInfrastructureError) as ctx:
        runner.allocate_port_block(7100, max_attempts=1)
    self.assertEqual(
        ctx.exception.error_kind, "harness_port_reservation_unavailable"
    )
    self.assertNotIn(7100, runner._RESERVED_PORT_BLOCKS)
    self.assertNotIn(7100, runner._RESERVATION_TOKENS)
    self.assertFalse(os.path.lexists(self._resv_path(7100)))

  def test_keyboard_interrupt_during_publication_rolls_back(self):
    with (
        mock.patch.object(runner, "_port_free", return_value=True),
        mock.patch.object(runner.os, "fsync", side_effect=KeyboardInterrupt),
    ):
      with self.assertRaises(KeyboardInterrupt):
        runner.allocate_port_block(7100)
    self.assertFalse(os.path.lexists(self._resv_path(7100)))
    self.assertNotIn(7100, runner._RESERVED_PORT_BLOCKS)
    self.assertNotIn(7100, runner._RESERVATION_TOKENS)

  def test_keyboard_interrupt_during_initial_fstat_rolls_back(self):
    directory_fd = runner._open_lock_directory()
    try:
      with mock.patch.object(runner.os, "fstat", side_effect=KeyboardInterrupt):
        with self.assertRaises(KeyboardInterrupt):
          runner._create_reservation(directory_fd, 7100, "owner")
    finally:
      os.close(directory_fd)
    self.assertFalse(os.path.lexists(self._resv_path(7100)))

  def test_interrupt_after_publication_rolls_back_the_reservation(self):
    interrupting_tokens = mock.MagicMock()
    interrupting_tokens.__setitem__.side_effect = KeyboardInterrupt
    interrupting_tokens.get.return_value = None
    with (
        mock.patch.object(runner, "_port_free", return_value=True),
        mock.patch.object(runner, "_RESERVATION_TOKENS", interrupting_tokens),
    ):
      with self.assertRaises(KeyboardInterrupt):
        runner.allocate_port_block(7100)
    self.assertFalse(os.path.lexists(self._resv_path(7100)))
    self.assertNotIn(7100, runner._RESERVED_PORT_BLOCKS)

  def test_trailing_slash_lock_directory_is_normalized(self):
    runner._PORT_LOCK_DIR = self._tmp.name + os.sep
    runner._PORT_GLOBAL_LOCK = os.path.join(runner._PORT_LOCK_DIR, "alloc.lock")
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    self.assertEqual(base, 7100)
    runner.release_port_block(base)
    self.assertFalse(os.path.exists(self._resv_path(base)))

  def test_guard_retirement_honors_thread_and_allocator_lock_deadline(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    intent_id = "a" * 32
    runner.guard_port_block_for_docker_create(base, intent_id, 0)

    runner._PORT_BLOCK_LOCK.acquire()
    started = time.monotonic()
    try:
      with self.assertRaises(TransientInfrastructureError):
        runner.clear_port_block_create_guard(
            base,
            intent_id,
            0,
            deadline=time.monotonic() + 0.03,
        )
    finally:
      runner._PORT_BLOCK_LOCK.release()
    self.assertLess(time.monotonic() - started, 0.15)

    lock_path = os.path.join(runner._PORT_LOCK_DIR, "alloc.lock")
    with open(lock_path, "a+") as held_allocator_lock:
      fcntl.flock(held_allocator_lock, fcntl.LOCK_EX)
      started = time.monotonic()
      with self.assertRaises(TransientInfrastructureError):
        runner.clear_port_block_create_guard(
            base,
            intent_id,
            0,
            deadline=time.monotonic() + 0.03,
        )
      self.assertLess(time.monotonic() - started, 0.15)
      fcntl.flock(held_allocator_lock, fcntl.LOCK_UN)

    runner.restore_port_block_after_docker_create(base, intent_id, 0)
    runner.release_port_block(base)

  def test_cleanup_guard_inventory_cancels_while_thread_lock_is_contended(self):
    cancelled = threading.Event()
    started = threading.Event()
    result = []

    def inventory():
      started.set()
      try:
        runner.port_block_cleanup_guard_blocks_slot(
            0,
            deadline=time.monotonic() + 5,
            cancel_event=cancelled,
        )
      except BaseException as error:
        result.append(error)

    runner._PORT_BLOCK_LOCK.acquire()
    try:
      thread = threading.Thread(target=inventory)
      thread.start()
      self.assertTrue(started.wait(timeout=0.5))
      time.sleep(0.03)
      cancelled.set()
      thread.join(timeout=0.25)
      self.assertFalse(thread.is_alive())
    finally:
      runner._PORT_BLOCK_LOCK.release()
    self.assertEqual(len(result), 1)
    self.assertIsInstance(result[0], InterruptedError)

  def test_cleanup_guard_inventory_cancels_while_allocator_lock_is_contended(
      self,
  ):
    cancelled = threading.Event()
    started = threading.Event()
    result = []

    def inventory():
      started.set()
      try:
        runner.port_block_cleanup_guard_blocks_slot(
            0,
            deadline=time.monotonic() + 5,
            cancel_event=cancelled,
        )
      except BaseException as error:
        result.append(error)

    lock_path = os.path.join(runner._PORT_LOCK_DIR, "alloc.lock")
    with open(lock_path, "a+") as held_allocator_lock:
      fcntl.flock(held_allocator_lock, fcntl.LOCK_EX)
      thread = threading.Thread(target=inventory)
      thread.start()
      self.assertTrue(started.wait(timeout=0.5))
      time.sleep(0.03)
      cancelled.set()
      thread.join(timeout=0.25)
      self.assertFalse(thread.is_alive())
      fcntl.flock(held_allocator_lock, fcntl.LOCK_UN)
    self.assertEqual(len(result), 1)
    self.assertIsInstance(result[0], InterruptedError)

  def test_foreign_release_without_token_cannot_remove_file(self):
    self._write_resv(7100, f"1:{runner._proc_starttime(1)}:foreign-token")
    runner.release_port_block(7100)
    self.assertTrue(os.path.exists(self._resv_path(7100)))

  def test_release_refuses_replaced_reservation(self):
    with mock.patch.object(runner, "_port_free", return_value=True):
      base = runner.allocate_port_block(7100)
    self._write_resv(base, f"{runner._reservation_id()}:replacement-token")
    with self.assertRaises(TransientInfrastructureError) as ctx:
      runner.release_port_block(base)
    self.assertEqual(
        ctx.exception.error_kind, "harness_port_reservation_ownership_lost"
    )
    self.assertIn(base, runner._RESERVED_PORT_BLOCKS)
    self.assertTrue(os.path.exists(self._resv_path(base)))

  def test_symlink_reservation_fails_closed(self):
    target = os.path.join(self._tmp.name, "target")
    with open(target, "w") as target_file:
      target_file.write("unrelated")
    os.symlink(target, self._resv_path(7100))
    with self.assertRaises(TransientInfrastructureError) as ctx:
      runner._block_reserved_by_live_pid(7100)
    self.assertEqual(
        ctx.exception.error_kind, "harness_port_reservation_unavailable"
    )
    self.assertTrue(os.path.islink(self._resv_path(7100)))

  def test_separate_processes_cannot_share_or_release_same_block(self):
    context = multiprocessing.get_context("fork")
    parent_connection, child_connection = context.Pipe()
    process = context.Process(
        target=_hold_cross_process_reservation,
        args=(self._tmp.name, child_connection),
    )
    process.start()
    self.addCleanup(lambda: process.kill() if process.is_alive() else None)
    child_base = parent_connection.recv()
    self.assertEqual(child_base, 7100)
    try:
      with mock.patch.object(runner, "_port_free", return_value=True):
        parent_base = runner.allocate_port_block(7100)
      self.assertEqual(parent_base, 7110)
      runner.release_port_block(child_base)
      self.assertTrue(os.path.exists(self._resv_path(child_base)))
      runner.release_port_block(parent_base)
    finally:
      parent_connection.send("release")
      process.join(timeout=5)
    self.assertEqual(process.exitcode, 0)
    self.assertFalse(os.path.exists(self._resv_path(child_base)))

  def test_allocator_waits_for_the_lock_and_honors_the_live_reservation(self):
    context = multiprocessing.get_context("fork")
    parent_connection, child_connection = context.Pipe()
    process = context.Process(
        target=_hold_allocator_lock_then_reservation,
        args=(self._tmp.name, child_connection),
    )
    process.start()
    self.addCleanup(lambda: process.kill() if process.is_alive() else None)
    self.assertEqual(parent_connection.recv(), "locked")

    allocated = []
    failed = []

    def allocate():
      try:
        with mock.patch.object(runner, "_port_free", return_value=True):
          allocated.append(runner.allocate_port_block(7100))
      except BaseException as error:  # pragma: no cover - assertion reports it
        failed.append(error)

    allocation_thread = threading.Thread(target=allocate, daemon=True)
    allocation_thread.start()
    # The allocator cannot finish while the other runner holds alloc.lock.
    allocation_thread.join(timeout=0.1)
    self.assertTrue(allocation_thread.is_alive())
    parent_connection.send("unlock")
    self.assertEqual(parent_connection.recv(), "unlocked")
    allocation_thread.join(timeout=5)
    self.assertFalse(allocation_thread.is_alive())
    self.assertEqual(failed, [])
    self.assertEqual(allocated, [7110])

    # The other process still holds :7100, and this one holds :7110.
    self.assertTrue(os.path.exists(self._resv_path(7100)))
    with open(self._resv_path(7110)) as record:
      content = record.read()
    self.assertTrue(content.startswith(runner._reservation_id() + ":"))
    self.assertEqual(content.count(":"), 2)
    runner.release_port_block(7110)
    self.assertFalse(os.path.exists(self._resv_path(7110)))

    parent_connection.send("exit")
    process.join(timeout=5)
    self.assertEqual(process.exitcode, 0)


if __name__ == "__main__":
  unittest.main()


class DockerErrorStderrTest(unittest.TestCase):
  """run_docker check=True failures must carry the docker stderr in str()."""

  def test_called_process_error_includes_stderr_tail(self):
    import subprocess

    from multiverse.benchmark import docker as docker_ops

    with mock.patch.object(docker_ops.subprocess, "run") as run:
      run.side_effect = subprocess.CalledProcessError(
          125,
          ["docker", "run", "-d", "multiverse-hermes"],
          output=b"",
          stderr=(
              b"docker: Error response from daemon: Conflict. The container"
              b' name "/hermes-x" is already in use.'
          ),
      )
      with self.assertRaises(subprocess.CalledProcessError) as ctx:
        docker_ops.run_docker(["run", "-d", "multiverse-hermes"], check=True)
    msg = str(ctx.exception)
    self.assertIn("exit status 125", msg)
    self.assertIn("already in use", msg)

  def test_success_passthrough(self):
    from multiverse.benchmark import docker as docker_ops

    with mock.patch.object(docker_ops.subprocess, "run") as run:
      run.return_value = mock.Mock(returncode=0)
      self.assertEqual(docker_ops.run_docker(["ps"]).returncode, 0)
