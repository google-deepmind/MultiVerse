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


def _task(task_id, *, connectors, goals=(), instruction="", query="", setup=""):
  return {
      "task_id": task_id,
      "user_simulation_metadata": {
          "query": query,
          "user_goals": [{"goal": goal} for goal in goals],
      },
      "environment_config": {
          "available_services": [{"connector": name} for name in connectors],
          "developer_instruction": {"instruction_text": instruction},
          "initialization": {"setup_code": setup},
      },
      "gold_trajectories": [{"tool_call_count": "3", "steps": []}],
      "task_properties": {"task_name": f"Name of {task_id}"},
  }


class TestTaskBrowserPages(unittest.TestCase):

  def setUp(self):
    self.tasks = [
        _task(
            "single-turn-task",
            connectors=["CLOCK", "CONTACTS"],
            query="Set an alarm for Zoë’s café visit",
            setup="SETUP-CODE-MARKER",
        ),
        _task(
            "multi-turn-task",
            connectors=["CLOCK"],
            goals=["Name the track"],
            instruction="Always confirm before deleting.",
        ),
    ]
    patcher = patch.object(sample_viewer, "TASKS", self.tasks)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.client = sample_viewer.app.test_client()

  def _listed(self, query=""):
    response = self.client.get("/" + query)
    self.assertEqual(response.status_code, 200)
    text = response.get_data(as_text=True)
    return [task["task_id"] for task in self.tasks if task["task_id"] in text]

  def test_filters_select_tasks(self):
    self.assertEqual(self._listed(), ["single-turn-task", "multi-turn-task"])
    self.assertEqual(self._listed("?turn_type=st"), ["single-turn-task"])
    self.assertEqual(self._listed("?turn_type=mt"), ["multi-turn-task"])
    self.assertEqual(self._listed("?instructions=yes"), ["multi-turn-task"])
    self.assertEqual(self._listed("?instructions=no"), ["single-turn-task"])
    self.assertEqual(self._listed("?reference=no"), [])
    self.assertEqual(
        self._listed("?connector=CLOCK&connector=CONTACTS"),
        ["single-turn-task"],
    )

  def test_search_reads_every_field_and_non_ascii_text(self):
    self.assertEqual(
        self._listed("?search=confirm+before"), ["multi-turn-task"]
    )
    self.assertEqual(self._listed("?search=zo%C3%AB"), ["single-turn-task"])
    self.assertEqual(
        self._listed("?search=setup-code-marker"), ["single-turn-task"]
    )

  def test_page_that_is_not_a_number_shows_the_first_page(self):
    self.assertEqual(self.client.get("/?page=abc").status_code, 200)
    self.assertEqual(self.client.get("/?page=999").status_code, 200)

  def test_page_links_keep_the_filters_encoded(self):
    tasks = [
        _task(f"task-{n:02d}", connectors=["CLOCK"], query="a&b")
        for n in range(45)
    ]
    with patch.object(sample_viewer, "TASKS", tasks):
      text = self.client.get("/?search=a%26b&connector=CLOCK").get_data(
          as_text=True
      )
    self.assertIn("?search=a%26b&amp;connector=CLOCK&amp;page=2", text)
    self.assertNotIn("task-20", text)

  def test_list_page_does_not_carry_task_content(self):
    text = self.client.get("/").get_data(as_text=True)
    self.assertNotIn("SETUP-CODE-MARKER", text)
    self.assertIn("Name of single-turn-task", text)

  def test_task_endpoint_returns_the_task_unchanged(self):
    response = self.client.get("/api/task/0")
    self.assertEqual(response.status_code, 200)
    self.assertEqual(response.get_json(), self.tasks[0])
    self.assertEqual(
        list(response.get_json()), list(self.tasks[0]), "field order is kept"
    )
    self.assertEqual(self.client.get("/api/task/2").status_code, 404)

  def test_tab_title_starts_with_the_page_name(self):
    text = self.client.get("/").get_data(as_text=True)
    self.assertIn("<title>Task browser · MultiVerse</title>", text)

  def test_favicon_is_served_in_its_own_color(self):
    svg = self.client.get("/favicon.svg")
    self.assertEqual(svg.status_code, 200)
    self.assertEqual(svg.mimetype, "image/svg+xml")
    # The blue tile of the task browser, not the tile of another page.
    self.assertIn('fill="#2468c8"', svg.get_data(as_text=True))
    png = self.client.get("/favicon-32.png")
    self.assertEqual(png.status_code, 200)
    self.assertEqual(png.mimetype, "image/png")
    self.assertTrue(png.data.startswith(b"\x89PNG"))
    page = self.client.get("/").get_data(as_text=True)
    self.assertIn('href="/favicon.svg"', page)
    self.assertIn('href="/favicon-32.png"', page)

  def test_search_text_is_escaped_in_the_page(self):
    text = self.client.get(
        "/?search=%3Cscript%3Ealert(1)%3C/script%3E"
    ).get_data(as_text=True)
    self.assertNotIn("<script>alert(1)</script>", text)

  def test_summaries_follow_a_replaced_dataset(self):
    self.assertEqual(len(sample_viewer.task_summaries()), 2)
    with patch.object(sample_viewer, "TASKS", [{"task_id": "other"}]):
      summaries = sample_viewer.task_summaries()
      self.assertEqual([entry["task_id"] for entry in summaries], ["other"])
      self.assertFalse(summaries[0]["is_mt"])
      self.assertIsNone(summaries[0]["tool_calls"])


if __name__ == "__main__":
  unittest.main()
