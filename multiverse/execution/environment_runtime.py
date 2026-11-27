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

"""Side-effecting filesystem, database, and connector setup for one task."""

import importlib
import os
import sys
from typing import List
from typing import Optional

from multiverse.config import CONTENT_DIR
from multiverse.tool_server.filesystem import activate_agent_file_root
from multiverse.tool_server.filesystem import DEFAULT_AGENT_FILE_ROOT
from multiverse.utils.notebook_utils import execute_db_init


class EnvironmentRuntime:
  """Activate MultiVerse content and initialize one task's runtime state."""

  def __init__(
      self,
      *,
      root_folder: Optional[str] = None,
      module_registry: Optional[dict] = None,
  ):
    self.root_folder = str(CONTENT_DIR) if root_folder is None else root_folder
    self.module_registry = {} if module_registry is None else module_registry

  def setup_file_system(self, setup_cells: List):
    """Add the active content directories to the module search path."""
    sys.path.append(os.path.join(self.root_folder))
    sys.path.append(os.path.join(self.root_folder, "APIs"))
    sys.path.append(os.path.join(self.root_folder, "Schemas"))
    sys.path.append(os.path.join(self.root_folder, "DBs"))
    sys.path.append(os.path.join(self.root_folder, "WS_DATA"))
    sys.path.append(os.path.join(self.root_folder, "workspace"))

  def prepare_db_init_script(
      self, setup_cells: List, is_cursor_sample: bool
  ) -> str:
    """Prepare database initialization script."""
    # Cursor and non-Cursor setup code are both self-contained. The flag is
    # retained because it controls prompt/runtime behavior outside this helper.
    del is_cursor_sample
    # The cells are the install code and the setup code, in that order.
    install_code, setup_code = setup_cells
    db_init = install_code or ""
    db_init += "\nimport os\n"
    db_init += setup_code or ""

    # Some initialization snippets use json.load(s) without importing json.
    # Supply that import in the snippet's execution namespace.
    if "import json" not in db_init and (
        "json.loads" in db_init or "json.load" in db_init
    ):
      db_init = "import json\n" + db_init

    return db_init

  def initialize_database(self, db_init: str):
    """Initialize database with the prepared script."""
    try:
      execute_db_init(db_init)
    except Exception as e:
      raise Exception(f"Error when initializing the DB: {e}")

  def import_modules(self, modules: List[str]):
    """Import required modules and store them in the shared task registry."""
    try:
      for mod in modules:
        print(mod)
        module = importlib.import_module(mod)
        self.module_registry[mod] = module
    except Exception as e:
      raise Exception(f"Error when importing the module: {e}")

  def activate_agent_file_root(self) -> str:
    """Confine relative producer outputs to this task's scratch namespace."""
    return activate_agent_file_root(
        os.environ.get("MULTIVERSE_AGENT_FILE_ROOT", DEFAULT_AGENT_FILE_ROOT)
    )
