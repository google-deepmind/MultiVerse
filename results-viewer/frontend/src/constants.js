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

export const API_BASE = '/api';

// One display order and vocabulary for every verifier surface. The metric
// keys are those of the evaluation result schema.
export const VERIFIERS = [
  { key: 'assertion', label: 'Assertion', metric: 'final_assertion_verdict', errorMetric: null, voteDim: null },
  { key: 'dblevel', label: 'DB State', metric: 'verifier_dblevel_verdict', errorMetric: 'verifier_dblevel_error', voteDim: 'dblevel' },
  { key: 'final_response', label: 'Response', metric: 'verifier_final_response_verdict', errorMetric: 'verifier_final_response_error', voteDim: 'final_response' },
  { key: 'instruction', label: 'Instruction', metric: 'verifier_instruction_verdict', errorMetric: 'verifier_instruction_error', voteDim: 'instruction' },
];

export const VERIFIER_METRIC_MAP = Object.fromEntries(
  VERIFIERS.map(({ key, metric }) => [key, metric])
);

// Display vocabulary mirrors results/state.py and the typed dispositions in
// exceptions.py. The saved reason and diagnostics remain available separately.
export const TERMINATION_BADGE = {
  completed:        { icon: '✓', label: 'Completed', description: 'Normal execution termination; the verifier determines task success.' },
  model_call_budget: { icon: '↻', label: 'Model-call limit', description: 'The model-call cap ended execution. This remains a scored model outcome.' },
  json_decode:      { icon: '{}', label: 'Malformed tool-call JSON', description: 'The model produced tool-call arguments that could not be parsed.' },
  context_window:   { icon: '↔', label: 'Context window exceeded', description: 'The model exceeded its context window.' },
  malformed:        { icon: '!', label: 'Malformed model output', description: 'Recorded malformed model outcome. A model error without a more specific reason also records this value; inspect the saved diagnostic.' },
  output_limit:     { icon: '…', label: 'Output limit', description: 'A provider output-length limit ended the response.' },
  policy_block:     { icon: '⊘', label: 'Safety / policy refusal', description: 'A source-owned safety, refusal, or policy terminal signal was recorded as policy_block. This remains a scored model outcome.' },
  content_filter:   { icon: '⊘', label: 'Content filter', description: 'The provider or harness recorded a content-filter termination.' },
  setup_infra:      { icon: '⚠', label: 'Setup infrastructure error', description: 'A typed setup infrastructure failure prevented normal evaluation.' },
  transient_infra:  { icon: '⚠', label: 'Transient infrastructure error', description: 'A typed provider, transport, or liveness failure interrupted evaluation.' },
  security_failure: { icon: '⚠', label: 'Security validation error', description: 'Trusted integrity or security validation failed; this is not an ordinary model verdict.' },
  unresolved:       { icon: '?', label: 'Unresolved execution error', description: 'Execution evidence is incomplete or inconsistent; no model failure subtype is inferred.' },
  untyped_skip:     { icon: '⚠', label: 'Untyped skip', description: 'The result is marked skipped and records neither a typed failure disposition nor a termination reason. A result file that cannot be read is reported this way; inspect the saved diagnostic.' },
  unknown:          { icon: '?', label: 'Unrecognized termination', description: 'The recorded reason is outside the execution taxonomy. Inspect the recorded value.' },
};

// A case the run has not finished has no result file. The outcome report of
// the run gives the reason (`not_run`); such a case is not an execution error.
// The page has one name for the state, "Not finished"; the description says
// whether the run is still going or was interrupted.
export const NOT_FINISHED_LABEL = 'Not finished';
const RUN_INTERRUPTED = { label: NOT_FINISHED_LABEL, interrupted: true, description: 'The run was interrupted before it finished this case, so the case has no result file.' };
export const NOT_RUN_STATES = {
  evaluation_in_progress: { label: NOT_FINISHED_LABEL, interrupted: false, description: 'The run has not finished this case: its outcome report lists the case as in progress, and the case has no result file yet.' },
  evaluation_interrupted: RUN_INTERRUPTED,
  evaluation_interrupted_cleanup_failed: RUN_INTERRUPTED,
};

export function getNotRunState(modelInfo) {
  const reason = modelInfo?.not_run;
  if (!reason) return null;
  return NOT_RUN_STATES[reason] || NOT_RUN_STATES.evaluation_in_progress;
}

// The server's classification takes precedence. A record without one is
// classified from its recorded reason, then from its skip state.
export function getTerminationReason(modelInfo, metrics) {
  const record = modelInfo?.termination_category || modelInfo?.termination_reason
    ? modelInfo : metrics || modelInfo || {};
  if (record.termination_category) return record.termination_category;
  const reason = record.termination_reason;
  if (reason) return Object.hasOwn(TERMINATION_BADGE, reason) ? reason : 'unknown';
  if (record.skipped) return 'untyped_skip';
  return null;
}

export function getTerminationDetails(modelInfo, metrics) {
  const category = getTerminationReason(modelInfo, metrics);
  const badge = TERMINATION_BADGE[category];
  if (!badge) return null;
  const record = modelInfo?.termination_category || modelInfo?.termination_reason
    ? modelInfo : metrics || modelInfo || {};
  const structured = record.failure_disposition || record.unresolved_failure;
  const fields = structured && typeof structured === 'object'
    ? ['error_kind', 'provider', 'http_status', 'phase', 'failure_scope', 'failure_subtype', 'provider_reason']
      .filter(key => structured[key] != null).map(key => `${key}: ${structured[key]}`)
    : [];
  const original = record.termination_reason || record.skip_kind;
  const diagnostic = modelInfo?.termination_error || modelInfo?.skip_reason
    || metrics?.termination_error || metrics?.skip_reason || metrics?.setup_errors;
  const title = [badge.description, original && `Recorded reason: ${original}`,
    record.termination_source && `Source: ${record.termination_source}`,
    ...fields, diagnostic].filter(Boolean).join('\n');
  return { ...badge, category, fields, original, diagnostic, title };
}
