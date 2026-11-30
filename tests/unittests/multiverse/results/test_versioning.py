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

"""Per-run timestamped result files and latest-run-wins resolution.

Covers:
- result_filename / split_result_filename round-trip (with and without ts)
- find_latest_result ordering: timestamped > un-timestamped; max ts wins
- latest_results_in_dir mapping (skips run_metadata.json and non-results)
- _result_path stamping from the MULTIVERSE_RUN_TS env var (container write path)
- generate_csv.list_json_files dedup (one row source per sample)
"""

import dataclasses
import hashlib
import json
import os
import tempfile
import unittest
from unittest import mock

from multiverse import config as multiverse_config
from multiverse.benchmark.run_plan import RunPlan
from multiverse.results.paths import clean_sample_id
from multiverse.results.paths import find_latest_result
from multiverse.results.paths import find_result_versions
from multiverse.results.paths import latest_results_in_dir
from multiverse.results.paths import result_filename
from multiverse.results.paths import result_path as _result_path
from multiverse.results.paths import RUN_TS_ENV
from multiverse.results.paths import split_result_filename
from multiverse.results.persistence import atomic_write_json


def _touch_json(directory, name, payload=None):
  path = os.path.join(directory, name)
  with open(path, "w") as f:
    json.dump(payload or {}, f)
  return path


def _run_plan(eval_name):
  return RunPlan(
      eval_name=eval_name,
      input_path="/datasets/tasks.parquet",
      sample_selector=None,
      agent="bare_harness_agent",
      harness=None,
      action_models=("gemini_3_flash",),
      user_simulator_model="gemini_3_5_flash",
      verifier_model="gemini_3_1_pro_high",
      image_name="model-eval-runner",
      tool_version="v1.0.0",
  )


class TestResultFilenames(unittest.TestCase):

  def test_round_trip_with_timestamp(self):
    name = result_filename("00009_abchash", "20260611_090000")
    self.assertEqual(name, "00009_abchash.20260611_090000.json")
    self.assertEqual(
        split_result_filename(name), ("00009_abchash", "20260611_090000")
    )

  def test_round_trip_with_fraction_and_collision_nonce(self):
    run_ts = "20260611_090000_123456-a1b2c3d4"
    name = result_filename("00009_abchash", run_ts)
    self.assertEqual(name, "00009_abchash.20260611_090000_123456-a1b2c3d4.json")
    self.assertEqual(split_result_filename(name), ("00009_abchash", run_ts))

  def test_round_trip_without_timestamp(self):
    name = result_filename("00009_abchash", None)
    self.assertEqual(name, "00009_abchash.json")
    self.assertEqual(split_result_filename(name), ("00009_abchash", None))

  def test_the_records_of_a_run_are_not_result_files(self):
    # A run keeps these beside its result files. Those with a timestamp have
    # the form `<name>.<run_ts>.json` of a result file.
    run_ts = "20260611_090000_123456-a1b2c3d4"
    for name in (
        "run_metadata.json",
        f"run_metadata.{run_ts}.json",
        "run_metadata.20260611_090000.json",
        f"outcome_report.{run_ts}.json",
        "outcome_report.20260611_090000.json",
        f"skip_report.{run_ts}.md",
        "result_summary.csv",
        "scoring_disagreements.json",
        "run_metadata.lock",
        "hermes_skills",
    ):
      self.assertIsNone(split_result_filename(name), name)

  def test_a_result_file_is_named_by_a_sample_id(self):
    # A sample ID is a position of five digits, an underscore and a task ID.
    for name in (
        "notes.json",
        "notes.20260611_090000.json",
        "abchash.20260611_090000.json",
        "0009_abchash.json",
        "00009abchash.json",
        "x00009_abchash.json",
        "00009_abchash.retry",
        "00009_abchash.20260611_090000.json.tmp.123",
        ".json",
    ):
      self.assertIsNone(split_result_filename(name), name)
    for name, parsed in (
        ("00009_abchash.json", ("00009_abchash", None)),
        ("100000_abchash.json", ("100000_abchash", None)),
        ("00009_case.v1.json", ("00009_case.v1", None)),
        (
            "00009_case.v1.20260611_090000.json",
            ("00009_case.v1", "20260611_090000"),
        ),
        # The task ID of a sample may hold the name of a record.
        (
            "00009_run_metadata.20260611_090000.json",
            ("00009_run_metadata", "20260611_090000"),
        ),
    ):
      self.assertEqual(split_result_filename(name), parsed, name)

  def test_round_trip_with_seconds_and_nonce_timestamp(self):
    # A timestamp without the fractional component is a valid result stamp.
    name = result_filename("00009_abchash", "20260611_090000-a1b2c3d4")
    self.assertEqual(name, "00009_abchash.20260611_090000-a1b2c3d4.json")
    self.assertEqual(
        split_result_filename(name),
        ("00009_abchash", "20260611_090000-a1b2c3d4"),
    )


class TestCleanSampleId(unittest.TestCase):
  """Only the one supported source extension is stripped -- never a
  generic filename extension, which truncates at the last dot regardless
  of what it means to the actual sample ID (e.g. a versioned task_id).
  """

  def test_strips_ipynb_suffix(self):
    self.assertEqual(clean_sample_id("00001_case.ipynb"), "00001_case")

  def test_preserves_dotted_ids_that_are_not_ipynb(self):
    self.assertEqual(clean_sample_id("00001_case.v1"), "00001_case.v1")

  def test_preserves_ipynb_occurring_mid_string_not_as_a_suffix(self):
    self.assertEqual(
        clean_sample_id("00001_notebook.ipynb.v2"), "00001_notebook.ipynb.v2"
    )

  def test_empty_and_none_pass_through(self):
    self.assertEqual(clean_sample_id(""), "")


class TestLatestWins(unittest.TestCase):

  def setUp(self):
    self.dir = tempfile.mkdtemp()
    _touch_json(self.dir, "00009_abc.json", {"tag": "untimestamped"})
    _touch_json(self.dir, "00009_abc.20260610_120000.json", {"tag": "run1"})
    self.newest = _touch_json(
        self.dir, "00009_abc.20260611_090000.json", {"tag": "run2"}
    )
    self.untimestamped_only = _touch_json(
        self.dir, "00010_def.json", {"tag": "solo"}
    )
    # The records of the run are in the same folder, and its skills pool.
    for record in (
        "run_metadata.json",
        "run_metadata.20260612_090000.json",
        "outcome_report.20260612_090000.json",
        "scoring_disagreements.json",
        "skip_report.20260612_090000.md",
        "result_summary.csv",
        "run_metadata.lock",
    ):
      _touch_json(self.dir, record, {"eval_name": "x"})
    os.mkdir(os.path.join(self.dir, "hermes_skills"))
    _touch_json(
        os.path.join(self.dir, "hermes_skills"),
        "00009_abc.20260613_090000.json",
    )
    open(os.path.join(self.dir, "00009_abc.retry"), "w").close()

  def test_find_latest_prefers_max_timestamp(self):
    self.assertEqual(find_latest_result(self.dir, "00009_abc"), self.newest)

  def test_find_versions_returns_newest_first_and_excludes_other_files(self):
    versions = find_result_versions(self.dir, "00009_abc")

    self.assertEqual(versions[0], self.newest)
    self.assertEqual(
        [os.path.basename(path) for path in versions],
        [
            "00009_abc.20260611_090000.json",
            "00009_abc.20260610_120000.json",
            "00009_abc.json",
        ],
    )

  def test_find_latest_falls_back_to_untimestamped(self):
    self.assertEqual(
        find_latest_result(self.dir, "00010_def"), self.untimestamped_only
    )

  def test_find_latest_missing_sample(self):
    self.assertIsNone(find_latest_result(self.dir, "00099_zzz"))

  def test_same_second_runs_order_by_fraction_before_nonce(self):
    # The nonce is collision protection, not chronology. In particular, an
    # earlier run with the lexically greatest nonce must not beat a later run
    # with the lexically smallest nonce.
    same_second_dir = tempfile.mkdtemp()
    first = _touch_json(
        same_second_dir,
        "00020_xyz.20260611_090000_000001-ffffffff.json",
        {"tag": "runner-a"},
    )
    second = _touch_json(
        same_second_dir,
        "00020_xyz.20260611_090000_000002-00000000.json",
        {"tag": "runner-b"},
    )
    self.assertNotEqual(first, second)
    self.assertTrue(os.path.exists(first))
    self.assertTrue(os.path.exists(second))
    self.assertEqual(find_latest_result(same_second_dir, "00020_xyz"), second)
    self.assertEqual(
        latest_results_in_dir(same_second_dir)["00020_xyz"], second
    )

  def test_latest_results_in_dir(self):
    mapping = latest_results_in_dir(self.dir)
    self.assertEqual(
        mapping,
        {"00009_abc": self.newest, "00010_def": self.untimestamped_only},
    )

  def test_generate_csv_dedup(self):
    from multiverse.results.csv_report import list_json_files

    with tempfile.TemporaryDirectory() as eval_dir:
      _touch_json(eval_dir, "00009_abc.json", {"sample_id": "00009_abc"})
      _touch_json(
          eval_dir,
          "00009_abc.20260610_120000.json",
          {"sample_id": "00009_abc"},
      )
      _touch_json(
          eval_dir,
          "00009_abc.20260611_090000.json",
          {"sample_id": "00009_abc"},
      )
      _touch_json(eval_dir, "00010_def.json", {"sample_id": "00010_def"})
      files = sorted(
          os.path.basename(path) for path in list_json_files(eval_dir)
      )
      self.assertEqual(
          files, ["00009_abc.20260611_090000.json", "00010_def.json"]
      )

  def test_generate_csv_same_second_uses_fraction_before_nonce(self):
    from multiverse.results.csv_report import list_json_files

    with tempfile.TemporaryDirectory() as eval_dir:
      earlier = "00009_abc.20260611_090000_000001-ffffffff.json"
      later = "00009_abc.20260611_090000_000002-00000000.json"
      _touch_json(eval_dir, earlier, {"sample_id": "00009_abc"})
      _touch_json(eval_dir, later, {"sample_id": "00009_abc"})

      files = list_json_files(eval_dir)

      self.assertEqual([os.path.basename(path) for path in files], [later])

  def test_dotted_task_id_result_stays_discoverable(self):
    # Reproduces the original bug: os.path.splitext() truncated at the
    # last dot, so a result filename built from a versioned task_id like
    # "00001_case.v1" lost the ".v1" -- desyncing it from the JSON
    # payload's own sample_id and making it invisible to discovery.
    from multiverse.results.csv_report import list_json_files

    with tempfile.TemporaryDirectory() as eval_dir:
      name = result_filename("00001_case.v1", "20260812_120000")
      self.assertEqual(name, "00001_case.v1.20260812_120000.json")
      _touch_json(eval_dir, name, {"sample_id": "00001_case.v1"})

      files = [os.path.basename(path) for path in list_json_files(eval_dir)]
      self.assertEqual(files, [name])


class TestAtomicWriteJson(unittest.TestCase):
  """Result files are either fully present or absent — never partial."""

  def setUp(self):
    self.dir = tempfile.mkdtemp()
    self.path = os.path.join(self.dir, "00009_abc.20260611_090000.json")

  def test_successful_write_is_complete(self):
    atomic_write_json(self.path, {"tag": "ok"})
    self.assertEqual(json.load(open(self.path)), {"tag": "ok"})
    self.assertEqual(
        os.listdir(self.dir), [os.path.basename(self.path)]
    )  # no orphan temp

  def test_serialization_crash_leaves_no_file(self):
    with self.assertRaises(TypeError):
      atomic_write_json(self.path, {"bad": object()})
    self.assertFalse(os.path.exists(self.path))
    self.assertEqual(os.listdir(self.dir), [])  # temp cleaned up too

  def test_crash_does_not_clobber_previous_result(self):
    atomic_write_json(self.path, {"tag": "good"})
    with self.assertRaises(TypeError):
      atomic_write_json(self.path, {"bad": object()})
    self.assertEqual(json.load(open(self.path)), {"tag": "good"})

  def test_tmp_files_invisible_to_latest_resolution(self):
    atomic_write_json(self.path, {"tag": "good"})
    open(self.path + ".tmp.99999", "w").write("{partial")
    self.assertEqual(find_latest_result(self.dir, "00009_abc"), self.path)


class TestResultPathStamping(unittest.TestCase):

  def test_stamped_when_env_set(self):
    with mock.patch.dict(os.environ, {RUN_TS_ENV: "20260611_115500"}):
      _, path = _result_path("ev", "00009_abc.ipynb")
    self.assertTrue(path.endswith("00009_abc.20260611_115500.json"))

  def test_a_result_is_saved_in_the_folder_of_its_run(self):
    with mock.patch.dict(os.environ, {RUN_TS_ENV: "20260611_115500"}):
      self.assertEqual(
          _result_path("ev/ST", "00009_abc", "/out/results"),
          (
              "/out/results/ev/ST",
              "/out/results/ev/ST/00009_abc.20260611_115500.json",
          ),
      )
      self.assertEqual(
          _result_path("ev", "00009_abc"),
          ("results/ev", "results/ev/00009_abc.20260611_115500.json"),
      )

  def test_high_resolution_stamp_is_accepted(self):
    run_ts = "20260611_115500_123456-00000000"
    with mock.patch.dict(os.environ, {RUN_TS_ENV: run_ts}):
      _, path = _result_path("ev", "00009_abc")
    self.assertEqual(split_result_filename(os.path.basename(path))[1], run_ts)

  def test_untimestamped_when_env_absent(self):
    env = {k: v for k, v in os.environ.items() if k != RUN_TS_ENV}
    with mock.patch.dict(os.environ, env, clear=True):
      _, path = _result_path("ev", "00009_abc")
    self.assertTrue(path.endswith("00009_abc.json"))


class TestRunMetadataSnapshots(unittest.TestCase):
  """Per-run immutable run_metadata snapshots + rebuilt latest-mirror index."""

  def setUp(self):
    import datetime
    from unittest import mock

    from multiverse.benchmark import runner

    self.mock, self.runner = mock, runner
    self.tmp = tempfile.mkdtemp()
    self._results_patch = mock.patch.object(
        multiverse_config, "RESULTS_DIR", self.tmp
    )
    self._results_patch.start()
    # Run times are recorded in UTC whatever the zone of the host.
    self.d = lambda *moment: datetime.datetime(
        *moment, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
    )

  def tearDown(self):
    self._results_patch.stop()

  def _launch(self, eval_name, run_ts, started, ended, sample_dir):
    with (
        self.mock.patch.object(self.runner, "RUN_TIMESTAMP", run_ts),
        self.mock.patch.dict(
            os.environ,
            {"MULTIVERSE_EVAL_COMMAND": f"multiverse eval #{run_ts}"},
        ),
    ):
      self.runner._write_run_metadata(_run_plan(eval_name))
      self.runner._record_dataset_sample_dir(eval_name, sample_dir)
      self.runner._record_run_timing(
          eval_name, started, ended, (ended - started).total_seconds() / 60
      )

  def test_snapshot_per_run_and_index_mirrors_latest(self):
    ev = "ev"
    self._launch(
        ev,
        "20260609_213600",
        self.d(2026, 6, 9, 21, 36),
        self.d(2026, 6, 10, 0, 14),
        "/samples/A",
    )
    self._launch(
        ev,
        "20260610_203700",
        self.d(2026, 6, 10, 20, 37),
        self.d(2026, 6, 11, 1, 23),
        "/samples/A",
    )
    mdir = os.path.join(self.tmp, ev)
    self.assertEqual(
        sorted(os.listdir(mdir)),
        [
            "run_metadata.20260609_213600.json",
            "run_metadata.20260610_203700.json",
            "run_metadata.json",
            "run_metadata.lock",
        ],
    )
    idx = json.load(open(os.path.join(mdir, "run_metadata.json")))
    self.assertEqual(
        [r["run_ts"] for r in idx["runs"]],
        ["20260609_213600", "20260610_203700"],
    )
    # top-level mirrors the newest run
    self.assertEqual(idx["run_ts"], "20260610_203700")
    # 20:37 at two hours ahead of UTC, written as UTC.
    self.assertEqual(idx["started_at"], "2026-06-10T18:37:00Z")
    self.assertEqual(idx["ended_at"], "2026-06-10T23:23:00Z")

  def test_same_second_snapshot_index_uses_fraction_before_nonce(self):
    ev = "same-second"
    earlier = "20260610_203700_000001-ffffffff"
    later = "20260610_203700_000002-00000000"
    self._launch(
        ev,
        earlier,
        self.d(2026, 6, 10, 20, 37, 1),
        self.d(2026, 6, 10, 20, 38),
        "/samples/A",
    )
    self._launch(
        ev,
        later,
        self.d(2026, 6, 10, 20, 37, 2),
        self.d(2026, 6, 10, 20, 39),
        "/samples/A",
    )

    with open(
        os.path.join(self.tmp, ev, "run_metadata.json"), encoding="utf-8"
    ) as file:
      index = json.load(file)

    self.assertEqual([run["run_ts"] for run in index["runs"]], [earlier, later])
    self.assertEqual(index["run_ts"], later)

  def test_snapshot_is_immutable_across_reruns(self):
    ev = "ev"
    self._launch(
        ev,
        "20260609_213600",
        self.d(2026, 6, 9, 21, 36),
        self.d(2026, 6, 10, 0, 14),
        "/A",
    )
    first = json.load(
        open(os.path.join(self.tmp, ev, "run_metadata.20260609_213600.json"))
    )
    self._launch(
        ev,
        "20260610_203700",
        self.d(2026, 6, 10, 20, 37),
        self.d(2026, 6, 11, 1, 23),
        "/A",
    )
    first_again = json.load(
        open(os.path.join(self.tmp, ev, "run_metadata.20260609_213600.json"))
    )
    self.assertEqual(first, first_again)  # re-run never touched run 1's file

  def test_run_metadata_binds_the_exact_dataset_bytes(self):
    dataset_path = os.path.join(self.tmp, "tasks.parquet")
    dataset_bytes = b"exact serialized benchmark fixture\x00\x01"
    with open(dataset_path, "wb") as file:
      file.write(dataset_bytes)
    plan = dataclasses.replace(
        _run_plan("dataset-bound"), input_path=dataset_path
    )
    with self.mock.patch.object(
        self.runner, "RUN_TIMESTAMP", "20260730_120000"
    ):
      self.runner._write_run_metadata(plan)

    snapshot_path = os.path.join(
        self.tmp,
        "dataset-bound",
        "run_metadata.20260730_120000.json",
    )
    with open(snapshot_path, encoding="utf-8") as file:
      snapshot = json.load(file)
    self.assertEqual(snapshot["evidence_schema_version"], 1)
    self.assertEqual(
        snapshot["dataset_sha256"], hashlib.sha256(dataset_bytes).hexdigest()
    )

  def test_index_only_runs_are_kept(self):
    ev = "index-only"
    os.makedirs(os.path.join(self.tmp, ev))
    json.dump(
        {
            "eval_name": ev,
            "runs": [{"run_ts": "20260101_000000", "command": "old"}],
        },
        open(os.path.join(self.tmp, ev, "run_metadata.json"), "w"),
    )
    self._launch(
        ev,
        "20260611_090000",
        self.d(2026, 6, 11, 9, 0),
        self.d(2026, 6, 11, 9, 30),
        "/A",
    )
    idx = json.load(open(os.path.join(self.tmp, ev, "run_metadata.json")))
    self.assertEqual(
        [r["run_ts"] for r in idx["runs"]],
        ["20260101_000000", "20260611_090000"],
    )


class TestConcurrentSnapshotUpdatesDoNotLoseRuns(unittest.TestCase):
  """update_run_snapshot's snapshot-write + index-rebuild must be one
  eval-local atomic unit across processes/threads -- otherwise a second
  writer's rebuild can run from a stale directory listing and overwrite the
  index with one that's missing the first writer's run.
  """

  def setUp(self):
    import threading

    from multiverse.results import metadata

    self.threading = threading
    self.metadata = metadata
    self.tmp = tempfile.mkdtemp()

  def test_second_writer_blocks_until_first_releases_the_lock(self):
    entered_critical_section = self.threading.Event()
    release_first_writer = self.threading.Event()
    real_rebuild = self.metadata.rebuild_run_index

    def paced_rebuild(results_dir, eval_name):
      entered_critical_section.set()
      # A real cross-thread/cross-process flock, not cooperative scheduling:
      # the second writer's attempt to enter its own critical section must
      # genuinely block here, not merely race on Python bytecode boundaries.
      release_first_writer.wait(timeout=5)
      real_rebuild(results_dir, eval_name)

    with mock.patch.object(self.metadata, "rebuild_run_index", paced_rebuild):
      first = self.threading.Thread(
          target=self.metadata.update_run_snapshot,
          args=(self.tmp, "ev", "20260611_090000-aaaaaaaa", {"tag": "first"}),
      )
      first.start()
      self.assertTrue(entered_critical_section.wait(timeout=5))

      second = self.threading.Thread(
          target=self.metadata.update_run_snapshot,
          args=(self.tmp, "ev", "20260611_090000-bbbbbbbb", {"tag": "second"}),
      )
      second.start()
      # The second writer must be blocked on the lock, not racing ahead.
      second.join(timeout=0.5)
      self.assertTrue(second.is_alive())

      release_first_writer.set()
      first.join(timeout=5)
      second.join(timeout=5)

    index_path = os.path.join(self.tmp, "ev", "run_metadata.json")
    index = json.load(open(index_path))
    self.assertEqual(
        sorted(run["run_ts"] for run in index["runs"]),
        ["20260611_090000-aaaaaaaa", "20260611_090000-bbbbbbbb"],
    )


if __name__ == "__main__":
  unittest.main()
