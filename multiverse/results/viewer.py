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

"""Web viewer for evaluation results."""

import argparse
import ast
import datetime
import difflib
import hashlib
import io
import json
import os
import shlex
import stat
import sys
import tempfile
import textwrap
import threading
import time

from flask import Flask
from flask import jsonify
from flask import render_template
from flask import request
import ijson
from ijson.common import ObjectBuilder
from multiverse_cli.release import DEFAULT_VERIFIER_MODEL
import pandas as pd

from multiverse import config
from multiverse.benchmark import tasks as sample_extraction
from multiverse.config import PROJECT_ROOT
from multiverse.config import sample_is_multiturn
from multiverse.exceptions import EvaluationDisposition
from multiverse.results.csv_report import AggregateBlockedError
from multiverse.results.csv_report import build_unpublished_summary
from multiverse.results.csv_report import certified_viewer_files
from multiverse.results.csv_report import generate_csv
from multiverse.results.csv_report import resolve_verifier_verdict
from multiverse.results.paths import clean_sample_id
from multiverse.results.paths import latest_results_in_dir
from multiverse.results.paths import result_versions_in_dir
from multiverse.results.paths import split_result_filename
from multiverse.results.persistence import open_bound_artifact
from multiverse.results.persistence import read_result_artifact
from multiverse.results.run_layout import group_settings
from multiverse.results.run_layout import resolve_evaluation_dir
from multiverse.results.run_layout import run_name
from multiverse.results.run_layout import TASK_SETTINGS
from multiverse.results.state import _SCOREABLE_TERMINATION_REASONS
from multiverse.results.summary import scored_model_cases
from multiverse.schema.task_schema import gold_tool_call_count
from multiverse.schema.task_schema import normalize_task
from multiverse.utils.gold_messages import gold_message_groups
from multiverse.verification.score_outputs import VERIFIER_DIMENSION_STATUS
from multiverse.verification.score_outputs import VERIFIER_DIMS

# --- Backend App ---

# React bundles and server-rendered detail pages share the results viewer.
_UI_DIR = str(PROJECT_ROOT / 'results-viewer' / 'static')
app = Flask(
    __name__,
    template_folder=_UI_DIR,
    static_folder=_UI_DIR,
    static_url_path='/static',
)
# One or more evaluation directories to serve, side by side. Single-eval is
# just the length-1 case; we always iterate this list.
EVAL_DIRS = []
# When True (viewer's --regenerate), force a full rebuild of every eval's
# result_summary.csv on load, ignoring the mtime-based up-to-date short-circuit.
REGENERATE_CSV = False

# Cache of the last loaded dataset, invalidated when the (count, max_mtime)
# signature of input JSONs under the eval dirs changes. Loading is expensive
# (gigabytes of JSON across hundreds of files), so we only recompute when
# something underneath has actually changed on disk.
_data_cache = {'key': None, 'signature': None, 'data': None}
_data_cache_lock = threading.Lock()

# Cache only small metadata on disk; trajectories and DB snapshots remain in
# their original result files and are read only for a selected sample.
_SUMMARY_CACHE_VERSION = 9
# What a result file says about its task, shown above the trajectories: the
# query, the expected approach, and the user goals of a multi-turn task with
# the information only the simulated user knows, as one text.
_TASK_TEXT_FIELDS = ('query', 'case_description', 'multiturn_info')
_VERDICT_FIELDS = (
    'final_assertion_verdict',
    *(f'verifier_{dim}_verdict' for dim in VERIFIER_DIMS),
)
_STATUS_FIELDS = tuple(f'verifier_{dim}_status' for dim in VERIFIER_DIMS)
_VERIFIER_ERROR_FIELDS = tuple(f'verifier_{dim}_error' for dim in VERIFIER_DIMS)
_SUMMARY_ROOT_FIELDS = frozenset({
    *_TASK_TEXT_FIELDS,
    'sample_id',
    'model_name',
    'available_services',
    'environment_config',
    'developer_instructions',
    'number_of_steps',
    'number_of_turns',
    'number_of_model_calls',
    'number_of_tool_calls',
    'skipped',
    'skip_reason',
    'skip_kind',
    'failure_disposition',
    'unresolved_failure',
    'termination_error',
    'termination_reason',
    'setup_errors',
    *_VERDICT_FIELDS,
    *_VERIFIER_ERROR_FIELDS,
    VERIFIER_DIMENSION_STATUS,
    'verifier_votes',
    *(
        f'verifier_{dim}_majority_vote_verdict_representer'
        for dim in VERIFIER_DIMS
    ),
})


_LEGACY_SUMMARY_FIELDS = _SUMMARY_ROOT_FIELDS.union(
    f'verifier_{dim}_output_text' for dim in VERIFIER_DIMS
)


def _read_result_summary(path, expected_sha256=None):
  """Stream a result, retaining metadata and compact log statistics only."""
  fields = _SUMMARY_ROOT_FIELDS if expected_sha256 else _LEGACY_SUMMARY_FIELDS
  content = {'trajectory': []}
  logs = content['trajectory']
  builder = None
  building = None
  log = None
  with (
      open_bound_artifact(path) if expected_sha256 else open(path, 'rb')
  ) as source:
    if expected_sha256:
      before = os.fstat(source.fileno())
      if hashlib.file_digest(source, 'sha256').hexdigest() != expected_sha256:
        raise RuntimeError('outcome case binding does not match its result')
      source.seek(0)
    events = iter(ijson.parse(source, use_float=True))
    for prefix, event, value in events:
      if builder is not None:
        builder.event(event, value)
        if prefix == building and event in ('end_map', 'end_array'):
          content[building] = builder.value
          builder = None
        continue
      if prefix in fields:
        if event in ('start_map', 'start_array'):
          building = prefix
          builder = ObjectBuilder()
          builder.event(event, value)
        elif event not in ('map_key', 'end_map', 'end_array'):
          content[prefix] = value
        continue
      # Consume excluded root objects directly, without constructing their
      # dictionaries or checking every database leaf against the log paths.
      if prefix and '.' not in prefix and prefix != 'trajectory':
        if event in ('start_map', 'start_array'):
          for child_prefix, child_event, _ in events:
            if child_prefix == prefix and child_event in (
                'end_map',
                'end_array',
            ):
              break
        continue
      if prefix == 'trajectory.item':
        if event == 'start_map':
          log = {
              'data': {'tool_calls': []},
              'tool_call_results': [],
              '_chars': 0,
          }
        elif event == 'end_map':
          if not log.pop('_has_data', False):
            log['data']['tool_calls'] = log.get('_root_tool_calls', [])
          log.pop('_root_tool_calls', None)
          logs.append(log)
          log = None
        elif event not in ('map_key', 'start_array', 'end_array'):
          logs.append(None)
        continue
      if log is None:
        continue
      if prefix == 'trajectory.item.data':
        log['_has_data'] = True
      elif prefix in (
          'trajectory.item.type',
          'trajectory.item.time_taken',
          'trajectory.item.final_assertion_passed',
      ) and event not in ('map_key', 'start_map', 'start_array'):
        log[prefix.rsplit('.', 1)[-1]] = value
      elif (
          prefix in (
              'trajectory.item.data.tool_calls.item.name',
              'trajectory.item.tool_calls.item.name',
          )
          and event == 'string'
      ):
        if prefix == 'trajectory.item.tool_calls.item.name':
          log.setdefault('_root_tool_calls', []).append({'name': value})
        else:
          log['data']['tool_calls'].append({'name': value})
      elif (
          prefix == 'trajectory.item.tool_call_results.item'
          and event == 'start_map'
      ):
        log['tool_call_results'].append({'name': 'unknown'})
      elif (
          prefix == 'trajectory.item.tool_call_results.item.name'
          and event == 'string'
      ):
        log['tool_call_results'][-1]['name'] = value
      elif (
          prefix in (
              'trajectory.item.data.content',
              'trajectory.item.data.content.item',
              'trajectory.item.data.content.item.text',
          )
          and event == 'string'
      ):
        log['_chars'] += len(value)
    if expected_sha256:
      if os.fstat(source.fileno()).st_ctime_ns != before.st_ctime_ns:
        raise RuntimeError('certified result changed while loading')
      content['_result_sha256'] = expected_sha256
      return content
  # Retain the derived verdict for legacy CSVs, without keeping a second
  # copy of the full rater text for every case in memory.
  for dim in VERIFIER_DIMS:
    field = f'verifier_{dim}_verdict'
    verdict = resolve_verifier_verdict(
        dim,
        content.get(field),
        content.get('verifier_votes'),
        content.pop(f'verifier_{dim}_output_text', None),
    )
    if pd.notna(verdict):
      content[field] = verdict
  return content


def _file_signature(path):
  info = os.lstat(path)
  signature = [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
  if stat.S_ISLNK(info.st_mode):
    # Ordinary archives can read through a link. Track changes to either end.
    try:
      target = os.stat(path)
    except FileNotFoundError:
      return signature
    signature.extend(
        (target.st_ino, target.st_size, target.st_mtime_ns, target.st_ctime_ns)
    )
  return signature


def _bound_inputs_unchanged(data):
  # Older layouts can bind results in model subdirectories, outside the
  # ordinary top-level input signature.
  try:
    return all(
        _file_signature(path) == signature
        for path, signature in data.get('nested_inputs', {}).items()
    )
  except OSError:
    return False


def _summary_cache_info(base_dir):
  """Fingerprint all input files, including CSV score updates, without reading them."""
  entries = []
  for root, dirs, files in os.walk(base_dir, followlinks=True):
    # Current runs are flat. The exact nested files bound by older
    # certificates are fingerprinted separately in _bound_inputs_unchanged.
    dirs[:] = []
    for name in sorted(files):
      if not name.endswith('.json') and name != 'result_summary.csv':
        continue
      path = os.path.join(root, name)
      entries.append((os.path.relpath(path, base_dir), _file_signature(path)))
  signature = hashlib.sha256(json.dumps(sorted(entries)).encode()).hexdigest()
  cache_root = os.environ.get('MULTIVERSE_VIEWER_CACHE_DIR') or os.path.join(
      os.environ.get('XDG_CACHE_HOME', os.path.expanduser('~/.cache')),
      'multiverse',
      'results-viewer',
  )
  key = hashlib.sha256(os.path.abspath(base_dir).encode()).hexdigest()
  return os.path.join(cache_root, key + '.json'), signature


def _read_cached_summary(path, signature):
  try:
    with open(path) as source:
      cached = json.load(source)
    if (
        cached.get('version') == _SUMMARY_CACHE_VERSION
        and cached.get('signature') == signature
        and _bound_inputs_unchanged(cached['data'])
    ):
      return {**cached['data'], 'source_signature': signature}
  except (OSError, ValueError, KeyError, TypeError):
    pass
  return None


def _write_cached_summary(path, signature, data):
  temporary = None
  try:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode='w', dir=os.path.dirname(path), delete=False
    ) as output:
      temporary = output.name
      json.dump(
          {
              'version': _SUMMARY_CACHE_VERSION,
              'signature': signature,
              'data': data,
          },
          output,
      )
    os.replace(temporary, path)
  except OSError as error:
    print(f'[cache] could not persist viewer summary: {error}')
  finally:
    if temporary and os.path.exists(temporary):
      os.unlink(temporary)


def _eval_name_of(base_dir):
  """The eval name for a results dir: `debug-run`, or `inkling-2-mini/ST`."""
  return run_name(base_dir, config.RESULTS_DIR)


def _expand_groups(eval_dirs):
  """Replace the folder of a group of runs by the folders of its settings.

  A group stands for its four task settings, in their order. A setting whose
  folder does not exist yet is kept: it is shown as a run that has not
  started. A folder that is named twice, for example as a group and as one of
  its settings, is kept once.
  """
  expanded = []
  for base_dir in eval_dirs:
    if group_settings(base_dir):
      expanded.extend(
          os.path.join(base_dir, setting) for setting in TASK_SETTINGS
      )
    else:
      expanded.append(base_dir)
  return list(dict.fromkeys(expanded))


def _model_key(eval_name, model_name, multi):
  """Column identity used as the dict key across samples/csv.

  With a single eval we keep the bare model name, which is also the name the
  frontend keeps in its localStorage filter state. With several evals loaded
  together two evals may share a model name, so we namespace by eval to keep
  columns distinct. The frontend renders the human label from `models_meta`
  rather than parsing this string, so the exact delimiter is irrelevant: it
  only has to be unique."""
  return f'{model_name} · {eval_name}' if multi else model_name


def _input_signature(base_dir):
  """Returns (count, max_mtime) over the result files in `base_dir`.

  A change in either field means a result file was added, deleted, or
  modified, so the summary should be built again. The records of the run in
  the same folder are left out: the run rewrites its metadata after the
  summary, and `result_summary.csv` is what this viewer writes itself."""
  count = 0
  max_mtime = 0.0
  for versions in result_versions_in_dir(base_dir).values():
    for path in versions:
      try:
        st = os.stat(path, follow_symlinks=False)
      except FileNotFoundError:
        continue
      count += 1
      if st.st_mtime > max_mtime:
        max_mtime = st.st_mtime
  return (count, max_mtime)


def _combined_signature():
  """Per-dir input signatures, so a change in any loaded eval invalidates."""
  return tuple(_summary_cache_info(d)[1] for d in EVAL_DIRS)


def _read_run_metadata(base_dir):
  """Load `run_metadata.json` from an eval dir, or None if absent/unreadable.

  An eval directory can lack this file; we treat its absence as "unknown run
  parameters" rather than an error."""
  path = os.path.join(base_dir, 'run_metadata.json')
  if not os.path.exists(path):
    return None
  try:
    with open(path, 'r') as f:
      return json.load(f)
  except (json.JSONDecodeError, OSError):
    return None


# base_dir -> (run_metadata mtime, resolved sample dir or None). The
# content-addressed sample dir is derived once per eval (deriving it digests a
# potentially large dataset), refreshed only when run_metadata.json changes on
# disk.
_sample_dir_cache = {}

# Properties intrinsic to the sample *definition* (turn type,
# instruction-following, ...) belong to the sample JSON, not the run — reading
# them off the result JSON makes an errored run (whose output lacks
# `multiturn_info`/`developer_instructions`) wrongly look single-turn /
# non-instruction-following. We read them from the canonical per-sample JSON
# instead. Cached per sample dir, which is content-addressed (immutable for a
# given dataset), so the digest survives across reloads.
_sample_properties_cache = {}


def _sample_properties(sample_dir):
  """Map sample_id -> {'is_multiturn', 'has_instructions', 'query',
  'case_description', 'user_goals'} from the canonical per-sample task
  definitions in `sample_dir`. Returns {} if unreadable, so callers fall back
  to the run-output heuristic for evals whose source dataset is unavailable.

  The query and the expected approach are values a run copies into each
  result file; a case with no result file shows them from here. The user
  goals of a multi-turn task, each with the information only the simulated
  user knows, are kept as the task file has them; a result file has them
  only as one text (`multiturn_info`)."""
  cached = _sample_properties_cache.get(sample_dir)
  if cached is not None:
    return cached
  props = {}
  try:
    names = os.listdir(sample_dir)
  except OSError:
    names = []
  for name in names:
    if not name.endswith('.json'):
      continue
    try:
      with open(os.path.join(sample_dir, name), 'r') as f:
        d = normalize_task(json.load(f))
    except (OSError, json.JSONDecodeError):
      continue
    sid = d.get('sample_id') or name[: -len('.json')]
    di = (d.get('environment_config') or {}).get('developer_instruction') or {}
    user_simulation = d.get('user_simulation_metadata') or {}
    props[sid] = {
        'is_multiturn': sample_is_multiturn(d.get('user_simulation_metadata')),
        'has_instructions': bool((di.get('instruction_text') or '').strip()),
        'query': user_simulation.get('query'),
        'case_description': user_simulation.get('expected_outcome'),
        'user_goals': user_simulation.get('user_goals'),
    }
  _sample_properties_cache[sample_dir] = props
  return props


def _input_reference_from_metadata(metadata):
  """Best-effort extract the dataset reference from a run's recorded command.

  Returns an absolute path, a Hub reference or None. Prefers `runner_command`
  (carries an absolute --input), falling back to the `multiverse eval`
  `command`. Relative paths resolve against PROJECT_ROOT.
  """
  for key in ('runner_command', 'command'):
    cmd = metadata.get(key)
    if not cmd:
      continue
    try:
      tokens = shlex.split(cmd)
    except ValueError:
      continue
    for i, tok in enumerate(tokens):
      path = None
      if tok == '--input' and i + 1 < len(tokens):
        path = tokens[i + 1]
      elif tok.startswith('--input='):
        path = tok.split('=', 1)[1]
      if path:
        if not sample_extraction.is_hub_reference(path) and not os.path.isabs(
            path
        ):
          path = os.path.join(str(PROJECT_ROOT), path)
        return path
  return None


def _resolve_sample_dir(base_dir):
  """Resolve this eval's content-addressed sample dir, or None.

  A run records `dataset_sample_dir` directly. When that dir is unavailable,
  it is inferred from the local `--input` path in the recorded command by
  recomputing the same `<dataset_name>-<sha256>` dir, which only resolves if
  that dataset still exists unchanged (content-addressing, by design). A Hub
  reference is never downloaded here. Memoized per run_metadata mtime because
  the digest read can be large.
  """
  meta_path = os.path.join(base_dir, 'run_metadata.json')
  try:
    mtime = os.path.getmtime(meta_path)
  except OSError:
    return None
  cached = _sample_dir_cache.get(base_dir)
  if cached and cached[0] == mtime:
    return cached[1]

  resolved = None
  metadata = _read_run_metadata(base_dir) or {}
  recorded = metadata.get('dataset_sample_dir')
  if recorded and os.path.isdir(recorded):
    resolved = recorded
  else:
    reference = _input_reference_from_metadata(metadata)
    if (
        reference
        and not sample_extraction.is_hub_reference(reference)
        and os.path.exists(reference)
    ):
      try:
        candidate = sample_extraction.dataset_dir(config.SAMPLES_DIR, reference)
      except (OSError, ValueError):
        candidate = None
      if candidate and os.path.isdir(candidate):
        resolved = candidate
  _sample_dir_cache[base_dir] = (mtime, resolved)
  return resolved


def _is_agent_message(step):
  """Whether a gold step is a text message of the agent."""
  return 'text' in step and step['text'].get('role') == 'AGENT'


def _code_step_call(code_step):
  """The tool call that a gold code step records, or None.

  Many gold trajectories record each tool call as a code step: a
  `# Function Call: <service>.<method>` comment, the call in Python syntax with
  keyword arguments, and its output as JSON that holds the response under
  `result`. The call is named as agents see the tool, `<service>_<method>`.
  An argument that is not a Python literal is kept as its source text.

  Args:
    code_step: The `code` of the step, with `code` and `code_output`.

  Returns:
    (name, arguments, response), with response None when there is no output;
    None when the code is not one call with keyword arguments.
  """
  try:
    tree = ast.parse(textwrap.dedent(code_step.get('code') or ''))
  except SyntaxError:
    return None
  if (
      len(tree.body) != 1
      or not isinstance(tree.body[0], ast.Expr)
      or not isinstance(tree.body[0].value, ast.Call)
  ):
    return None
  call = tree.body[0].value
  if call.args or any(keyword.arg is None for keyword in call.keywords):
    return None
  arguments = {}
  for keyword in call.keywords:
    try:
      arguments[keyword.arg] = ast.literal_eval(keyword.value)
    except ValueError:
      arguments[keyword.arg] = ast.unparse(keyword.value)
  output = code_step.get('code_output')
  response = output or None
  if output:
    try:
      parsed = json.loads(output)
    except ValueError:
      parsed = output
    if isinstance(parsed, dict) and set(parsed) == {'result'}:
      parsed = parsed['result']
    response = parsed
  return ast.unparse(call.func).replace('.', '_'), arguments, response


def _gold_to_chat_logs(gold, multiturn=False):
  """Adapt gold trajectory steps into ChatView's `logs` shape.

  Mirrors how the agent trajectory is consumed: human/ai/system entries, plus a
  trailing carrier entry whose `tool_call_results` holds every tool response
  keyed by id (ChatView reads tool responses only off the last entry).
  function_call steps are matched to their later function_call_response by
  name (FIFO).
  Explicit assistant_message_id groups keep text and its calls in one bubble;
  steps without that id are rendered one at a time.

  A gold trajectory is an agent run under an annotator's guidance, and the
  annotator's hints are `hint` entries. A hint is a text step without the
  role AGENT after the query or the agent's first step, except a USER step of
  a multi-turn task right after a message of the agent: that is the user's
  reply. The user speaks only when the agent ends its turn with a message, so
  a USER step after a tool response is a hint, as is every later USER step of
  a single-turn task.

  Args:
    gold: The gold trajectory, with its `steps`.
    multiturn: Whether the task has a simulated user who replies.
  """
  logs = []
  responses = []
  pending = []  # FIFO of {id, name} awaiting a function_call_response
  counter = 0
  steps = gold.get('steps', []) or []
  message_starts = {
      indices[0]: indices for indices in gold_message_groups(steps).values()
  }
  grouped_calls = {
      index for indices in message_starts.values() for index in indices[1:]
  }

  def make_call(fc):
    nonlocal counter
    cid = f'gold-{counter}'
    counter += 1
    name = fc.get('name', '')
    pending.append({'id': cid, 'name': name})
    return {'id': cid, 'name': name, 'args': fc.get('arguments', {})}

  # A step role is only USER/AGENT/UNSPECIFIED_ROLE. Before the query and the
  # agent's first step, an unset role is the system prompt and USER is the
  # system prompt or the query, both shown as they were given.
  started = False
  for index, step in enumerate(steps):
    if index in grouped_calls:
      continue
    if index in message_starts:
      logs.append({
          'type': 'ai',
          'data': {
              'content': step['text']['content'],
              'tool_calls': [
                  make_call(steps[call_index]['function_call'])
                  for call_index in message_starts[index][1:]
              ],
          },
      })
      started = True
      continue
    if 'text' in step:
      t = step['text']
      content = t.get('content', '')
      role = t.get('role')
      if role == 'AGENT':
        logs.append(
            {'type': 'ai', 'data': {'content': content, 'tool_calls': []}}
        )
        started = True
      elif not started:
        if role == 'USER':
          logs.append({'type': 'human', 'data': {'content': content}})
          started = content.lstrip().startswith('USER_QUERY')
        else:
          logs.append({'type': 'system', 'data': {'content': content}})
      elif (
          role == 'USER'
          and multiturn
          and index > 0
          and _is_agent_message(steps[index - 1])
      ):
        logs.append({'type': 'human', 'data': {'content': content}})
      else:
        logs.append({'type': 'hint', 'data': {'content': content}})
    elif 'thought' in step:
      content = step['thought'].get('content', '')
      logs.append(
          {'type': 'ai', 'data': {'content': content, 'tool_calls': []}}
      )
      started = True
    elif 'code' in step:
      c = step['code']
      call = _code_step_call(c)
      if call is not None:
        # Shown as a tool call, as the calls of the runs are.
        name, arguments, response = call
        call_id = f'gold-{counter}'
        counter += 1
        logs.append({
            'type': 'ai',
            'data': {
                'content': '',
                'tool_calls': [
                    {'id': call_id, 'name': name, 'args': arguments}
                ],
            },
        })
        if response is not None:
          responses.append({'id': call_id, 'response': response})
      else:
        body = '```python\n' + (c.get('code') or '') + '\n```'
        out = c.get('code_output')
        if out:
          body += '\n\n**Output:**\n```\n' + out + '\n```'
        logs.append({'type': 'ai', 'data': {'content': body, 'tool_calls': []}})
      started = True
    elif 'function_call' in step:
      fc = step['function_call']
      logs.append({
          'type': 'ai',
          'data': {
              'content': '',
              'tool_calls': [make_call(fc)],
          },
      })
      started = True
    elif 'function_call_response' in step:
      fr = step['function_call_response']
      name = fr.get('name', '')
      args = fr.get('arguments', {})
      resp = args.get('result', args) if isinstance(args, dict) else args
      match = next((p for p in pending if p['name'] == name), None)
      if match is None and pending:
        match = pending[0]
      if match is not None:
        pending.remove(match)
        responses.append({'id': match['id'], 'response': resp})
  if responses:
    # Invisible carrier: empty ai + no tool_calls renders nothing, but its
    # tool_call_results feed ChatView's tool-response map.
    logs.append({
        'type': 'ai',
        'data': {'content': '', 'tool_calls': []},
        'tool_call_results': responses,
    })
  return logs


def _load_gold_for_sample(sample_id):
  """Locate and adapt the gold trajectory for a sample, or None.

  Gold is sample-level (one per task, identical across evals over the same dataset),
  so we return the first eval whose sample dir holds <sample_id>.json. Result
  shape: {logs, tool_call_count, step_count}.
  """
  for base_dir in EVAL_DIRS:
    sample_dir = _resolve_sample_dir(base_dir)
    if not sample_dir:
      continue
    path = os.path.join(sample_dir, f'{sample_id}.json')
    if not os.path.isfile(path):
      continue
    try:
      with open(path, 'r') as f:
        data = normalize_task(json.load(f))
    except (OSError, json.JSONDecodeError):
      continue
    golds = data.get('gold_trajectories') or []
    if not golds:
      return None
    gold = golds[0]
    multiturn = sample_is_multiturn(data.get('user_simulation_metadata'))
    return {
        'logs': _gold_to_chat_logs(gold, multiturn=multiturn),
        'tool_call_count': gold_tool_call_count(gold),
        'step_count': gold.get('step_count'),
    }
  return None


def _run_started(base_dir):
  """Whether a run has written anything into its results folder.

  A run named on the command line before it starts has no folder yet, or an
  empty one. It is shown as a run that has not started and is loaded once
  its folder has content.
  """
  try:
    with os.scandir(base_dir) as entries:
      return any(True for _ in entries)
  except (FileNotFoundError, NotADirectoryError):
    return False


def _declared_sample_ids(metadata):
  """The tasks a run was started on, from its run metadata, as a set."""
  cases = (metadata or {}).get('declared_cases')
  if not isinstance(cases, list):
    return set()
  return {
      case['sample_id']
      for case in cases
      if isinstance(case, dict) and isinstance(case.get('sample_id'), str)
  }


def _runs_of_each_task(declared_ids, result_ids):
  """Map sample_id -> names of the runs that include the task, in run order.

  A run includes the tasks its metadata declares and the tasks it has results
  for. A run without a declared task list is taken to include the tasks of
  every loaded run that it shares a task with, so that a result missing from
  one of two runs on the same tasks still counts as missing.
  """
  known = {
      eval_name: set(ids) | declared_ids.get(eval_name, set())
      for eval_name, ids in result_ids.items()
  }
  covered = {}
  for eval_name, ids in known.items():
    covered[eval_name] = set(ids)
    if declared_ids.get(eval_name):
      continue
    for other_ids in known.values():
      if result_ids[eval_name] & other_ids:
        covered[eval_name] |= other_ids
  runs = {}
  for eval_name, ids in covered.items():
    for sample_id in ids:
      runs.setdefault(sample_id, []).append(eval_name)
  return runs


# Before a task setting has a pace of its own, its cases are taken to last as
# long as those of the setting with the same kind of task.
_PACE_SOURCE = {'IF': 'ST', 'MTIF': 'MT'}


def _settings_in_command(command):
  """The task settings that an eval command names with --settings, or None."""
  try:
    words = shlex.split(command or '')
  except ValueError:
    return None
  named = []
  taking = False
  for word in words:
    if word.startswith('--settings='):
      named.extend(word.split('=', 1)[1].replace(',', ' ').split())
      taking = False
    elif word == '--settings':
      taking = True
    elif word.startswith('-'):
      taking = False
    elif taking:
      named.append(word)
  return [setting for setting in named if setting in TASK_SETTINGS] or None


def _utc_seconds(text):
  """Seconds since the epoch of a UTC time written as in run metadata."""
  try:
    return datetime.datetime.fromisoformat(
        str(text).replace('Z', '+00:00')
    ).timestamp()
  except ValueError:
    return None


def _setting_progress(base_dir, metadata):
  """Return (cases, cases left, seconds per case or None) of a started run.

  The pace is that of the latest invocation of the run that finished a case:
  the time from its start to its latest result file, divided by the result
  files it wrote. A pause between invocations is not counted, nor the time
  since the latest result, so a run that has stopped keeps its estimate.
  """
  cases = metadata.get('declared_case_count')
  if type(cases) is not int:
    cases = len(_declared_sample_ids(metadata))
  versions = result_versions_in_dir(base_dir)
  left = max(0, cases - len(versions))
  finished = {}  # run_ts -> modification times of the result files it wrote
  for paths in versions.values():
    for path in paths:
      _, run_ts = split_result_filename(os.path.basename(path))
      try:
        finished.setdefault(run_ts, []).append(os.path.getmtime(path))
      except OSError:
        continue
  for run in reversed(metadata.get('runs') or []):
    if not isinstance(run, dict):
      continue
    times = finished.get(run.get('run_ts'))
    started = _utc_seconds(run.get('timestamp'))
    if times and started is not None:
      return cases, left, max(0.0, max(times) - started) / len(times)
  return cases, left, None


def _time_left(eval_dirs, evals_meta):
  """Estimate the time each evaluation needs for the cases it has left.

  An evaluation is the group of task settings of one name, run one after
  another. Its cases left are those of its started settings without a result
  file, and every case of the settings that its command includes and that have
  not started; such a setting is taken to have as many cases as the setting
  its pace comes from. Each case takes the time per case of its setting (see
  `_setting_progress`), or of `_PACE_SOURCE` or the setting before it while it
  has none.

  Returns {run name: {'seconds', 'cases', 'total', 'started_at'}}, keyed by
  the started setting that has cases left: `cases` are the cases left and
  `total` all cases of the evaluation, the settings not started counted as
  above; `started_at` is the start of the evaluation's first invocation, as its
  run metadata writes it. An evaluation without such a setting, or without a
  pace for some case left, has no estimate.
  """
  groups = {}
  for base_dir in eval_dirs:
    name = _eval_name_of(base_dir)
    group, _, setting = name.rpartition('/')
    if setting not in TASK_SETTINGS:
      group, setting = name, None
    groups.setdefault(group, []).append((setting, base_dir, name))
  estimates = {}
  for runs in groups.values():
    progress = {}  # setting -> (cases, cases left, seconds per case)
    included = None
    running = None
    started = None  # (seconds, text) of the first invocation's start
    for setting, base_dir, name in runs:
      metadata = evals_meta.get(name)
      if not isinstance(metadata, dict):
        continue
      progress[setting] = _setting_progress(base_dir, metadata)
      for run in metadata.get('runs') or []:
        text = run.get('timestamp') if isinstance(run, dict) else None
        at = _utc_seconds(text)
        if at is not None and (started is None or at < started[0]):
          started = (at, text)
      included = included or _settings_in_command(metadata.get('command'))
      if running is None and progress[setting][1] > 0:
        running = name
    if running is None:
      continue
    seconds = 0.0
    cases_left = 0
    total = 0
    previous = None  # (cases, seconds per case) of the last setting with a pace
    for setting, _, _ in runs:
      if setting is not None and included and setting not in included:
        continue
      own = progress.get(setting)
      source = progress.get(_PACE_SOURCE.get(setting))
      if source is None or source[2] is None:
        source = (previous[0], None, previous[1]) if previous else None
      if own is not None:
        cases, left, pace = own
      else:
        # Not started: as many cases as the setting its pace comes from.
        cases = left = source[0] if source else None
        pace = None
      if pace is None and source is not None:
        pace = source[2]
      if left is None or (left and pace is None):
        seconds = None
        break
      seconds += left * (pace or 0)
      cases_left += left
      total += cases
      if own is not None and own[2] is not None:
        previous = (own[0], own[2])
    if seconds is not None:
      estimates[running] = {
          'seconds': round(seconds),
          'cases': cases_left,
          'total': total,
          'started_at': started[1] if started else None,
      }
  return estimates


def _time_left_of_runs_going(data):
  """`_time_left` of the loaded runs, for the runs that are still going.

  A run is going while its outcome report lists a case as in progress; a run
  that was stopped has no estimate.
  """
  models_meta = data.get('models_meta', {})
  going = {
      models_meta[key]['eval_name']
      for sample in data.get('samples', [])
      for key, entry in sample.get('models', {}).items()
      if entry.get('not_run') == 'evaluation_in_progress' and key in models_meta
  }
  return {
      run: estimate
      for run, estimate in _time_left(
          EVAL_DIRS, data.get('evals_meta', {})
      ).items()
      if run in going
  }


def _load_combined():
  """Load every eval dir and fold them into one dataset with namespaced
  columns. Conflicting run parameters across evals are intentionally NOT
  reconciled — we lump them together and let `models_meta`/`evals_meta`
  carry the provenance the UI surfaces per card."""
  multi = len(EVAL_DIRS) > 1
  combined = {}  # sample_id -> merged sample
  combined_csv = {}  # sample_id -> model_key -> metrics
  models_meta = {}  # model_key -> {eval_name, model_name, dir}
  evals_meta = {}  # eval_name -> run_metadata (or None when absent)
  incomplete_runs = {}  # eval_name -> notice, for runs with unscored cases
  not_started_runs = []  # eval names whose results folder has no content yet
  declared_ids = {}  # eval_name -> sample ids its metadata declares
  result_ids = {}  # eval_name -> sample ids it has results or cases for
  nested_inputs = {}
  input_signatures = []

  for base_dir in EVAL_DIRS:
    eval_name = _eval_name_of(base_dir)
    if not _run_started(base_dir):
      not_started_runs.append(eval_name)
      input_signatures.append(_summary_cache_info(base_dir)[1])
      continue
    # base_dir may be an explicit directory outside config.RESULTS_DIR (the CLI
    # documents accepting one), so generate_csv must read/write there
    # directly rather than reconstructing a path from eval_name alone.
    summary_path = os.path.join(base_dir, 'result_summary.csv')
    try:
      refresh_csv = (
          REGENERATE_CSV
          or not os.path.isfile(summary_path)
          or os.path.getmtime(summary_path) < _input_signature(base_dir)[1]
      )
      data = load_eval_data(base_dir, refresh_csv=refresh_csv)
    except AggregateBlockedError as blocked:
      # Read a blocked run from its current results, even if an older
      # result_summary.csv still exists and has a fresh timestamp.
      data = load_eval_data(
          base_dir, summary_frame=build_unpublished_summary(base_dir)
      )
      incomplete_runs[eval_name] = _incomplete_run_notice(
          base_dir, blocked, data
      )
    nested_inputs.update(data.get('nested_inputs', {}))
    input_signatures.append(data['source_signature'])
    evals_meta[eval_name] = _read_run_metadata(base_dir)
    result_ids[eval_name] = {s['sample_id'] for s in data['samples']}
    declared_ids[eval_name] = (
        result_ids[eval_name]
        if data['certified']
        else _declared_sample_ids(evals_meta[eval_name])
    )

    # Authoritative turn-type / instruction-following from the sample defs;
    # falls back to the per-sample run-output heuristic when unavailable.
    sample_dir = _resolve_sample_dir(base_dir)
    props_by_id = _sample_properties(sample_dir) if sample_dir else {}

    for s in data['samples']:
      sid = s['sample_id']
      props = props_by_id.get(sid)
      is_mt = props['is_multiturn'] if props else bool(s.get('is_multiturn'))
      has_instr = (
          props['has_instructions']
          if props
          else bool(s.get('has_instructions'))
      )
      tgt = combined.get(sid)
      if tgt is None:
        tgt = combined[sid] = {
            'sample_id': sid,
            **{field: s.get(field) for field in _TASK_TEXT_FIELDS},
            'models': {},
            'tool_apis': set(s.get('tool_apis') or []),
            'tool_api_model_counts': dict(s.get('tool_api_model_counts') or {}),
            'is_multiturn': is_mt,
            'has_instructions': has_instr,
        }
      else:
        for field in _TASK_TEXT_FIELDS:
          if not tgt.get(field):
            tgt[field] = s.get(field)
        tgt['tool_apis'].update(s.get('tool_apis') or [])
        for api, c in (s.get('tool_api_model_counts') or {}).items():
          tgt['tool_api_model_counts'][api] = (
              tgt['tool_api_model_counts'].get(api, 0) + c
          )
        if is_mt:
          tgt['is_multiturn'] = True
        if has_instr:
          tgt['has_instructions'] = True
      if props:
        # A case that no result file describes (not finished yet, or failed
        # before the task was loaded) still shows its task text.
        for field in ('query', 'case_description'):
          if not tgt.get(field):
            tgt[field] = props.get(field)
        # The user goals of a multi-turn task, as the task file has them.
        if props.get('user_goals'):
          tgt['user_goals'] = props['user_goals']

      for model_name, mentry in s['models'].items():
        key = _model_key(eval_name, model_name, multi)
        tgt['models'][key] = mentry
        models_meta[key] = {
            'eval_name': eval_name,
            'model_name': model_name,
            'dir': base_dir,
        }

    for sid, per_model in data['csv_summary'].items():
      dst = combined_csv.setdefault(sid, {})
      for model_name, metrics in per_model.items():
        dst[_model_key(eval_name, model_name, multi)] = metrics

  # A column owes a result only for the tasks of its run. Runs on different
  # task sets shown side by side are not missing each other's tasks.
  runs_of_task = _runs_of_each_task(declared_ids, result_ids)
  for s in combined.values():
    s['tool_apis'] = sorted(s['tool_apis'])
    s['runs'] = runs_of_task.get(s['sample_id'], [])

  return {
      'samples': sorted(combined.values(), key=lambda s: s['sample_id']),
      'csv_summary': combined_csv,
      'models_meta': models_meta,
      'evals_meta': evals_meta,
      'incomplete_runs': incomplete_runs,
      'not_started_runs': not_started_runs,
      'nested_inputs': nested_inputs,
      'source_signatures': tuple(input_signatures),
  }


def get_fresh_data():
  global EVAL_DIRS
  # A name given before its evaluation started is one run that has not
  # started. Once its folder is a group of runs, the settings take its place.
  # The list changes under the lock of the load, which reads it.
  with _data_cache_lock:
    expanded = _expand_groups(EVAL_DIRS)
    if expanded != EVAL_DIRS:
      EVAL_DIRS = expanded
  current_sig = _combined_signature()
  cache_key = tuple(EVAL_DIRS)
  with _data_cache_lock:
    if (
        _data_cache['key'] == cache_key
        and _data_cache['data'] is not None
        and _data_cache['signature'] == current_sig
        and _bound_inputs_unchanged(_data_cache['data'])
    ):
      return _data_cache['data']

    t0 = time.monotonic()
    data = _load_combined()
    eval_names = [_eval_name_of(d) for d in EVAL_DIRS]
    data['eval_names'] = eval_names
    data['eval_name'] = ', '.join(eval_names)
    data['sample_index'] = {s['sample_id']: s for s in data['samples']}
    print(f'[cache] reloaded eval data in {time.monotonic() - t0:.2f}s')

    _data_cache['key'] = cache_key
    # Use the versions actually loaded, including any CSV we regenerated.
    # A runner may have published another gate since this snapshot was read.
    _data_cache['signature'] = data.pop('source_signatures')
    _data_cache['data'] = data
    return data


@app.route('/')
def index():
  # Vite writes new asset hashes on every build. Serve its entrypoint directly
  # so a running viewer never keeps a cached template pointing at old assets.
  return app.send_static_file('index.html')


@app.route('/apple-touch-icon.png')
def apple_touch_icon():
  return app.send_static_file('apple-touch-icon.png')


@app.route('/api/data')
def get_data():
  """Constructs the master dataset (Lightweight version)."""
  try:
    full_data = get_fresh_data()

    # Create lightweight list (exclude logs, db states)
    lightweight_samples = []
    for s in full_data['samples']:
      light_s = {
          'sample_id': s['sample_id'],
          'query': s['query'],
          'models': {},
          'runs': s.get('runs', []),
          'tool_apis': s.get('tool_apis', []),
          'tool_api_model_counts': s.get('tool_api_model_counts', {}),
          'is_multiturn': s.get('is_multiturn', False),
          'has_instructions': s.get('has_instructions', False),
      }
      for m_name, m_data in s['models'].items():
        light_s['models'][m_name] = {
            'success': m_data.get('success', False),
            'skipped': m_data.get('skipped', False),
            'not_run': m_data.get('not_run'),
            'termination_reason': m_data.get('termination_reason'),
            'termination_category': m_data.get('termination_category'),
            'termination_source': m_data.get('termination_source'),
            'skip_kind': m_data.get('skip_kind'),
            'failure_disposition': m_data.get('failure_disposition'),
            'unresolved_failure': m_data.get('unresolved_failure'),
            'time_taken': m_data.get('time_taken'),
            'number_of_turns': m_data.get('number_of_turns'),
            'number_of_model_calls': m_data.get('number_of_model_calls'),
            'number_of_tool_calls': m_data.get('number_of_tool_calls'),
            'tool_apis': m_data.get('tool_apis', []),
        }
      lightweight_samples.append(light_s)

    # Strip the server-side `dir` from each column's metadata — the client
    # only needs the human-facing eval/model labels.
    models_meta = {
        key: {'eval_name': m['eval_name'], 'model_name': m['model_name']}
        for key, m in full_data.get('models_meta', {}).items()
    }

    return jsonify({
        'samples': lightweight_samples,
        'csv_summary': full_data['csv_summary'],
        'eval_name': full_data['eval_name'],
        'eval_names': full_data.get('eval_names', []),
        'models_meta': models_meta,
        'evals_meta': full_data.get('evals_meta', {}),
        'incomplete_runs': full_data.get('incomplete_runs', {}),
        'not_started_runs': full_data.get('not_started_runs', []),
        # The time each running evaluation needs for its cases left, from
        # the result files as they are at this load.
        'time_left': _time_left_of_runs_going(full_data),
        # The page names the judge only when a run used another one.
        'default_verifier_model': DEFAULT_VERIFIER_MODEL,
    })
  except Exception as e:
    return jsonify({'error': str(e)}), 500


def _read_selected_result(metadata):
  path = metadata['_result_path']
  expected = metadata.get('_result_sha256')
  if expected:
    raw, result = read_result_artifact(path)
    if hashlib.sha256(raw).hexdigest() != expected:
      raise RuntimeError('outcome case binding does not match its result')
    return result
  with open(path) as source:
    return json.load(source)


@app.route('/api/sample/<sample_id>')
def get_sample_detail(sample_id):
  """Returns full details for a single sample."""
  try:
    full_data = get_fresh_data()
    sample = full_data['sample_index'].get(sample_id)
    if not sample:
      return jsonify({'error': 'Sample not found'}), 404
    # Keep the global cache small even after many different samples are opened.
    detail = {**sample, 'models': {}}
    sample_metrics = full_data.get('csv_summary', {}).get(sample_id, {})
    for model, metadata in sample['models'].items():
      model_detail = {
          key: value
          for key, value in metadata.items()
          if not key.startswith('_')
      }
      metrics = sample_metrics.get(model, {})
      model_detail.update({
          field: metrics[field] for field in _STATUS_FIELDS if field in metrics
      })
      if metadata.get('_result_path'):
        result = _read_selected_result(metadata)
        model_detail.update({
            'logs': result.get('trajectory', []),
            'initial_db': result.get('initial_db_state'),
            'final_db': result.get('final_db_state'),
        })
      detail['models'][model] = model_detail
    detail['gold'] = (
        sample.get('gold')
        if 'gold' in sample
        else _load_gold_for_sample(sample_id)
    )
    return jsonify(detail)
  except Exception as e:
    return jsonify({'error': str(e)}), 500


def _resolve_api(tool_name, apis):
  """Match a tool name to its API using longest-prefix match."""
  best = None
  for api in apis:
    if tool_name.startswith(f'{api}_'):
      if best is None or len(api) > len(best):
        best = api
  return best or 'other'


def _trajectory_summary(logs):
  last = logs[-1] if isinstance(logs, list) and logs else None
  return last if isinstance(last, dict) and 'type' not in last else {}


def _summary_tool_call_results(model_data):
  if '_tool_call_results' in model_data:
    return model_data['_tool_call_results']
  return _trajectory_summary(model_data.get('logs')).get(
      'tool_call_results', []
  )


@app.route('/api/analytics/tool_calls')
def get_tool_call_analytics():
  """Returns aggregated tool call counts by tool, model, and API."""
  try:
    full_data = get_fresh_data()
    # by_api: { api -> { tool_name -> { model -> count } } }
    by_api = {}
    by_model = {}  # model_name -> count
    # Collect all known API names across all samples
    all_service_names = set()

    for sample in full_data['samples']:
      for model_name, model_data in sample['models'].items():
        all_service_names.update(model_data.get('available_services') or [])

    for sample in full_data['samples']:
      for model_name, model_data in sample['models'].items():
        for fc in _summary_tool_call_results(model_data):
          name = fc.get('name', 'unknown')
          api = _resolve_api(name, all_service_names)
          if api not in by_api:
            by_api[api] = {}
          if name not in by_api[api]:
            by_api[api][name] = {}
          by_api[api][name][model_name] = (
              by_api[api][name].get(model_name, 0) + 1
          )
          by_model[model_name] = by_model.get(model_name, 0) + 1

    return jsonify({'by_api': by_api, 'by_model': by_model})
  except Exception as e:
    return jsonify({'error': str(e)}), 500


@app.route('/api/analytics/tool_success')
def get_tool_success_analytics():
  """Returns per-tool and per-API success rates grouped by model.

  For each sample+model, determines which tools/APIs were used and whether
  the sample passed or failed. Returns:
    per_tool: { api -> { tool_name -> { model -> { pass, total } } } }
    per_api:  { api -> { model -> { pass, total } } }
  """
  try:
    full_data = get_fresh_data()
    csv_summary = full_data.get('csv_summary', {})
    # Classify each attempt once, using the same population and verdicts as
    # the evaluator's model statistics. A case can use more than one tool.
    case_rows = {
        (sid, model): {
            field: metrics[field]
            for field in (*_VERDICT_FIELDS, *_STATUS_FIELDS)
            if field in metrics
        }
        for sid, models in csv_summary.items()
        for model, metrics in models.items()
        if not metrics.get('skipped')
    }
    frame = pd.DataFrame.from_dict(case_rows, orient='index')
    _, scored = scored_model_cases(frame)
    outcomes = scored.to_dict()
    all_service_names = set()

    for sample in full_data['samples']:
      for model_data in sample['models'].values():
        all_service_names.update(model_data.get('available_services') or [])

    per_tool = {}  # api -> { tool -> { model -> { pass, total } } }
    per_api = {}  # api -> { model -> { pass, total } }

    for sample in full_data['samples']:
      sample_id = sample['sample_id']
      for model_name, model_data in sample['models'].items():
        if model_data.get('skipped') or model_data.get('not_run'):
          continue
        passed = outcomes.get((sample_id, model_name))
        if passed is None:
          continue

        # Find which tools were called
        tools_used = set()
        apis_used = set()
        for fc in _summary_tool_call_results(model_data):
          name = fc.get('name', 'unknown')
          tools_used.add(name)
          apis_used.add(_resolve_api(name, all_service_names))

        # Per-tool counts
        for tool_name in tools_used:
          api = _resolve_api(tool_name, all_service_names)
          if api not in per_tool:
            per_tool[api] = {}
          if tool_name not in per_tool[api]:
            per_tool[api][tool_name] = {}
          if model_name not in per_tool[api][tool_name]:
            per_tool[api][tool_name][model_name] = {'pass': 0, 'total': 0}
          per_tool[api][tool_name][model_name]['total'] += 1
          if passed:
            per_tool[api][tool_name][model_name]['pass'] += 1

        # Per-API counts (one entry per sample, not per tool)
        for api in apis_used:
          if api not in per_api:
            per_api[api] = {}
          if model_name not in per_api[api]:
            per_api[api][model_name] = {'pass': 0, 'total': 0}
          per_api[api][model_name]['total'] += 1
          if passed:
            per_api[api][model_name]['pass'] += 1

    return jsonify({'per_tool': per_tool, 'per_api': per_api})
  except Exception as e:
    return jsonify({'error': str(e)}), 500


@app.route('/api/analytics/verbosity')
def get_verbosity_analytics():
  """Returns per-sample response verbosity metrics by model."""
  try:
    full_data = get_fresh_data()
    # samples: [ { sample_id, models: { model: { total_chars, total_tokens_approx, num_responses } } } ]
    samples = []

    for sample in full_data['samples']:
      sample_entry = {
          'sample_id': sample['sample_id'],
          'query': sample.get('query', ''),
          'models': {},
      }
      for model_name, model_data in sample['models'].items():
        if '_verbosity' in model_data:
          sample_entry['models'][model_name] = model_data['_verbosity']
          continue
        logs = model_data.get('logs') or []
        total_chars = 0
        num_responses = 0
        for entry in logs:
          if isinstance(entry, dict) and entry.get('type') == 'ai':
            content = entry.get('data', {}).get('content', '')
            if isinstance(content, str):
              total_chars += len(content)
            elif isinstance(content, list):
              for part in content:
                if isinstance(part, str):
                  total_chars += len(part)
                elif isinstance(part, dict):
                  total_chars += len(part.get('text', ''))
            num_responses += 1
        sample_entry['models'][model_name] = {
            'total_chars': total_chars,
            'num_responses': num_responses,
        }
      samples.append(sample_entry)

    return jsonify({'samples': samples})
  except Exception as e:
    return jsonify({'error': str(e)}), 500


def _lookup_path(state, path):
  """Walk a path-list into a nested dict; return _MISSING if any step fails."""
  cur = state
  for key in path:
    if not isinstance(cur, dict) or key not in cur:
      return _MISSING
    cur = cur[key]
  return cur


_MISSING = object()


def _value_to_lines(v):
  """Pretty-print a value to a list of lines. Returns None when absent."""
  if v is _MISSING:
    return None
  try:
    text = json.dumps(v, indent=2, default=str)
  except Exception:
    text = str(v)
  return text.split('\n')


def _spine_align_lines(a, b, c):
  """Fallback alignment for very large cells: anchor on `a`, fit `b` and `c`.

  Uses pairwise SequenceMatcher matches against `a`. Lines from `b`/`c` that
  don't match any `a` line are appended at the end on their own rows.
  """
  sm_b = difflib.SequenceMatcher(None, a, b)
  sm_c = difflib.SequenceMatcher(None, a, c)
  b_for_a = [None] * len(a)
  for ai, bi, sz in sm_b.get_matching_blocks():
    for off in range(sz):
      if ai + off < len(a):
        b_for_a[ai + off] = bi + off
  c_for_a = [None] * len(a)
  for ai, ci, sz in sm_c.get_matching_blocks():
    for off in range(sz):
      if ai + off < len(a):
        c_for_a[ai + off] = ci + off
  used_b, used_c = set(), set()
  rows = []
  for ai, line in enumerate(a):
    bi = b_for_a[ai]
    ci = c_for_a[ai]
    if bi is not None:
      used_b.add(bi)
    if ci is not None:
      used_c.add(ci)
    rows.append({
        'a': line,
        'b': b[bi] if bi is not None else None,
        'c': c[ci] if ci is not None else None,
    })
  for bi, line in enumerate(b):
    if bi not in used_b:
      rows.append({'a': None, 'b': line, 'c': None})
  for ci, line in enumerate(c):
    if ci not in used_c:
      rows.append({'a': None, 'b': None, 'c': line})
  return rows


def _two_way_pairs(left, right):
  """Pairwise line alignment via difflib. Returns list of (left, right)
  where one slot may be None. Equal blocks pair up in order."""
  sm = difflib.SequenceMatcher(a=left, b=right, autojunk=False)
  rows = []
  for tag, i1, i2, j1, j2 in sm.get_opcodes():
    if tag == 'equal':
      for off in range(i2 - i1):
        rows.append((left[i1 + off], right[j1 + off]))
    elif tag == 'replace':
      for off in range(i2 - i1):
        rows.append((left[i1 + off], None))
      for off in range(j2 - j1):
        rows.append((None, right[j1 + off]))
    elif tag == 'delete':
      for off in range(i2 - i1):
        rows.append((left[i1 + off], None))
    elif tag == 'insert':
      for off in range(j2 - j1):
        rows.append((None, right[j1 + off]))
  return rows


def _align_three_way_lines(a, b, c):
  """Align three line-lists. Returns a list of `{a, b, c}` dicts.

  Each entry's slots are either a string or None; common-to-all rows have
  three equal strings. Strategy:
    - When two sides are identical, reduce to a 2-way alignment and
      replicate (fast path for agent-only / golden-only / no-change paths).
    - Otherwise, run a 3-way LCS by DP.
    - Bail to pairwise spine alignment when the DP is too large.
  """
  n, m, p = len(a), len(b), len(c)
  if n == 0 and m == 0 and p == 0:
    return []

  # Fast paths for two-equal cases. These cover the common eval scenarios:
  #   a == b: agent-only path (golden didn't touch this key)
  #   a == c: golden-only path (agent didn't touch this key)
  #   b == c: divergence where agent and golden agree on the same change
  if a == b == c:
    return [{'a': l, 'b': l, 'c': l} for l in a]
  if a == b:
    return [{'a': l, 'b': l, 'c': r} for l, r in _two_way_pairs(a, c)]
  if a == c:
    return [{'a': l, 'b': r, 'c': l} for l, r in _two_way_pairs(a, b)]
  if b == c:
    return [{'a': l, 'b': r, 'c': r} for l, r in _two_way_pairs(a, b)]

  # Bail to pairwise alignment if the DP would be unreasonably large. The
  # spine fallback still goes through the post-process below so its trailing
  # b-only/c-only blocks get pair-aligned.
  # 2M cells ≈ tens of MB of nested Python lists per request — already
  # generous. The previous 20M cap allowed ~600MB+ allocations on a threaded
  # server (two concurrent large diffs could OOM the viewer); bigger inputs
  # take the spine fallback below, which exists exactly for this.
  if (n + 1) * (m + 1) * (p + 1) > 2_000_000:
    rows = _spine_align_lines(a, b, c)
    return _refine_runs_bc(rows)

  dp = [[[0] * (p + 1) for _ in range(m + 1)] for _ in range(n + 1)]
  for i in range(1, n + 1):
    ai = a[i - 1]
    for j in range(1, m + 1):
      bj = b[j - 1]
      for k in range(1, p + 1):
        if ai == bj == c[k - 1]:
          dp[i][j][k] = dp[i - 1][j - 1][k - 1] + 1
        else:
          v = dp[i - 1][j][k]
          if dp[i][j - 1][k] > v:
            v = dp[i][j - 1][k]
          if dp[i][j][k - 1] > v:
            v = dp[i][j][k - 1]
          dp[i][j][k] = v

  rows = []
  i, j, k = n, m, p
  while i > 0 or j > 0 or k > 0:
    if i > 0 and j > 0 and k > 0 and a[i - 1] == b[j - 1] == c[k - 1]:
      rows.append({'a': a[i - 1], 'b': b[j - 1], 'c': c[k - 1]})
      i -= 1
      j -= 1
      k -= 1
      continue
    s_a = dp[i - 1][j][k] if i > 0 else -1
    s_b = dp[i][j - 1][k] if j > 0 else -1
    s_c = dp[i][j][k - 1] if k > 0 else -1
    if s_a >= s_b and s_a >= s_c and i > 0:
      rows.append({'a': a[i - 1], 'b': None, 'c': None})
      i -= 1
    elif s_b >= s_c and j > 0:
      rows.append({'a': None, 'b': b[j - 1], 'c': None})
      j -= 1
    else:
      rows.append({'a': None, 'b': None, 'c': c[k - 1]})
      k -= 1
  rows.reverse()

  # Merge adjacent single-side rows whose content matches: catches lines that
  # are shared by exactly two of the three sides and happen to land next to
  # each other in the LCS backtrack.
  merged = []
  i = 0
  while i < len(rows):
    if i + 1 < len(rows):
      cur, nxt = rows[i], rows[i + 1]
      cf = [s for s in ('a', 'b', 'c') if cur[s] is not None]
      nf = [s for s in ('a', 'b', 'c') if nxt[s] is not None]
      if (
          len(cf) == 1
          and len(nf) == 1
          and cf[0] != nf[0]
          and cur[cf[0]] == nxt[nf[0]]
      ):
        combined = {'a': None, 'b': None, 'c': None}
        combined[cf[0]] = cur[cf[0]]
        combined[nf[0]] = nxt[nf[0]]
        merged.append(combined)
        i += 2
        continue
    merged.append(rows[i])
    i += 1

  # Within each run of non-three-way-common rows, run a 2-way diff between
  # the golden-only and actual-only line sequences so shared lines pair up.
  # This is what catches "golden and actual both inserted a near-identical
  # block": the LCS-3 backtrack leaves them as two separate single-side
  # blocks, but the b/c lines often line up almost perfectly.
  return _refine_runs_bc(merged)


def _is_three_way_common(row):
  return (
      row['a'] is not None
      and row['b'] is not None
      and row['c'] is not None
      and row['a'] == row['b'] == row['c']
  )


def _refine_runs_bc(rows):
  """Re-align b-only vs c-only line sequences within each non-common run."""
  out = []
  i = 0
  n = len(rows)
  while i < n:
    if _is_three_way_common(rows[i]):
      out.append(rows[i])
      i += 1
      continue
    start = i
    while i < n and not _is_three_way_common(rows[i]):
      i += 1
    out.extend(_refine_run_bc(rows[start:i]))
  return out


def _refine_run_bc(run):
  """Pair up golden-only and actual-only lines within a single run via 2-way
  diff. a-only rows and already-paired rows are passed through unchanged
  (preserving their relative ordering: a-only first, then bc-paired, then
  other pairs)."""
  a_only_rows = []
  b_only_lines = []
  c_only_lines = []
  other_rows = []
  for r in run:
    a_v, b_v, c_v = r['a'], r['b'], r['c']
    if a_v is not None and b_v is None and c_v is None:
      a_only_rows.append(r)
    elif b_v is not None and a_v is None and c_v is None:
      b_only_lines.append(b_v)
    elif c_v is not None and a_v is None and b_v is None:
      c_only_lines.append(c_v)
    else:
      other_rows.append(r)
  if not b_only_lines or not c_only_lines:
    return run
  bc_rows = [
      {'a': None, 'b': left, 'c': right}
      for left, right in _two_way_pairs(b_only_lines, c_only_lines)
  ]
  return a_only_rows + bc_rows + other_rows


def _annotate_alignment(
    aligned, absent_a=False, absent_b=False, absent_c=False
):
  """Tag each aligned row with a `kind` and per-cell highlight class.

  kind values:
    common     all three slots equal
    pair_ab    initial+golden share, actual missing
    pair_ac    initial+actual share, golden missing
    pair_bc    golden+actual share, initial missing
    only_a     line only in initial (both sides removed it)
    only_b     line only in golden (golden expected something agent missed)
    only_c     line only in actual (agent introduced something golden didn't)

  Per-cell `cell_<x>` is one of: empty, common, accent.
  Common rows are muted; accent cells are highlighted in the side's color.

  When one side is absent for the entire block (e.g. the path didn't exist
  in the initial DB), "common" really means the two present sides agree on
  a line — there's no third side to compare against. The matching pair_xy
  rows are muted alongside three-way commons.
  """
  absent_flags = (absent_a, absent_b, absent_c)
  pair_agreement_kind = None
  if sum(absent_flags) == 1:
    present = ''.join(s for s, miss in zip('abc', absent_flags) if not miss)
    pair_agreement_kind = 'pair_' + present

  for row in aligned:
    filled = [s for s in ('a', 'b', 'c') if row[s] is not None]
    if len(filled) == 3 and row['a'] == row['b'] == row['c']:
      row['kind'] = 'common'
    elif len(filled) == 2:
      row['kind'] = 'pair_' + ''.join(filled)
    elif len(filled) == 1:
      row['kind'] = 'only_' + filled[0]
    else:
      row['kind'] = 'common'  # all-empty row (shouldn't happen)

    is_common = row['kind'] == 'common' or row['kind'] == pair_agreement_kind

    for s in ('a', 'b', 'c'):
      if row[s] is None:
        row['cell_' + s] = 'empty'
      elif is_common:
        row['cell_' + s] = 'common'
      else:
        row['cell_' + s] = 'accent'
  return aligned


def _build_three_way_rows(
    initial_db, gold_final_db_state, final_db, db_diff, gold_db_diff
):
  """Join db_diff and gold_db_diff by path and produce per-line-aligned rows.

  Categories (path-level):
    - match:        agent-actual matches golden
    - diverged:     both touched the path with different results
    - agent-only:   agent touched a path golden didn't
    - golden-only:  golden expected a change agent missed
  """
  if isinstance(db_diff, str):
    db_diff = json.loads(db_diff) if db_diff.strip() else []
  if isinstance(gold_db_diff, str):
    gold_db_diff = json.loads(gold_db_diff) if gold_db_diff.strip() else []
  if not isinstance(db_diff, list):
    db_diff = []
  if not isinstance(gold_db_diff, list):
    gold_db_diff = []

  by_path = {}
  for entry in db_diff:
    by_path.setdefault(tuple(entry['path']), {})['actual'] = entry
  for entry in gold_db_diff:
    by_path.setdefault(tuple(entry['path']), {})['golden'] = entry

  rows = []
  for path in sorted(by_path.keys()):
    pair = by_path[path]
    initial = _lookup_path(initial_db, path)
    golden = (
        _lookup_path(gold_final_db_state, path)
        if gold_final_db_state is not None
        else _MISSING
    )
    actual = _lookup_path(final_db, path)

    if 'golden' in pair and 'actual' in pair:
      category = (
          'match'
          if pair['golden']['d2_content'] == pair['actual']['d2_content']
          else 'diverged'
      )
    elif 'golden' in pair:
      category = 'golden-only'
    else:
      category = 'agent-only'

    a_lines = _value_to_lines(initial)
    b_lines = _value_to_lines(golden)
    c_lines = _value_to_lines(actual)
    absent_a = a_lines is None
    absent_b = b_lines is None
    absent_c = c_lines is None

    aligned = _align_three_way_lines(
        a_lines or [], b_lines or [], c_lines or []
    )
    aligned = _annotate_alignment(
        aligned, absent_a=absent_a, absent_b=absent_b, absent_c=absent_c
    )

    rows.append({
        'path': '.'.join(str(p) for p in path),
        'category': category,
        'aligned': aligned,
        'absent_a': absent_a,
        'absent_b': absent_b,
        'absent_c': absent_c,
        'span': max(1, len(aligned)),
    })
  return rows


@app.route('/db-diff/<sample_id>')
def db_diff_view(sample_id):
  """Render a 3-way diff (initial / golden / actual) for a sample+model."""
  model = request.args.get('model') or ''
  if not model:
    return 'Missing required ?model= parameter.', 400

  data = get_fresh_data()
  meta = data['models_meta'].get(model)
  if not meta:
    return f'Unknown model column: {model}', 404
  sample = data['sample_index'].get(sample_id, {})
  selected = sample.get('models', {}).get(model, {})
  if not selected.get('_result_path'):
    return f'No result file found for {sample_id} in {meta["dir"]}', 404
  try:
    content = _read_selected_result(selected)
  except Exception as e:
    return f'Failed to read result file: {e}', 500

  initial_db = content.get('initial_db_state') or {}
  final_db = content.get('final_db_state') or {}
  gold_final_db_state = content.get('gold_final_db_state')
  db_diff = content.get('db_diff') or '[]'
  gold_db_diff = content.get('gold_db_diff') or '[]'

  rows = _build_three_way_rows(
      initial_db, gold_final_db_state, final_db, db_diff, gold_db_diff
  )
  has_gold_final = gold_final_db_state is not None
  has_gold_diff = bool(
      gold_db_diff and gold_db_diff != '[]' and gold_db_diff != {}
  )

  return render_template(
      'db_diff_3way.html',
      sample_id=sample_id,
      model=model,
      rows=rows,
      has_gold_final=has_gold_final,
      has_gold_diff=has_gold_diff,
  )


@app.route('/assertion-code/<sample_id>')
def assertion_code_view(sample_id):
  """Render the assertion verification code for a sample."""
  line = request.args.get('line', type=int)
  model = request.args.get('model')

  full_data = get_fresh_data()
  csv_summary = full_data.get('csv_summary', {})
  sample_metrics = csv_summary.get(sample_id, {})

  # A model-specific link belongs to the selected run. Without a model,
  # the first available assertion is the default.
  candidates = (
      (sample_metrics.get(model, {}),) if model else sample_metrics.values()
  )
  assertion_code = None
  failing_line = line
  for metrics in candidates:
    code = metrics.get('assertion_code')
    if not code or not code.strip() or code == 'None':
      continue
    assertion_code = code
    if not failing_line and metrics.get('assertion_failing_line'):
      try:
        failing_line = int(float(metrics['assertion_failing_line']))
      except (ValueError, TypeError):
        pass
    break

  if not assertion_code:
    return 'No verification code found for this sample.', 404

  return render_template(
      'assertion_code.html',
      sample_id=sample_id,
      code=assertion_code,
      failing_line=failing_line,
      model=model,
  )


def _termination_display_fields(content, *, source='result_json'):
  """Describe saved termination evidence without changing its scoring meaning.

  Structured dispositions are validated by the same record parser as the
  execution/accounting code. A recorded reason outside the execution taxonomy
  is displayed as `unknown`; diagnostic prose is never promoted to a
  classification.
  """
  raw_disposition = content.get('failure_disposition')
  reason = content.get('termination_reason')
  skip_kind = content.get('skip_kind')
  if raw_disposition is not None:
    disposition = EvaluationDisposition.from_mapping(raw_disposition)
    if disposition is None or skip_kind not in {None, disposition.disposition}:
      return {
          'termination_category': 'unresolved',
          'termination_source': f'{source}:invalid_failure_disposition',
      }
    return {
        'termination_category': disposition.disposition,
        'termination_source': f'{source}:failure_disposition',
    }
  if reason:
    if reason in _SCOREABLE_TERMINATION_REASONS or reason in {
        'setup_infra',
        'transient_infra',
        'security_failure',
        'unresolved',
    }:
      category = reason
    else:
      category = 'unknown'
    return {
        'termination_category': category,
        'termination_source': f'{source}:termination_reason',
    }
  if content.get('skipped'):
    # A skipped row with neither a typed disposition nor a recorded reason.
    # The CSV summary writes such a row for a result file it cannot read.
    return {
        'termination_category': 'untyped_skip',
        'termination_source': f'{source}:untyped_skip',
    }
  return {'termination_category': None, 'termination_source': None}


def load_eval_data(base_dir, summary_frame=None, *, refresh_csv=False):
  """Reads the folder of one run:

  base_dir/
    result_summary.csv
    00000_<task_id>.<run_ts>.json
    00001_<task_id>.<run_ts>.json

  A run is the results of one model, so it is one column, under the name of
  that model.

  `summary_frame` stands in for result_summary.csv when the run has no
  certified summary (see `_load_combined`); the file on disk is then not read
  and the loaded data is not cached.
  """
  cache_path, signature = _summary_cache_info(base_dir)
  certified = None
  nested_inputs = {}
  if summary_frame is None:
    if not refresh_csv:
      cached = _read_cached_summary(cache_path, signature)
      if cached is not None:
        return cached
    certified = certified_viewer_files(base_dir)
    if refresh_csv and (certified is None or REGENERATE_CSV):
      generate_csv(
          _eval_name_of(base_dir), force=REGENERATE_CSV, eval_dir=base_dir
      )
      cache_path, signature = _summary_cache_info(base_dir)
      # A runner may have finished while an unbound summary was regenerating.
      if certified is None:
        certified = certified_viewer_files(base_dir)
    if certified is not None:
      nested_inputs = {
          path: _file_signature(path)
          for _, _, path, _ in certified
          if os.path.dirname(os.path.abspath(path)) != os.path.abspath(base_dir)
      }
  samples_map = {}  # sample_id -> { sample_id, query, models: {} }

  # 1. Load CSV Summary first (for metrics)
  csv_summary = {}  # sample_id -> model -> metrics
  csv_path = os.path.join(base_dir, 'result_summary.csv')

  if summary_frame is not None or os.path.exists(csv_path):
    try:
      # A frame built in memory takes the same path through CSV text as a
      # saved summary, so both are parsed into the same values.
      df = pd.read_csv(
          csv_path
          if summary_frame is None
          else io.StringIO(summary_frame.to_csv(index=False))
      )
      # We need to reconstruct the mapping
      # CSV structure: sample_id, modelA_metric, modelB_metric

      # Identify models from columns
      model_names_map = {}  # csv_model_name -> sanitized_model_name
      for col in df.columns:
        for field in (*_VERDICT_FIELDS, *_STATUS_FIELDS):
          if col.endswith(f'_{field}'):
            raw_name = col.removesuffix(f'_{field}')
            model_names_map[raw_name] = raw_name.replace('/', '_')
            break

      for _, row in df.iterrows():
        sid = row['sample_id']
        if isinstance(sid, str):
          sid = clean_sample_id(sid)

        if sid not in csv_summary:
          csv_summary[sid] = {}

        for raw_m, sanitized_m in model_names_map.items():
          m = sanitized_m  # Use sanitized name as key for consistency with directory names

          # Extract all known metrics
          metrics = {}

          # Check skipped status
          skipped_col = f'{raw_m}_skipped'
          if skipped_col in df.columns:
            val = row[skipped_col]
            metrics['skipped'] = (not pd.isna(val)) and str(
                val
            ).lower() == 'true'
          else:
            metrics['skipped'] = False

          reason_col = f'{raw_m}_skip_reason'
          if reason_col in df.columns:
            val = row[reason_col]
            metrics['skip_reason'] = None if pd.isna(val) else str(val)
          else:
            metrics['skip_reason'] = None

          term_col = f'{raw_m}_termination_reason'
          if term_col in df.columns:
            val = row[term_col]
            metrics['termination_reason'] = None if pd.isna(val) else str(val)
          else:
            metrics['termination_reason'] = None

          for metric_suffix in _VERDICT_FIELDS:
            col = f'{raw_m}_{metric_suffix}'
            if col in df.columns:
              # Convert to JS-friendly bool or null
              val = row[col]
              if pd.isna(val):
                val = None
              else:
                val = str(val).lower() == 'true'
              metrics[metric_suffix] = val

          for field in _STATUS_FIELDS:
            val = row.get(f'{raw_m}_{field}')
            if pd.notna(val):
              metrics[field] = str(val).lower()

          # Extract result strings
          for result_suffix in [
              'skip_kind',
              'termination_error',
              'failure_disposition',
              'unresolved_failure',
              'verifier_dblevel_output_text',
              'verifier_dblevel_error',
              'verifier_dblevel_votes',
              'verifier_final_response_output_text',
              'verifier_final_response_error',
              'verifier_final_response_votes',
              'verifier_instruction_output_text',
              'verifier_instruction_error',
              'verifier_instruction_votes',
              'final_assertion_errors',
              'setup_errors',
              'assertion_code',
              'assertion_failing_line',
              # Scorer provenance: scoring stamps verifier_model /
              # user_simulator_model / scored_at.
              'verifier_model',
              'user_simulator_model',
              'scored_at',
              'reference_response',
          ]:
            col = f'{raw_m}_{result_suffix}'
            if col in df.columns:
              val = row[col]
              if pd.isna(val):
                val = None
              else:
                val = str(val)
              metrics[result_suffix] = val

          for field in ('failure_disposition', 'unresolved_failure'):
            if metrics.get(field):
              try:
                metrics[field] = json.loads(metrics[field])
              except (TypeError, ValueError):
                # Preserve invalid evidence for inspection; never infer a
                # trusted disposition from the accompanying diagnostic text.
                pass
          metrics.update(_termination_display_fields(metrics, source='csv'))

          csv_summary[sid][m] = metrics
    except Exception as e:
      if certified is not None:
        raise
      print(f'Error loading CSV: {e}')

  # 2. Read the result files of the run
  if not os.path.isdir(base_dir):
    raise ValueError(f'Directory not found: {base_dir}')
  # A certified summary binds exact artifact versions. In an unbound
  # archive or a live run, latest_results_in_dir selects the newest attempt.
  result_files = (
      certified
      if certified is not None
      else (
          (sid, None, path, None)
          for sid, path in latest_results_in_dir(base_dir).items()
      )
  )
  summaries = []
  for view_sample_id, bound_model, fpath, digest in sorted(result_files):
    try:
      content = _read_result_summary(fpath, digest)
      if certified is not None and (
          content.get('sample_id') != view_sample_id
          or content.get('model_name') != bound_model
      ):
        raise RuntimeError('declared result artifact identity does not match')
      summaries.append((view_sample_id, fpath, content, None))
    except Exception as e:
      if certified is not None:
        raise
      print(f'ERROR: Corrupted JSON in file: {fpath} - {e}')
      summaries.append((view_sample_id, fpath, None, e))
  # The column of the run: the model that its result files name. A file that
  # cannot be read is a result of the same model.
  default_model_name = next(
      (
          content['model_name']
          for _, _, content, _ in summaries
          if content and content.get('model_name')
      ),
      'unknown_model',
  )

  for view_sample_id, fpath, content, read_error in summaries:
    model_name = (content or {}).get('model_name') or default_model_name
    try:
      if content is None:
        sample_id = view_sample_id
        if sample_id not in samples_map:
          samples_map[sample_id] = {
              'sample_id': sample_id,
              'query': None,
              'models': {},
              'tool_apis': set(),
              'tool_api_model_counts': {},
          }
        samples_map[sample_id]['models'][model_name] = {
            'logs': [],
            'initial_db': None,
            'final_db': None,
            'success': False,
            'skipped': True,
            'skip_reason': f'Corrupted JSON: {read_error}',
        }
        continue

      # Sample id from the filename, with any per-run timestamp suffix
      # already stripped by latest_results_in_dir.
      sample_id = view_sample_id

      # Resolve used services from the tool names in the trajectory.
      service_names = content.get('available_services') or []
      environment = normalize_task(
          {'environment_config': content.get('environment_config', {})}
      )['environment_config']
      service_records = environment.get('available_services', [])
      service_names = [name.lower() for name in service_names if name] or [
          record['connector'].lower()
          for record in service_records
          if record.get('connector')
      ]
      known_services = set(service_names)

      # Collect tool call names from logs
      called_tool_names = set()
      for log_entry in content.get('trajectory', []):
        if isinstance(log_entry, dict):
          data = log_entry.get('data', log_entry)
          for tc in data.get('tool_calls', []):
            name = tc.get('name', '')
            if name:
              called_tool_names.add(name.lower())

      # Match tool names against service prefixes.
      if called_tool_names and known_services:
        tool_apis = sorted(
            api
            for api in known_services
            if any(name.startswith(api + '_') for name in called_tool_names)
        )
      elif called_tool_names:
        # No known API list; deduce prefixes from tool call names
        tool_apis = sorted(
            set(
                name.rsplit('_', 1)[0]
                for name in called_tool_names
                if '_' in name
            )
        )
      else:
        tool_apis = []

      is_multiturn = bool(content.get('multiturn_info'))
      # An instruction-following sample carries developer instructions the
      # model is expected to obey (the structured chunks rendered in the
      # popup); mirror is_multiturn's truthiness test on the source field.
      has_instructions = bool(content.get('developer_instructions'))

      if sample_id not in samples_map:
        samples_map[sample_id] = {
            'sample_id': sample_id,
            **{field: content.get(field) for field in _TASK_TEXT_FIELDS},
            'models': {},
            'tool_apis': set(tool_apis),
            'tool_api_model_counts': {},
            'is_multiturn': is_multiturn,
            'has_instructions': has_instructions,
        }
      else:
        for field in _TASK_TEXT_FIELDS:
          if not samples_map[sample_id].get(field):
            samples_map[sample_id][field] = content.get(field)
        # Union tool_apis across models
        samples_map[sample_id]['tool_apis'].update(tool_apis)
        # Set multiturn if any model file indicates it
        if is_multiturn:
          samples_map[sample_id]['is_multiturn'] = True
        # Set instruction-following if any model file indicates it
        if has_instructions:
          samples_map[sample_id]['has_instructions'] = True

      # Track per-tool model counts
      for api in tool_apis:
        counts = samples_map[sample_id]['tool_api_model_counts']
        counts[api] = counts.get(api, 0) + 1

      # Check execution success from JSON
      # Sometimes logs are inside a list or dict
      logs = content.get('trajectory', [])
      root_verdict = content.get('final_assertion_verdict')
      success = root_verdict if isinstance(root_verdict, bool) else None
      # The engine records the number of agent turns. Counting `human`
      # entries instead gives one too many for a multi-turn case, whose
      # trajectory ends with the empty entry of the finished dialogue, so
      # the count is only the fallback for a record without the number.
      number_of_turns = content.get('number_of_turns')
      if isinstance(number_of_turns, bool) or not isinstance(
          number_of_turns, int
      ):
        number_of_turns = (
            sum(
                1
                for e in logs
                if isinstance(e, dict) and e.get('type') == 'human'
            )
            if isinstance(logs, list)
            else 0
        )

      trailer = _trajectory_summary(logs)
      assertion_passed = trailer.get('final_assertion_passed')
      if isinstance(assertion_passed, bool):
        success = assertion_passed

      model_entry = {
          '_result_path': os.path.abspath(fpath),
          '_tool_call_results': trailer.get('tool_call_results', []),
          '_verbosity': {
              'total_chars': sum(
                  e.get('_chars', 0)
                  for e in logs
                  if isinstance(e, dict) and e.get('type') == 'ai'
              ),
              'num_responses': sum(
                  1
                  for e in logs
                  if isinstance(e, dict) and e.get('type') == 'ai'
              ),
          },
          'success': success,
          'time_taken': trailer.get('time_taken'),
          'number_of_turns': number_of_turns,
          'number_of_steps': content.get('number_of_steps'),
          'number_of_model_calls': content.get('number_of_model_calls'),
          'number_of_tool_calls': content.get('number_of_tool_calls'),
          'skipped': content.get('skipped', False),
          'skip_reason': content.get('skip_reason'),
          'skip_kind': content.get('skip_kind'),
          'failure_disposition': content.get('failure_disposition'),
          'unresolved_failure': content.get('unresolved_failure'),
          'termination_error': content.get('termination_error'),
          # Authoritative termination reason recorded by the execution
          # engine.
          'termination_reason': content.get('termination_reason'),
          'tool_apis': tool_apis,
          'available_services': service_names,
      }

      if certified is not None:
        model_entry['_result_sha256'] = content['_result_sha256']
      model_entry.update(_termination_display_fields(content))

      samples_map[sample_id]['models'][model_name] = model_entry

      # A direct result load or an older CSV may lack the score columns.
      # Read only values the result actually contains: legacy records have
      # no dimension plan, and pending records have no verifier verdicts.
      per_model = csv_summary.setdefault(sample_id, {})
      if (
          model_name not in per_model
          and model_name.replace('/', '_') in per_model
      ):
        per_model[model_name] = per_model.pop(model_name.replace('/', '_'))
      slot = per_model.setdefault(model_name, {})
      if certified is None:
        for field in _VERDICT_FIELDS:
          if slot.get(field) is None and content.get(field) is not None:
            slot[field] = str(content[field]).lower() == 'true'
        plan = content.get(VERIFIER_DIMENSION_STATUS)
        if isinstance(plan, dict):
          for dim in VERIFIER_DIMS:
            if plan.get(dim) is not None:
              slot.setdefault(f'verifier_{dim}_status', str(plan[dim]).lower())
      for field in ('setup_errors', *_VERIFIER_ERROR_FIELDS):
        if slot.get(field) is None and content.get(field) is not None:
          slot[field] = str(content[field])

      # Attach the structured `developer_instructions` list (chunks with
      # their rubrics) onto csv_summary, bypassing the CSV's repr-encoding
      # so the React popup can render it natively.
      di = content.get('developer_instructions')
      if di:
        slot['developer_instructions'] = di

      # Attach the structured per-pass verifier votes (majority-voting
      # scoring) natively as well — the CSV only carries the flat "2/3"
      # tallies; the popup renders each pass's verdict + rationale from
      # this list. verifier_<dim>_majority_vote_verdict_representer identifies the canonical
      # rationale.
      votes = content.get('verifier_votes')
      if isinstance(votes, list) and votes:
        slot['verifier_votes'] = votes
        for dim in VERIFIER_DIMS:
          representer = content.get(
              f'verifier_{dim}_majority_vote_verdict_representer'
          )
          if representer is not None:
            slot[f'verifier_{dim}_majority_vote_verdict_representer'] = (
                representer
            )

    except Exception as e:
      if certified is not None:
        raise
      print(f'Failed to process {fpath}: {e}')

  # Convert tool_apis sets to sorted lists for JSON serialization
  for s in samples_map.values():
    s['tool_apis'] = sorted(s.get('tool_apis', set()))

  data = {
      'samples': sorted(samples_map.values(), key=lambda s: s['sample_id']),
      'csv_summary': csv_summary,
      'certified': certified is not None,
      'nested_inputs': nested_inputs,
  }
  if certified is not None and (
      _summary_cache_info(base_dir)[1] != signature
      or not _bound_inputs_unchanged(data)
  ):
    raise RuntimeError('certified snapshot changed while loading')
  if summary_frame is None:
    _write_cached_summary(cache_path, signature, data)
  data['source_signature'] = signature
  return data


# What the outcome report says of a case that the run has not finished: the
# run is still going, or it was interrupted. Such a case has no result file
# and is not an error.
_NOT_RUN_REASONS = frozenset({
    'evaluation_in_progress',
    'evaluation_interrupted',
    'evaluation_interrupted_cleanup_failed',
})


def _incomplete_run_notice(base_dir, blocked, data):
  """Describe a run without a certified summary and show its missing cases.

  `blocked` is the AggregateBlockedError of the run's latest outcome report.
  A case that report lists but that has no result file is added to `data`, so
  that it is counted and visible instead of absent: as a case the run has not
  finished when the report says so (`not_run` holds the report's reason), and
  as an error entry otherwise.
  Returns what the report says about the run, for the page and the log.
  """
  report = blocked.report if isinstance(blocked.report, dict) else {}
  by_id = {sample['sample_id']: sample for sample in data['samples']}
  missing = []
  not_run = 0
  for case in report.get('cases') or []:
    if not isinstance(case, dict):
      continue
    sample_id = case.get('sample_id')
    model_dir = case.get('model_dir')
    if not isinstance(sample_id, str) or not isinstance(model_dir, str):
      continue
    if model_dir in by_id.get(sample_id, {}).get('models', {}):
      continue
    category = case.get('category')
    reason = case.get('reason')
    sample = by_id.get(sample_id)
    if sample is None:
      sample = by_id[sample_id] = {
          'sample_id': sample_id,
          'query': None,
          'models': {},
          'tool_apis': [],
          'tool_api_model_counts': {},
      }
      data['samples'].append(sample)
    entry = {
        'logs': [],
        'initial_db': None,
        'final_db': None,
        'success': False,
    }
    if reason in _NOT_RUN_REASONS:
      entry.update({'skipped': False, 'not_run': reason})
      not_run += 1
    else:
      recorded = ', '.join(str(value) for value in (category, reason) if value)
      entry.update({
          'skipped': True,
          'skip_reason': (
              'No result file was written for this case'
              + (f' (outcome report: {recorded})' if recorded else '')
          ),
      })
    sample['models'][model_dir] = entry
    missing.append({'sample_id': sample_id, 'model_dir': model_dir})
  data['samples'].sort(key=lambda sample: sample['sample_id'])
  notice = {
      'outcome_report': blocked.report_name,
      'attempted': report.get('attempted'),
      'scored': report.get('scored'),
      'cases_without_result_file': missing,
      'cases_not_run': not_run,
  }
  print(
      f'[incomplete run] {_eval_name_of(base_dir)}:'
      f" {notice['scored']} of {notice['attempted']} cases scored"
      f' ({blocked.report_name}); {len(missing)} without a result file,'
      f' {not_run} of them not finished by the run.'
      ' Showing the result files that exist; no summary was written.'
  )
  return notice


def main():
  parser = argparse.ArgumentParser(
      description='Serve MultiVerse Evaluation Results'
  )
  parser.add_argument(
      'evaluations',
      nargs='+',
      metavar='EVAL',
      help=(
          'Evaluation names under the results directory, or paths of results'
          ' directories. The name or the path of an evaluation of the released'
          ' dataset (e.g. "inkling-2-mini") stands for the runs of its task'
          ' settings; one of them is named with its setting (e.g.'
          ' "inkling-2-mini/ST"). Name'
          ' several, separated by spaces, to view them side by side (e.g.'
          ' "run-a run-b").'
      ),
  )
  parser.add_argument('--port', type=int, default=5000, help='Port to serve on')
  parser.add_argument(
      '--host',
      default='127.0.0.1',
      help=(
          'Address to listen on. The default is reachable from this machine'
          ' only; use 0.0.0.0 to serve other machines.'
      ),
  )
  parser.add_argument(
      '--await_runs',
      action='store_true',
      help=(
          'Serve also when none of the named runs has started.'
          ' `multiverse eval` starts the viewer of its evaluation this way,'
          ' before the first result exists.'
      ),
  )
  parser.add_argument(
      '--debug_load',
      action='store_true',
      help='Debug data loading without starting server',
  )
  parser.add_argument(
      '--regenerate',
      action='store_true',
      help=(
          "Force-regenerate each eval's result_summary.csv even if it is"
          ' already up to date (ignores the mtime-based skip).'
      ),
  )
  parser.add_argument(
      '--output',
      default=None,
      help=(
          'Output folder whose results/ holds the evaluations. Default:'
          ' output/ in the repository.'
      ),
  )
  args = parser.parse_args()
  if args.output:
    config.set_output_dir(args.output, create=False)

  global EVAL_DIRS, REGENERATE_CSV
  REGENERATE_CSV = args.regenerate
  resolved = []
  for name in args.evaluations:
    name = name.strip()
    if not name:
      continue
    resolved.append(
        resolve_evaluation_dir(
            name,
            config.RESULTS_DIR,
            output_selected=bool(args.output),
            await_runs=args.await_runs,
        )
    )
  # The name or the path of a group of runs stands for its task settings.
  resolved = _expand_groups(resolved)

  if not resolved:
    print('Error: no evaluation names or paths provided.')
    sys.exit(1)
  # A run that has not started yet may be named next to runs that have: it is
  # shown as not started and loaded when its folder has content. With no
  # started run there is nothing to show, and a wrong name is the likely cause.
  waiting = [base_dir for base_dir in resolved if not _run_started(base_dir)]
  # Each argument is one evaluation. Names joined by commas are read as one
  # name, which matches no folder.
  comma_note = (
      'A name with a comma is read as one evaluation. Separate several'
      ' evaluations with spaces.'
      if any(',' in base_dir for base_dir in waiting)
      else None
  )
  if len(waiting) == len(resolved) and not args.await_runs:
    for base_dir in waiting:
      print(f'Error: Directory not found or empty at {base_dir}')
    print(comma_note or 'Please provide a valid path or evaluation name.')
    sys.exit(1)
  for base_dir in waiting:
    print(
        f'Not started yet: {base_dir} has no results. It is shown as a run'
        ' that has not started and is loaded when the run starts.'
    )
  if comma_note:
    print(comma_note)
  EVAL_DIRS = resolved

  if args.debug_load:
    print(f'Debugging data loading from: {", ".join(EVAL_DIRS)}')
    data = _load_combined()
    print(f"Successfully loaded {len(data['samples'])} samples.")
    print(
        f"Columns: {len(data['models_meta'])} across {len(EVAL_DIRS)} eval(s)."
    )

    print('Attempting JSON serialization to check for validity and size...')
    try:
      # Use default=str to handle non-serializable types gracefully if possible,
      # but we want to know if there's an error.
      json_str = json.dumps(data)
      print(
          'Serialization successful. Payload size:'
          f' {len(json_str)/1024/1024:.2f} MB'
      )
    except Exception as e:
      print(f'Serialization FAILED: {e}')
      print(
          "Tip: If the error is 'Object of type ... is not JSON serializable',"
          ' check your data loading logic.'
      )
    sys.exit(0)

  print(f'Serving results from: {", ".join(EVAL_DIRS)}')
  print(f'Open http://localhost:{args.port} in your browser')

  # No reloader/debugger: this is a read-only result viewer. The reloader
  # would restart the process (wiping the in-memory `_data_cache`) on any .py
  # change in the project tree — e.g. while editing in an IDE — making every
  # re-access regenerate from scratch. `threaded=True` keeps the heavy first
  # load from blocking other requests. Set MULTIVERSE_VIEW_DEBUG=1 to opt back in.
  debug = os.environ.get('MULTIVERSE_VIEW_DEBUG') == '1'
  app.run(
      host=args.host,
      port=args.port,
      debug=debug,
      use_reloader=debug,
      threaded=True,
  )


if __name__ == '__main__':
  main()
