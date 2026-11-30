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

"""Prints a summary of evaluation results from the CSV report."""

import argparse
import sys

import pandas as pd

# ANSI Color Codes
GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"


def print_header(title):
  print(f"\n{BOLD}{CYAN}{'='*60}{RESET}")
  print(f"{BOLD}{CYAN}{title.center(60)}{RESET}")
  print(f"{BOLD}{CYAN}{'='*60}{RESET}")


def print_metric(label, count, total):
  if total == 0:
    print(f"  - {label:<30} N/A (No samples)")
    return
  percentage = count / total * 100
  color = GREEN if percentage == 100 else (YELLOW if percentage >= 80 else RED)
  print(f"  - {label:<30} {count}/{total} ({color}{percentage:.1f}%{RESET})")


def print_model_stats(model_name, stats):
  print(f"\n{BOLD}Model: {YELLOW}{model_name}{RESET}")
  print(f"{'-'*60}")

  # Skipped
  skipped = stats.get("skipped", 0)
  if skipped > 0:
    total_with_skipped = stats.get(
        "total_with_skipped", stats["total"] + skipped
    )
    print(f"  - {YELLOW}{'Skipped':<30} {skipped}/{total_with_skipped}{RESET}")

  # Unscored (inference recorded, verdicts pending — e.g. rater failure
  # left the sample inputs_only). Excluded from every rate below; a plain
  # re-run scores them. Reported so partial scoring is visible.
  unscored = stats.get("unscored", 0)
  if unscored > 0:
    total_with_skipped = stats.get(
        "total_with_skipped", stats["total"] + unscored
    )
    print(
        f"  - {YELLOW}{'Unscored (rerun to rate)':<30}"
        f" {unscored}/{total_with_skipped}{RESET}"
    )

  # Overall Pass
  print_metric(
      f"{BOLD}Pass Rate (fully scored){RESET}",
      stats["overall_pass"],
      stats["total"],
  )
  print_metric(
      "Scored / Attempted",
      stats["total"],
      stats.get("planned", stats["total"]),
  )
  print_metric(
      "Pass Yield (attempted)",
      stats["overall_pass"],
      stats.get("planned", stats["total"]),
  )

  # Components
  if "dblevel" in stats:
    print_metric(
        "DB State Check", stats["dblevel"]["count"], stats["dblevel"]["total"]
    )
  if "assertion" in stats:
    print_metric(
        "Final Assertion",
        stats["assertion"]["count"],
        stats["assertion"]["total"],
    )
  if "final_response" in stats:
    print_metric(
        "Final Response Check",
        stats["final_response"]["count"],
        stats["final_response"]["total"],
    )
  if "instruction" in stats:
    print_metric(
        "Instruction Check",
        stats["instruction"]["count"],
        stats["instruction"]["total"],
    )


def summarize_results_from_csv(csv_path: str):
  try:
    df = pd.read_csv(csv_path)
  except FileNotFoundError:
    print(f"{RED}Error: File not found at {csv_path}{RESET}")
    sys.exit(1)
  except Exception as e:
    print(f"{RED}Error reading CSV: {e}{RESET}")
    sys.exit(1)

  print_header(
      "EVALUATION SUMMARY:"
      f" {csv_path.split('/')[-2] if '/' in csv_path else 'Report'}"
  )

  statistics = model_statistics(df)
  if not statistics:
    print(f"{YELLOW}No relevant model metrics found in CSV.{RESET}")
    return

  for model, stats in statistics.items():
    print_model_stats(model, stats)

  print(f"\n{BOLD}{CYAN}{'='*60}{RESET}\n")


def scored_model_cases(
    evaluated_df: pd.DataFrame, model: str | None = None
) -> tuple[pd.DataFrame, pd.Series]:
  """Return the fully scored rows and their pass verdicts for one model.

  With a model, the columns use its prefix in result_summary.csv. Without a
  model, they are bare metric names. Callers exclude skipped attempts first.
  """
  prefix = f"{model}_" if model is not None else ""
  # A row is fully scored only when every applicable dimension has an
  # outcome. Result files distinguish applicable dimensions from
  # ``not_applicable`` explicitly through the status columns.
  # Missing/unknown/error status is unresolved, never neutral. For a row
  # without any status value, final assertion + DB are required while
  # absent optional outcomes are treated as not applicable.
  unscored_mask = pd.Series(False, index=evaluated_df.index)

  final_assertion_col = f"{prefix}final_assertion_verdict"
  if final_assertion_col in evaluated_df.columns:
    unscored_mask |= evaluated_df[final_assertion_col].isna()
  else:
    unscored_mask |= True

  status_cols = {
      dim: f"{prefix}verifier_{dim}_status"
      for dim in ("dblevel", "final_response", "instruction")
  }
  has_explicit_status = pd.Series(False, index=evaluated_df.index)
  for col in status_cols.values():
    if col in evaluated_df.columns:
      has_explicit_status |= evaluated_df[col].notna()

  # DB is mandatory for rows without a status value.
  dblevel_col = f"{prefix}verifier_dblevel_verdict"
  statusless_rows = ~has_explicit_status
  if dblevel_col in evaluated_df.columns:
    unscored_mask |= statusless_rows & evaluated_df[dblevel_col].isna()
  else:
    unscored_mask |= statusless_rows

  # A status-bearing row must resolve all four dimensions. ``scored``
  # requires a Boolean outcome; ``not_applicable`` requires none.
  for dim, status_col in status_cols.items():
    outcome_col = f"{prefix}verifier_{dim}_verdict"
    if status_col not in evaluated_df.columns:
      unscored_mask |= has_explicit_status
      continue
    status = evaluated_df[status_col].astype("string").str.lower()
    resolved = status.isin(("scored", "not_applicable"))
    unscored_mask |= has_explicit_status & ~resolved.fillna(False)
    if outcome_col in evaluated_df.columns:
      unscored_mask |= (
          has_explicit_status
          & status.eq("scored").fillna(False)
          & evaluated_df[outcome_col].isna()
      )
    else:
      unscored_mask |= has_explicit_status & status.eq("scored").fillna(False)

  scored_df = evaluated_df[~unscored_mask]

  # Calculate Overall Pass Rate
  # strict_metrics: MUST be present and True
  strict_metrics = [
      "final_assertion_verdict",
      "verifier_dblevel_verdict",
  ]

  # optional_metrics: If present and NOT NaN, must be True.
  optional_metrics = [
      "verifier_final_response_verdict",
      "verifier_instruction_verdict",
  ]

  # Overall runs over SCORED samples only (see unscored_mask above).
  pass_mask = pd.Series(True, index=scored_df.index)

  # 1. Check Strict Metrics
  for suffix in strict_metrics:
    col = f"{prefix}{suffix}"
    if col in scored_df.columns:
      # Must be explicitly "true"
      pass_mask &= scored_df[col].astype(str).str.lower() == "true"
    else:
      # Missing core metric = Fail
      pass_mask = pd.Series(False, index=scored_df.index)

  # 2. Check Optional Metrics
  for suffix in optional_metrics:
    col = f"{prefix}{suffix}"
    if col in scored_df.columns:
      val_series = scored_df[col]
      # Fail if: NOT NaN AND NOT True (i.e. Explicit False)
      is_explicit_fail = val_series.notna() & (
          val_series.astype(str).str.lower() != "true"
      )
      pass_mask &= ~is_explicit_fail

  return scored_df, pass_mask


def model_statistics(df: pd.DataFrame) -> dict[str, dict]:
  """Returns the counts of the summary for each model of a results table.

  `df` has the columns of result_summary.csv. The counts of a model are the
  ones `print_model_stats` prints: the fully scored cases (`total`), the ones
  among them that pass (`overall_pass`), the skipped and the unscored cases,
  and for each check the cases it applies to and the ones that pass it.
  """
  # Metrics map for display
  metrics_map = {
      "assertion": "final_assertion_verdict",
      "dblevel": "verifier_dblevel_verdict",
      "final_response": "verifier_final_response_verdict",
      "instruction": "verifier_instruction_verdict",
  }

  # Every column suffix this function ever recognizes as belonging to a
  # model's row-group. Used both to detect model names below and to collect
  # a model's own columns further down -- model names are not prefix-free
  # (e.g. "claude_sonnet_5" is a prefix of "claude_sonnet_5_5", and
  # "claude" is a prefix of most of its own model family), so
  # matching columns by exact "{model}_{suffix}" membership rather than
  # col.startswith(f"{model}_") is required -- the latter lets every column
  # belonging to a longer model name also count toward a shorter model name
  # that happens to be its prefix.
  recognized_suffixes = (
      ("skipped",)
      + tuple(metrics_map.values())
      + tuple(
          f"verifier_{dim}_status"
          for dim in ("dblevel", "final_response", "instruction")
      )
  )

  # Identify unique model names. An all-skipped condition has no outcome
  # columns, but its ``<model>_skipped`` column must remain visible rather
  # than collapsing to "No relevant model metrics".
  models = set()
  cols = df.columns.tolist()
  for col in cols:
    for suffix in recognized_suffixes:
      if col.endswith(f"_{suffix}"):
        models.add(col[: -len(f"_{suffix}")])
        break

  statistics = {}
  for model in sorted(list(models)):
    model_columns = [
        f"{model}_{suffix}"
        for suffix in recognized_suffixes
        if f"{model}_{suffix}" in df.columns
    ]
    attempted_mask = df[model_columns].notna().any(axis=1)
    attempted_df = df[attempted_mask]

    # Detect skipped samples
    skipped_col = f"{model}_skipped"
    if skipped_col in attempted_df.columns:
      skipped_mask = attempted_df[skipped_col].astype(str).str.lower() == "true"
    else:
      skipped_mask = pd.Series(False, index=attempted_df.index)

    skipped_count = skipped_mask.sum()
    evaluated_df = attempted_df[~skipped_mask]

    scored_df, pass_mask = scored_model_cases(evaluated_df, model)

    stats = {
        "total": len(scored_df),
        # Every visible model row was attempted. Skips and unresolved rater
        # outcomes stay in this denominator so neither can inflate coverage
        # or pass yield while the fully-scored pass rate remains clearly
        # scoped to its scored subset.
        "planned": len(attempted_df),
        "skipped": skipped_count,
        "unscored": len(evaluated_df) - len(scored_df),
        "total_with_skipped": len(attempted_df),
    }

    # Calculate individual metric stats (Count True / Count Applicable) on
    # the scored subset only, the same population the overall pass rate uses
    # below, so that a dimension's total and the overall total describe one
    # population. Unscored and skipped rows are reported separately in
    # `stats`.
    for key, suffix in metrics_map.items():
      col = f"{model}_{suffix}"
      if col in scored_df.columns:
        valid = scored_df[scored_df[col].notna()]
        is_true = valid[col].astype(str).str.lower() == "true"
        stats[key] = {"count": is_true.sum(), "total": len(valid)}

    stats["overall_pass"] = pass_mask.sum()
    statistics[model] = stats
  return statistics


def main():
  parser = argparse.ArgumentParser(
      description="Summarize MultiVerse evaluation results from CSV."
  )
  parser.add_argument("csv_path", help="Path to the result_summary.csv file")
  args = parser.parse_args()
  summarize_results_from_csv(args.csv_path)


if __name__ == "__main__":
  main()
