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

"""Public API release identities and default models of every runtime surface.

Keep this module dependency-free: the CLI imports it during bootstrap and the
slim MultiVerse/OpenClaw images vendor it without installing the full CLI.
"""

import os
from typing import Mapping

SUPPORTED_API_VERSIONS = ("v1.0.0", "v1.1.0")
DEFAULT_API_VERSION = "v1.1.0"

# The model that plays the user in multi-turn tasks, and the model that the
# evaluation verifiers use. Each is selected on its own.
DEFAULT_USER_SIMULATOR_MODEL = "gemini_3_5_flash"
DEFAULT_VERIFIER_MODEL = "gemini_3_1_pro_high"
DEFAULT_VERIFIER_VOTES = 1
SUPPORTED_VERIFIER_VOTES = (1, 3)


def validate_verifier_votes(votes: int) -> int:
  """Check the vote count requested for an evaluation."""
  if type(votes) is not int or votes not in SUPPORTED_VERIFIER_VOTES:
    raise ValueError("verifier vote count must be 1 or 3")
  return votes


def normalize_api_version(value: str) -> str:
  """Accept the public version with or without its leading v."""
  version = str(value).strip()
  if version[:1].lower() == "v":
    version = version[1:]
  version = f"v{version}"
  if version not in SUPPORTED_API_VERSIONS:
    raise ValueError(
        f"Unsupported API release {value!r}; choose "
        + " or ".join(SUPPORTED_API_VERSIONS)
    )
  return version


def get_api_version(value: str | None = None) -> str:
  """Resolve an explicit selection or this process's selected API release."""
  return normalize_api_version(
      value
      if value is not None
      else os.environ.get("MULTIVERSE_API_VERSION", DEFAULT_API_VERSION)
  )


def api_runtime_directory(api_version: str | None = None) -> str:
  return f"api_runtime/{get_api_version(api_version)}"


def api_content_path(api_version: str | None = None) -> str:
  return f"{api_runtime_directory(api_version)}/content.tar"


def validate_image_api_identity(
    api_version: str | None = None,
    *,
    image_environment: Mapping[str, str],
) -> dict[str, str]:
  """Reject an image built from another release, before executing its APIs."""
  version = get_api_version(api_version)
  image_version = image_environment.get("MULTIVERSE_IMAGE_API_VERSION")
  content_tar = image_environment.get("MULTIVERSE_API_CONTENT_TAR")
  if not image_version or not content_tar:
    raise ValueError(
        "Image API identity is missing MULTIVERSE_IMAGE_API_VERSION or "
        "MULTIVERSE_API_CONTENT_TAR; rebuild the image for the selected release"
    )
  if normalize_api_version(image_version) != version:
    raise ValueError(
        f"Image API release {image_version} does not match selected {version}"
    )
  expected_path = api_content_path(version)
  if content_tar != expected_path:
    raise ValueError(
        f"Image API archive {content_tar!r} does not match {expected_path!r}"
    )
  return {"api_version": version, "content_tar": content_tar}


# Default-only compatibility names for callers that do not select a runtime.
# Execution paths must resolve get_api_version() at invocation time.
APPROVED_TOOL_VERSION = DEFAULT_API_VERSION
API_RUNTIME_DIRECTORY = api_runtime_directory(DEFAULT_API_VERSION)
API_CONTENT_TAR = api_content_path(DEFAULT_API_VERSION)
