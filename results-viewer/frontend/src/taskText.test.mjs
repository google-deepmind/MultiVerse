// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import test from 'node:test';
import assert from 'node:assert/strict';
import { userGoalFields, joinLabels } from './taskText.js';

test('a multi-turn task shows its user goal and its hidden information as two fields', () => {
  const fields = userGoalFields({
    user_goals: [{
      goal: 'Declan wants the deck assembled before the 9 AM sync.',
      hidden_information: { "Today's deck title": 'Burren Launch: T-2 Status Check', "Today's image": 'Lookbook_Burren_03.jpg' },
    }],
    multiturn_info: 'text of the result file, not used when the task file is available',
  });
  assert.deepEqual(fields, [
    { key: 'user_goal', label: 'User goal', text: 'Declan wants the deck assembled before the 9 AM sync.' },
    { key: 'hidden_information', label: 'Hidden information', text: "Today's deck title: Burren Launch: T-2 Status Check\nToday's image: Lookbook_Burren_03.jpg" },
  ]);
});

test('several goals are numbered and each keeps its own hidden information', () => {
  const fields = userGoalFields({
    user_goals: [
      { goal: 'Book the room.', hidden_information: { Room: 'Atlas' } },
      { goal: 'Invite the team.', hidden_information: {} },
      { goal: 'Send the agenda.', hidden_information: 'The agenda is in the shared drive.' },
    ],
  });
  assert.equal(fields[0].label, 'User goals');
  assert.equal(fields[0].text, '1. Book the room.\n2. Invite the team.\n3. Send the agenda.');
  assert.equal(fields[1].text, 'Goal 1\nRoom: Atlas\nGoal 3\nThe agenda is in the shared drive.');
});

test('a goal without hidden information gives one field', () => {
  assert.deepEqual(userGoalFields({ user_goals: [{ goal: 'Only a goal.' }] }),
    [{ key: 'user_goal', label: 'User goal', text: 'Only a goal.' }]);
});

test('without the task file the text of the result file is one field', () => {
  assert.deepEqual(userGoalFields({ multiturn_info: 'The goal.\nDeck title: T-2 Status Check\n' }),
    [{ key: 'user_goal', label: 'User goal and hidden information', text: 'The goal.\nDeck title: T-2 Status Check' }]);
});

test('a single-turn task has no user goal fields', () => {
  assert.deepEqual(userGoalFields({ user_goals: null, multiturn_info: '' }), []);
  assert.deepEqual(userGoalFields({}), []);
  assert.deepEqual(userGoalFields(undefined), []);
});

test('field labels join into one phrase', () => {
  assert.equal(joinLabels(['User query']), 'User query');
  assert.equal(joinLabels(['User query', 'Expected agent approach']), 'User query and expected agent approach');
  assert.equal(joinLabels(['User query', 'User goal', 'Hidden information', 'Expected agent approach']),
    'User query, user goal, hidden information and expected agent approach');
});
