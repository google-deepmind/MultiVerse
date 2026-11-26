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

"""Published corpus identity and the operator/visitor execution boundary."""

import hashlib
import json

from fastapi.testclient import TestClient
import pytest

from visualizer.backend import app as app_module
from visualizer.backend import env_manager
from visualizer.backend import playgrounds
from visualizer.backend import samples
from visualizer.backend import settings


@pytest.fixture
def corpus(tmp_path, monkeypatch):
  for name, path in (
      ("VIZ_DATA_DIR", tmp_path),
      ("SAMPLES_DIR", tmp_path / "samples"),
      ("ENV_CACHE_DIR", tmp_path / "cache"),
  ):
    path.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, name, path)
  monkeypatch.setattr(settings, "VIZ_READ_ONLY", True)
  monkeypatch.setattr(
      settings,
      "ENVIRONMENTS",
      {
          "v1.1.0": {"apis_dir": "/test/apis", "gui_bundle": "/test/gui"},
      },
  )
  task = {
      "task_id": "published",
      "environment_config": {"available_services": [{"connector": "clock"}]},
      "gold_trajectories": [{"steps": [{"text": {"content": "Example"}}]}],
  }
  samples.save_sample(json.dumps(task).encode())
  data = {
      "repository": "example/tasks",
      "revision": "v1.1.0",
      "resolved_revision": "a" * 40,
      "split": "validation",
      "source_url": "https://huggingface.co/datasets/example/tasks",
      "total": 1,
      "counts": {"ST": 1},
      "tasks": [{
          "task_id": "published",
          "task_sha256": (
              hashlib.sha256(
                  samples.sample_path("published").read_bytes()
              ).hexdigest()
          ),
      }],
  }
  (tmp_path / "dataset-manifest.json").write_text(json.dumps(data))
  # A stray file may exist locally but must never become a published sample.
  task["task_id"] = "unpublished"
  samples.save_sample(json.dumps(task).encode())
  return tmp_path


def test_publishes_only_verified_manifest_members(corpus):
  with TestClient(app_module.create_app()) as client:
    assert [s["id"] for s in client.get("/api/samples").json()] == ["published"]
    assert client.get("/api/samples/unpublished").status_code == 403
    assert client.get("/api/samples/published/trajectory").status_code == 200
    config = client.get("/api/config").json()
    assert config["read_only"] is True
    assert config["dataset"]["task_count"] == 1
    assert config["dataset"]["resolved_revision"] == "a" * 40


def test_changed_sample_cannot_be_served_as_pinned_release(corpus):
  samples.sample_path("published").write_text("{}")
  with pytest.raises(RuntimeError, match="differs from its manifest"):
    app_module.create_app()


def test_empty_annotated_diff_keeps_initial_state_instead_of_replay(
    monkeypatch,
):
  monkeypatch.setattr(
      samples,
      "load",
      lambda _: {
          "verification": {"gold_db_diff": "[]"},
      },
  )
  result = {
      "initial": {"clock": {"value": "initial"}},
      "final": {"clock": {"value": "replayed"}},
  }
  final, source = app_module._final_state("task", result)
  assert source == "reference_diff"
  assert final == result["initial"]
  assert final is not result["initial"]


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/api/samples"),
        ("post", "/api/samples/published/env?force=true"),
        ("delete", "/api/playgrounds/viewer"),
        ("post", "/api/playgrounds/viewer/push"),
        ("put", "/pg/viewer/api/services/clock/state"),
        ("post", "/pg/viewer/api/services/clock/tools/show_stopwatch"),
        ("post", "/pg/viewer/api/upload-databases"),
    ],
)
def test_visitors_cannot_mutate_or_execute(corpus, method, path):
  with TestClient(app_module.create_app()) as client:
    assert client.request(method, path, json={}).status_code == 403


@pytest.mark.parametrize("mode", [None, "desktop", "tools"])
def test_viewer_requires_existing_snapshot_and_same_origin(
    corpus, monkeypatch, mode
):
  calls = []
  monkeypatch.setattr(
      playgrounds, "spawn", lambda **kw: calls.append(kw) or {"id": "viewer"}
  )
  payload = {"sample_id": "published", "environment": "v1.1.0"}
  if mode:
    payload["view_mode"] = mode
  with TestClient(app_module.create_app()) as client:
    assert client.post("/api/playgrounds", json=payload).status_code == 403
    monkeypatch.setattr(
        env_manager,
        "result_for",
        lambda *args: {
            "initial": {"clock": {}},
            "final": {"clock": {}},
        },
    )
    assert (
        client.post(
            "/api/playgrounds",
            json=payload,
            headers={"Origin": "https://unrelated.example"},
        ).status_code
        == 403
    )
    assert calls == []
    assert client.post("/api/playgrounds", json=payload).status_code == 200
    assert len(calls) == 1


def test_playground_allows_only_service_read_endpoints(corpus, monkeypatch):
  monkeypatch.setattr(
      playgrounds,
      "_get",
      lambda _: {
          "sample_id": "published",
          "services": ["clock"],
      },
  )
  monkeypatch.setattr(
      playgrounds,
      "proxy",
      lambda *args: (200, [("Content-Type", "application/json")], b"{}"),
  )
  with TestClient(app_module.create_app()) as client:
    assert client.get("/pg/viewer/api/services/clock/state").status_code == 200
    assert (
        client.get("/pg/viewer/api/services/unknown/state").status_code == 403
    )
    assert client.get("/pg/viewer/api/config").json()["read_only"] is True


def test_reference_snapshots_are_not_reported_as_independent_replay(
    corpus, monkeypatch
):
  monkeypatch.setattr(
      env_manager,
      "result_for",
      lambda *args: {
          "initial": {"clock": {}},
          "final": {"clock": {"new": True}},
          "replay_skipped_reason": "reference snapshots only",
      },
  )
  with TestClient(app_module.create_app()) as client:
    result = client.get("/api/samples/published/db_diff").json()
    assert result["computed"] is None
