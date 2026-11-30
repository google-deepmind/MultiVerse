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

"""Tests of the Slack message that `multiverse eval` sends when it ends.

No request leaves the machine: the function that opens a request is replaced
in every test that would send one.
"""

import email.message
import io
import json
from unittest import mock
import urllib.error

import click
from multiverse_cli import commands
from multiverse_cli import notify
from multiverse_cli.progress import EvaluationProgress
import pytest

from tests.unittests.cli.test_eval_display import _invoke_eval

_URL = "https://hooks.slack.com/services/T000/B000/secret-part"
_SETTINGS = ("ST", "IF", "MT", "MTIF")
# Taken while the module is loaded, before the stand-in of conftest.py.
_REAL_READER = commands._slack_webhook_url


def _event(name, **fields):
  return {"v": 1, "event": name, **fields}


def _model_counts(scored, passed):
  check = {"passed": passed, "total": scored}
  return {
      "action_model": "some_model",
      "scored": scored,
      "passed": passed,
      "checks": dict.fromkeys(
          ("final_assertion", "db_state", "final_response", "instruction"),
          check,
      ),
  }


def _end(progress, position, return_code, *events, interrupted=False):
  """Runs the run at `position` with what its runner reports."""
  progress.start_run(position, 0.0)
  for event in events:
    progress.apply(event, 1.0)
  progress.finish_run(return_code, interrupted, 2.0)


def _started(scheduled):
  return _event(
      "run_started",
      eval_name="",
      action_models=["some_model"],
      scheduled=scheduled,
      reused=0,
      workers=4,
  )


def _complete(declared, passed):
  return _event(
      "run_finished",
      declared=declared,
      scored=declared,
      skipped=0,
      failed=0,
      not_started=0,
      models=[_model_counts(declared, passed)],
  )


def _incomplete(declared, scored, skipped):
  return _event(
      "run_finished",
      declared=declared,
      scored=scored,
      skipped=skipped,
      failed=declared - scored - skipped,
      not_started=0,
      models=None,
  )


def _call(settings=_SETTINGS, max_retries=0):
  return EvaluationProgress(
      [(setting, f"name/{setting}") for setting in settings], 0.0, max_retries
  )


def _message(progress, **options):
  options = {
      "eval_name": "name",
      "action_model": "some_model",
      "harness": None,
      "seconds": 3 * 3600 + 12 * 60 + 5,
      **options,
  }
  return notify.evaluation_message(progress, **options).split("\n")


# The text of the message.


def test_a_complete_call_names_what_every_task_setting_scored():
  progress = _call()
  for position, passed in enumerate((41, 30, 22, 17), 1):
    _end(progress, position, 0, _started(100), _complete(100, passed))
  progress.finish()

  assert _message(progress, harness="openclaw") == [
      "🎉 MultiVerse evaluation name: finished, every case is scored",
      "some_model, openclaw harness, 3 h 12 min",
      "✅ ST: 100/100 scored, 41 passed (41.0%)",
      "✅ IF: 100/100 scored, 30 passed (30.0%)",
      "✅ MT: 100/100 scored, 22 passed (22.0%)",
      "✅ MTIF: 100/100 scored, 17 passed (17.0%)",
  ]


def test_cases_without_a_score_are_counted_with_the_retries_that_were_made():
  progress = _call(("ST", "MT"), max_retries=2)
  _end(progress, 1, 0, _started(100), _complete(100, 41))
  for _ in range(3):
    _end(progress, 2, 1, _started(5), _incomplete(100, 97, 2))
  progress.finish()

  lines = _message(progress, seconds=95)

  assert (
      lines[0]
      == "⚠️ MultiVerse evaluation name: finished, 3 cases are not scored"
  )
  assert lines[1] == "some_model, bare harness, 1 min"
  # The pass count of a run with results of earlier starts is not known.
  assert lines[3] == (
      "⚠️ MT: 97/100 scored, 2 skipped, 1 ended with an error, after 2 retries"
  )


def test_one_case_without_a_score_is_one_case():
  progress = _call(("ST",))
  _end(progress, 1, 1, _started(3), _incomplete(3, 2, 1))
  progress.finish()

  assert _message(progress)[0].endswith("finished, 1 case is not scored")


def test_an_interrupted_call_says_where_it_stopped():
  progress = _call(("ST", "MT"))
  _end(progress, 1, 130, _started(100), interrupted=True)
  progress.finish()

  assert _message(progress) == [
      "⏹️ MultiVerse evaluation name: interrupted",
      "some_model, bare harness, 3 h 12 min",
      "⏹️ ST: interrupted after 0 of 100 cases",
      "⏳ MT: not started",
  ]


def test_a_run_that_ended_with_an_error_gives_its_exit_status():
  progress = _call(("ST",))
  _end(progress, 1, 1)
  progress.finish()

  assert _message(progress)[0].endswith(": ended with an error")
  assert _message(progress)[2] == "❌ ST: ended with an error (exit status 1)"


def test_an_endpoint_that_stopped_answering_is_named():
  progress = _call(("ST", "MT"))
  _end(progress, 1, 74)
  progress.finish()

  lines = _message(progress)

  assert lines[0].endswith(": stopped, the model endpoint stopped answering")
  assert lines[2] == "❌ ST: stopped, the model endpoint stopped answering"
  assert lines[3] == "⏳ MT: not started"


def test_a_call_that_ended_before_its_first_run_names_the_step():
  progress = _call()

  assert _message(progress, seconds=20) == [
      (
          "⚠️ MultiVerse evaluation name: did not start, it ended during the"
          " image build"
      ),
      "some_model, bare harness, under a minute",
  ]
  progress.images_built(1.0)
  assert "the check of the host dependencies" in _message(progress)[0]


def test_a_call_without_a_name_takes_the_name_its_runner_gave():
  progress = EvaluationProgress([(None, None)], 0.0)
  progress.start_run(1, 0.0)
  progress.apply({**_started(2), "eval_name": "261128-ST-some_model-bare"}, 1.0)
  progress.apply(_complete(2, 1), 1.0)
  progress.finish_run(0, False, 2.0)
  progress.finish()

  lines = _message(progress, eval_name=None)

  assert lines[0].startswith(
      "🎉 MultiVerse evaluation 261128-ST-some_model-bare:"
  )
  assert (
      lines[2] == "✅ 261128-ST-some_model-bare: 2/2 scored, 1 passed (50.0%)"
  )


def test_a_call_whose_display_stopped_gives_only_its_exit_status():
  assert _message(None, exit_status=1) == [
      (
          "⚠️ MultiVerse evaluation name: ended with exit status 1; what its"
          " runs scored is in the output of the command"
      ),
      "some_model, bare harness, 3 h 12 min",
  ]


def test_the_characters_that_slack_reads_as_markup_are_escaped():
  progress = _call(("ST",))

  text = notify.evaluation_message(
      progress,
      eval_name="a<!channel>&b",
      action_model="some_model",
      harness=None,
      seconds=0,
  )

  assert "a&lt;!channel&gt;&amp;b" in text
  assert "<" not in text and ">" not in text


# Sending.


class _Answer:

  def __enter__(self):
    return self

  def __exit__(self, *exc_info):
    return False


def _http_error(code, body=b"no_service"):
  return urllib.error.HTTPError(
      _URL, code, "error", email.message.Message(), io.BytesIO(body)
  )


def test_the_message_is_one_json_post_to_the_webhook():
  opener = mock.Mock(return_value=_Answer())

  problem = notify.send_slack_message(_URL, "two\nlines", opener=opener)

  assert problem is None
  (request,), options = opener.call_args
  assert request.full_url == _URL
  assert request.get_method() == "POST"
  assert request.get_header("Content-type") == "application/json"
  assert json.loads(request.data) == {"text": "two\nlines"}
  assert options["timeout"] > 0


def test_a_message_that_slack_refuses_is_not_sent_again():
  opener = mock.Mock(side_effect=_http_error(404))
  sleep = mock.Mock()

  problem = notify.send_slack_message(_URL, "text", opener=opener, sleep=sleep)

  assert problem == "Slack answered HTTP 404 (no_service)"
  assert opener.call_count == 1
  sleep.assert_not_called()


@pytest.mark.parametrize(
    "failure, problem",
    [
        (_http_error(503, b""), "Slack answered HTTP 503"),
        (
            urllib.error.URLError("Temporary failure in name resolution"),
            "Slack was not reached (Temporary failure in name resolution)",
        ),
        (TimeoutError("timed out"), "Slack was not reached (TimeoutError)"),
    ],
)
def test_a_request_that_failed_is_repeated_and_then_given_up(failure, problem):
  opener = mock.Mock(side_effect=failure)
  sleep = mock.Mock()

  assert (
      notify.send_slack_message(_URL, "text", opener=opener, sleep=sleep)
      == problem
  )
  assert opener.call_count == 3
  assert sleep.call_count == 2


def test_a_request_that_fails_once_is_sent_again():
  opener = mock.Mock(side_effect=[_http_error(500), _Answer()])

  assert (
      notify.send_slack_message(_URL, "text", opener=opener, sleep=mock.Mock())
      is None
  )
  assert opener.call_count == 2


@pytest.mark.parametrize(
    "url", ["http://hooks.slack.com/services/T/B/x", "hooks.slack.com", ""]
)
def test_a_value_that_is_no_https_url_is_never_opened(url):
  opener = mock.Mock()

  problem = notify.send_slack_message(url, "text", opener=opener)

  assert problem == (
      "SLACK_WEBHOOK_URL is not a webhook URL: it has to be an https:// URL"
  )
  opener.assert_not_called()


def test_no_reason_for_a_failure_contains_the_webhook():
  for failure in (
      _http_error(403, b"invalid_token"),
      urllib.error.URLError(OSError("connection refused")),
      OSError(f"cannot open {_URL}"),
  ):
    problem = notify.send_slack_message(
        _URL, "text", opener=mock.Mock(side_effect=failure), sleep=mock.Mock()
    )
    assert "secret-part" not in problem


# The notification of a call.


class _Display:

  def __init__(self, progress):
    self.progress = progress


def _notification(send, clock=None, settings=("ST", "MT")):
  return notify.EvaluationNotification(
      _URL,
      eval_name="name",
      action_model="some_model",
      harness=None,
      settings=settings,
      clock=clock or mock.Mock(side_effect=[100.0, 400.0]),
      send=send,
  )


def test_the_start_of_a_call_is_one_line_with_what_it_evaluates():
  assert notify.start_message(
      eval_name="name",
      action_model="some_model",
      harness="openclaw",
      settings=("ST", "IF", "MT", "MTIF"),
  ).split("\n") == [
      "🎬 MultiVerse evaluation name: started",
      "some_model, openclaw harness, ST IF MT MTIF",
  ]
  # A run of --input has no task setting, and a call may have no name.
  assert notify.start_message(
      eval_name=None, action_model="a<b", harness=None
  ).split("\n") == [
      "🎬 MultiVerse evaluation: started",
      "a&lt;b, bare harness",
  ]


def test_the_notification_sends_a_message_at_the_start_and_one_at_the_end():
  progress = _call(("ST",))
  _end(progress, 1, 0, _started(2), _complete(2, 1))
  progress.finish()
  send = mock.Mock(return_value=None)

  with _notification(send) as notification:
    # The start is reported when the notification is entered, which the
    # command does before its display takes the terminal.
    send.assert_called_once_with(
        _URL,
        "🎬 MultiVerse evaluation name: started\n"
        "some_model, bare harness, ST MT",
    )
    notification.watch(_Display(progress))

  assert send.call_count == 2
  send.assert_called_with(
      _URL,
      "🎉 MultiVerse evaluation name: finished, every case is scored\n"
      "some_model, bare harness, 5 min\n"
      "✅ ST: 2/2 scored, 1 passed (50.0%)",
  )


def test_a_webhook_that_does_not_work_is_said_at_the_start(capsys):
  send = mock.Mock(return_value="Slack answered HTTP 404 (no_service)")

  with _notification(send):
    assert capsys.readouterr().err == (
        "The Slack message about the start of the evaluation was not sent:"
        " Slack answered HTTP 404 (no_service). `multiverse slack` sets the"
        " webhook up again.\n"
    )


def test_a_call_that_ended_before_it_had_a_display_reports_no_end():
  send = mock.Mock(return_value=None)

  with _notification(send):
    pass

  # Only the message about the start.
  assert send.call_count == 1


def test_the_exit_of_the_command_is_not_changed_by_the_notification(capsys):
  send = mock.Mock(return_value="Slack answered HTTP 404 (no_service)")

  with pytest.raises(click.exceptions.Exit) as raised:
    with _notification(send) as notification:
      notification.watch(_Display(None))
      raise click.exceptions.Exit(130)

  assert raised.value.exit_code == 130
  assert "ended with exit status 130" in send.call_args.args[1]
  assert capsys.readouterr().err.splitlines()[-1] == (
      "The Slack message about the end of the evaluation was not sent: Slack"
      " answered HTTP 404 (no_service). `multiverse slack` sets the webhook up"
      " again."
  )


def test_an_error_while_sending_is_reported_and_not_raised(capsys):
  with _notification(
      mock.Mock(side_effect=RuntimeError("boom"))
  ) as notification:
    notification.watch(_Display(_call(("ST",))))

  assert (
      capsys.readouterr().err.count(
          "was not sent: internal error, RuntimeError."
      )
      == 2
  )


# The command.


def test_the_start_names_the_address_of_the_result_viewer():
  lines = notify.start_message(
      eval_name="name",
      action_model="some_model",
      harness=None,
      settings=("ST",),
      viewer_address="http://203.0.113.7:5000",
  ).split("\n")

  assert lines[2:] == ["📊 Results, while it runs: http://203.0.113.7:5000"]


@pytest.mark.parametrize(
    "address",
    ["http://127.0.0.1:5001", "http://localhost:5000", "http://[::1]:5000"],
)
def test_a_viewer_address_of_the_machine_itself_is_said_to_open_only_there(
    address,
):
  lines = notify.start_message(
      eval_name="name",
      action_model="some_model",
      harness=None,
      viewer_address=address,
  ).split("\n")[2:]

  # The note has a line of its own, so that neither line is long.
  assert lines == [
      f"📊 Results, while it runs: {address}",
      (
          "(opens on the evaluation machine only; add --viewer_host 0.0.0.0 for"
          " other machines)"
      ),
  ]
  assert all(len(line) < 90 for line in lines)


class _Viewer:
  """Stands in for a result viewer that runs, at a given address."""

  address = "http://203.0.113.7:5003"
  problem = None

  def __init__(self, *_arguments, **_options):
    pass

  def __enter__(self):
    return self

  def __exit__(self, *_exc):
    return None


def test_eval_puts_the_address_of_its_result_viewer_into_the_start_message():
  with mock.patch.object(commands._viewer_process, "ResultViewer", _Viewer):
    result, _, send = _eval_with_webhook(
        ["--eval_name", "name", "--settings", "ST"]
    )

  assert result.exit_code == 0, result.output
  start, end = (call.args[1] for call in send.call_args_list)
  assert start.split("\n")[2] == (
      "📊 Results, while it runs: http://203.0.113.7:5003"
  )
  # The viewer stops with the command, so the message about the end has no
  # address.
  assert "203.0.113.7" not in end


def _eval_with_webhook(arguments, run_results=None, url=_URL):
  """Runs `multiverse eval` with a webhook and a stand-in for the sender."""
  with (
      mock.patch.object(commands, "_slack_webhook_url", return_value=url),
      mock.patch.object(
          notify, "send_slack_message", return_value=None
      ) as send,
      # A webhook that is exported in the shell is in the environment too.
      mock.patch.dict("os.environ", {"SLACK_WEBHOOK_URL": _URL}),
  ):
    result, run, _ = _invoke_eval(arguments, run_results)
  return result, run, send


def test_eval_sends_a_message_when_it_starts_and_one_when_it_has_ended():
  result, run, send = _eval_with_webhook(
      ["--eval_name", "name", "--settings", "ST", "MT"]
  )

  assert result.exit_code == 0, result.output
  assert run.call_count == 2
  (start_url, start), (end_url, end) = (
      call.args for call in send.call_args_list
  )
  assert start_url == end_url == _URL
  assert start.split("\n") == [
      "🎬 MultiVerse evaluation name: started",
      "some_model, bare harness, ST MT",
  ]
  lines = end.split("\n")
  assert (
      lines[0]
      == "🎉 MultiVerse evaluation name: finished, every case is scored"
  )
  assert [line.partition(":")[0] for line in lines[2:]] == ["✅ ST", "✅ MT"]


def test_eval_sends_the_message_after_a_run_that_failed_too():
  result, _, send = _eval_with_webhook(
      ["--eval_name", "name", "--settings", "ST"], [(1, None)]
  )

  assert result.exit_code == 1
  assert send.call_args.args[1].split("\n")[0].endswith("ended with an error")


def test_the_runner_does_not_get_the_webhook():
  _, run, _ = _eval_with_webhook(["--eval_name", "name", "--settings", "ST"])

  assert "SLACK_WEBHOOK_URL" not in run.call_args.kwargs["env"]


def test_eval_without_a_webhook_sends_nothing():
  result, _, send = _eval_with_webhook(
      ["--eval_name", "name", "--settings", "ST"], url=None
  )

  assert result.exit_code == 0, result.output
  send.assert_not_called()


def test_a_command_that_eval_rejects_sends_nothing():
  result, run, send = _eval_with_webhook(["--force", "--force_score"])

  assert result.exit_code == 2
  run.assert_not_called()
  send.assert_not_called()


# Where the webhook is read from.


@pytest.fixture
def real_webhook_reader():
  """Undoes the stand-in of conftest.py for the tests of the reader itself."""
  with mock.patch.object(commands, "_slack_webhook_url", _REAL_READER):
    yield


def test_the_webhook_is_read_from_the_checkout_env_file(
    tmp_path, monkeypatch, real_webhook_reader
):
  env_file = tmp_path / ".env"
  env_file.write_text(f"SLACK_WEBHOOK_URL={_URL}\n", encoding="utf-8")
  monkeypatch.chdir(tmp_path)
  monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/other")

  assert commands._slack_webhook_url() == _URL


def test_a_shell_webhook_and_alternate_env_file_are_ignored(
    tmp_path, monkeypatch, real_webhook_reader
):
  env_file = tmp_path / ".env"
  env_file.write_text("GEMINI_API_KEY=key\n", encoding="utf-8")
  monkeypatch.chdir(tmp_path)
  other = tmp_path / "other.env"
  other.write_text(f"SLACK_WEBHOOK_URL={_URL}\n", encoding="utf-8")
  monkeypatch.setenv("MULTIVERSE_ENV_FILE", str(other))
  monkeypatch.setenv("SLACK_WEBHOOK_URL", f"  {_URL}  ")

  assert commands._slack_webhook_url() is None


def test_without_a_webhook_there_is_none(
    tmp_path, monkeypatch, real_webhook_reader
):
  monkeypatch.chdir(tmp_path)
  monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)

  assert commands._slack_webhook_url() is None


def test_a_webhook_that_is_no_https_url_is_a_usage_error(
    tmp_path, monkeypatch, real_webhook_reader
):
  monkeypatch.chdir(tmp_path)
  (tmp_path / ".env").write_text(
      "SLACK_WEBHOOK_URL=hooks.slack.com/services/T/B/x\n", encoding="utf-8"
  )

  with pytest.raises(click.UsageError) as raised:
    commands._slack_webhook_url()

  assert "SLACK_WEBHOOK_URL is not a Slack webhook URL" in str(raised.value)
  assert "services/T/B/x" not in str(raised.value)
