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

"""Select the desktop or generic playground without changing API environments."""

from . import playgrounds
from . import settings


def bundle_for(environment: dict, view_mode: str | None) -> str | None:
  # A request without a view mode uses the environment's configured gui_bundle.
  if view_mode is None:
    return environment.get("gui_bundle")
  if view_mode == "tools":
    return environment.get("tools_gui_bundle") or str(
        settings.VISUALIZER_ROOT / "bundles" / "default"
    )
  if view_mode == "desktop":
    return environment.get("desktop_gui_bundle") or str(
        settings.VISUALIZER_ROOT / ".desktop-bundle"
    )
  raise ValueError("view_mode must be 'desktop' or 'tools'")


def configuration() -> dict:
  modes = {}
  for mode, label in (("desktop", "Desktop GUI"), ("tools", "Tools and state")):
    available = bool(settings.ENVIRONMENTS)
    for environment in settings.ENVIRONMENTS.values():
      try:
        playgrounds.check_bundle(
            bundle_for(environment, mode), environment.get("apis_dir")
        )
      except playgrounds.PlaygroundError:
        available = False
        break
    modes[mode] = {"label": label, "available": available}
  return {
      "playground_modes": modes,
      "default_playground_mode": (
          "desktop" if modes["desktop"]["available"] else "tools"
      ),
  }
