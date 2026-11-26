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

"""Public Hermes harness API."""

from multiverse.harnesses.hermes.backend import abort_hermes
from multiverse.harnesses.hermes.backend import attest_hermes_image_lockdown
from multiverse.harnesses.hermes.backend import build_hermes_config
from multiverse.harnesses.hermes.backend import build_soul_md
from multiverse.harnesses.hermes.backend import estimate_usage_tokens
from multiverse.harnesses.hermes.backend import extract_sample_frozen_time
from multiverse.harnesses.hermes.backend import get_hermes_usage
from multiverse.harnesses.hermes.backend import HERMES_IMAGE
from multiverse.harnesses.hermes.backend import parse_curator_cadence
from multiverse.harnesses.hermes.backend import run_hermes_one_shot
from multiverse.harnesses.hermes.backend import run_persistent_curator_pass
from multiverse.harnesses.hermes.backend import SELF_IMPROVING_NUDGE
from multiverse.harnesses.hermes.backend import setup_hermes_container
from multiverse.harnesses.hermes.backend import should_curate_after_sample
from multiverse.harnesses.hermes.backend import should_curate_at_eval_end
from multiverse.harnesses.hermes.backend import start_hermes_backend
from multiverse.harnesses.hermes.backend import trigger_curator
from multiverse.harnesses.hermes.backend import write_hermes_profile
from multiverse.harnesses.hermes.trace import read_hermes_native_turns

__all__ = [
    "HERMES_IMAGE",
    "SELF_IMPROVING_NUDGE",
    "abort_hermes",
    "attest_hermes_image_lockdown",
    "build_hermes_config",
    "build_soul_md",
    "estimate_usage_tokens",
    "extract_sample_frozen_time",
    "get_hermes_usage",
    "parse_curator_cadence",
    "read_hermes_native_turns",
    "run_hermes_one_shot",
    "run_persistent_curator_pass",
    "setup_hermes_container",
    "should_curate_after_sample",
    "should_curate_at_eval_end",
    "start_hermes_backend",
    "trigger_curator",
    "write_hermes_profile",
]
