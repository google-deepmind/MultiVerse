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

"""Tests for cli.sample_viewer."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cli import sample_viewer


class TestCanonicalTaskSchema(unittest.TestCase):

  def test_missing_dataset_loads_no_tasks(self):
    with tempfile.TemporaryDirectory() as directory:
      missing = str(Path(directory) / "missing.parquet")
      self.assertEqual(sample_viewer.load_tasks(missing), [])

  def test_requires_explicit_dataset(self):
    with self.assertRaisesRegex(ValueError, "No bundled default dataset"):
      sample_viewer.load_tasks()

  def test_reads_debranded_connector_names_from_dataset(self):
    from multiverse.benchmark.tasks import write_tasks

    task = {
        "task_id": "debranded-task",
        "environment_config": {
            "available_services": [{"connector": "SHOPSTER"}]
        },
    }
    with tempfile.TemporaryDirectory() as directory:
      dataset = Path(directory) / "tasks.parquet"
      write_tasks(str(dataset), [task])
      tasks = sample_viewer.load_tasks(str(dataset))
    self.assertEqual(tasks[0]["task_id"], "debranded-task")
    self.assertEqual(
        tasks[0]["environment_config"]["available_services"][0]["connector"],
        "SHOPSTER",
    )

  def test_services_are_read_without_mutation(self):
    task = {
        "environment_config": {
            "available_services": [{"connector": "SHOPSTER"}]
        }
    }
    self.assertEqual(sample_viewer.get_tools_needed(task), ["SHOPSTER"])
    self.assertIn("available_services", task["environment_config"])

  def test_public_task_id_is_displayed(self):
    with patch.object(sample_viewer, "TASKS", [{"task_id": "public-id"}]):
      with sample_viewer.app.test_client() as client:
        response = client.get("/")
    self.assertIn(b"public-id", response.data)


if __name__ == "__main__":
  unittest.main()
