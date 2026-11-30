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

"""The questions that fill in the .env file: API keys and the Slack webhook.

`multiverse eval` asks for the API keys when it is run in a terminal without
a Gemini key, and `multiverse slack` asks for the webhook of the messages that
`multiverse eval` sends when it starts and when it ends. Both ask one question
at a time and save the answers in the .env file, so nobody has to edit that
file by hand.

What is asked and saved is here; `Terminal` is the only part that draws, and
it loads rich when it is created.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile

from dotenv import dotenv_values
from multiverse_cli import notify
from multiverse_cli.route_policy import PRIVATE_PROVIDER_SETTINGS
from multiverse_cli.route_policy import UNSUPPORTED_PROVIDER_SETTINGS
from multiverse_cli.route_policy import VERTEX_RUNTIME_SETTING_NAMES

GEMINI_KEY = "GEMINI_API_KEY"
# Where a Gemini key is made; the key of Google AI Studio is the one in use.
GEMINI_KEY_PAGE = "https://aistudio.google.com/apikey"
# The keys that only the models of one provider need, and that provider.
OPTIONAL_KEYS = (
    ("OPENAI_API_KEY", "OpenAI"),
    ("ANTHROPIC_API_KEY", "Anthropic"),
    ("OPENROUTER_API_KEY", "OpenRouter"),
)
# The token that `multiverse submit --publish` opens the pull request with, and
# the page that makes a classic token with the one scope it needs.
GITHUB_TOKEN = "GITHUB_TOKEN"
GITHUB_TOKEN_PAGE = (
    "https://github.com/settings/tokens/new?scopes=public_repo"
    "&description=MultiVerse%20leaderboard%20submission"
)
SLACK_APPS_PAGE = "https://api.slack.com/apps"
SLACK_TEST_MESSAGE = (
    "\N{WAVING HAND SIGN} MultiVerse: this channel gets a message when an"
    " evaluation starts and when it ends."
)

# What .env.example has in place of a key.
_PLACEHOLDER = "..."
_ASSIGNMENT = r"^\s*(?:export\s+)?{name}\s*="


def checkout_dir() -> str:
  """Returns the MultiVerse checkout, which holds .env and .env.eval.

  The files are read from the checkout from whatever folder a command runs.
  """
  return os.path.dirname(
      os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
  )


def env_file_path() -> str:
  """Returns the .env file that the commands read and these questions fill."""
  return os.path.join(checkout_dir(), ".env")


def private_provider_settings(
    path: str | os.PathLike[str],
) -> dict[str, str | None]:
  """Read private provider settings for this eval and clear unsupported routes."""
  values = dotenv_values(path)
  return {
      **dict.fromkeys(
          VERTEX_RUNTIME_SETTING_NAMES + UNSUPPORTED_PROVIDER_SETTINGS
      ),
      **{name: values.get(name) for name in PRIVATE_PROVIDER_SETTINGS},
  }


def interactive(stdin=None, stdout=None, environment=None) -> bool:
  """Returns whether a question can be asked: both ends are a terminal."""
  stdin = sys.stdin if stdin is None else stdin
  stdout = sys.stdout if stdout is None else stdout
  environment = os.environ if environment is None else environment
  if environment.get("TERM") == "dumb":
    return False
  try:
    return bool(stdin.isatty() and stdout.isatty())
  except (AttributeError, ValueError):
    return False


def read_setting(path: str, name: str) -> str:
  """Returns the value of a setting, or "" when it is not set.

  API keys may come from the process when absent from the file. The Slack
  webhook belongs to the file. The placeholder of .env.example is no value.
  """
  try:
    values = dotenv_values(path)
  except OSError:
    values = {}
  value = values.get(name)
  if name not in values and name != notify.WEBHOOK_URL_ENV:
    value = os.environ.get(name)
  value = str(value or "").strip()
  return "" if value == _PLACEHOLDER else value


def is_set(path: str, name: str) -> bool:
  """Returns whether a key is set, alone or as a pool of keys (`<name>S`)."""
  return bool(read_setting(path, name) or read_setting(path, name + "S"))


def value_problem(value: str) -> str | None:
  """Returns why a value cannot be saved as it is, or None when it can."""
  if not value:
    return "it is empty"
  if any(character.isspace() for character in value):
    return "it has a space or a line break in it"
  if any(character in value for character in "'\"#"):
    return "it has a quote or a # in it"
  return None


def write_settings(path: str, values: dict[str, str]) -> None:
  """Saves settings in the .env file and leaves every other line as it is.

  A setting that the file assigns already gets its new value on that line;
  any other is added at the end. A new file can be read by its owner only,
  because it holds keys. The file is replaced in one step.
  """
  for name, value in values.items():
    problem = value_problem(value)
    if problem is not None:
      raise ValueError(f"{name} cannot be saved: {problem}")
  try:
    with open(path, encoding="utf-8") as existing:
      lines = existing.read().splitlines()
    mode = os.stat(path).st_mode & 0o777
  except FileNotFoundError:
    lines, mode = [], 0o600
  for name, value in values.items():
    assignment = re.compile(_ASSIGNMENT.format(name=re.escape(name)))
    line = f"{name}={value}"
    at = [i for i, text in enumerate(lines) if assignment.match(text)]
    if at:
      lines[at[0]] = line
      # A later assignment of the same name would win over this one.
      for index in reversed(at[1:]):
        del lines[index]
    else:
      lines.append(line)
  directory = os.path.dirname(os.path.abspath(path))
  descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".env.")
  try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as replacement:
      replacement.write("\n".join(lines) + "\n")
    os.chmod(temporary, mode)
    os.replace(temporary, path)
  except BaseException:
    try:
      os.unlink(temporary)
    except OSError:
      pass
    raise


def _shown(path: str) -> str:
  relative = os.path.relpath(path)
  return path if relative.startswith("..") else relative


def _ending(value: str) -> str:
  """The last characters of a secret, enough to tell two of them apart."""
  return f"...{value[-4:]}" if len(value) > 8 else "..."


class Terminal:
  """Asks the questions and prints on the terminal."""

  def __init__(self, console=None):
    if console is None:
      from multiverse_cli import views

      console = views.terminal_console()
    self._console = console

  def panel(self, title: str, lines) -> None:
    """Prints a framed block of lines under a title."""
    from rich import box
    from rich.panel import Panel
    from rich.text import Text

    self._console.print(
        Panel(
            Text("\n".join(lines)),
            box=box.ROUNDED,
            border_style="mv.secondary",
            title=title,
            title_align="left",
            padding=(0, 1),
        )
    )

  def say(self, text: str, style: str | None = None) -> None:
    """Prints one line."""
    from rich.text import Text

    self._console.print(Text(text, style=style or ""), soft_wrap=True)

  def ask(self, label: str) -> str:
    """Asks for one value; what is typed or pasted is not shown."""
    from rich.text import Text

    answer = self._console.input(
        Text.assemble((label, "bold"), ": "), password=True
    )
    # A value copied with its quotes, or with a line break at its end.
    return answer.strip().strip("'\"").strip()


def _ask_key(terminal, label: str, required: bool) -> str:
  """Asks for one key until it can be saved; "" when it was skipped."""
  while True:
    value = terminal.ask(label)
    if not value and not required:
      return ""
    problem = value_problem(value)
    if problem is None:
      return value
    terminal.say(f"That cannot be the key: {problem}.", "mv.warning")


def ask_for_api_keys(terminal, path: str) -> list[str]:
  """Asks for the API keys that are not set and saves them in the .env file.

  The Gemini key has to be given. The key of each other provider can be
  skipped, and one that is set already is not asked for.

  Returns:
    The names of the keys that were saved.
  """
  terminal.panel(
      "API keys",
      [
          f"{GEMINI_KEY} is not set. The user simulator and the verifiers use",
          "Gemini, so every evaluation needs it, whichever model it evaluates.",
          f"Create a key at {GEMINI_KEY_PAGE}",
          "",
          "The other keys are for the models of that provider only; Enter",
          f"skips one. The keys are saved in {_shown(path)}. What you type or",
          "paste is not shown.",
      ],
  )
  values = {GEMINI_KEY: _ask_key(terminal, GEMINI_KEY, required=True)}
  for name, provider in OPTIONAL_KEYS:
    if is_set(path, name):
      continue
    value = _ask_key(
        terminal,
        f"{name} (for {provider} models, Enter to skip)",
        required=False,
    )
    if value:
      values[name] = value
  write_settings(path, values)
  terminal.say(f"Saved in {_shown(path)}: {', '.join(values)}.", "mv.pass")
  return list(values)


def ask_for_github_token(terminal, path: str) -> str:
  """Asks for the GitHub token of `multiverse submit --publish` and saves it.

  Returns:
    The token, which is also saved in the .env file as GITHUB_TOKEN.
  """
  terminal.panel(
      "GitHub token",
      [
          "--publish opens a pull request on the leaderboard repository from",
          "a fork under your GitHub account, so it needs a GitHub token.",
          "Create a classic token with the public_repo scope (write access to",
          "public repositories) at",
          GITHUB_TOKEN_PAGE,
          "",
          f"The token is saved in {_shown(path)} as {GITHUB_TOKEN}. What you",
          "type or paste is not shown.",
      ],
  )
  value = _ask_key(terminal, GITHUB_TOKEN, required=True)
  write_settings(path, {GITHUB_TOKEN: value})
  terminal.say(f"Saved in {_shown(path)}: {GITHUB_TOKEN}.", "mv.pass")
  return value


def set_up_slack(terminal, path: str, send=None) -> bool:
  """Asks for a Slack webhook, tries it, and saves it in the .env file.

  The webhook is saved only after a test message went through, so a wrong
  one is noticed now and not at the end of an evaluation.

  Args:
    terminal: Asks and prints.
    path: The .env file.
    send: Sends a message and returns why it could not, or None;
      `notify.send_slack_message` by default.

  Returns:
    Whether a webhook was saved.
  """
  send = notify.send_slack_message if send is None else send
  terminal.panel(
      "Slack messages when an evaluation starts and ends",
      [
          f"1. Open {SLACK_APPS_PAGE} and create a new Starter app.",
          "2. Go to App Settings.",
          "3. In the sidebar, open Incoming Webhooks and switch Activate",
          "   Incoming Webhooks on.",
          (
              "4. On that page, choose Add New Webhook, pick the channel and"
              " allow."
          ),
          "5. Copy the Webhook URL (https://hooks.slack.com/services/...).",
      ],
  )
  current = read_setting(path, notify.WEBHOOK_URL_ENV)
  if current:
    terminal.say(
        f"A webhook is set already (it ends in {_ending(current)}). A new one"
        " replaces it."
    )
  while True:
    url = terminal.ask("Webhook URL (Enter to leave without a change)")
    if not url:
      terminal.say("Nothing was changed.")
      return False
    problem = value_problem(url) or notify.webhook_url_problem(url)
    if problem is not None:
      terminal.say(f"That cannot be the webhook URL: {problem}.", "mv.warning")
      continue
    terminal.say("Sending a test message...", "mv.secondary")
    problem = send(url, SLACK_TEST_MESSAGE)
    if problem is None:
      break
    terminal.say(
        f"The test message was not sent: {problem}. Check the URL and paste"
        " it again.",
        "mv.warning",
    )
  write_settings(path, {notify.WEBHOOK_URL_ENV: url})
  terminal.say(
      "The test message is in your channel, and the webhook is saved in"
      f" {_shown(path)}. multiverse eval sends a message when it starts and"
      " one when it ends.",
      "mv.pass",
  )
  return True
