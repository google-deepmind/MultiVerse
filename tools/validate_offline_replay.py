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

"""Offline fixture/gold replay or saved-state assertion comparison.

Run in a fresh --network none container with the unmodified archived API mounted
read-only. Writes evidence only; never updates datasets or recorded scores.
"""

import argparse
import ast
import contextlib
import copy
import gzip
import importlib
import io
import json
import os
from pathlib import Path
import sys
import traceback

# The documented container mounts this script at /runner.py; its installed
# benchmark package lives under /content. Local direct invocation uses the repo.
for root in (Path(__file__).resolve().parent.parent, Path('/content')):
  if (root / 'multiverse').is_dir() and str(root) not in sys.path:
    sys.path.insert(0, str(root))

from multiverse_cli.release import get_api_version
from multiverse_cli.release import normalize_api_version
from multiverse_cli.release import validate_image_api_identity

from multiverse.schema.task_schema import normalize_task


def no_external_operations(event, args):
  if event in {
      'socket.connect',
      'socket.getaddrinfo',
      'subprocess.Popen',
      'os.system',
      'os.exec',
      'os.posix_spawn',
  }:
    raise RuntimeError(f'External operation disabled: {event}')


def snapshot(modules):
  state = {}
  for name, module in modules.items():
    db = module.SimulationEngine.db.DB
    state[name] = db if isinstance(db, dict) else db.get_db_state()
  return copy.deepcopy(state)


def restore(modules, state):
  for name, module in modules.items():
    db = module.SimulationEngine.db.DB
    if not all(
        callable(getattr(db, method, None)) for method in ('clear', 'update')
    ):
      raise TypeError(f'Saved-state comparison requires a dict-like DB: {name}')
    db.clear()
    db.update(copy.deepcopy(state[name]))
  if snapshot(modules) != state:
    raise ValueError('Saved final-state restoration changed its contents')


def numeric_arguments(value):
  if isinstance(value, float) and value.is_integer():
    return int(value)
  if isinstance(value, dict):
    return {k: numeric_arguments(v) for k, v in value.items()}
  if isinstance(value, list):
    return [numeric_arguments(v) for v in value]
  return value


def differences(before, after, path=()):
  if isinstance(before, dict) and isinstance(after, dict):
    result = []
    for key in sorted(before.keys() | after.keys()):
      if key not in before:
        result.append({
            'path': [*path, key],
            'd1_content': '<MISSING_IN_D1>',
            'd2_content': after[key],
        })
      elif key not in after:
        result.append({
            'path': [*path, key],
            'd1_content': before[key],
            'd2_content': '<MISSING_IN_D2>',
        })
      else:
        result.extend(differences(before[key], after[key], (*path, key)))
    return result
  return (
      []
      if before == after
      else [{'path': list(path), 'd1_content': before, 'd2_content': after}]
  )


def assertion(code, modules):
  before = snapshot(modules)
  logs = io.StringIO()
  try:
    with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
      exec(compile(code, '<assertions>', 'exec'), {})
    result = {'outcome': True}
  except Exception as error:
    result = {
        'outcome': False,
        'exception': type(error).__name__,
        'error': str(error),
        'traceback': traceback.format_exc(),
    }
  result['state_unchanged'] = snapshot(modules) == before
  result['stdout_stderr'] = logs.getvalue()
  return result


def resolve_call(name, modules):
  """Resolve either spelling against declared connectors' public tool maps."""
  matches = []
  for service, module in modules.items():
    registry = vars(module).get('_function_map')
    if registry is None:
      registry = vars(module).get('__all__', ())
    for function in registry:
      if name in (f'{service}.{function}', f'{service}_{function}'):
        matches.append((service, function))
  if len(matches) != 1:
    reason = 'ambiguous' if matches else 'unknown or undeclared'
    raise ValueError(f'Gold tool is {reason}: {name}')
  service, function = matches[0]
  if not callable(getattr(modules[service], function, None)):
    raise ValueError(f'Gold tool is not callable: {name}')
  return service, function


def execute_code(source, namespace, filename):
  """Run a notebook-style cell, retaining bindings and its last expression."""
  tree = ast.parse(source, filename=filename)
  if not tree.body:
    raise ValueError('Gold code has no executable statements')
  if tree.body and isinstance(tree.body[-1], ast.Expr):
    expression = tree.body.pop().value
    exec(compile(tree, filename, 'exec'), namespace)
    return eval(
        compile(ast.Expression(expression), filename, 'eval'), namespace
    )
  exec(compile(tree, filename, 'exec'), namespace)
  return None


def replay_gold(gold_trajectory, modules):
  """Replay both gold step formats without modifying the source gold trajectory.

  Structural errors are rejected before any call runs. Execution errors are
  recorded separately from assertion outcomes, including invalid Python in a
  source gold. Code cells share bindings as they do in the authoring notebook.
  """
  gold_trajectory = copy.deepcopy(gold_trajectory)
  steps = gold_trajectory.get('steps', [])
  executable = []
  for index, step in enumerate(steps):
    if 'function_call' in step and 'code' in step:
      raise ValueError(f'Gold step {index} has two executable formats')
    if 'function_call' in step:
      call = step['function_call']
      target = resolve_call(call['name'], modules)
      response = (
          steps[index + 1].get('function_call_response')
          if index + 1 < len(steps)
          else None
      )
      if not response or response.get('name') != call['name']:
        raise ValueError(
            f'Gold call at step {index} lacks its matching recorded response'
        )
      if not isinstance(call.get('arguments', {}), dict):
        raise ValueError(f'Gold call at step {index} has invalid arguments')
      executable.append((index, 'function_call', target))
    elif 'code' in step:
      source = (
          step['code'].get('code') if isinstance(step['code'], dict) else None
      )
      if not isinstance(source, str) or not source.strip():
        raise ValueError(f'Gold code at step {index} is empty or invalid')
      executable.append((index, 'code', None))
  if not executable:
    raise ValueError('Gold gold_trajectory has no executable steps')

  namespace = {'__name__': '__gold_replay__', **modules}
  calls = []
  for index, kind, target in executable:
    step = steps[index]
    rec = {'step_index': index, 'kind': kind}
    if kind == 'function_call':
      call = step['function_call']
      kwargs = numeric_arguments(call.get('arguments', {}))
      rec.update(name=call['name'], arguments=copy.deepcopy(kwargs))
    else:
      rec['code'] = step['code']['code']
    logs = io.StringIO()
    try:
      with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
        if kind == 'function_call':
          service, function = target
          result = getattr(modules[service], function)(**kwargs)
        else:
          result = execute_code(rec['code'], namespace, f'<gold-step-{index}>')
      rec.update(status='returned', result=copy.deepcopy(result))
    except Exception as error:
      result = {'error': str(error), 'exception_type': type(error).__name__}
      rec.update(
          status='exception', result=result, traceback=traceback.format_exc()
      )
    rec['stdout_stderr'] = logs.getvalue()
    if kind == 'function_call':
      steps[index + 1]['function_call_response']['arguments'] = {
          'result': rec['result']
      }
    else:
      step['code']['code_output'] = json.dumps(
          {
              'status': rec['status'],
              'result': rec['result'],
              'stdout_stderr': rec['stdout_stderr'],
          },
          ensure_ascii=False,
      )
    calls.append(rec)
  if not calls or len(calls) != len(executable):
    raise RuntimeError('Gold replay did not execute every executable step')
  errors = [rec['step_index'] for rec in calls if rec['status'] == 'exception']
  return {
      'calls': calls,
      'gold_trajectory': gold_trajectory,
      'gold_replay': {
          'status': 'completed_with_errors' if errors else 'completed',
          'executable_steps': len(executable),
          'executed_steps': len(calls),
          'function_call_steps': sum(
              rec['kind'] == 'function_call' for rec in calls
          ),
          'code_steps': sum(rec['kind'] == 'code' for rec in calls),
          'error_steps': errors,
      },
  }


def main():
  parser = argparse.ArgumentParser()
  parser.add_argument('mode', choices=['gold', 'assertions'])
  parser.add_argument('input', type=Path)
  parser.add_argument('output', type=Path)
  parser.add_argument('--start', type=int, default=0)
  parser.add_argument('--stop', type=int)
  parser.add_argument('--api_version', type=normalize_api_version)
  args = parser.parse_args()
  if os.environ.get('DATA_REPAIR_OFFLINE') != '1':
    raise RuntimeError('Requires the isolated offline container launcher')
  api_version = get_api_version(args.api_version)
  validate_image_api_identity(api_version, image_environment=os.environ)
  sys.addaudithook(no_external_operations)
  raw = args.input.read_bytes()
  payload = json.loads(
      gzip.decompress(raw) if args.input.suffix == '.gz' else raw
  )
  task = normalize_task(payload['task'])
  initialization = task['environment_config']['initialization']['setup_code']
  log = io.StringIO()
  with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
    exec(compile(initialization, '<initialization>', 'exec'), {})
    modules = {
        item['connector'].lower(): importlib.import_module(
            item['connector'].lower()
        )
        for item in task['environment_config']['available_services']
    }
  output = {
      'task_id': task['task_id'],
      'api_version': api_version,
      'provider_calls': 0,
      'network_disabled': True,
      'initialization_code': initialization,
      'initialization_succeeded': True,
      'initialization_log': log.getvalue(),
  }
  new_code = task['verification']['assertion_code']
  if args.mode == 'gold':
    before = snapshot(modules)
    replay = replay_gold(task['gold_trajectories'][0], modules)
    after = snapshot(modules)
    check = assertion(new_code, modules)
    output.update(replay)
    output.update(
        gold_db_diff=differences(before, after),
        initial_state=before,
        final_state=after,
        assertion=check,
        assertion_outcome=check['outcome'],
    )
  else:
    compared = []
    for record in payload['records'][args.start : args.stop]:
      state = record['final_db_state']
      restore(modules, state)
      old = assertion(record['assertion_code'], modules)
      restore(modules, state)
      new = assertion(new_code, modules)
      compared.append(
          {
              k: v
              for k, v in record.items()
              if k not in {'final_db_state', 'assertion_code'}
          }
          | {'old_assertion': old, 'new_assertion': new}
      )
      with args.output.with_suffix('.jsonl').open('a') as stream:
        stream.write(json.dumps(compared[-1]) + '\n')
      print(
          json.dumps({
              'task': task['task_id'],
              'model': record['model'],
              'setup': record['setup'],
              'old': old['outcome'],
              'new': new['outcome'],
          }),
          flush=True,
      )
    output['comparisons'] = compared
  with args.output.open('x') as stream:
    json.dump(output, stream, indent=2, ensure_ascii=False)
    stream.write('\n')
  print(
      json.dumps({
          'task_id': output['task_id'],
          'mode': args.mode,
          'gold_replay': output.get('gold_replay'),
          'assertion_outcome': output.get('assertion_outcome'),
          'comparisons': len(output.get('comparisons', [])),
      }),
      flush=True,
  )


if __name__ == '__main__':
  main()
