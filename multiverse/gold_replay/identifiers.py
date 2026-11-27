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

"""Typed ID repair for Gridwell files, device cards and list items.

Other connectors retain the baseline matcher. Initial-state protection remains
global. No task IDs or fixture values are special-cased; ambiguity fails closed.
"""

import copy
import json

_FILE_PREFIXES = (
    'gridwell_drive_',
    'gridwell_docs_',
    'gridwell_slides_',
    'gridwell_sheets_',
)
_DRIVE_PREFIX = 'gridwell_drive_'


def canonical(value):
  return json.dumps(
      value, ensure_ascii=False, sort_keys=True, separators=(',', ':')
  )


def account(call):
  return str(call.arguments.get('userId', 'me'))


def file_domain(call):
  # The four file services share one ID domain per account.
  return 'gridwell.file:' + account(call)


def parent_file(call, ledger, result=None):
  ids = (
      'presentationId',
      'documentId',
      'spreadsheetId',
      'spreadsheet_id',
      'fileId',
      'file_id',
  )
  value = next((call.arguments[k] for k in ids if k in call.arguments), None)
  if value is None and isinstance(result, dict):
    value = next((result[k] for k in ids if k in result), None)
  return ledger.typed_bindings.get(file_domain(call), {}).get(value, value)


def commit(call, ledger, domain, old, new, path):
  from multiverse.gold_replay import engine as gold

  if old == new:
    return
  if not isinstance(old, str) or not isinstance(new, str):
    raise gold._fail(
        'typed_identifier_shape', f'{call.name}: non-string ID at {path}'
    )
  if not ledger.guard_armed or old in ledger.protected_values:
    ledger.refuse(
        path,
        old,
        new,
        'initial_state_value' if ledger.guard_armed else 'guard_disarmed',
        f'Global initial-state protection blocks {domain} {old!r} -> {new!r}',
    )
    raise gold._fail(
        'typed_identifier_protected',
        f'Cannot bind protected/disarmed {domain} at {path}',
    )
  bindings = ledger.typed_bindings.setdefault(domain, {})
  if old in bindings and bindings[old] != new:
    raise gold._fail(
        'typed_identifier_ambiguous',
        f'Conflicting {domain} targets for {old!r}',
    )
  if old not in bindings:
    if (
        sum(map(len, ledger.typed_bindings.values()))
        >= gold._MAX_IDENTIFIER_BINDINGS
    ):
      raise gold._fail('typed_identifier_cap', 'Typed ID binding cap reached')
    bindings[old] = new
    ledger.typed_binding_records.append(
        dict(
            call=call.tool_call_id,
            name=call.name,
            domain=domain,
            path=path,
            recorded=old,
            live=new,
            initial_guard_armed=True,
            method='same_typed_field'
            if not domain.startswith('notes.item:')
            else 'parent_scoped_unique_full_nonid_record',
        )
    )


def learn_notes(call, old, live, ledger):
  from multiverse.gold_replay import engine as gold

  if not isinstance(old, dict) or not isinstance(live, dict):
    return
  left, right = old.get('lists'), live.get('lists')
  if not isinstance(left, list) or not isinstance(right, list):
    return
  old_lists, new_lists = {x['id']: x for x in left}, {x['id']: x for x in right}
  if (
      len(old_lists) != len(left)
      or len(new_lists) != len(right)
      or old_lists.keys() != new_lists.keys()
  ):
    raise gold._fail(
        'typed_identifier_ambiguous', 'List parents do not uniquely align'
    )
  staged = []
  for parent, before in old_lists.items():
    after = new_lists[parent]
    a, b = before.get('items', {}), after.get('items', {})
    if canonical(
        {k: v for k, v in before.items() if k != 'items'}
    ) != canonical({k: v for k, v in after.items() if k != 'items'}):
      raise gold._fail(
          'gold_list_result_diverged', f'List metadata changed under {parent}'
      )
    if not isinstance(a, dict) or not isinstance(b, dict) or len(a) != len(b):
      raise gold._fail(
          'gold_list_result_diverged',
          f'List item cardinality changed under {parent}',
      )
    for items in (a, b):
      if any(
          not isinstance(v, dict) or v.get('id') != k for k, v in items.items()
      ):
        raise gold._fail(
            'typed_identifier_shape', f'Item key/id mismatch under {parent}'
        )
    for key in a.keys() & b.keys():
      if canonical(a[key]) != canonical(b[key]):
        raise gold._fail(
            'gold_list_result_diverged',
            f'Existing item changed under {parent}/{key}',
        )
    unmatched_old, unmatched_new = a.keys() - b.keys(), b.keys() - a.keys()
    used = set()
    for key in sorted(unmatched_old):
      fingerprint = canonical({k: v for k, v in a[key].items() if k != 'id'})
      candidates = [
          k
          for k in unmatched_new
          if canonical({f: v for f, v in b[k].items() if f != 'id'})
          == fingerprint
      ]
      if len(candidates) != 1 or candidates[0] in used:
        raise gold._fail(
            'typed_identifier_ambiguous',
            f'No unique item match under {parent}/{key}',
        )
      used.add(candidates[0])
      staged.append((
          'notes.item:' + str(parent),
          key,
          candidates[0],
          f'lists[{parent}].items[{key}].id',
      ))
    if used != unmatched_new:
      raise gold._fail(
          'typed_identifier_ambiguous',
          f'Unmatched live list items under {parent}',
      )
  # Full records, timestamps and parent metadata were compared before commits.
  for domain, a, b, path in staged:
    commit(call, ledger, domain, a, b, path)


def learn_call(call, result, ledger):
  from multiverse.gold_replay import engine as gold

  old = gold._parse_recorded_response(call.recorded_response)
  if call.name == 'notes_and_lists_add_to_list':
    learn_notes(call, old, result, ledger)
    return
  if call.name == 'notes_and_lists_delete_list_item':
    return
  if not call.name.startswith(_FILE_PREFIXES + ('device_setting_',)):
    gold.learn_identifier_bindings(call.recorded_response, result, ledger)
    return
  old_blob, new_blob = repr(old), repr(result)
  parent = parent_file(call, ledger, result)

  def walk(a, b, key='', path=''):
    if isinstance(a, dict) and isinstance(b, dict):
      for k in a.keys() & b.keys():
        walk(a[k], b[k], k, f'{path}.{k}' if path else k)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
      if key == 'files' and all(
          isinstance(x, dict) and 'id' in x for x in a + b
      ):
        for x in a:
          same = [y for y in b if x['id'] == y['id']]
          matches = same or [
              y
              for y in b
              if canonical({k: v for k, v in x.items() if k != 'id'})
              == canonical({k: v for k, v in y.items() if k != 'id'})
          ]
          if len(matches) != 1:
            raise gold._fail(
                'typed_identifier_ambiguous',
                'Drive file list has no unique full-record match',
            )
          walk(x, matches[0], key, path + '[]')
      else:
        for i, (x, y) in enumerate(zip(a, b)):
          walk(x, y, key, f'{path}[{i}]')
    elif isinstance(a, str) and isinstance(b, str) and a != b:
      if not gold._looks_like_identifier(
          key, a
      ) or not gold._looks_like_identifier(key, b):
        return
      domain = None
      if call.name.startswith('device_setting_') and key == 'card_id':
        domain = 'device.card:' + str(
            call.arguments.get('setting_type', 'default')
        )
      elif key in ('revisionId', 'revision_id'):
        domain = 'gridwell.revision:' + str(parent)
      elif key in (
          'presentationId',
          'documentId',
          'spreadsheetId',
          'spreadsheet_id',
          'fileId',
          'file_id',
      ) or (
          call.name.startswith(_DRIVE_PREFIX)
          and key == 'id'
          and (path == 'id' or path == 'files[].id')
      ):
        domain = file_domain(call)
      elif key == 'objectId':
        domain = 'gridwell.object:' + str(parent)
      if domain and a not in new_blob and b not in old_blob:
        commit(call, ledger, domain, a, b, path)

  walk(old, result)


def rebind_call(call, ledger, applied):
  from multiverse.gold_replay import engine as gold

  parent = parent_file(call, ledger)

  def typed_value(value, domain, path):
    replacement = ledger.typed_bindings.get(domain, {}).get(value)
    if replacement is not None:
      applied.append(
          gold.IdentifierSubstitution(
              path=path,
              recorded=value,
              live=replacement,
              context='typed-domain:' + domain,
          )
      )
      return replacement
    # Never fall back to an unrelated domain's global UUID mapping.
    return value

  def walk(value, key='', path=''):
    if isinstance(value, dict):
      return {
          k: walk(v, k, f'{path}.{k}' if path else k) for k, v in value.items()
      }
    if isinstance(value, (list, tuple)):
      return [walk(v, key, f'{path}[{i}]') for i, v in enumerate(value)]
    if not isinstance(value, str):
      return value
    if call.name.startswith(_DRIVE_PREFIX):
      if key == 'parents' and path.startswith('body.parents['):
        return typed_value(value, file_domain(call), path)
      if path in ('addParents', 'removeParents'):
        parts = []
        for part in value.split(','):
          identifier = part.strip()
          replacement = typed_value(identifier, file_domain(call), path)
          parts.append(
              part.replace(identifier, replacement, 1) if identifier else part
          )
        return ','.join(parts)
    domain = None
    if call.name.startswith('gridwell_'):
      if key in (
          'presentationId',
          'documentId',
          'spreadsheetId',
          'spreadsheet_id',
          'fileId',
          'file_id',
      ):
        domain = file_domain(call)
      elif key in (
          'requiredRevisionId',
          'targetRevisionId',
          'revisionId',
          'revision_id',
      ):
        domain = 'gridwell.revision:' + str(parent)
      elif key == 'objectId' and '.create' not in '.' + path:
        domain = 'gridwell.object:' + str(parent)
    if call.name.startswith('device_setting_') and key == 'card_id':
      domain = 'device.card:' + str(
          call.arguments.get('setting_type', 'default')
      )
    if (
        call.name == 'notes_and_lists_delete_list_item'
        and key == 'elements_to_delete'
    ):
      domain = 'notes.item:' + str(call.arguments.get('list_id'))
    if domain is not None:
      return typed_value(value, domain, path)
    # Embedded shared-file links/Drive query literals are references only in
    # connector-specific query or URL fields; never rewrite arbitrary prose.
    if call.name.startswith(_DRIVE_PREFIX) and key == 'q':
      return gold._rebind_text(
          value, ledger.typed_bindings.get(file_domain(call), {}), path, applied
      )
    return gold._rebind_text(value, ledger.bindings, path, applied)

  return walk(copy.deepcopy(call.arguments))


def notes_delete_matches(call, live, ledger):
  """Compare the full deletion outcome after only parent-scoped item-ID edits."""
  from multiverse.gold_replay import engine as gold

  old = gold._parse_recorded_response(call.recorded_response)
  if (
      call.name != 'notes_and_lists_delete_list_item'
      or not isinstance(old, dict)
      or not isinstance(live, dict)
  ):
    return True
  mapping = ledger.typed_bindings.get(
      'notes.item:' + str(call.arguments.get('list_id')), {}
  )

  def normalize(value, key=''):
    if isinstance(value, dict):
      return {
          (mapping.get(k, k) if key == 'items' else k): normalize(v, k)
          for k, v in value.items()
      }
    if isinstance(value, list):
      return [normalize(x, key) for x in value]
    return (
        mapping.get(value, value)
        if key == 'id' and isinstance(value, str)
        else value
    )

  return canonical(normalize(old)) == canonical(live)
