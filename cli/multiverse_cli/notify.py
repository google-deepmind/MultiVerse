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

"""The Slack messages that `multiverse eval` sends when it starts and ends.

A message goes to a Slack incoming webhook, whose URL the user keeps in
`SLACK_WEBHOOK_URL`. It is one HTTPS request with the text of the message, so
nothing has to be installed for it. The text is plain, with no Slack markup.
The message about the end says how the call ended and what each of its runs
scored; the one about the start shows, before hours of evaluation, that the
webhook works.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Name of the setting that holds the webhook URL, in .env or the environment.
WEBHOOK_URL_ENV = "SLACK_WEBHOOK_URL"

_ATTEMPTS = 3
_SECONDS_BETWEEN_ATTEMPTS = 2
_TIMEOUT_SECONDS = 10
_ANSWER_CHARACTERS = 120

_UNSCORED_KINDS = {
    "skipped": "skipped",
    "failed": "ended with an error",
    "not_started": "not started",
}


def webhook_url_problem(url: str) -> str | None:
  """Returns why a value cannot be a webhook URL, or None when it can."""
  if not url.startswith("https://") or len(url) <= len("https://"):
    return "it has to be an https:// URL"
  if any(character.isspace() for character in url):
    return "it has a space in it"
  return None


def _escape(text: str) -> str:
  # Slack reads these three characters as the start of a link or a mention.
  return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _duration(seconds: float) -> str:
  minutes = int(max(0, seconds)) // 60
  if minutes < 1:
    return "under a minute"
  hours, minutes = divmod(minutes, 60)
  if hours:
    return f"{hours} h {minutes:02d} min"
  return f"{minutes} min"


def _retries(run) -> str:
  if not run.retry:
    return ""
  return f", after {run.retry} {'retry' if run.retry == 1 else 'retries'}"


# The mark in front of a message or of the line of a run. A message is read
# on a phone, among other messages, and the mark says how things went before
# the words do.
_STARTED = "\N{CLAPPER BOARD}"
_COMPLETE = "\N{PARTY POPPER}"
_SCORED = "\N{WHITE HEAVY CHECK MARK}"
_WARNING = "\N{WARNING SIGN}\N{VARIATION SELECTOR-16}"
_ERROR = "\N{CROSS MARK}"
_CRASHED = "\N{SKULL AND CROSSBONES}\N{VARIATION SELECTOR-16}"
_INTERRUPTED = "\N{BLACK SQUARE FOR STOP}\N{VARIATION SELECTOR-16}"
_NOT_STARTED = "\N{HOURGLASS WITH FLOWING SAND}"
_ENDPOINT_GONE = "\N{ELECTRIC PLUG}"
_RESULTS = "\N{BAR CHART}"


def _run_line(run) -> str:
  """One line that says how a run ended and what it scored."""
  if run.status in ("pending", "not_started"):
    return f"{_NOT_STARTED} {run.label}: not started"
  if run.status in ("running", "interrupted"):
    done = (
        ""
        if run.scheduled is None
        else f" after {run.finished} of {run.scheduled} cases"
    )
    return f"{_INTERRUPTED} {run.label}: interrupted{done}"
  if run.status == "failed":
    if run.endpoint_unreachable:
      return (
          f"{_ERROR} {run.label}: stopped, the model endpoint stopped answering"
      )
    return (
        f"{_ERROR} {run.label}: ended with an error (exit status"
        f" {run.return_code})"
    )
  mark = _SCORED if run.status == "complete" else _WARNING
  counts = run.counts()
  if counts is None:
    return f"{mark} {run.label}: {run.status}"
  scored = str(counts.scored)
  if run.totals is not None:
    scored += f"/{run.totals['declared']}"
  parts = [f"{scored} scored"]
  if counts.passed is not None:
    passed = f"{counts.passed} passed"
    if counts.scored:
      passed += f" ({counts.passed / counts.scored * 100:.1f}%)"
    parts.append(passed)
  parts += [
      f"{number} {_UNSCORED_KINDS[kind]}"
      for kind, number in run.unscored().items()
  ]
  return f"{mark} {run.label}: {', '.join(parts)}{_retries(run)}"


def _headline(progress) -> tuple[str, str]:
  """The mark of the call as a whole, and how it ended."""
  if progress.phase == "images":
    return _WARNING, "did not start, it ended during the image build"
  if progress.phase == "host":
    return (
        _WARNING,
        "did not start, it ended during the check of the host dependencies",
    )
  runs = progress.runs
  if any(run.status in ("running", "interrupted") for run in runs):
    return _INTERRUPTED, "interrupted"
  if any(run.endpoint_unreachable for run in runs):
    return _ENDPOINT_GONE, "stopped, the model endpoint stopped answering"
  if any(run.status == "failed" for run in runs):
    return _CRASHED, "ended with an error"
  unscored = sum(
      run.totals["declared"] - run.totals["scored"]
      for run in runs
      if run.status == "incomplete"
  )
  if unscored:
    cases = "1 case is" if unscored == 1 else f"{unscored} cases are"
    return _WARNING, f"finished, {cases} not scored"
  return _COMPLETE, "finished, every case is scored"


def evaluation_message(
    progress,
    *,
    eval_name,
    action_model,
    harness,
    seconds: float,
    exit_status: int = 0,
) -> str:
  """Returns the text of the message about one `multiverse eval` call.

  Args:
    progress: The `EvaluationProgress` of the call, after it has ended, or
      None when the display of the call did not follow its runs to the end.
    eval_name: The --eval_name of the call, if one was given.
    action_model: The action model of the call.
    harness: The harness of the call, or None for the built-in agent.
    seconds: How long the call took, from the image build on.
    exit_status: The exit status of the command, which is all that is known
      of a call without `progress`.
  """
  runs = () if progress is None else progress.runs
  title = eval_name or next((run.name for run in runs if run.name), None)
  subject = (
      f"MultiVerse evaluation {title}" if title else "MultiVerse evaluation"
  )
  agent = f"{harness} harness" if harness else "built-in agent"
  if progress is None:
    mark = _WARNING if exit_status else _COMPLETE
    headline = (
        f"ended with exit status {exit_status}; what its runs scored is in"
        " the output of the command"
    )
  else:
    mark, headline = _headline(progress)
  lines = [
      f"{mark} {subject}: {headline}",
      f"{action_model}, {agent}, {_duration(seconds)}",
  ]
  if progress is not None and progress.phase not in ("images", "host"):
    lines += [_run_line(run) for run in runs]
  return _escape("\n".join(lines))


def send_slack_message(
    webhook_url: str,
    text: str,
    *,
    opener=urllib.request.urlopen,
    sleep=time.sleep,
) -> str | None:
  """Posts a message to a Slack incoming webhook.

  A request that fails is repeated twice. The URL is a secret of the user and
  is in no text that this function returns.

  Args:
    webhook_url: The URL of the webhook.
    text: The text of the message.
    opener: Opens the request, `urllib.request.urlopen` by default.
    sleep: Waits between two attempts, `time.sleep` by default.

  Returns:
    None when Slack took the message, and otherwise why it was not sent.
  """
  problem = webhook_url_problem(webhook_url)
  if problem is not None:
    return f"{WEBHOOK_URL_ENV} is not a webhook URL: {problem}"
  request = urllib.request.Request(
      webhook_url,
      data=json.dumps({"text": text}).encode("utf-8"),
      headers={"Content-Type": "application/json"},
      method="POST",
  )
  reason = ""
  for attempt in range(_ATTEMPTS):
    if attempt:
      sleep(_SECONDS_BETWEEN_ATTEMPTS)
    try:
      with opener(request, timeout=_TIMEOUT_SECONDS):
        return None
    except urllib.error.HTTPError as error:
      try:
        answer = error.read(_ANSWER_CHARACTERS).decode("utf-8", "replace")
      except OSError:
        answer = ""
      reason = f"Slack answered HTTP {error.code}"
      if answer.strip():
        reason += f" ({answer.strip()})"
      if error.code < 500 and error.code != 429:
        # The webhook refuses this message, and would refuse it again.
        break
    except urllib.error.URLError as error:
      reason = f"Slack was not reached ({error.reason})"
    except OSError as error:
      reason = f"Slack was not reached ({type(error).__name__})"
  return reason


def _exit_status(error) -> int:
  """The exit status of a command that ends with `error`, or with none."""
  if error is None:
    return 0
  # SystemExit has `code` and the exit of click has `exit_code`.
  for name in ("code", "exit_code"):
    if hasattr(error, name):
      status = getattr(error, name)
      if status is None:
        return 0
      return status if isinstance(status, int) else 1
  return 1


def _viewer_line(address: str) -> str:
  """The line with the address of the result viewer of a call.

  The viewer runs as long as the call does. An address of the machine itself
  cannot be opened from where the message is read, and the line says so.
  """
  line = f"{_RESULTS} Results, while it runs: {address}"
  host = urllib.parse.urlsplit(address).hostname or ""
  if host in ("localhost", "::1") or host.startswith("127."):
    line += (
        " (it opens on the evaluation machine only; with --viewer_host"
        " 0.0.0.0 it opens from other machines)"
    )
  return line


def start_message(
    *, eval_name, action_model, harness, settings=(), viewer_address=None
) -> str:
  """Returns the text of the message about the start of a call.

  Args:
    eval_name: The --eval_name of the call, if one was given.
    action_model: The action model of the call.
    harness: The harness of the call, or None for the built-in agent.
    settings: The task settings that the call evaluates, in order.
    viewer_address: The address of the result viewer of the call, if one
      runs.
  """
  subject = (
      f"MultiVerse evaluation {eval_name}"
      if eval_name
      else "MultiVerse evaluation"
  )
  agent = f"{harness} harness" if harness else "built-in agent"
  details = [action_model, agent]
  if settings:
    details.append(" ".join(settings))
  lines = [f"{_STARTED} {subject}: started", ", ".join(details)]
  if viewer_address:
    lines.append(_viewer_line(viewer_address))
  return _escape("\n".join(lines))


class EvaluationNotification:
  """Sends a Slack message when a `multiverse eval` call starts and ends.

  The command enters it before its display. The message about the start is
  sent then, while the terminal still shows what is printed, so a webhook
  that does not work is said at once and not when the call has ended.

  It is left after the display, when the summary is on the terminal and the
  state of the call is final, however the call ended: every run finished, an
  error, or a signal. A call that ended before `watch` had nothing to report
  and sends no message about its end. A message that cannot be sent never
  changes the exit status.
  """

  def __init__(
      self,
      webhook_url: str,
      *,
      eval_name,
      action_model,
      harness,
      settings=(),
      viewer_address=None,
      clock=time.monotonic,
      send=None,
  ):
    """Creates the notification of a call.

    Args:
      webhook_url: The URL of the Slack incoming webhook.
      eval_name: The --eval_name of the call, if one was given.
      action_model: The action model of the call.
      harness: The harness of the call, or None for the built-in agent.
      settings: The task settings that the call evaluates, in order.
      viewer_address: The address of the result viewer of the call, if one
        runs.
      clock: Monotonic time source.
      send: Sends the message and returns why it could not, or None;
        `send_slack_message` by default.
    """
    self._webhook_url = webhook_url
    self._eval_name = eval_name
    self._action_model = action_model
    self._harness = harness
    self._settings = tuple(settings)
    self._viewer_address = viewer_address
    self._clock = clock
    self._send = send_slack_message if send is None else send
    self._display = None
    self._started_at = None

  def _post(self, text, moment: str) -> None:
    """Sends a message, and says so on standard error when it is not sent."""
    try:
      problem = self._send(self._webhook_url, text())
    except Exception as error:  # pylint: disable=broad-exception-caught
      problem = f"internal error, {type(error).__name__}"
    if problem is not None:
      print(
          f"The Slack message about the {moment} of the evaluation was not"
          f" sent: {problem}. `multiverse slack` sets the webhook up again.",
          file=sys.stderr,
      )

  def watch(self, display) -> None:
    """Names the display of the call, when the image build is about to start.

    Args:
      display: The display, whose `progress` is the state of the call.
    """
    self._display = display
    self._started_at = self._clock()

  def __enter__(self) -> EvaluationNotification:
    self._post(
        lambda: start_message(
            eval_name=self._eval_name,
            action_model=self._action_model,
            harness=self._harness,
            settings=self._settings,
            viewer_address=self._viewer_address,
        ),
        "start",
    )
    return self

  def __exit__(self, exc_type, exc_value, traceback) -> None:
    del exc_type, traceback
    if self._display is None:
      return None
    self._post(
        lambda: evaluation_message(
            self._display.progress,
            eval_name=self._eval_name,
            action_model=self._action_model,
            harness=self._harness,
            seconds=self._clock() - self._started_at,
            exit_status=_exit_status(exc_value),
        ),
        "end",
    )
    return None
