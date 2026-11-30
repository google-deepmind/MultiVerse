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

"""CLI task selection keeps the identity and service inputs of a task."""

import json
from pathlib import Path

from multiverse_cli import commands
import pytest

from multiverse.benchmark import tasks as sample_extraction


def test_harness_sample_selection_keeps_task_fields(monkeypatch):
  task = {
      'task_id': 'wanted-task',
      'environment_config': {'available_services': [{'connector': 'CLOCK'}]},
  }
  monkeypatch.setattr(
      sample_extraction, 'parse_samples', lambda reference: [task]
  )
  path = Path(commands._resolve_sample_path('wanted-task', 'fixture.parquet'))
  try:
    loaded = json.loads(path.read_text())
    assert loaded['task_id'] == 'wanted-task'
    assert loaded['environment_config']['available_services'] == [
        {'connector': 'CLOCK'}
    ]
  finally:
    path.unlink()


def test_harness_sample_selection_names_a_missing_dataset(tmp_path, capsys):
  missing = str(tmp_path / 'data' / 'ST')
  with pytest.raises(SystemExit) as stopped:
    commands._resolve_sample_path('wanted-task', missing)
  assert stopped.value.code == 1
  assert f'Dataset not found: {missing}' in capsys.readouterr().err
