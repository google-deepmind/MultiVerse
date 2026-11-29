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

"""Estimates use declared rates, including the initial cache fill charge."""

import pytest

from tools.estimate_dataset_cost import cost_of
from tools.estimate_dataset_cost import resolve_pricing


def test_cost_loader_reads_public_task_fields(tmp_path):
  from multiverse.benchmark.tasks import write_tasks
  from tools.estimate_dataset_cost import load_tasks

  path = tmp_path / "cost.parquet"
  write_tasks(
      str(path),
      [{
          "task_id": "cost-task",
          "user_simulation_metadata": {"query": "Find the document"},
          "gold_trajectories": [{"tool_call_count": "2"}],
      }],
  )
  loaded = load_tasks(str(path))[0]
  assert loaded["task_id"] == "cost-task"
  assert loaded["user_simulation_metadata"]["query"] == "Find the document"
  assert loaded["gold_trajectories"][0]["tool_call_count"] == "2"


@pytest.mark.parametrize(
    "name", ["claude_sonnet_5", "anthropic/claude-sonnet-5"]
)
def test_sonnet_alias_and_wire_id_use_sonnet_prices(name):
  assert resolve_pricing(name) == {
      "input": 2,
      "output": 10,
      "cache_read": 0.2,
      "cache_write": 2.5,
  }


def test_no_cache_write_surcharge_still_bills_initial_input():
  # The configuration of gpt-5.4 declares a cache write price of zero.
  price = resolve_pricing("gpt_5_4")
  usage = dict(
      model_calls=2,
      prefix_billed=2_000_000,
      conv_billed=0,
      output_tokens=0,
      input_tokens=2_000_000,
  )
  assert cost_of(usage, price, True) == 2.5 + 0.25
  assert cost_of(usage, price, False) == 5.0


@pytest.mark.parametrize("model", ["vllm_qwen3_6_35b_a3b", "vllm/review-model"])
def test_vllm_cost_requires_explicit_estimates_without_resolving_a_route(
    model, capsys
):
  with pytest.raises(
      ValueError, match="self-hosted.*--input_price.*--output_price"
  ):
    resolve_pricing(model)
  price = resolve_pricing(model, input_price=0.2, output_price=0.6)
  assert price["input"] == 0.2 and price["output"] == 0.6
  assert not capsys.readouterr().err


def test_explicit_prices_suppress_only_the_unused_fallback_warning(capsys):
  resolve_pricing("unknown-review-model", input_price=2, output_price=6)
  assert not capsys.readouterr().err
  resolve_pricing("unknown-review-model", input_price=2)
  assert "planning fallback" in capsys.readouterr().err


def test_vllm_cli_explains_required_prices_before_loading_data(
    monkeypatch, capsys
):
  from tools.estimate_dataset_cost import main

  monkeypatch.setattr(
      "sys.argv",
      [
          "estimate_dataset_cost.py",
          "absent.parquet",
          "--model",
          "vllm/SmolLM-review",
      ],
  )
  with pytest.raises(SystemExit) as error:
    main()
  assert error.value.code == 2
  output = capsys.readouterr().err
  assert "self-hosted" in output and "--input_price" in output
  assert "Traceback" not in output
