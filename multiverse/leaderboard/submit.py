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

"""Checks finished evaluations and submits them to the leaderboard.

  multiverse submit EVAL
      --model_name "Qwen3.5-0.8B" --model_developer "Alibaba"
      --model_access open --model_url https://huggingface.co/Qwen/Qwen3.5-0.8B
      --submitter "My Lab"

EVAL is the name under which `multiverse eval` saved the four task settings.
Evaluations saved under names of their own are given one by one, as in
`multiverse submit EVAL_ST EVAL_IF EVAL_MT EVAL_MTIF`.

Without --publish nothing leaves this machine: the command checks the four
evaluations and writes the score file and the trajectory archive. With
--publish it uploads the archive, or takes its public address, and opens the
pull request that adds the score file to the leaderboard.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys

from multiverse import config
from multiverse.leaderboard import publish
from multiverse.leaderboard import run_folders
from multiverse.leaderboard import submission_format as fmt
from multiverse.results import run_layout
from multiverse.utils.progress_pipe import ProgressPipe
from multiverse.utils.progress_pipe import reporting

RELEASE = "v1.1.0"
SPLIT = "validation"
_REFERENCE_DIR = os.path.join(os.path.dirname(__file__), "reference")


def load_reference(release: str = RELEASE, split: str = SPLIT) -> dict:
  """Return what a submission for one release is checked against."""
  path = os.path.join(_REFERENCE_DIR, f"{release}.{split}.json")
  with open(path, encoding="utf-8") as handle:
    return json.load(handle)


def _evaluation_dir(name: str) -> str:
  """Resolve an evaluation given by name or by the path of its folder."""
  if os.path.isdir(name):
    return os.path.abspath(name)
  return os.path.join(str(config.RESULTS_DIR), name)


def _evaluation_dirs(names: list[str]) -> tuple[list[str], list[str]]:
  """Resolve the named evaluations to their folders, one per run.

  A group of runs, given by name or by the path of its folder, stands for the
  task setting folders it holds. Returns the folders, and a message for each
  name whose folder holds neither an evaluation nor a task setting folder
  with one.
  """
  eval_dirs: list[str] = []
  problems: list[str] = []
  for name in names:
    path = _evaluation_dir(name)
    settings = run_layout.group_settings(path)
    if settings:
      eval_dirs += [os.path.join(path, setting) for setting in settings]
    elif os.path.isdir(path) and not run_layout.is_run_folder(path):
      problems.append(
          f"{run_layout.run_name(path, config.RESULTS_DIR)}: no readable"
          " run_metadata.json, in the folder or in a task setting folder"
          f" ({', '.join(fmt.SETTINGS)}) inside it; is this an evaluation"
          " folder?"
      )
    else:
      eval_dirs.append(path)
  return eval_dirs, problems


def build_submission(
    eval_dirs: list[str],
    reference: dict,
    *,
    model_name: str,
    model_developer: str,
    model_access: str,
    submitter: str,
    model_url: str,
    model_id: str | None = None,
    submitter_url: str | None = None,
    action_model: str | None = None,
    repository: str | None = None,
    today: str | None = None,
    progress=None,
) -> tuple[dict | None, dict[str, bytes], run_folders.Collected]:
  """Read the evaluations of one model into a score file and its members.

  Returns (None, {}, collected) when the evaluations cannot be submitted;
  `collected.errors` then says why.
  """
  collected = run_folders.Collected()
  sensitive = run_folders.sensitive_strings()
  # The entry is checked before any result file is read.
  model_id = model_id or fmt.model_id_of(model_name)
  model = {
      "id": model_id,
      "name": model_name,
      "developer": model_developer,
      "access": model_access,
      "url": model_url,
  }
  submitter_entry = {"name": submitter}
  if submitter_url:
    submitter_entry["url"] = submitter_url
  submitted_on = (
      today or datetime.datetime.now(datetime.timezone.utc).date().isoformat()
  )
  if not fmt.is_model_id(model_id):
    collected.errors.append(
        "the model needs an identifier of lowercase letters, digits and"
        f" underscores; {model_id!r} is none. Pass one with --model_id"
    )
    return None, {}, collected
  collected.errors += fmt.check_entry({
      "id": fmt.entry_id_of(model_id, fmt.BARE_HARNESS),
      "model": model,
      "harness": fmt.BARE_HARNESS,
      "submitter": submitter_entry,
      "submitted_on": submitted_on,
  })
  if collected.errors:
    return None, {}, collected
  for eval_dir in eval_dirs:
    run_folders.collect_evaluation(
        eval_dir,
        reference,
        collected,
        action_model=action_model,
        sensitive=sensitive,
        progress=progress,
    )
  missing = [name for name in fmt.SETTINGS if name not in collected.datasets]
  if missing and not collected.errors:
    collected.errors.append(
        f"no evaluation of {', '.join(missing)}: a submission needs one"
        f" finished evaluation of each of {', '.join(fmt.SETTINGS)}"
    )
  shared = run_folders.shared_settings(collected) if collected.tasks else {}
  if collected.dirty:
    collected.errors.append(
        "an evaluation ran from code with uncommitted changes (git_dirty);"
        " commit the changes and run again"
    )
  if collected.errors:
    return None, {}, collected

  harness = shared["harness"] or fmt.BARE_HARNESS
  commits = sorted(collected.commits)
  changed = (
      run_folders.changed_paths(repository, commits) if repository else None
  )
  if changed is not None:
    # A model file of the submitter's own that no commit holds differs from
    # the public code like a committed one.
    changed = sorted({*changed, *collected.new_model_files})
  if changed is not None and len(changed) > fmt.MAX_CHANGED_PATHS:
    listed = fmt.MAX_CHANGED_PATHS - 1
    changed = changed[:listed] + [f"({len(changed) - listed} more paths)"]
  run = {
      "api_version": shared["api_version"],
      "agent": shared["agent"],
      "action_model": shared["action_model"],
      "resolved_model_name": shared["resolved_model_name"],
      "user_simulator_model": shared["user_simulator_model"],
      "verifier_model": shared["verifier_model"],
      "verifier_votes": shared["verifier_votes"],
      "max_model_calls_allowed": shared["max_model_calls_allowed"],
      "model_call_timeout_seconds": sorted(collected.model_call_timeouts),
      "action_model_behavior": fmt.settings_groups(collected.model_settings),
      "developer_instruction_placement": shared[
          "developer_instruction_placement"
      ],
      "code": {
          "commits": commits,
          "dirty": False,
          "changed_paths": changed,
      },
      "datasets": {
          setting: collected.datasets[setting] for setting in fmt.SETTINGS
      },
      "completed_at": collected.completed_at,
  }
  if not isinstance(run["resolved_model_name"], str):
    del run["resolved_model_name"]
  if collected.token_usage and collected.token_usage_cases == len(
      collected.tasks
  ):
    run["token_usage"] = collected.token_usage
  tasks = {
      task_id: collected.tasks[task_id] for task_id in sorted(collected.tasks)
  }
  document = {
      "format": fmt.FORMAT,
      "schema_version": fmt.SCHEMA_VERSION,
      "release": reference["release"],
      "split": reference["split"],
      "entry": {
          "id": fmt.entry_id_of(model_id, harness),
          "model": model,
          "harness": harness,
          "submitter": submitter_entry,
          "submitted_on": submitted_on,
      },
      "run": run,
      "tasks": tasks,
      "summary": fmt.summary_of(tasks),
      "trajectories": {"url": None, "sha256": "", "bytes": 0},
  }
  text = fmt.canonical_json(document)
  for what, needle in sensitive.items():
    if needle in text:
      collected.errors.append(f"the score file would contain {what}")
  if collected.errors:
    return None, {}, collected
  return document, collected.members, collected


def score_file_bytes(document: dict) -> bytes:
  """Return a score file as the bytes that are committed."""
  return (json.dumps(document, indent=1, ensure_ascii=False) + "\n").encode()


def write_submission(
    document: dict, members: dict[str, bytes], output_dir: str
) -> tuple[str, str]:
  """Write the archive and the score file; return their paths."""
  os.makedirs(output_dir, exist_ok=True)
  entry_id = document["entry"]["id"]
  archive_path = os.path.join(output_dir, f"{entry_id}.trajectories.tar.gz")
  fmt.write_archive(archive_path, entry_id, members)
  with open(archive_path, "rb") as handle:
    data = handle.read()
  document["trajectories"]["sha256"] = fmt.sha256_hex(data)
  document["trajectories"]["bytes"] = len(data)
  score_path = os.path.join(output_dir, f"{entry_id}.json")
  with open(score_path, "wb") as handle:
    handle.write(score_file_bytes(document))
  return score_path, archive_path


def _print_summary(document: dict) -> None:
  summary = document["summary"]
  print("\nSuccess rate (passed of scored tasks):")
  for name in ("Average", *fmt.SETTINGS):
    cell = summary[name]
    print(
        f"  {name:8s} {100 * cell['passed'] / cell['scored']:5.1f}%"
        f"  ({cell['passed']} of {cell['scored']})"
    )


def run_warnings(document: dict) -> dict[str, str]:
  """Return the reasons an entry gets a warning mark on the leaderboard.

  A reader should know them before comparing the entry with the others: tasks
  that were run again after a scored result, developer instructions that
  were not in the system message, and tasks that ran under other settings of
  the action model than most of the entry. Two settings records differ when
  a setting that both state has different values; a record that only states
  more or fewer settings does not. The limit on one model request is no
  reason: a slow self-hosted model needs a longer one.

  The leaderboard page applies the same three reasons (`runWarnings` in its
  src/lib/runDetails.ts) and words them the same way. Each reason is under the
  name the score file or `attempt_totals` gives the fact it states:
  `rerun_after_score`, `developer_instruction_placement`,
  `action_model_behavior`. Empty for a run under the defaults.
  """
  run = document["run"]
  count = lambda tasks: f"{tasks} {'task' if tasks == 1 else 'tasks'}"
  reasons = {}
  rerun = fmt.attempt_totals(document["tasks"])["rerun_after_score"]
  if rerun:
    reasons["rerun_after_score"] = (
        f"{count(rerun)} {'was' if rerun == 1 else 'were'} run again after a"
        " scored result."
    )
  placement = run["developer_instruction_placement"]
  if placement != fmt.INSTRUCTION_PLACEMENTS[0]:
    # The sentence of the page for any setting that is not the default, then
    # the setting as the page's run details name it.
    reasons["developer_instruction_placement"] = (
        "The tasks ran under a different setting than the default.\n"
        f"Developer instructions: in the {placement} message (default: the"
        f" {fmt.INSTRUCTION_PLACEMENTS[0]} message)"
    )
  most, *others = run["action_model_behavior"]
  differing = sum(
      group["tasks"]
      for group in others
      if any(
          field in most["settings"] and most["settings"][field] != value
          for field, value in group["settings"].items()
      )
  )
  if differing:
    reasons["action_model_behavior"] = (
        f"{count(differing)} ran under different model settings than the"
        f" other {len(document['tasks']) - differing}."
    )
  return reasons


class _Events(ProgressPipe):
  """Reports what `main` does and finds to the display of `multiverse submit`.

  In a terminal the command draws these events, and the lines `main` prints
  go to its console log. Elsewhere there is no pipe and nothing is reported.
  """

  @reporting
  def checked(
      self,
      document: dict,
      collected: run_folders.Collected,
      score_path: str,
      archive_path: str,
      *,
      evaluations: int,
      publish: bool,
  ) -> None:
    """Reports a submission that passed its checks, with what `main` prints.

    Args:
      document: The score file.
      collected: What the evaluations hold.
      score_path: Where the score file was written.
      archive_path: Where the trajectory archive was written.
      evaluations: Number of evaluations that were read.
      publish: Whether the submission is sent next.
    """
    entry, run = document["entry"], document["run"]
    changed = run["code"]["changed_paths"]
    harness = entry["harness"]
    self._write(
        "submission_checked",
        evaluations=evaluations,
        publish=publish,
        release=document["release"],
        split=document["split"],
        entry_id=entry["id"],
        model=entry["model"],
        harness=None if harness == fmt.BARE_HARNESS else harness,
        submitter=entry["submitter"]["name"],
        summary=document["summary"],
        # The reasons the entry gets a warning mark on the leaderboard.
        warnings=run_warnings(document),
        notes=collected.warnings[:10],
        left_out=sorted(collected.dropped.items()),
        changed_paths=changed if changed is None else changed[:20],
        model_settings=[
            {
                "tasks": group["tasks"],
                "settings": {
                    field: group["settings"][field]
                    for field in fmt.MODEL_SETTING_FIELDS
                    if field in group["settings"]
                },
            }
            for group in run["action_model_behavior"]
        ],
        developer_instruction_placement=run["developer_instruction_placement"],
        attempts=fmt.attempt_totals(document["tasks"]),
        model_call_timeout_seconds=run["model_call_timeout_seconds"],
        default_model_call_timeout_seconds=(
            fmt.DEFAULT_MODEL_CALL_TIMEOUT_SECONDS
        ),
        score_file=score_path,
        archive=archive_path,
        archive_bytes=document["trajectories"]["bytes"],
    )


def _parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      prog="multiverse submit",
      description=__doc__,
      formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  parser.add_argument(
      "evaluations",
      nargs="+",
      metavar="EVAL",
      help=(
          "The four finished evaluations of one model, one per task setting"
          " (ST, IF, MT, MTIF): the name of the folder under output/results"
          " that holds the four, or its path. Four evaluations in folders of"
          " their own are given one by one, in any order: evaluation names"
          " under output/results, or paths of their folders."
      ),
  )
  parser.add_argument(
      "--model_name",
      required=True,
      help="Name of the model on the leaderboard.",
  )
  parser.add_argument(
      "--model_developer",
      required=True,
      help="Organization that developed the model.",
  )
  parser.add_argument(
      "--model_access",
      required=True,
      choices=fmt.ACCESS,
      help="open for an open-weight model, closed for a proprietary one.",
  )
  parser.add_argument(
      "--model_id",
      help=(
          "Identifier of the model in the entry: lowercase letters, digits and"
          " underscores. Default: the model name in that form."
      ),
  )
  parser.add_argument(
      "--model_url",
      required=True,
      help=(
          "Public page that best represents the model: its announcement, its"
          " Hugging Face model card, its paper, or the like (https). The model"
          " name on the leaderboard links to it."
      ),
  )
  parser.add_argument(
      "--submitter",
      required=True,
      help="Person or organization that ran the evaluation.",
  )
  parser.add_argument("--submitter_url", help="Public page of the submitter.")
  parser.add_argument(
      "--action_model",
      help=(
          "The model to submit, when an evaluation folder holds results of"
          " several models."
      ),
  )
  parser.add_argument(
      "--output",
      help=(
          "Folder for the score file and the trajectory archive. Default:"
          " output/submissions/<entry>."
      ),
  )
  parser.add_argument(
      "--publish",
      action="store_true",
      help=(
          "Send the submission: open a pull request on the leaderboard"
          " repository. Needs --trajectories_url or --trajectories_repo, and a"
          " GitHub token (GITHUB_TOKEN, GH_TOKEN, or a logged-in GitHub CLI)."
      ),
  )
  parser.add_argument(
      "--trajectories_url",
      help=(
          "Public https address of the trajectory archive, when you have"
          " uploaded it yourself. It must return the file without signing in."
      ),
  )
  parser.add_argument(
      "--trajectories_repo",
      metavar="OWNER/NAME",
      help=(
          "Hugging Face dataset repository to upload the trajectory archive"
          " to; created as a public repository when it does not exist."
      ),
  )
  parser.add_argument(
      "--leaderboard_repo",
      default=publish.LEADERBOARD_REPOSITORY,
      help="GitHub repository of the leaderboard (default: %(default)s).",
  )
  return parser


def main(argv: list[str] | None = None) -> int:
  """Run `multiverse submit`; return the exit status."""
  args = _parser().parse_args(argv)
  if args.trajectories_url and args.trajectories_repo:
    print("Give --trajectories_url or --trajectories_repo, not both.")
    return 2
  if args.publish and not (args.trajectories_url or args.trajectories_repo):
    print(
        "--publish needs the trajectory archive at a public address: pass"
        " --trajectories_repo OWNER/NAME to upload it to the Hugging Face Hub,"
        " or --trajectories_url after uploading it yourself."
    )
    return 2
  reference = load_reference()
  eval_dirs, not_evaluations = _evaluation_dirs(args.evaluations)
  events = _Events.from_environment()
  print(
      f"Checking {len(eval_dirs)} evaluations against the"
      f" {reference['split']} set of {reference['release']} ..."
  )

  def read(message: str) -> None:
    print(f"  {message}", flush=True)
    events.report("submission_activity", activity="reading", text=message)

  document, members, collected = build_submission(
      eval_dirs,
      reference,
      model_name=args.model_name,
      model_developer=args.model_developer,
      model_access=args.model_access,
      submitter=args.submitter,
      model_id=args.model_id,
      model_url=args.model_url,
      submitter_url=args.submitter_url,
      action_model=args.action_model,
      repository=str(config.PROJECT_ROOT),
      progress=read,
  )
  if not_evaluations:
    # A named folder without an evaluation fails the submission, like an
    # evaluation that cannot be read.
    document = None
    collected.errors[:0] = not_evaluations
  for warning in collected.warnings[:10]:
    print(f"Note: {warning}")
  if document is None:
    print("\nThese evaluations cannot be submitted:")
    for error in collected.errors:
      print(f"  - {error}")
    events.report(
        "submission_refused",
        stage="evaluations",
        reasons=collected.errors,
        notes=collected.warnings[:10],
    )
    return 1

  output_dir = args.output or os.path.join(
      str(config.OUTPUT_DIR), "submissions", document["entry"]["id"]
  )
  events.report("submission_activity", activity="writing")
  score_path, archive_path = write_submission(document, members, output_dir)
  errors = fmt.check_submission(document, reference, require_url=False)
  with open(archive_path, "rb") as handle:
    errors += fmt.check_archive(document, handle, reference)
  if errors:
    # A submission that fails its checks leaves no files behind.
    for path in (score_path, archive_path):
      os.remove(path)
    if not os.listdir(output_dir):
      os.rmdir(output_dir)
    print("\nThe submission does not pass the leaderboard's checks:")
    for error in errors:
      print(f"  - {error}")
    events.report(
        "submission_refused",
        stage="checks",
        reasons=errors,
        notes=collected.warnings[:10],
    )
    return 1

  for what, number in sorted(collected.dropped.items()):
    print(f"Note: left out of the archive: {number} x {what}")
  changed = document["run"]["code"]["changed_paths"]
  if changed is None:
    print(
        "Note: this checkout does not have the commit of the run, so the"
        " submission does not list how its code differs from the public code."
    )
  elif changed:
    print("Paths in which the code of the run differs from the public code:")
    for path in changed[:20]:
      print(f"  {path}")
  print("Settings of the action model, as the cases recorded them:")
  for group in document["run"]["action_model_behavior"]:
    print(f"  {group['tasks']} tasks:")
    for field in fmt.MODEL_SETTING_FIELDS:
      if field in group["settings"]:
        print(f"    {field}: {group['settings'][field]}")
  print(
      "Developer instructions were placed in the"
      f" {document['run']['developer_instruction_placement']} message."
  )
  totals = fmt.attempt_totals(document["tasks"])
  print(
      "Tasks run again after a scored result:"
      f" {totals['rerun_after_score']}; tasks retried after an infrastructure"
      f" failure: {totals['retried_after_skip']}. The newest result of a task"
      " is the one submitted."
  )
  limits = document["run"]["model_call_timeout_seconds"]
  if limits != [fmt.DEFAULT_MODEL_CALL_TIMEOUT_SECONDS]:
    print(
        "Limits on one model request that the cases ran under:"
        f" {', '.join(f'{limit} s' for limit in limits)}"
    )
  _print_summary(document)
  megabytes = document["trajectories"]["bytes"] / (1024 * 1024)
  print(f"\nAll checks passed for {document['entry']['id']}.")
  print(f"  Score file:          {score_path}")
  print(f"  Trajectory archive:  {archive_path} ({megabytes:.1f} MB)")
  events.checked(
      document,
      collected,
      score_path,
      archive_path,
      evaluations=len(eval_dirs),
      publish=args.publish,
  )

  if not args.publish:
    print(
        "\nNothing was sent. To submit, run the same command with --publish"
        " and --trajectories_repo OWNER/NAME (or --trajectories_url URL)."
    )
    return 0

  try:
    if not args.trajectories_url:
      events.report(
          "submission_activity",
          activity="uploading",
          repository=args.trajectories_repo,
      )
    url = args.trajectories_url or publish.upload_archive(
        archive_path, args.trajectories_repo, document["entry"]["id"]
    )
    print(f"\nChecking the trajectory archive at {url} ...")
    events.report("submission_activity", activity="checking_archive", url=url)
    publish.verify_archive_url(
        url,
        document["trajectories"]["sha256"],
        document["trajectories"]["bytes"],
    )
    document["trajectories"]["url"] = url
    errors = fmt.check_submission(document, reference)
    if errors:
      raise publish.PublishError("; ".join(errors))
    with open(score_path, "wb") as handle:
      handle.write(score_file_bytes(document))
    token = publish.github_token()
    if not token:
      raise publish.PublishError(
          "No GitHub token: set GITHUB_TOKEN, or log in with `gh auth login`."
          f" You can also open the pull request yourself: add {score_path} to"
          f" https://github.com/{args.leaderboard_repo} as"
          f" {publish.submission_path(document['release'], document['entry']['id'])}."
      )
    events.report(
        "submission_activity",
        activity="opening_pull_request",
        repository=args.leaderboard_repo,
    )
    pull = publish.open_pull_request(
        document, score_file_bytes(document), args.leaderboard_repo, token
    )
  except publish.PublishError as error:
    print(f"\nThe submission was not sent: {error}")
    events.report("submission_publication", error=str(error))
    return 1
  print(f"\nSubmitted. Pull request: {pull}")
  print(
      "The repository checks it automatically; a maintainer then merges it and"
      " the leaderboard is rebuilt."
  )
  events.report("submission_publication", pull_request=pull)
  return 0


if __name__ == "__main__":
  sys.exit(main())
