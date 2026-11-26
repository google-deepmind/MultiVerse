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

"""Replay explicitly selected tasks, then judge their saved native evidence.

The dataset directory is a local copy of the task dataset, with the Parquet
files of each setting under data/<SETTING>/. Each task gets a fresh, offline
container. Credentials are supplied only to the separate judge process. This
launcher never edits task data or scores.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import click
from dotenv import dotenv_values

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))
sys.path.insert(0, str(REPOSITORY_ROOT / "cli"))

from multiverse_cli.release import get_api_version
from multiverse_cli.runtime import require_docker_image_id
from multiverse_cli.runtime import resolve_content_tar

from multiverse.gold_replay.run import parse_api_version
from multiverse.gold_replay.run import read_api_identity


def save(path, value):
  with path.open("x") as handle:
    json.dump(value, handle, indent=2, sort_keys=True)
    handle.write("\n")


def validate_api_image(image, repository, api_version=None):
  """Check the replay image ID, configured API path, and local archive presence."""
  require_docker_image_id(image.get("Id", ""), source="gold replay image")
  config = image.get("Config") or {}
  environment = dict(
      item.split("=", 1) for item in config.get("Env") or [] if "=" in item
  )
  identity = read_api_identity(api_version, environment)
  resolve_content_tar(repository, api_version=api_version)
  return identity


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--dataset_dir", type=Path, required=True)
  parser.add_argument("--output_dir", type=Path, required=True)
  parser.add_argument("--image", required=True)
  parser.add_argument("--api_version", type=parse_api_version, default=None)
  parser.add_argument(
      "--split", choices=("validation", "test"), default="validation"
  )
  parser.add_argument("--env_file", type=Path, required=True)
  parser.add_argument("--tasks", nargs="+", required=True, help="FAMILY:INDEX")
  parser.add_argument("--jobs", type=int, default=3)
  parser.add_argument("--verifier_model", default="gemini_3_1_pro_high")
  args = parser.parse_args(argv)
  args.api_version = get_api_version(args.api_version)
  repo = REPOSITORY_ROOT
  dataset = args.dataset_dir.resolve()
  output = args.output_dir.resolve()
  if output.is_relative_to(dataset) or output.exists():
    parser.error("Use a new output directory outside the dataset")
  if not 1 <= args.jobs <= 8:
    parser.error("--jobs must be between 1 and 8")
  image = json.loads(
      subprocess.check_output(
          ["docker", "image", "inspect", args.image], text=True
      )
  )[0]
  try:
    api_identity = validate_api_image(image, repo, args.api_version)
  except (click.ClickException, ValueError, RuntimeError, OSError) as error:
    parser.error(str(error))
  if (repo / ".env").exists():
    parser.error("Checkout .env could override the explicit credential source")
  credentials = dotenv_values(args.env_file)
  if not credentials.get("GEMINI_API_KEY"):
    parser.error("Explicit env file has no GEMINI_API_KEY")
  judge_env = dict(os.environ, GEMINI_API_KEY=credentials["GEMINI_API_KEY"])
  judge_env["PYTHONPATH"] = str(repo) + ":" + str(repo / "cli")
  judge_env["PYTHONDONTWRITEBYTECODE"] = "1"
  judge_env["MULTIVERSE_API_VERSION"] = args.api_version
  tasks = []
  for spec in args.tasks:
    family, raw_index = spec.split(":")
    if family not in {"ST", "IF", "MT", "MTIF"}:
      parser.error(f"Unknown family: {family}")
    index = int(raw_index)
    setting_dir = dataset / "data" / family
    shards = sorted(setting_dir.glob(f"{args.split}-*.parquet"))
    if not shards:
      parser.error(
          f"Expected {args.split}-*.parquet files in data/{family} of the"
          " dataset directory"
      )
    # One file is passed as it is; several files are read as a directory.
    source = shards[0] if len(shards) == 1 else setting_dir
    tasks.append((family, index, source.relative_to(dataset)))
  if len(set((family, index) for family, index, _ in tasks)) != len(tasks):
    parser.error("Duplicate task selection")
  output.mkdir(parents=True)
  (output / "replay").mkdir()
  (output / "judges").mkdir()
  (output / "logs").mkdir()

  def dataset_hashes():
    return {
        str(p.relative_to(dataset)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(dataset.rglob("*.parquet"))
    }

  hashes = dataset_hashes()
  save(
      output / "run.json",
      {
          "argv": sys.argv,
          "repo": str(repo),
          "image_id": image["Id"],
          **api_identity,
          "credential_file": str(args.env_file.resolve()),
          "dataset_sha256": hashes,
          "tasks": args.tasks,
          "git_head": (
              subprocess.check_output(
                  ["git", "rev-parse", "HEAD"], cwd=repo, text=True
              ).strip()
          ),
      },
  )

  def replay(task):
    family, index, source = task
    name = f"{family}{index}"
    container = (
        "gold-"
        + hashlib.sha256(str(output).encode()).hexdigest()[:8]
        + "-"
        + name.lower()
    )
    command = [
        "docker",
        "run",
        "--rm",
        "--name",
        container,
        "--network",
        "none",
        "--entrypoint",
        "/content/.venv/bin/python",
        "-v",
        f"{dataset}:/gold-data:ro",
        "-v",
        f"{output / 'replay'}:/gold-results",
        image["Id"],
        "-m",
        "multiverse.gold_replay.run",
        "--api_version",
        args.api_version,
        "--input",
        f"/gold-data/{source.as_posix()}",
        "--index",
        str(index),
        "--family",
        family,
        "--output_dir",
        f"/gold-results/{name}",
        "--execute",
    ]
    print(f"REPLAY start {name}", flush=True)
    with (output / "logs" / f"{name}.replay.log").open("x") as log:
      try:
        code = subprocess.run(
            command,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=repo,
            timeout=1800,
        ).returncode
      except subprocess.TimeoutExpired:
        subprocess.run(
            ["docker", "stop", "--time", "10", container],
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
        code = 124
    path = output / "replay" / name / "result.json"
    result = json.loads(path.read_text()) if path.exists() else {}
    row = {
        "task": name,
        "replay_exit": code,
        "sample_id": result.get("sample_id"),
        "replay_verdict": result.get("verdict", "ERROR"),
        "score_eligible": result.get("score_eligible", False),
    }
    print(
        f"REPLAY done {name}: {row['replay_verdict']},"
        f" score_eligible={row['score_eligible']}",
        flush=True,
    )
    return row

  with ThreadPoolExecutor(max_workers=args.jobs) as pool:
    rows = list(pool.map(replay, tasks))
  save(output / "replay_summary.json", rows)

  def judge(row):
    name = row["task"]
    if not row["score_eligible"]:
      return dict(row, judge_status="NOT_SCORE_ELIGIBLE", joint_outcome=None)
    dest = output / "judges" / f"{name}.json.gz"
    command = [
        sys.executable,
        "-m",
        "multiverse.gold_replay.verify",
        "--input",
        str(output / "replay" / name / "score_inputs.json.gz"),
        "--output",
        str(dest),
        "--verifier_model",
        args.verifier_model,
        "--execute",
    ]
    print(f"JUDGES start {name}", flush=True)
    with (output / "logs" / f"{name}.judges.log").open("x") as log:
      try:
        code = subprocess.run(
            command,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=repo,
            env=judge_env,
            timeout=7200,
        ).returncode
      except subprocess.TimeoutExpired:
        code = 124
    result = (
        json.loads(gzip.decompress(dest.read_bytes())) if dest.exists() else {}
    )
    summary = result.get("gold_verification", {})
    row = dict(
        row,
        judge_exit=code,
        judge_complete=summary.get("complete", False),
        joint_outcome=summary.get("joint_outcome"),
        dimensions=summary.get("dimensions"),
        judge_outcomes={
            key: value
            for key, value in result.items()
            if key.startswith("autorater_") and key.endswith("_outcome")
        },
    )
    print(
        f"JUDGES done {name}: joint_outcome={row['joint_outcome']}", flush=True
    )
    return row

  with ThreadPoolExecutor(max_workers=args.jobs) as pool:
    rows = list(pool.map(judge, rows))
  save(output / "summary.json", rows)
  if dataset_hashes() != hashes:
    raise RuntimeError("Dataset changed during verification")
  passed = sum(row["joint_outcome"] is True for row in rows)
  failed = sum(row["joint_outcome"] is False for row in rows)
  print(
      json.dumps({
          "pass": passed,
          "fail": failed,
          "unresolved": len(rows) - passed - failed,
          "output": str(output),
      }),
      flush=True,
  )
  return 0 if passed == len(rows) else 1


if __name__ == "__main__":
  raise SystemExit(main())
