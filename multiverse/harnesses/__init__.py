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

"""Harness setup modules — shared utilities for the three external agents
(OpenCode, OpenClaw, OpenHands)."""

import os
import re
from typing import List


def get_multiverse_label_args() -> List[str]:
  """Return `["--label", "<key>=<pid>"]` if the runner-side env vars
  are set, else an empty list.

  The benchmark runner sets `MULTIVERSE_RUN_PID` and `MULTIVERSE_RUN_LABEL` before invoking harness
  setup. When the user runs a harness shell script directly (e.g.
  dev/run_opencode.sh for debugging) these env vars are absent and the
  function returns [] so the container starts unlabeled — which means
  cleanup_orphan_containers won't sweep it.
  """
  pid = os.environ.get("MULTIVERSE_RUN_PID")
  label = os.environ.get("MULTIVERSE_RUN_LABEL")
  if pid and label:
    starttime = os.environ.get("MULTIVERSE_RUN_STARTTIME")
    nonce = os.environ.get("MULTIVERSE_RUN_NONCE")
    owner_version = os.environ.get("MULTIVERSE_RUN_OWNER_VERSION")
    extended = (starttime, nonce, owner_version)
    if not any(extended):
      # PID-only form, for a caller that exports only the PID and the label.
      # The benchmark runner always sets the full recyclable-PID-safe
      # identity below.
      return ["--label", f"{label}={pid}"]
    if not (
        re.fullmatch(r"[1-9][0-9]*", pid)
        and re.fullmatch(r"[0-9]+", starttime or "")
        and re.fullmatch(r"[0-9a-f]{32}", nonce or "")
        and owner_version == "1"
    ):
      raise RuntimeError("incomplete runner Docker owner identity")
    return [
        "--label",
        f"{label}={pid}",
        "--label",
        "multiverse-run-owner-version=1",
        "--label",
        f"multiverse-run-starttime={starttime}",
        "--label",
        f"multiverse-run-nonce={nonce}",
    ]
  return []
