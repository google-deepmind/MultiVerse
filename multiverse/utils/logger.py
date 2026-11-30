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

"""Logging setup."""

import logging
from pathlib import Path

from multiverse import config


def setup_logging():
  """
  Set up root logger with console and file handlers.
  This should be called once at application startup.
  """
  logger = logging.getLogger()  # Root logger
  if logger.handlers:
    return  # Already configured

  logger.setLevel(config.LOG_LEVEL)

  formatter = logging.Formatter(
      "[%(asctime)s] %(levelname)s - %(name)s: %(message)s"
  )

  # Console handler
  console_handler = logging.StreamHandler()
  console_handler.setFormatter(formatter)
  logger.addHandler(console_handler)

  # File handler (per-run)
  if config.LOG_TO_FILE:
    log_file = Path(config.CURRENT_LOG_FILE)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_file)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
