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

"""Token counters keyed to a model's *real* tokenizer.

Single source of truth for "how many tokens is this string" across the repo:
  - utils/gold_budget       : gold-trajectory token/cost simulation
  - scripts/estimate_dataset_cost : dataset cost estimate

Each provider's real tokenizer is used so token counts match what the provider
actually bills at run time:
  - OpenAI  : tiktoken o200k_base   (offline, exact)
  - Gemini  : count_tokens API      (free, online; no offline tokenizer)
  - Claude  : count_tokens API      (free, online; no offline tokenizer)
The count_tokens APIs are NOT billed.

API-backed counters cache by text and support a record/warm pattern: call
`record(text)` during a dry pass, then `warm()` to count every recorded text
concurrently, so a subsequent real pass is all cache hits. `count(text)` also
works standalone (counts-on-miss), which is what the single-task eval path uses.

`strict` controls behavior when the real tokenizer is unavailable or a remote
count fails:
  - strict=False (script): fall back to the tiktoken cl100k_base approximation
    (with a warning) so a cost *estimate* still completes.
  - strict=True (eval): never substitute a different tokenizer — raise instead.
    The eval budget must use the action model's real tokenizer; if it can't,
    the caller degrades to a default budget rather than mis-measuring.
"""

from __future__ import annotations

import concurrent.futures
import sys
import time
from typing import Dict

import tiktoken


class TokenCounter:
  """Base tokenizer interface."""

  label = "?"
  needs_warm = False

  def count(self, text: str) -> int:
    raise NotImplementedError

  def record(self, text: str) -> None:
    """Note a text to be counted later (API counters only)."""

  def warm(self) -> None:
    """Count all recorded texts (API counters only)."""


class TiktokenCounter(TokenCounter):
  """Offline tokenizer. o200k_base is exact for current OpenAI models;
  cl100k_base is the provider-agnostic approximation used by --approx."""

  def __init__(self, encoding: str):
    self._enc = tiktoken.get_encoding(encoding)
    self.label = f"tiktoken/{encoding}"

  def count(self, text: str) -> int:
    if not text:
      return 0
    return len(self._enc.encode(text, disallowed_special=()))


class _ApiCounter(TokenCounter):
  """Counts via a provider's free count_tokens API. Caches by text and warms
  the cache with concurrent calls so a per-task walk stays fast."""

  needs_warm = True
  workers = 12

  def __init__(self, strict: bool = False):
    self._cache: Dict[str, int] = {}
    self._pending: set = set()
    self._strict = strict
    # Only constructed when a fallback is actually allowed.
    self._fallback = None if strict else TiktokenCounter("cl100k_base")
    self._failures = 0

  def count(self, text: str) -> int:
    if not text:
      return 0
    if text not in self._cache:
      # Seen only in the real pass (not warmed) — count it now.
      self._cache[text] = self._count_remote_safe(text)
    return self._cache[text]

  def record(self, text: str) -> None:
    if text and text not in self._cache:
      self._pending.add(text)

  def warm(self) -> None:
    todo = sorted(t for t in self._pending if t not in self._cache)
    self._pending.clear()
    if not todo:
      return
    print(
        f"  counting {len(todo):,} unique text pieces via {self.label} "
        f"(free API, {self.workers} workers) ...",
        file=sys.stderr,
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as ex:
      counts = list(ex.map(self._count_remote_safe, todo))
    for text, n in zip(todo, counts):
      self._cache[text] = n
    if self._failures:
      print(
          f"  WARNING: {self._failures} API counts failed — used "
          "tiktoken/cl100k_base for those.",
          file=sys.stderr,
      )

  def _count_remote_safe(self, text: str) -> int:
    for attempt in range(4):
      try:
        return self._count_remote(text)
      except Exception:  # noqa: BLE001 - rate limit / network; retry then fall back
        if attempt == 3:
          if self._strict:
            raise  # eval: do not substitute a different tokenizer
          self._failures += 1
          return self._fallback.count(text)
        time.sleep(1.5 * (attempt + 1))
    return self._fallback.count(text) if self._fallback else 0

  def _count_remote(self, text: str) -> int:
    raise NotImplementedError


class AnthropicCounter(_ApiCounter):
  """Claude has no offline tokenizer; this uses the free count_tokens API."""

  def __init__(self, model: str, strict: bool = False):
    super().__init__(strict=strict)
    import anthropic

    self._client = anthropic.Anthropic()  # key from ANTHROPIC_API_KEY
    self._model = model
    self.label = f"anthropic/{model} count_tokens"

  def _count_remote(self, text: str) -> int:
    resp = self._client.messages.count_tokens(
        model=self._model,
        messages=[{"role": "user", "content": text}],
    )
    return resp.input_tokens


class GeminiCounter(_ApiCounter):
  """Gemini token count via the free count_tokens API."""

  def __init__(self, model: str, strict: bool = False):
    super().__init__(strict=strict)
    from google import genai

    # Pin the transport: google-genai otherwise selects Vertex from ambient
    # process state.
    self._client = genai.Client(vertexai=False)  # key from GEMINI_API_KEY
    self._model = model
    self.label = f"gemini/{model} count_tokens"

  def _count_remote(self, text: str) -> int:
    resp = self._client.models.count_tokens(model=self._model, contents=text)
    return resp.total_tokens


# count_tokens for the family — the tokenizer is family-stable, so the exact
# sub-model id below does not matter for counting.
_COUNT_MODEL = {
    "anthropic": "claude-sonnet-4-6",
    "gemini": "gemini-3-flash-preview",
}


def build_counter(
    model: str, approx: bool = False, strict: bool = False
) -> TokenCounter:
  """Pick the real tokenizer for `model`.

  approx=True   -> always the offline cl100k_base approximation.
  strict=False  -> if the exact tokenizer can't be built (missing key/SDK or
                   no mapping), fall back to cl100k_base with a warning.
  strict=True   -> raise instead of substituting a different tokenizer; the
                   caller must use the action model's real tokenizer.
  """
  if approx:
    if strict:
      raise ValueError("approx=True is incompatible with strict=True")
    return TiktokenCounter("cl100k_base")
  ml = model.lower()
  try:
    if "gemini" in ml or "gemma" in ml:
      return GeminiCounter(_COUNT_MODEL["gemini"], strict=strict)
    if "claude" in ml:
      return AnthropicCounter(_COUNT_MODEL["anthropic"], strict=strict)
    if "gpt" in ml or "open_ai" in ml or "openai" in ml or ml.startswith("o3"):
      return TiktokenCounter("o200k_base")  # exact + offline for OpenAI
  except Exception as e:  # noqa: BLE001
    if strict:
      raise
    print(
        f"  WARNING: exact tokenizer unavailable ({e}); "
        "using tiktoken/cl100k_base approximation.",
        file=sys.stderr,
    )
    return TiktokenCounter("cl100k_base")
  if strict:
    raise ValueError(
        f"no exact tokenizer mapped for model '{model}'; refusing to "
        "substitute an approximation (strict mode)"
    )
  print(
      f"  NOTE: no exact tokenizer mapped for '{model}'; "
      "using tiktoken/cl100k_base approximation.",
      file=sys.stderr,
  )
  return TiktokenCounter("cl100k_base")
