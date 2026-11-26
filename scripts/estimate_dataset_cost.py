#!/usr/bin/env python3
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

"""Estimate the API cost of running a whole dataset, BEFORE running it.

For every task in a dataset this reconstructs the *gold trajectory* as a
conversation and replays the per-call billing the way the real agents are
billed: every LLM call re-sends the full prior context, so input tokens grow
quadratically across a task. The fixed prefix (system prompt + tool schemas)
is re-sent on every call too — usually the single largest cost driver.

The trajectory walk and token counters live in
multiverse.utils.gold_budget and .utils.token_counting.
They are planning tools, not benchmark termination policy.

Two numbers are reported per dataset:
  - Gold-path cost   : cost of walking exactly the optimal trajectory.
  - Projected cost   : gold-path x --headroom_multiplier (default 1.2), a
                       user-selected planning allowance for a non-optimal run.

A real agent run may exceed either estimate; token totals do not decide the
benchmark outcome.

Token counting follows --model by default, using each provider's real
tokenizer (all free — count_tokens APIs are not billed):
  - OpenAI  : tiktoken o200k_base       (offline, exact)
  - Gemini  : count_tokens API          (free, online)
  - Claude  : count_tokens API          (free, online; no offline tokenizer)
Pass --approx to use tiktoken cl100k_base everywhere instead (offline, fast,
~10-30% approximate). Treat dollar figures as estimates regardless.

Usage:
  cd /path/to/multiverse
  .venv/bin/python scripts/estimate_dataset_cost.py \
      hf://datasets/google/MultiVerse@v1.1.0/data/ST
  .venv/bin/python scripts/estimate_dataset_cost.py DATASET --model claude_sonnet_4_6
  .venv/bin/python scripts/estimate_dataset_cost.py DATASET --approx --top 20
  .venv/bin/python scripts/estimate_dataset_cost.py DATASET \
      --input_price 3 --output_price 15   # override pricing directly
"""

from __future__ import annotations

import argparse
import pathlib
import sys
from typing import Any
from typing import Dict
from typing import List
from typing import Tuple

# Allow `.venv/bin/python scripts/estimate_dataset_cost.py ...` from repo root.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from multiverse.benchmark.tasks import dataset_name
from multiverse.models.model_config import get_model_configuration
from multiverse.models.model_config import Model
from multiverse.schema.task_schema import normalize_task
from multiverse.utils.gold_budget import build_prefix_strings
from multiverse.utils.gold_budget import simulate_trajectory
from multiverse.utils.token_counting import build_counter

# USD per million tokens. Undeclared models use a planning
# fallback; registered prices come from the same JSON used by the harnesses.
_DEFAULT_PRICE = {
    "input": 5.0,
    "output": 15.0,
    "cache_read": 0.5,
    "cache_write": 5.0,
}


# === Harness system-prompt overhead ========================================
# llm_agent / adk_agent build their own system prompt
# (build_action_system_prompt),
# already counted. The harness agents run an external scaffold (OpenCode /
# OpenClaw / OpenHands) that injects ITS OWN system prompt on top — re-sent
# every call, like any system prompt. Only that extra is added here; the
# multiverse tool schemas are shared and already counted.
#
# Values below are token counts of each harness's system prompt (the prose
# only — its tool listing is excluded, since tool schemas are counted
# separately):
#   opencode  : measured system-prompt overhead, rounded to 3,400 tokens.
#   openhands : measured system-prompt overhead, about 3,050 tokens.
#   openclaw  : APPROX — OpenClaw has no static prompt file; it is assembled
#               by buildAgentSystemPrompt() in src/agents/system-prompt.ts.
#               This is the summed prose string literals from that file at
#               the pinned tag v2026.4.20 (~2,200). A real run includes only
#               the conditional sections that apply, so treat as a ballpark.
# These defaults depend on the harness version and configuration. Override
# per run with --harness_overhead when estimating a different setup.
HARNESS_SYSTEM_PROMPT_TOKENS: Dict[str, int] = {
    "opencode": 3400,  # measured (log)
    "openclaw": 2200,  # approx (v2026.4.20 source literals)
    "openhands": 3050,  # measured (log)
}
# Which defaults above are real measurements (vs. the openclaw estimate);
# only affects the "measured"/"estimate" label printed in the report.
_HARNESS_OVERHEAD_MEASURED = {"opencode", "openhands"}


def resolve_pricing(
    model: str,
    *,
    input_price: float | None = None,
    output_price: float | None = None,
) -> Dict[str, float]:
  """Resolve declared rates or explicit estimates for self-hosted models."""
  overridden = input_price is not None and output_price is not None
  try:
    is_vllm = Model(model).registration.provider == "vllm"
  except ValueError:
    is_vllm = model.lower().startswith("vllm/")
  if is_vllm and not overridden:
    raise ValueError(
        f"{model!r} is self-hosted; no API token price is assumed. Supply both"
        " --input_price and --output_price for your own cost estimate."
    )
  cost = None if is_vllm else get_model_configuration(model).catalog_cost
  if cost and "input" in cost and "output" in cost:
    price = {
        "input": cost["input"],
        "output": cost["output"],
        "cache_read": cost.get("cacheRead", cost["input"]),
        # Zero denotes no separate write charge, not a free initial prompt.
        "cache_write": cost.get("cacheWrite") or cost["input"],
    }
  else:
    if not overridden:
      print(
          f"Pricing undeclared for {model!r}; using planning fallback. Override"
          " with --input_price/--output_price.",
          file=sys.stderr,
      )
    price = dict(_DEFAULT_PRICE)
  if input_price is not None:
    for cache in ("cache_read", "cache_write"):
      price[cache] = (
          price[cache] / price["input"] if price["input"] else 1
      ) * input_price
    price["input"] = input_price
  if output_price is not None:
    price["output"] = output_price
  return price


# === Dataset loading ========================================================
def load_tasks(dataset: str) -> List[Dict[str, Any]]:
  """Read a dataset reference into a list of task dicts.

  Mirrors cli/sample_viewer.load_tasks but without the Flask import chain.
  """
  from multiverse.benchmark.tasks import parse_samples

  return [normalize_task(task) for task in parse_samples(str(dataset))]


# === Pinned tool schemas ====================================================
_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def resolve_schemas_dir(
    api_version: str | None = None,
) -> Tuple[pathlib.Path, str]:
  """Read tool definitions from the selected public runtime."""
  from multiverse_cli.release import get_api_version
  from multiverse_cli.runtime import resolve_api_runtime_root

  version = get_api_version(api_version)
  schemas_dir = (
      pathlib.Path(resolve_api_runtime_root(version, _REPO_ROOT)) / "Schemas"
  )
  if not schemas_dir.is_dir():
    sys.exit(f"Schemas directory not found: {schemas_dir}")
  return schemas_dir, f"{version} (debranded)"


# === Cost ===================================================================
def cost_of(
    sim: Dict[str, Any], price: Dict[str, float], use_cache: bool
) -> float:
  """USD cost for one task's simulated token usage."""
  out_cost = sim["output_tokens"] / 1e6 * price["output"]
  if use_cache and sim["n_calls"] > 0:
    # Fixed prefix: written once, read on every subsequent call.
    write = sim["prefix_billed"] / sim["n_calls"]  # one prefix
    reads = sim["prefix_billed"] - write  # (n_calls-1) prefixes
    prefix_cost = (
        write / 1e6 * price["cache_write"] + reads / 1e6 * price["cache_read"]
    )
    conv_cost = sim["conv_billed"] / 1e6 * price["input"]
    return prefix_cost + conv_cost + out_cost
  return sim["input_tokens"] / 1e6 * price["input"] + out_cost


def _is_multiturn(task: Dict[str, Any]) -> bool:
  user_sim = task.get("user_simulation_metadata", {}) or {}
  return bool(user_sim.get("user_goals"))


# === Main ===================================================================
def main() -> None:
  p = argparse.ArgumentParser(
      description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
  )
  p.add_argument(
      "dataset",
      help=(
          "Dataset reference: a Parquet task file, a directory with the"
          " Parquet files of one setting, or"
          " hf://datasets/<repository>[@<revision>]/<path>"
      ),
  )
  p.add_argument(
      "--api_version",
      choices=("v1.0.0", "v1.1.0"),
      help="Public API release (defaults to MULTIVERSE_API_VERSION or v1.1.0).",
  )
  p.add_argument(
      "--model",
      default="claude",
      help=(
          "Action model key for pricing + prompt build (e.g. "
          "claude_sonnet_4_6, gemini_3_flash, gpt_5). Default: claude"
      ),
  )
  p.add_argument(
      "--harness",
      choices=sorted(HARNESS_SYSTEM_PROMPT_TOKENS),
      default=None,
      help=(
          "Harness agent to model. Adds that harness's own "
          "system-prompt overhead to the per-call prefix. Omit "
          "for llm_agent / adk_agent (no extra scaffold)."
      ),
  )
  p.add_argument(
      "--harness_overhead",
      type=int,
      default=None,
      help=(
          "Override the harness system-prompt token overhead "
          "(measured value beats the built-in estimate)."
      ),
  )
  p.add_argument(
      "--headroom_multiplier",
      type=float,
      default=1.2,
      help="Planning headroom factor for the projected estimate. Default: 1.2",
  )
  p.add_argument(
      "--no_cache",
      action="store_true",
      help=(
          "Cost the fixed prefix at full price on every call "
          "(disables prompt-cache modeling). Upper bound."
      ),
  )
  p.add_argument("--input_price", type=float, help="Override input $/1M tokens")
  p.add_argument(
      "--output_price", type=float, help="Override output $/1M tokens"
  )
  p.add_argument(
      "--cache_read_price",
      type=float,
      help="Override cache-read multiplier (x input price)",
  )
  p.add_argument(
      "--cache_write_price",
      type=float,
      help="Override cache-write multiplier (x input price)",
  )
  p.add_argument(
      "--top",
      type=int,
      default=0,
      help=(
          "If >0, show only the N most expensive tasks "
          "(cost-sorted). Default 0: show all tasks, in dataset "
          "index order."
      ),
  )
  p.add_argument(
      "--approx",
      action="store_true",
      help=(
          "Use the offline tiktoken cl100k_base approximation for "
          "all models instead of each model's real tokenizer. "
          "Faster and needs no API key; ~10-30%% off."
      ),
  )
  args = p.parse_args()

  try:
    price = resolve_pricing(
        args.model, input_price=args.input_price, output_price=args.output_price
    )
  except ValueError as error:
    p.error(str(error))
  if args.cache_read_price is not None:
    price["cache_read"] = args.cache_read_price * price["input"]
  if args.cache_write_price is not None:
    price["cache_write"] = args.cache_write_price * price["input"]
  use_cache = not args.no_cache
  schemas_dir, api_label = resolve_schemas_dir(args.api_version)

  if args.harness:
    if args.harness_overhead is not None:
      harness_overhead = args.harness_overhead
      src = "override"
    else:
      harness_overhead = HARNESS_SYSTEM_PROMPT_TOKENS[args.harness]
      src = (
          "measured"
          if args.harness in _HARNESS_OVERHEAD_MEASURED
          else "estimate"
      )
    harness_label = (
        f"{args.harness}  (+{harness_overhead:,} prefix tokens, {src})"
    )
  else:
    harness_overhead = 0
    harness_label = "none (llm_agent / adk_agent)"

  print(f"Loading {args.dataset} ...", file=sys.stderr)
  print(f"Tool schemas: {api_label} ({schemas_dir})", file=sys.stderr)
  print(f"Harness: {harness_label}", file=sys.stderr)
  tasks = load_tasks(args.dataset)
  if not tasks:
    print("No tasks found.", file=sys.stderr)
    sys.exit(1)

  # Tokenizer follows --model (unless --approx). Load .env so API counters
  # find their keys. The script tolerates a missing exact tokenizer (falls
  # back to the cl100k approximation with a warning) since it only produces an
  # estimate — unlike the eval path, which is strict.
  try:
    from multiverse.credentials.environment import EnvConfig

    EnvConfig.load(_REPO_ROOT / ".env")
  except Exception:  # noqa: BLE001 - keys may already be in the environment
    pass
  counter = build_counter(args.model, approx=args.approx, strict=False)
  print(f"Tokenizer: {counter.label}", file=sys.stderr)

  def prefix_strings(task: Dict[str, Any], is_mt: bool) -> Tuple[str, str]:
    return build_prefix_strings(task, args.model, is_mt, schemas_dir)

  # API counters: warm the cache with a recording dry-pass over the whole
  # dataset (one concurrent warm for all tasks), so the real pass is cache hits.
  if counter.needs_warm:

    def record(text: str) -> int:
      counter.record(text)
      return 0

    for task in tasks:
      if not task.get("gold_trajectories"):
        continue
      try:
        is_mt = _is_multiturn(task)
        system_text, schema_json = prefix_strings(task, is_mt)
        simulate_trajectory(
            task,
            count=record,
            system_text=system_text,
            schema_json=schema_json,
            harness_overhead=harness_overhead,
        )
      except Exception:  # noqa: BLE001 - the real pass reports per-task errors
        pass
    counter.warm()

  rows: List[Dict[str, Any]] = []
  skipped = 0
  for idx, task in enumerate(tasks):
    if not task.get("gold_trajectories"):
      skipped += 1
      continue
    try:
      is_mt = _is_multiturn(task)
      system_text, schema_json = prefix_strings(task, is_mt)
      sim = simulate_trajectory(
          task,
          count=counter.count,
          system_text=system_text,
          schema_json=schema_json,
          harness_overhead=harness_overhead,
      )
    except Exception as e:  # noqa: BLE001 - keep going, report at the end
      print(
          f"  (skipped task {idx} {task.get('task_id','?')}: {e})",
          file=sys.stderr,
      )
      skipped += 1
      continue
    sim["index"] = idx
    sim["task_id"] = task.get("task_id", f"task_{idx}")
    sim["multiturn"] = is_mt
    sim["cost"] = cost_of(sim, price, use_cache)
    rows.append(sim)
    print(f"  [{len(rows)}/{len(tasks)}] {sim['task_id']}", file=sys.stderr)

  if not rows:
    print("No tasks with gold trajectories to estimate.", file=sys.stderr)
    sys.exit(1)

  mult = args.headroom_multiplier
  total_in = sum(r["input_tokens"] for r in rows)
  total_out = sum(r["output_tokens"] for r in rows)
  total_think = sum(r["thinking_tokens"] for r in rows)
  total_cost = sum(r["cost"] for r in rows)
  n = len(rows)

  print()
  print("=" * 72)
  print(f"  DATASET COST ESTIMATE — {dataset_name(str(args.dataset))}")
  print("=" * 72)
  print(f"  Model              : {args.model}")
  print(f"  Tokenizer          : {counter.label}")
  print(f"  Tool schemas       : {api_label}")
  print(f"  Harness            : {harness_label}")
  print(
      f"  Pricing ($/1M tok) : input={price['input']}  output={price['output']}"
      f"  cache_read={price['cache_read']} "
      f" cache_write={price['cache_write']}"
  )
  print(
      "  Prompt caching     :"
      f" {'modeled' if use_cache else 'OFF (upper bound)'}"
  )
  print(
      f"  Tasks estimated    : {n}"
      + (
          f"   ({skipped} skipped — no gold trajectory / error)"
          if skipped
          else ""
      )
  )
  print()
  print(
      f"  Gold-path tokens   : {total_in:>13,d} input   {total_out:>12,d}"
      " output"
  )
  print(
      f"  (of output, thinking: {total_think:>11,d}  — gold thought steps, a"
      " floor)"
  )
  print(
      f"  Gold-path cost     : ${total_cost:>12,.2f}   (avg"
      f" ${total_cost / n:.3f}/task)"
  )
  print(
      f"  Projected cost (x{mult}): ${total_cost * mult:>10,.2f}   "
      f"(avg ${total_cost * mult / n:.3f}/task)"
  )
  print()
  print("  This is a planning estimate; token totals do not determine scores.")
  print()

  if args.top and args.top > 0:
    shown = sorted(rows, key=lambda r: r["cost"], reverse=True)[: args.top]
    print(f"  Top {len(shown)} most expensive tasks:")
  else:
    shown = sorted(rows, key=lambda r: r["index"])
    print(f"  All {len(shown)} tasks:")
  print(
      f"    {'index':>5}  {'task_id':<40} {'calls':>5} {'in_tok':>10} "
      f"{'out_tok':>9} {'cost':>9}"
  )
  for r in shown:
    print(
        f"    {r['index']:>5}  {str(r['task_id'])[:40]:<40} {r['n_calls']:>5} "
        f"{r['input_tokens']:>10,d} {r['output_tokens']:>9,d} "
        f"${r['cost']:>8,.3f}"
    )
  t_calls = sum(r["n_calls"] for r in shown)
  t_in = sum(r["input_tokens"] for r in shown)
  t_out = sum(r["output_tokens"] for r in shown)
  t_cost = sum(r["cost"] for r in shown)
  print(f"    {'-' * 80}")
  print(
      f"    {'':>5}  {f'TOTAL ({len(shown)} tasks)':<40} {t_calls:>5,d} "
      f"{t_in:>10,d} {t_out:>9,d} ${t_cost:>8,.2f}"
  )
  print("=" * 72)


if __name__ == "__main__":
  main()
