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

"""The output folder of a process: the default and the one of --output."""

from pathlib import Path
import shutil
import subprocess
import sys

from multiverse import config


def test_the_default_output_folder_is_output_of_the_repository():
  assert config.OUTPUT_DIR == config.PROJECT_ROOT / "output"
  assert config.output_arguments() == []


def test_set_output_dir_moves_every_path_and_creates_its_folders(tmp_path):
  config.set_output_dir(tmp_path / "out")

  output = (tmp_path / "out").resolve()
  assert config.OUTPUT_DIR == output
  assert config.RESULTS_DIR == output / "results"
  assert config.LOGS_DIR == output / "logs"
  assert config.SAMPLES_DIR == output / "samples"
  assert config.CURRENT_LOG_FILE.parent == output / "logs"
  assert all(
      folder.is_dir()
      for folder in (config.RESULTS_DIR, config.LOGS_DIR, config.SAMPLES_DIR)
  )
  assert config.output_arguments() == ["--output", str(output)]


def test_a_command_that_only_reads_creates_no_folder(tmp_path):
  config.set_output_dir(tmp_path / "mistyped", create=False)

  assert config.RESULTS_DIR == (tmp_path / "mistyped" / "results").resolve()
  assert not (tmp_path / "mistyped").exists()


def test_import_in_read_only_checkout_and_default_log_writer(tmp_path):
  checkout = tmp_path / "checkout"
  package = checkout / "multiverse"
  (package / "utils").mkdir(parents=True)
  (package / "__init__.py").touch()
  shutil.copyfile(config.__file__, package / "config.py")
  shutil.copyfile(
      Path(config.__file__).parent / "utils/logger.py",
      package / "utils/logger.py",
  )

  # Run a fresh interpreter for each operation so it imports the copied
  # config with this checkout as PROJECT_ROOT.
  def run(source):
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1])\n" + source,
            str(checkout),
            str(tmp_path / "external"),
        ],
        check=True,
    )

  checkout.chmod(0o555)
  try:
    run("from multiverse import config\nconfig.set_output_dir(sys.argv[2])")
    assert (tmp_path / "external/results").is_dir()
    assert not (checkout / "output").exists()
  finally:
    checkout.chmod(0o755)

  run("from multiverse.utils.logger import setup_logging\nsetup_logging()")
  assert list((checkout / "output/logs").glob("eval_run_*.log"))
