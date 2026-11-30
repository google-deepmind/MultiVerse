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

const asText = value => (typeof value === 'string' ? value : JSON.stringify(value));

// The lines of what only the simulated user knows for one goal. A task file
// gives it as names and values; other shapes are shown as they are.
function hiddenLines(hidden) {
  if (hidden == null || hidden === '') return [];
  if (typeof hidden === 'string') return [hidden];
  if (Array.isArray(hidden)) return hidden.filter(item => item != null && item !== '').map(asText);
  if (typeof hidden === 'object') {
    return Object.entries(hidden)
      .filter(([name, value]) => name && value != null && value !== '')
      .map(([name, value]) => `${name}: ${asText(value)}`);
  }
  return [asText(hidden)];
}

// The fields that describe the simulated user of a multi-turn task: what the
// user wants, and what the user knows and tells the agent only when asked.
// The agent sees neither, so the trajectory does not show them. Each field is
// { key, label, text }.
//
// `sample.user_goals` is the list of the task file, [{ goal,
// hidden_information }]. Without the task files, `sample.multiturn_info` is
// the same content as the one text a result file records.
export function userGoalFields(sample) {
  const goals = Array.isArray(sample?.user_goals)
    ? sample.user_goals.filter(goal => goal && typeof goal === 'object')
    : [];
  if (goals.length === 0) {
    const text = typeof sample?.multiturn_info === 'string' ? sample.multiturn_info.trim() : '';
    return text ? [{ key: 'user_goal', label: 'User goal and hidden information', text }] : [];
  }

  const several = goals.length > 1;
  const goalText = goals
    .map((goal, index) => {
      const text = goal.goal == null ? '' : asText(goal.goal).trim();
      return several ? `${index + 1}. ${text}` : text;
    })
    .filter(text => text && !/^\d+\. $/.test(text))
    .join('\n');
  const hiddenText = goals
    .map((goal, index) => {
      const lines = hiddenLines(goal.hidden_information);
      if (lines.length === 0) return '';
      return (several ? [`Goal ${index + 1}`, ...lines] : lines).join('\n');
    })
    .filter(Boolean)
    .join('\n');

  return [
    goalText && { key: 'user_goal', label: several ? 'User goals' : 'User goal', text: goalText },
    hiddenText && { key: 'hidden_information', label: 'Hidden information', text: hiddenText },
  ].filter(Boolean);
}

// "A", "A and b", "A, b and c": field labels as one phrase.
export function joinLabels(labels) {
  const names = labels.map((label, index) => (index === 0 ? label : label.charAt(0).toLowerCase() + label.slice(1)));
  if (names.length <= 1) return names.join('');
  return `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`;
}
