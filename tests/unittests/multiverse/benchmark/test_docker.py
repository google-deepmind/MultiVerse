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

"""Tests for the centralized Docker mutation-contention classifier."""

from __future__ import annotations

import subprocess

from multiverse.benchmark.docker import classify_docker_mutation_contention


def _docker_error(stderr: str, cmd=None) -> subprocess.CalledProcessError:
  return subprocess.CalledProcessError(
      1,
      cmd if cmd is not None else ["docker", "network", "create", "x"],
      stderr=stderr,
  )


def test_classifies_key_modified_as_docker_key_conflict():
  exc = _docker_error("Error: key modified during transaction")
  assert classify_docker_mutation_contention(exc) == "docker_key_conflict"


def test_classifies_already_in_progress_as_docker_operation_in_progress():
  exc = _docker_error("Error: an operation is already in progress")
  assert (
      classify_docker_mutation_contention(exc) == "docker_operation_in_progress"
  )


def test_is_case_insensitive():
  exc = _docker_error("KEY MODIFIED")
  assert classify_docker_mutation_contention(exc) == "docker_key_conflict"


def test_returns_none_for_unrelated_docker_failure():
  exc = _docker_error("Error: no such image: foo")
  assert classify_docker_mutation_contention(exc) is None


def test_bytes_stderr_is_decoded():
  exc = _docker_error(None)
  exc.stderr = b"key modified"
  assert classify_docker_mutation_contention(exc) == "docker_key_conflict"


def test_never_classifies_from_prose_alone_non_called_process_error():
  # A plain RuntimeError happening to mention the trusted substring must
  # not be classified -- only a typed CalledProcessError counts.
  exc = RuntimeError("key modified")
  assert classify_docker_mutation_contention(exc) is None


def test_non_docker_command_is_not_classified():
  exc = _docker_error("key modified", cmd=["git", "commit"])
  assert classify_docker_mutation_contention(exc) is None


def test_string_cmd_form_is_recognized():
  exc = _docker_error("key modified", cmd="docker network create x")
  assert classify_docker_mutation_contention(exc) == "docker_key_conflict"


def test_string_cmd_not_starting_with_docker_is_rejected():
  exc = _docker_error("key modified", cmd="sudo docker network create x")
  assert classify_docker_mutation_contention(exc) is None


def test_walks_the_cause_chain():
  inner = _docker_error("already in progress")
  outer = RuntimeError("wrapped")
  outer.__cause__ = inner
  assert (
      classify_docker_mutation_contention(outer)
      == "docker_operation_in_progress"
  )


def test_walks_the_context_chain():
  inner = _docker_error("already in progress")
  outer = RuntimeError("wrapped")
  outer.__context__ = inner
  assert (
      classify_docker_mutation_contention(outer)
      == "docker_operation_in_progress"
  )


def test_does_not_loop_forever_on_a_self_referential_chain():
  exc = _docker_error("no such image")
  exc.__cause__ = exc
  assert classify_docker_mutation_contention(exc) is None
