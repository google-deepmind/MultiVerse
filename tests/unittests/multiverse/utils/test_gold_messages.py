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

"""Gold-message grouping uses task fields, never per-task exceptions."""

import copy
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest

from multiverse.utils.gold_messages import gold_message_groups
from multiverse.utils.gold_messages import gold_step_kind


def text(content="Plan", role="AGENT", message_id=None):
  step = {"text": {"content": content, "role": role}}
  if message_id is not None:
    step["assistant_message_id"] = message_id
  return step


def call(name="service_read", message_id=None):
  step = {"function_call": {"name": name, "arguments": {"key": "value"}}}
  if message_id is not None:
    step["assistant_message_id"] = message_id
  return step


class TestGoldMessageGroups(unittest.TestCase):

  def test_steps_without_message_ids_are_not_grouped_or_modified(self):
    steps = [text(), call(), call()]
    original = copy.deepcopy(steps)
    self.assertEqual(gold_message_groups(steps), {})
    self.assertEqual(steps, original)

  def test_multiple_groups_and_unannotated_steps(self):
    steps = [
        text(message_id=7),
        call(message_id=7),
        call(message_id=7),
        {"function_call_response": {"name": "service_read"}},
        text(role="USER"),
        text(message_id=2),
        call(message_id=2),
        text(),
    ]
    self.assertEqual(gold_message_groups(steps), {7: (0, 1, 2), 2: (5, 6)})

  def test_task_file_preserves_messages_and_connector_names(self):
    program = textwrap.dedent("""
        import contextlib
        import io
        import json
        from pathlib import Path
        import tempfile

        from multiverse.benchmark.tasks import write_tasks
        from multiverse.utils.gold_messages import gold_message_groups
        from multiverse.gold_replay.run import load_task, main

        steps = [
            {'text': {'content': 'Read the item.', 'role': 'AGENT'},
             'assistant_message_id': 1},
            {'function_call': {'name': 'test_read'},
             'assistant_message_id': 1},
            {'function_call_response': {
                'name': 'test_read', 'arguments': {'result': '{}'}}},
        ]
        task = {
            'task_id': 'synthetic',
            'environment_config': {
                'available_services': [{'connector': 'GRIDWELL_MAIL'}]},
            'gold_trajectories': [{'steps': steps}],
        }
        assert gold_message_groups(steps) == {1: (0, 1)}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'synthetic.parquet'
            write_tasks(str(path), [task])
            loaded = load_task(path, 0)
            actual = loaded['environment_config']['available_services'][0]
            assert actual['connector'] == 'GRIDWELL_MAIL'
            assert gold_message_groups(loaded['gold_trajectories'][0]['steps']) == {1: (0, 1)}
            assert load_task(path, 0) == loaded
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(['--input', str(path), '--index', '0',
                               '--family', 'ST'])
            report = json.loads(output.getvalue())
            assert status == 0 and report['executed'] is False
            assert report['calls'] == 1 and report['batches'] == 1
            assert report['assistant_message_groups'] == {'1': [0, 1]}
    """)
    result = subprocess.run(
        [sys.executable, "-c", program],
        cwd=Path(__file__).resolve().parents[4],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

  def test_explicit_zero_is_not_absence(self):
    with self.assertRaisesRegex(ValueError, "positive uint32"):
      gold_message_groups([{"assistant_message_id": 0}])

  def test_bad_ids_rejected(self):
    for invalid in (0, -1, True, 1.0, "1", None, 2**32):
      with self.subTest(value=invalid):
        step = {"assistant_message_id": invalid, **text()}
        with self.assertRaisesRegex(ValueError, "positive uint32"):
          gold_message_groups([step])

  def test_disconnected_id_rejected(self):
    with self.assertRaisesRegex(ValueError, "not contiguous"):
      gold_message_groups([
          text(message_id=1),
          call(message_id=1),
          text(),
          text(message_id=1),
          call(message_id=1),
      ])

  def test_full_batch_is_required(self):
    with self.assertRaisesRegex(ValueError, "complete call batch"):
      gold_message_groups([text(message_id=1), call(message_id=1), call()])

  def test_cannot_start_at_call_or_mark_only_text(self):
    for steps in (
        [call(message_id=1), call(message_id=1)],
        [text(message_id=1)],
    ):
      with self.assertRaisesRegex(
          ValueError, "start with AGENT text and calls"
      ):
        gold_message_groups(steps)

  def test_cannot_group_user_hint_or_blank_text(self):
    for plan in (
        text(role="USER", message_id=1),
        text(role="UNSPECIFIED_ROLE", message_id=1),
        text(content="   ", message_id=1),
    ):
      with self.assertRaisesRegex(ValueError, "nonempty AGENT text"):
        gold_message_groups([plan, call(message_id=1)])

  def test_noncall_barriers_cannot_be_grouped(self):
    barriers = [
        text(),
        {"thought": {"content": "Think", "role": "AGENT"}},
        {"code": {"code": "print(1)"}},
        {"function_call_response": {"name": "service_read"}},
    ]
    for barrier in barriers:
      with self.subTest(barrier=barrier):
        barrier["assistant_message_id"] = 1
        with self.assertRaisesRegex(ValueError, "non-call step"):
          gold_message_groups([text(message_id=1), barrier, call(message_id=1)])

  def test_kind_does_not_depend_on_dictionary_field_order(self):
    self.assertEqual(
        gold_step_kind({"assistant_message_id": 1, **text()}), "text"
    )
    self.assertEqual(gold_step_kind({}), None)
    with self.assertRaisesRegex(ValueError, "more than one"):
      gold_step_kind({**text(), **call()})


if __name__ == "__main__":
  unittest.main()
