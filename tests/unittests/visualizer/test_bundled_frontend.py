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

"""Tests for the bundled visualizer frontends."""

from pathlib import Path


def test_bundled_frontends_exist_and_use_relative_urls():
  root = Path(__file__).parents[3] / "visualizer"
  source = root / "gui-frontend" / "index.html"

  for flavor in ("default",):
    bundle = root / "bundles" / flavor / "gui" / "frontend" / "dist"
    server = root / "bundles" / flavor / "gui" / "backend" / "server.py"
    assert (bundle / "index.html").read_bytes() == source.read_bytes()
    html = (bundle / "index.html").read_text()
    assert "jget('api/services')" in html
    assert "jget(`api/services/${current}/state`)" in html
    assert "method:'PUT'" not in html
    server_source = server.read_text()
    assert "MULTIVERSE_PLAYGROUND_TOKEN" in server_source
    assert "PlaygroundAuthMiddleware" in server_source
