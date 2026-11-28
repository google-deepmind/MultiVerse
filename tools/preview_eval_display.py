#!/usr/bin/env python3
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

"""Draw the progress display of `multiverse eval` from a scripted call.

No evaluation is started. A fixed sequence of progress events goes through
the state and the drawing code that `multiverse eval` uses, and what a
terminal of the given width shows is saved, one file for each scene:

  build             while the evaluation image is built
  progress          a task setting in progress
  summary           the end of a call with a setting that is not complete
  summary_complete  the end of a call with four complete settings
  failure           the end of a call in which a runner failed

Usage:
  .venv/bin/python tools/preview_eval_display.py --output_dir /tmp/display
  .venv/bin/python tools/preview_eval_display.py --width 80 --svg \
      --output_dir /tmp/display
"""

from __future__ import annotations

import argparse
import io
from pathlib import Path
import sys
import uuid

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "cli"))

from multiverse_cli import views
from multiverse_cli.progress import CallInfo
from multiverse_cli.progress import EvaluationProgress

SCENES = ("build", "progress", "summary", "summary_complete", "failure")
_SETTINGS = ("ST", "IF", "MT", "MTIF")
_MODEL = "gpt_5_6_sol"
_NAME = "sol-validation"
_ENDPOINT_NOTICE = (
    "The model endpoint no longer passes the check made at the start of the"
    " run (vllm_local_preflight/endpoint_unavailable). 59 scheduled case(s)"
    " were not started. Restart the model server, confirm that its /v1/models"
    " address answers, then run the same command again: finished cases are"
    " kept and only the remaining ones are evaluated."
)
_RUNNER_OUTPUT = (
    "=== API key resolution (host-side) ===",
    "  action model gpt_5_6_sol: OPENAI_API_KEY (set)",
    "========================================",
    "Traceback (most recent call last):",
    '  File "multiverse/benchmark/runner.py", line 4244, in <module>',
    "    main(args)",
    (
        "multiverse.exceptions.SetupInfrastructureError: the current run"
        " metadata snapshot could not be persisted before evaluation"
    ),
)


def call_info(action_models=(_MODEL,)) -> CallInfo:
  """Returns the fixed description of the scripted call."""
  return CallInfo(
      eval_name=_NAME,
      action_models=tuple(action_models),
      dataset="MultiVerse v1.1.0 validation",
      harness=None,
      log_path="output/logs/eval_console_20261128_101502_114201.log",
      command=f"multiverse eval --eval_name {_NAME} --action_models {_MODEL}",
  )


def _event(name: str, **fields) -> dict:
  return {"v": 1, "event": name, **fields}


def _sample_id(index: int) -> str:
  return f"{index:05d}_{uuid.uuid5(uuid.NAMESPACE_URL, f'task-{index}')}"


def _checks(index: int) -> dict:
  """A fixed pattern: most cases pass, and two checks do not always apply."""
  return {
      "final_assertion": index % 4 != 1,
      "db_state": index % 5 != 2,
      "inspection": None if index % 3 else index % 9 != 3,
      "rubric": None if index % 2 else index % 14 != 6,
  }


def case_events(index: int, outcome: str = "scored") -> list[dict]:
  """Returns the events of one case from its start to its outcome."""
  identity = {"sample_id": _sample_id(index), "action_model": _MODEL}
  finished = {"outcome": outcome, "seconds": 95.0 + 7 * (index % 11)}
  if outcome == "scored":
    checks = _checks(index)
    finished["checks"] = checks
    finished["passed"] = all(
        verdict is not False for verdict in checks.values()
    )
  else:
    finished["checks"] = dict.fromkeys(_checks(index))
    finished["passed"] = None
    finished["reason"] = (
        "provider_rate_limit" if outcome == "skipped" else "worker_failed"
    )
  return [
      _event("case_started", **identity),
      _event("case_scoring", **identity),
      _event("case_finished", **identity, **finished),
  ]


def _summary_counts(cases: int) -> dict:
  """The counts a complete run reports, for the fixed pattern of checks."""
  counts = {name: [0, 0] for name in _checks(0)}
  passed = 0
  for index in range(cases):
    checks = _checks(index)
    passed += all(verdict is not False for verdict in checks.values())
    for name, verdict in checks.items():
      if verdict is not None:
        counts[name][0] += verdict
        counts[name][1] += 1
  return {
      "action_model": _MODEL,
      "scored": cases,
      "passed": passed,
      "checks": {
          name: {"passed": count[0], "total": count[1]}
          for name, count in counts.items()
      },
  }


def _run_complete_setting(progress, position: int, clock: list, cases=100):
  progress.start_run(position, clock[0])
  progress.apply(
      _event(
          "run_started",
          eval_name=f"{_NAME}-{_SETTINGS[position - 1]}",
          action_models=[_MODEL],
          scheduled=cases,
          reused=0,
          workers=4,
      ),
      clock[0],
  )
  for index in range(cases):
    for event in case_events(index):
      progress.apply(event, clock[0])
    clock[0] += 30
  progress.apply(
      _event(
          "run_finished",
          declared=cases,
          scored=cases,
          skipped=0,
          failed=0,
          not_started=0,
          models=[_summary_counts(cases)],
      ),
      clock[0],
  )
  progress.finish_run(0, False, clock[0])


def _start_setting(progress, position: int, clock: list, cases=100, reused=0):
  progress.start_run(position, clock[0])
  progress.apply(
      _event(
          "run_started",
          eval_name=f"{_NAME}-{_SETTINGS[position - 1]}",
          action_models=[_MODEL],
          scheduled=cases,
          reused=reused,
          workers=4,
      ),
      clock[0],
  )


def scripted_call(scene: str):
  """Returns the state of the scripted call at `scene`, and the time then."""
  if scene not in SCENES:
    raise ValueError(
        f"unknown scene {scene!r}; choose from {', '.join(SCENES)}"
    )
  clock = [1000.0]
  progress = EvaluationProgress(
      [(setting, f"{_NAME}-{setting}") for setting in _SETTINGS], clock[0]
  )
  clock[0] += 42
  if scene == "build":
    return progress, clock[0]
  progress.images_built(clock[0])

  if scene == "failure":
    progress.start_run(1, clock[0])
    clock[0] += 6
    progress.finish_run(1, False, clock[0], _RUNNER_OUTPUT)
    for position in (2, 3, 4):
      _run_complete_setting(progress, position, clock, cases=12)
    progress.finish()
    return progress, clock[0]

  _run_complete_setting(progress, 1, clock)
  if scene == "summary_complete":
    for position in (2, 3, 4):
      _run_complete_setting(progress, position, clock)
    progress.finish()
    return progress, clock[0]

  # The second setting: 37 of 100 cases are finished, two of them skipped.
  _start_setting(progress, 2, clock)
  for index in range(37):
    outcome = "skipped" if index in (20, 35) else "scored"
    for event in case_events(index, outcome):
      progress.apply(event, clock[0])
    clock[0] += 31
  for offset, index in enumerate(range(37, 41)):
    events = case_events(index)
    progress.apply(events[0], clock[0] - 150 + 40 * offset)
    if offset == 0:
      progress.apply(events[1], clock[0] - 20)
  if scene == "progress":
    return progress, clock[0]

  # The endpoint stops answering: the four running cases end as skips and the
  # waiting cases are not started.
  progress.apply(
      _event("notice", level="warning", text=_ENDPOINT_NOTICE), clock[0]
  )
  for index in range(37, 41):
    progress.apply(case_events(index, "skipped")[-1], clock[0])
  progress.apply(
      _event(
          "run_finished",
          declared=100,
          scored=35,
          skipped=6,
          failed=0,
          not_started=59,
          models=None,
      ),
      clock[0],
  )
  progress.finish_run(74, False, clock[0])
  progress.finish()
  return progress, clock[0]


def draw(scene: str, width: int, height: int = 40):
  """Draws one scene on a recording console of the given size."""
  progress, now = scripted_call(scene)
  console = views.terminal_console(
      io.StringIO(),
      record=True,
      force_terminal=True,
      width=width,
      height=height,
  )
  info = call_info()
  if scene in ("build", "progress"):
    console.print(views.progress_view(console, progress, info, now))
  else:
    views.print_summary(console, progress, info)
  return console


def main() -> None:
  parser = argparse.ArgumentParser(
      description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
  )
  parser.add_argument("--width", type=int, default=110, help="Columns.")
  parser.add_argument(
      "--output_dir", required=True, help="Folder for the saved scenes."
  )
  parser.add_argument(
      "--scenes",
      nargs="+",
      default=SCENES,
      choices=SCENES,
      help="The scenes to draw (default: all of them).",
  )
  parser.add_argument(
      "--svg", action="store_true", help="Also save each scene as an SVG image."
  )
  args = parser.parse_args()
  output_dir = Path(args.output_dir)
  output_dir.mkdir(parents=True, exist_ok=True)
  for scene in args.scenes:
    console = draw(scene, args.width)
    text_path = output_dir / f"{scene}_{args.width}.txt"
    console.save_text(str(text_path), clear=not args.svg)
    print(text_path)
    if args.svg:
      svg_path = output_dir / f"{scene}_{args.width}.svg"
      console.save_svg(str(svg_path), title=f"multiverse eval: {scene}")
      print(svg_path)


if __name__ == "__main__":
  main()
