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

"""What the multiverse commands draw on a terminal, and their styles.

The first part is shared: the styles, the marks of a check and the table
style, for any command that draws. The second part draws the state of one
`multiverse eval` call: `progress_view` while it goes on, `print_summary`
when it has ended. The third part does the same for one `multiverse submit`
call: `submission_view` and `print_submission`.

This module imports rich. A command loads it when it draws something, so the
plain output of a command does not need it.
"""

from __future__ import annotations

import dataclasses
import shlex

from multiverse_cli.progress import CallInfo
from multiverse_cli.progress import CHECKS
from multiverse_cli.progress import EvaluationProgress
from multiverse_cli.progress import SubmissionProgress
from multiverse_cli.runtime import TASK_SETTINGS
from rich import box
from rich.console import Console
from rich.console import Group
from rich.padding import Padding
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

# The styles of the multiverse commands: one accent colour, green, red and
# amber for pass, fail and warning, and dim for secondary text. rich leaves
# the colours out when NO_COLOR is set.
STYLES = {
    "mv.accent": "cyan",
    # A style of its own: rich does not read "bold mv.accent", a theme name
    # with an attribute, and draws such text without any style.
    "mv.running": "bold cyan",
    "mv.pass": "green",
    "mv.fail": "red",
    "mv.warning": "yellow",
    "mv.secondary": "dim",
}


def terminal_console(file=None, **options) -> Console:
  """Returns a rich console that has the styles of the multiverse commands.

  Args:
    file: The stream to draw on, standard output by default.
    **options: Further options of `rich.console.Console`.
  """
  return Console(file=file, theme=Theme(STYLES), highlight=False, **options)


def check_mark(verdict: bool | None, ascii_only: bool = False) -> Text:
  """Returns the mark of one check: a tick, a cross, or a dot for none."""
  if verdict is True:
    return Text("+" if ascii_only else "✓", style="mv.pass")
  if verdict is False:
    return Text("x" if ascii_only else "✗", style="mv.fail")
  return Text("." if ascii_only else "·", style="mv.secondary")


def plain_table(**options) -> Table:
  """Returns an empty table in the style of the multiverse commands."""
  return Table(
      box=box.SIMPLE_HEAD,
      header_style="mv.secondary",
      title_style="bold",
      title_justify="left",
      show_edge=False,
      pad_edge=False,
      **options,
  )


# Column title of each check, and its short form for a narrow terminal.
_CHECK_TITLES = {
    "final_assertion": ("assertion", "assert"),
    "db_state": ("DB state", "DB"),
    "inspection": ("inspection", "inspect"),
    "rubric": ("rubric", "rubric"),
}
_MAX_RUNNING_ROWS = 8
_CASE_ID_CHARACTERS = 24
_REASON_CHARACTERS = 24
_COMPACT_BELOW_COLUMNS = 100
# Lines of the progress view around its two tables: the header, the progress
# of the run, the footer and the empty lines between them.
_LINES_AROUND_TABLES = 14
_LINES_OF_A_NOTICE = 3


@dataclasses.dataclass(frozen=True)
class _Screen:
  """What the layout takes from the terminal it is drawn on."""

  width: int
  height: int
  ascii_only: bool

  @property
  def compact(self) -> bool:
    """Whether the terminal is too narrow for the full column titles."""
    return self.width < _COMPACT_BELOW_COLUMNS

  def check_title(self, name: str) -> str:
    return _CHECK_TITLES[name][self.compact]


def _screen(console: Console) -> _Screen:
  return _Screen(console.width, console.height, console.options.ascii_only)


def _duration(seconds: float) -> str:
  seconds = int(max(0, seconds))
  hours, seconds = divmod(seconds, 3600)
  minutes, seconds = divmod(seconds, 60)
  if hours:
    return f"{hours}:{minutes:02d}:{seconds:02d}"
  return f"{minutes}:{seconds:02d}"


def _time_left(seconds: float) -> str:
  minutes = round(seconds / 60)
  if minutes < 1:
    return "under a minute left"
  if minutes < 60:
    return f"about {minutes} min left"
  hours, minutes = divmod(minutes, 60)
  return f"about {hours} h {minutes:02d} min left"


def _rate(passed: int | None, total: int | None) -> str:
  if passed is None or not total:
    return "–"
  return f"{passed / total * 100:.1f}%"


def _or_dash(value) -> str:
  return "–" if value is None else str(value)


def _spinner(now: float, ascii_only: bool) -> str:
  frames = "|/-\\" if ascii_only else "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
  return frames[int(now * 10) % len(frames)]


def _title(progress: EvaluationProgress, info: CallInfo) -> str:
  if info.eval_name:
    return info.eval_name
  return next((run.name for run in progress.runs if run.name), "evaluation")


def _settings_line(progress: EvaluationProgress) -> Text | None:
  """One line with every task setting of the call and where it stands."""
  if all(run.setting is None for run in progress.runs):
    return None
  parts = []
  for run in progress.runs:
    counts = run.counts() if run.ended else None
    # Passed of scored, and it says so: beside "running" a bare 48/100 reads
    # as the number of cases that are done.
    score = (
        ""
        if counts is None
        else f" {_or_dash(counts.passed)}/{counts.scored} passed"
    )
    text, style = {
        "pending": (run.setting, "mv.secondary"),
        "not_started": (f"{run.setting} not started", "mv.secondary"),
        "running": (f"{run.setting} running", "mv.running"),
        "complete": (f"{run.setting}{score}", "mv.pass"),
        "incomplete": (f"{run.setting}{score}, incomplete", "mv.warning"),
        "interrupted": (f"{run.setting} interrupted", "mv.warning"),
        "failed": (f"{run.setting} error", "mv.fail"),
    }[run.status]
    parts.append(Text(text, style=style))
  return Text("    ").join(parts)


def _header(progress: EvaluationProgress, info: CallInfo) -> Panel:
  agent = f"{info.harness} harness" if info.harness else "built-in agent"
  lines = [
      Text.assemble(
          (_title(progress, info), "bold"),
          "    ",
          (", ".join(info.action_models), "mv.accent"),
          no_wrap=True,
          overflow="ellipsis",
      ),
      Text(
          f"{info.dataset}, {agent}",
          style="mv.secondary",
          no_wrap=True,
          overflow="ellipsis",
      ),
  ]
  settings = _settings_line(progress)
  if settings is not None:
    lines.append(settings)
  return Panel(
      Group(*lines),
      box=box.ROUNDED,
      border_style="mv.secondary",
      title="MultiVerse evaluation",
      title_align="left",
      padding=(0, 1),
  )


def _setup_line(
    progress: EvaluationProgress, info: CallInfo, now: float, screen: _Screen
) -> Text:
  if progress.phase == "images":
    label = (
        "Building the evaluation and harness images"
        if info.harness
        else "Building the evaluation image"
    )
  else:
    label = "Checking the host dependencies"
  return Text.assemble(
      (_spinner(now, screen.ascii_only), "mv.accent"),
      f" {label}  ",
      (_duration(now - progress.phase_started_at), "mv.secondary"),
  )


def _progress_line(run, now: float) -> Table:
  elapsed = _duration(now - run.started_at)
  left = run.seconds_left(now)
  timing = f"{elapsed} elapsed"
  if run.finished < run.scheduled:
    timing += ", " + ("estimating" if left is None else _time_left(left))
  grid = Table.grid(expand=True, padding=(0, 1))
  grid.add_column(no_wrap=True)
  grid.add_column(ratio=1)
  grid.add_column(no_wrap=True, justify="right")
  grid.add_row(
      Text(run.label, style="bold"),
      ProgressBar(
          total=run.scheduled,
          completed=run.finished,
          style="mv.secondary",
          complete_style="mv.accent",
          finished_style="mv.pass",
      ),
      Text.assemble(
          (f"{run.finished}/{run.scheduled}", "bold"),
          (f"  {timing}", "mv.secondary"),
      ),
  )
  return grid


def _count(number: int, noun: str, style: str) -> tuple[str, str]:
  return (f"{number} {noun}", style if number else "mv.secondary")


def _counts_line(run, info: CallInfo) -> Text:
  """The cases of this call by result, and the pass rate so far."""
  live = run.live_counts()
  parts = [
      _count(live.passed, "passed", "mv.pass"),
      _count(live.scored - live.passed, "failed", "mv.fail"),
      _count(sum(run.skipped.values()), "skipped", "mv.warning"),
  ]
  if run.failed:
    parts.append(_count(run.failed, "with an error", "mv.fail"))
  parts.append((f"pass rate {_rate(live.passed, live.scored)}", "bold"))
  if info.several_models:
    for model in run.models():
      counts = run.live.get(model)
      if counts is not None:
        parts.append(
            (f"{model} {counts.passed}/{counts.scored}", "mv.secondary")
        )
  if run.reused:
    parts.append(
        (f"{run.reused} results of earlier runs are kept", "mv.secondary")
    )
  return Text("   ").join(Text(text, style=style) for text, style in parts)


def _case_columns(table: Table, info: CallInfo) -> None:
  table.add_column("case", no_wrap=True, overflow="ellipsis")
  if info.several_models:
    table.add_column("model", no_wrap=True, overflow="ellipsis")


def _case_cells(case, info: CallInfo) -> list[str]:
  # A case is named by its number in the dataset and its task ID; the start
  # of the two tells the cases of a run apart.
  sample_id = case.sample_id
  if len(sample_id) > _CASE_ID_CHARACTERS:
    sample_id = sample_id[: _CASE_ID_CHARACTERS - 1] + "…"
  if info.several_models:
    return [sample_id, case.action_model]
  return [sample_id]


def _running_table(run, info: CallInfo, now: float, rows: int) -> Table:
  table = plain_table(title="Running now")
  _case_columns(table, info)
  table.add_column("state", no_wrap=True)
  table.add_column("elapsed", no_wrap=True, justify="right")
  cases = sorted(run.running.values(), key=lambda case: case.started_at)
  for case in cases[:rows]:
    table.add_row(
        *_case_cells(case, info),
        Text("verifiers") if case.verifying else Text("agent", "mv.accent"),
        _duration(now - case.started_at),
    )
  if len(cases) > rows:
    table.add_row(
        Text(f"and {len(cases) - rows} more", style="mv.secondary"),
        *[""] * (len(table.columns) - 1),
    )
  return table


def _result_cell(case, screen: _Screen) -> Text:
  if case.outcome == "scored":
    if case.passed is None:
      return Text("scored")
    return Text("pass", "mv.pass") if case.passed else Text("fail", "mv.fail")
  label, style = (
      ("skipped", "mv.warning")
      if case.outcome == "skipped"
      else ("error", "mv.fail")
  )
  if not case.reason or screen.compact:
    return Text(label, style=style)
  reason = case.reason
  if len(reason) > _REASON_CHARACTERS:
    reason = reason[: _REASON_CHARACTERS - 1] + "…"
  return Text.assemble((label, style), (f" ({reason})", "mv.secondary"))


def _finished_table(run, info: CallInfo, rows: int, screen: _Screen) -> Table:
  table = plain_table(title="Finished", collapse_padding=screen.compact)
  _case_columns(table, info)
  for name in CHECKS:
    table.add_column(screen.check_title(name), justify="center", no_wrap=True)
  table.add_column("result", no_wrap=True, overflow="ellipsis")
  table.add_column("time", no_wrap=True, justify="right")
  # The newest case first.
  for case in list(run.recent)[::-1][:rows]:
    table.add_row(
        *_case_cells(case, info),
        *[
            check_mark(case.checks.get(name), screen.ascii_only)
            for name in CHECKS
        ],
        _result_cell(case, screen),
        "" if case.seconds is None else _duration(case.seconds),
    )
  return table


def _table_lines(rows: int) -> int:
  # A table takes its title, its header, a rule and an empty line.
  return rows + 4 if rows else 0


def _table_rows(height: int, running: int, recent: int, other_lines: int):
  """How many rows of each table fit on a terminal of `height` lines."""
  running = min(running, _MAX_RUNNING_ROWS)
  available = height - other_lines
  while recent and _table_lines(running) + _table_lines(recent) > available:
    recent -= 1
  while running > 1 and _table_lines(running) > available:
    running -= 1
  return running, recent


def _notices(run) -> list[Text]:
  return [Text(notice.text, style="mv.warning") for notice in run.notices]


def _run_view(run, info: CallInfo, now: float, screen: _Screen) -> list:
  if run.scheduled is None:
    return [
        Text.assemble(
            (_spinner(now, screen.ascii_only), "mv.accent"),
            f" Starting {run.label}: reading the dataset and scheduling the"
            " cases  ",
            (_duration(now - run.started_at), "mv.secondary"),
        )
    ]
  if not run.scheduled:
    return [
        Text(
            f"{run.label}: no case to evaluate. The results of {run.reused}"
            " cases of earlier runs are kept, and the summary is written."
        )
    ]
  notices = _notices(run)
  running, recent = _table_rows(
      screen.height,
      len(run.running),
      len(run.recent),
      _LINES_AROUND_TABLES + _LINES_OF_A_NOTICE * len(notices),
  )
  parts = [_progress_line(run, now), _counts_line(run, info), Text("")]
  if running:
    parts += [_running_table(run, info, now, running), Text("")]
  if recent:
    parts += [_finished_table(run, info, recent, screen), Text("")]
  return parts + notices


def _footer(
    progress: EvaluationProgress, info: CallInfo, screen: _Screen
) -> list[Text]:
  log = Text.assemble(("Full output: ", "mv.secondary"), info.log_path)
  option = Text("--full_output prints it here instead", style="mv.secondary")
  separator = "  -  " if screen.ascii_only else "  ·  "
  if len(log) + len(separator) + len(option) <= screen.width:
    lines = [Text.assemble(log, (separator, "mv.secondary"), option)]
  else:
    lines = [log, option]
  if progress.stopping:
    lines.append(
        Text(
            "Stopping. The running cases are shut down first, which can take"
            " a minute.",
            style="mv.warning",
        )
    )
  elif progress.phase == "runs":
    lines.append(
        Text(
            "Ctrl-C stops the run; the same command resumes it",
            style="mv.secondary",
        )
    )
  return lines


def progress_view(
    console: Console, progress: EvaluationProgress, info: CallInfo, now: float
) -> Group:
  """Returns what the display shows while the call is going.

  The layout follows the size of the console: a narrow one gets short column
  titles, and a low one gets shorter tables.

  Args:
    console: The rich console the view is drawn on.
    progress: The state of the call.
    info: What stays the same during the call.
    now: The current time, on the clock of the state.
  """
  screen = _screen(console)
  parts = [_header(progress, info)]
  if progress.current is not None:
    parts += _run_view(progress.current, info, now, screen)
  elif progress.phase != "runs":
    parts.append(_setup_line(progress, info, now, screen))
  if not isinstance(parts[-1], Text) or parts[-1].plain:
    parts.append(Text(""))
  return Group(*parts, *_footer(progress, info, screen))


def _check_cell(count) -> str:
  if count is None or not count[1]:
    return "–"
  return f"{count[0]}/{count[1]}"


def _summary_table(
    progress: EvaluationProgress, info: CallInfo, screen: _Screen
) -> Table:
  """One row for each run, or for each run and action model."""
  styles = {
      "complete": "mv.pass",
      "incomplete": "mv.warning",
      "interrupted": "mv.warning",
      "failed": "mv.fail",
  }
  named = any(run.setting for run in progress.runs)
  table = plain_table(collapse_padding=screen.compact)
  table.add_column("setting" if named else "run", no_wrap=True)
  if info.several_models:
    table.add_column("model", no_wrap=True, overflow="ellipsis")
  for title in ("scored", "passed", "rate" if screen.compact else "pass rate"):
    table.add_column(title, justify="right", no_wrap=True)
  for name in CHECKS:
    table.add_column(screen.check_title(name), justify="right", no_wrap=True)
  table.add_column("skipped", justify="right", no_wrap=True)
  for run in progress.runs:
    label = Text(run.label, style=styles.get(run.status, "mv.secondary"))
    for model in info.action_models if info.several_models else (None,):
      counts = run.counts(model)
      if counts is None:
        cells = ["–"] * 7
      else:
        scored = str(counts.scored)
        if model is None and run.totals is not None:
          scored += f"/{run.totals['declared']}"
        cells = [
            scored,
            _or_dash(counts.passed),
            _rate(counts.passed, counts.scored),
            *[_check_cell(counts.checks.get(name)) for name in CHECKS],
        ]
      if model is None and run.totals is not None:
        skipped = str(run.totals["skipped"])
      elif run.scheduled is None:
        skipped = "–"
      else:
        skipped = str(
            sum(run.skipped.values()) if model is None else run.skipped[model]
        )
      table.add_row(label, *([model] if model else []), *cells, skipped)
  return table


def _notes(progress: EvaluationProgress) -> list[Text]:
  """One line for every run that is not complete, and the runner's notices."""
  notes = []
  for run in progress.runs:
    notes += _notices(run)
    if run.status == "incomplete":
      kinds = {
          "skipped": "skipped",
          "failed": "ended with an error",
          "not_started": "not started",
      }
      detail = ", ".join(
          f"{number} {kinds[kind]}" for kind, number in run.unscored().items()
      )
      text = (
          f"{run.label}: {run.totals['declared'] - run.totals['scored']} of"
          f" {run.totals['declared']} cases are not scored ({detail})."
      )
      if run.counts().passed is None:
        text += (
            " Its pass rate is shown when every case is scored, because the"
            " run has results of earlier runs."
        )
      notes.append(Text(text, style="mv.warning"))
    elif run.status == "failed":
      notes.append(
          Text(
              f"{run.label}: the run ended with an error (exit status"
              f" {run.return_code}). The last lines of its output are shown"
              " above.",
              style="mv.fail",
          )
      )
    elif run.status == "interrupted":
      done = (
          ""
          if run.scheduled is None
          else f" after {run.finished} of {run.scheduled} cases"
      )
      notes.append(Text(f"{run.label}: interrupted{done}.", style="mv.warning"))
  not_started = [
      run.label for run in progress.runs if run.status == "not_started"
  ]
  if not_started:
    notes.append(
        Text(f"{', '.join(not_started)}: not started.", style="mv.warning")
    )
  return notes


def result_commands(
    eval_name: str | None, run_names, several_models: bool = False
) -> tuple[str, str]:
  """Returns the commands that view and that submit the results of a call.

  This is the one place that knows how the results of a call are named. The
  task settings of an evaluation are saved inside one folder, as
  `<eval_name>/<SETTING>`, and both commands take that one name. Runs that
  are not saved this way (one run of `--input`, or runs the runner named) are
  given by their own names.

  Args:
    eval_name: The --eval_name of the call, or None when the runner named
      its runs.
    run_names: The names that the runs of the call are saved under.
    several_models: Whether the call has more than one action model, of
      which a submission takes one.
  """
  run_names = list(run_names)
  if eval_name and all(name.startswith(f"{eval_name}/") for name in run_names):
    evaluations = shlex.quote(eval_name)
  else:
    evaluations = " ".join(shlex.quote(name) for name in run_names)
  # The fields are the ones `multiverse submit` requires, in the order of
  # the README. A test reads both lines with the parsers of the commands.
  submit = [
      f"multiverse submit {evaluations}",
      '--model_name "<model name>"',
      '--model_developer "<organization>"',
      '--model_access "<open or closed>"',
      '--model_url "<https page of the model>"',
      '--submitter "<your name>"',
  ]
  if several_models:
    submit.append('--action_model "<action model>"')
  return f"multiverse view {evaluations}", " ".join(submit)


def next_steps(
    progress: EvaluationProgress, info: CallInfo
) -> list[tuple[str, str]]:
  """Returns the (description, command) pairs of the "Next" section."""
  steps = []
  if progress.needs_resume:
    steps.append((
        "Evaluate the cases that are not scored; finished cases are reused",
        info.command,
    ))
  run_names = [
      run.name
      for run in progress.runs
      if run.name and run.status != "not_started"
  ]
  if not run_names:
    return steps
  view, submit = result_commands(info.eval_name, run_names, info.several_models)
  steps.append(("View the results", view))
  # A submission is the four task settings of one model, all complete.
  if (
      not progress.needs_resume
      and len(run_names) == len(progress.runs)
      and {run.setting for run in progress.runs} == set(TASK_SETTINGS)
  ):
    steps.append(
        ("Submit to the leaderboard, with the quoted fields filled in", submit)
    )
  return steps


def _print_output_lines(console: Console, lines) -> None:
  for line in lines:
    console.print(
        Text("  " + Text.from_ansi(line).plain, style="mv.secondary"),
        soft_wrap=True,
    )


def _print_log_path(console: Console, info: CallInfo) -> None:
  console.print(
      Text.assemble(("Full output: ", "mv.secondary"), info.log_path),
      soft_wrap=True,
  )


def print_summary(
    console: Console, progress: EvaluationProgress, info: CallInfo
) -> None:
  """Prints what stays on the terminal when the call has ended.

  The commands of the "Next" section are printed as plain lines that the
  terminal wraps, with no frame around them, so a line that is copied is a
  command.

  Args:
    console: The rich console to print on.
    progress: The state of the call, after `finish`.
    info: What stays the same during the call.
  """
  console.print(_header(progress, info))
  for run in progress.runs:
    if run.log_tail:
      console.print(
          Text(f"Last lines of the output of {run.label}:", style="mv.fail")
      )
      _print_output_lines(console, run.log_tail)
      console.print()
  console.print(_summary_table(progress, info, _screen(console)))
  console.print()
  notes = _notes(progress)
  for note in notes:
    console.print(note)
  if notes:
    console.print()
  console.print(
      Rule(Text("Next", style="bold"), align="left", style="mv.secondary")
  )
  for description, command in next_steps(progress, info):
    console.print(Text(description, style="mv.secondary"))
    console.print(Text("  " + command), soft_wrap=True)
    console.print()
  _print_log_path(console, info)
  console.print(Rule(style="mv.secondary"))


def print_setup_failure(
    console: Console,
    progress: EvaluationProgress,
    info: CallInfo,
    lines,
    interrupted: bool,
) -> None:
  """Prints why the call ended before any run started.

  Args:
    console: The rich console to print on.
    progress: The state of the call.
    info: What stays the same during the call.
    lines: The last lines of the output so far.
    interrupted: Whether a signal ended the call.
  """
  step = (
      "the image build"
      if progress.phase == "images"
      else "the check of the host dependencies"
  )
  if interrupted:
    console.print(Text(f"Interrupted during {step}.", style="mv.warning"))
  else:
    console.print(
        Text(
            f"The evaluation did not start: {step} failed. Last lines of the"
            " output:",
            style="mv.fail",
        )
    )
    _print_output_lines(console, lines)
  _print_log_path(console, info)


# What `multiverse submit` draws.

# What the command is doing, by the name its events give the activity.
_ACTIVITIES = {
    "reading": "Reading the evaluations",
    "writing": (
        "Writing the score file and the trajectory archive, and checking them"
    ),
    "uploading": "Uploading the trajectory archive to {repository}",
    "checking_archive": "Checking the trajectory archive at {url}",
    "opening_pull_request": "Opening the pull request on {repository}",
}
_REFUSALS = {
    "evaluations": "These evaluations cannot be submitted",
    "checks": "The submission does not pass the leaderboard's checks",
}
_NOT_RECORDED = "not recorded"


def submission_view(
    console: Console, progress: SubmissionProgress, now: float
) -> Text:
  """Returns the one line the display shows while the command goes on.

  Args:
    console: The rich console the line is drawn on.
    progress: The state of the call.
    now: The current time, on the clock of the state.
  """
  activity = progress.activity
  label = _ACTIVITIES.get(activity.get("activity"), _ACTIVITIES["reading"])
  return Text.assemble(
      (_spinner(now, console.options.ascii_only), "mv.accent"),
      " ",
      label.format(
          repository=activity.get("repository"), url=activity.get("url")
      ),
      (f"  {activity.get('text') or ''}".rstrip(), "mv.secondary"),
      (f"  {_duration(now - progress.started_at)}", "mv.secondary"),
      no_wrap=True,
      overflow="ellipsis",
  )


def _marked(rows) -> Table:
  """Lines that each start with a mark; a long line wraps under its text."""
  grid = Table.grid(padding=(0, 1))
  grid.add_column(no_wrap=True)
  grid.add_column()
  for mark, text in rows:
    grid.add_row(mark, text)
  return grid


def _panel(content, title: str, style: str) -> Panel:
  # rich reads a style of the theme by its name alone, so the weight of the
  # title is added to the text.
  heading = Text(title, style=style)
  heading.stylize("bold")
  return Panel(
      content,
      box=box.ROUNDED,
      border_style=style,
      title=heading,
      title_align="left",
      padding=(0, 1),
  )


def _task_count(number: int) -> str:
  return f"{number} {'task' if number == 1 else 'tasks'}"


def _checks(checked: dict, screen: _Screen) -> Panel:
  """What was checked and passed, the facts of the run, and the notes.

  A fact that puts a warning mark on the entry is stated with the entry, as
  the reason for the mark, and is left out here.
  """
  passed = check_mark(True, screen.ascii_only)
  fact = check_mark(None, screen.ascii_only)
  note = Text("!", style="mv.warning")
  warnings, attempts = checked["warnings"], checked["attempts"]
  tasks = checked["summary"]["Average"]["scored"]
  rows = [
      (
          passed,
          (
              f"The {checked['evaluations']} evaluations hold a scored result"
              f" for each of the {tasks} {checked['split']} tasks of"
              f" {checked['release']}."
          ),
      ),
      (passed, "Every case ran with the same action model and the same agent."),
      (
          passed,
          (
              "The API version, user simulator, verifier, number of verifier"
              " votes and limit on model calls are the ones the leaderboard"
              " requires."
          ),
      ),
      (passed, "No case ran from code with uncommitted changes."),
      (
          passed,
          "No result file differs from the one its outcome report recorded.",
      ),
      (
          passed,
          (
              "The trajectory archive holds the trajectory of every task, and"
              " the verifier votes in it give the verdicts of the score file."
          ),
      ),
      (
          passed,
          (
              "Neither file contains the home directory of this machine or a"
              " credential from its environment."
          ),
      ),
  ]
  if "developer_instruction_placement" not in warnings:
    rows.append((
        fact,
        (
            "Developer instructions were placed in the"
            f" {checked['developer_instruction_placement']} message."
        ),
    ))
  run_again = (
      "Tasks retried after an infrastructure failure:"
      f" {attempts['retried_after_skip']}. The newest result of a task is the"
      " one submitted."
  )
  if "rerun_after_score" not in warnings:
    run_again = f"No task was run again after a scored result. {run_again}"
  rows.append((fact, run_again))
  limits = checked["model_call_timeout_seconds"]
  default = checked["default_model_call_timeout_seconds"]
  if limits != [default]:
    rows.append((
        fact,
        (
            "Limits on one model request that the cases ran under:"
            f" {', '.join(f'{limit} s' for limit in limits)}. The default is"
            f" {default} s."
        ),
    ))
  rows += [(note, text) for text in checked["notes"]]
  rows += [
      (note, f"Left out of the archive: {number} x {what}.")
      for what, number in checked["left_out"]
  ]
  if checked["changed_paths"] is None:
    rows.append((
        note,
        (
            "This checkout does not have the commit of the run, so the"
            " submission does not list how its code differs from the public"
            " code."
        ),
    ))
  return _panel(_marked(rows), "Checks", "mv.accent")


def _entry(checked: dict, screen: _Screen) -> Panel:
  """The entry as a row of the leaderboard, with the reasons for its mark."""
  model = checked["model"]
  agent = (
      f"{checked['harness']} harness"
      if checked["harness"]
      else "built-in agent"
  )
  separator = " - " if screen.ascii_only else " · "
  lines = [
      Text.assemble(
          (model["name"], "bold"),
          "   ",
          separator.join([model["developer"], model["access"], agent]),
      ),
      Text(f"Submitted by {checked['submitter']}", style="mv.secondary"),
      *[
          Text(reason, style="mv.warning")
          for reason in checked["warnings"].values()
      ],
  ]
  # Each row says what its numbers are: a bare 183/400 reads as progress. In
  # a narrow terminal the names of the rows are wrapped, never the numbers.
  scores = plain_table(collapse_padding=screen.compact)
  cells = checked["summary"]
  scores.add_column("")
  for name in cells:
    scores.add_column(name, justify="right", no_wrap=True)
  scores.add_row(
      "Success rate",
      *[
          Text(_rate(cell["passed"], cell["scored"]), style="bold")
          for cell in cells.values()
      ],
  )
  scores.add_row(
      Text("Passed of scored tasks", style="mv.secondary"),
      *[
          Text(f"{cell['passed']}/{cell['scored']}", style="mv.secondary")
          for cell in cells.values()
      ],
  )
  content = Group(*lines, Text(""), scores)
  if checked["warnings"]:
    mark = Text("!" if screen.ascii_only else "⚠", style="mv.warning")
    content = _marked([(mark, content)])
  return _panel(content, "Entry as the board will show it", "mv.secondary")


def differing_settings(settings: dict, largest: dict) -> dict:
  """Returns the settings of a group that differ from the largest group.

  A setting differs when the two groups record different values for it, or
  when one of them does not record it. Each is given with the value of the
  group, or as not recorded.
  """
  fields = [*settings, *[field for field in largest if field not in settings]]
  return {
      field: settings.get(field, _NOT_RECORDED)
      for field in fields
      if field not in settings
      or field not in largest
      or settings[field] != largest[field]
  }


def _settings_grid(settings: dict, name_width: int) -> Padding:
  grid = Table.grid(padding=(0, 2))
  grid.add_column(style="mv.secondary", no_wrap=True, min_width=name_width)
  grid.add_column()
  for field, value in settings.items():
    shown = ", ".join(value) if isinstance(value, list) else str(value)
    grid.add_row(field, shown)
  return Padding(grid, (0, 0, 0, 4), expand=False)


def _model_settings(checked: dict) -> list:
  """The largest group of settings in full, and what differs in the others."""
  largest, *others = checked["model_settings"]
  differing = [
      differing_settings(group["settings"], largest["settings"])
      for group in others
  ]
  # The values of every group start in the same column.
  name_width = max(
      len(field)
      for settings in (largest["settings"], *differing)
      for field in settings
  )
  parts = [
      Text(
          "Settings of the action model, as the cases recorded them",
          style="bold",
      ),
      Text(f"  {_task_count(largest['tasks'])}"),
      _settings_grid(largest["settings"], name_width),
  ]
  for group, settings in zip(others, differing):
    differ = "differs" if group["tasks"] == 1 else "differ"
    parts += [
        Text(
            f"  {_task_count(group['tasks'])}, which {differ} from the"
            f" {largest['tasks']} in"
        ),
        _settings_grid(settings, name_width),
    ]
  return parts


def _refusal(refused: dict) -> list:
  notes = [
      Text.assemble(("! ", "mv.warning"), text) for text in refused["notes"]
  ]
  reasons = _marked([("-", reason) for reason in refused["reasons"]])
  return notes + [_panel(reasons, _REFUSALS[refused["stage"]], "mv.fail")]


def _publication(publication: dict | None) -> list:
  """What follows the files: the next step, or how the sending went."""
  if publication is None:
    return [
        Text(
            "Nothing was sent. To submit, run the same command with --publish"
            " and --trajectories_repo OWNER/NAME (or --trajectories_url URL)."
        )
    ]
  if publication.get("pull_request"):
    return [
        Text.assemble(
            ("Submitted.", "mv.pass"),
            f" Pull request: {publication['pull_request']}",
        ),
        Text(
            "The repository checks it automatically; a maintainer then merges"
            " it and the leaderboard is rebuilt."
        ),
    ]
  return [
      _panel(
          Text(str(publication["error"])),
          "The submission was not sent",
          "mv.fail",
      )
  ]


def print_submission(console: Console, progress: SubmissionProgress) -> None:
  """Prints what stays on the terminal when `multiverse submit` has ended.

  Everything is built before the first line is printed. The paths and the
  addresses are printed as plain lines that the terminal wraps, so one that
  is copied is whole.

  Args:
    console: The rich console to print on.
    progress: The state of the call, which tells its outcome.
  """
  screen = _screen(console)
  if progress.refused is not None:
    for part in _refusal(progress.refused):
      console.print(part)
    return
  checked = progress.checked
  megabytes = checked["archive_bytes"] / (1024 * 1024)
  panels = [
      _checks(checked, screen),
      _entry(checked, screen),
      *_model_settings(checked),
  ]
  paths = [Text(f"  {path}") for path in checked["changed_paths"] or ()]
  files = [
      Text(f"  Score file:          {checked['score_file']}"),
      Text(f"  Trajectory archive:  {checked['archive']} ({megabytes:.1f} MB)"),
  ]
  if progress.archive_url:
    files.append(Text(f"  Archive address:     {progress.archive_url}"))
  closing = _publication(progress.publication)

  for panel in panels:
    console.print(panel)
  if paths:
    console.print()
    console.print(
        Text(
            "Paths in which the code of the run differs from the public code",
            style="bold",
        )
    )
  for path in paths:
    console.print(path, soft_wrap=True)
  console.print()
  console.print(
      Text(f"All checks passed for {checked['entry_id']}.", style="mv.pass")
  )
  for line in files:
    console.print(line, soft_wrap=True)
  console.print()
  for part in closing:
    console.print(part)
