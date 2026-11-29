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

export interface SampleSummary {
  id: string;
  task_id: string | null;
  query: string;
  services: string[];
  step_count: number;
  step_kinds: Record<string, number>;
  tool_call_count: number | null;
  gold_trajectory_count: number;
  current_time: string | null;
  has_reference_diff: boolean;
  task_name: string | null;
  uploaded_at: number | null;
  imported_count?: number;
  dataset?: {
    setting: string;
    split: string;
    revision: string;
    source_url: string;
  };
}

export interface DatasetInfo {
  repo_id: string;
  revision: string;
  resolved_revision: string;
  split: string;
  task_count: number;
  source_url: string;
  counts: Record<string, number>;
}

export interface VisualizerConfig {
  environments: Record<string, EnvironmentInfo>;
  read_only?: boolean;
  dataset?: DatasetInfo;
  playground_modes?: PlaygroundModes;
  default_playground_mode?: PlaygroundMode;
}

export type PlaygroundMode = 'desktop' | 'tools';
export type PlaygroundModes = Partial<Record<PlaygroundMode, {
  label: string;
  available: boolean;
}>>;

export interface Step {
  kind: 'text' | 'thought' | 'code' | 'tool_call' | 'tool_response';
  index: number;
  role?: string | null;
  content?: string;
  code?: string;
  code_output?: string;
  name?: string;
  arguments?: Record<string, unknown>;
  response_index?: number | null;
  result?: unknown;
  result_raw?: unknown;
  replay_status?: string;
  replay_error?: string;
}

export interface GoldTrajectory {
  gold_trajectory_index: number;
  gold_trajectory_count: number;
  final_response?: string;
  steps: Step[];
}

export interface EnvStatus {
  status: 'pending' | 'running' | 'done' | 'error';
  started_at?: number;
  error?: string;
  modules?: string[];
  replay_summary?: { total: number; by_status: Record<string, number> };
  replay_skipped_reason?: string;
  final_source?: 'reference_diff' | 'replay';
}

export interface DiffEntry {
  path: string[];
  op: 'added' | 'removed' | 'changed';
  old: unknown;
  new: unknown;
}

export interface Playground {
  id: string;
  sample_id: string;
  variant: 'initial' | 'final';
  environment: string;
  view_mode?: PlaygroundMode;
  url: string;
  services: string[];
  started_at?: number;
  compat?: {
    services?: string[];
    bundle_apis_version?: string | null;
    missing_in_apis: string[];
    missing_gui_app: string[];
    bundle_flavor?: string | null;
  };
}

export interface EnvironmentInfo {
  gui_bundle_ok: boolean;
  gui_bundle_error?: string;
  gui_flavor?: string | null;
}
