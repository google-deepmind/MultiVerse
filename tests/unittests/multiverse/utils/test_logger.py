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

"""Tests for utils.logger.setup_logging."""

import logging
import os
import tempfile
import unittest
from unittest.mock import patch

from multiverse.utils import logger as logger_module


class TestSetupLogging(unittest.TestCase):

  def setUp(self):
    """Wipe the root logger between tests; setup_logging() bails early if any
    handler is already attached, so a previous test's handler would mask the
    next call's effect.
    """
    self._original = logging.getLogger().handlers[:]
    logging.getLogger().handlers.clear()

  def tearDown(self):
    logging.getLogger().handlers.clear()
    for h in self._original:
      logging.getLogger().addHandler(h)

  def test_attaches_console_handler(self):
    with patch.object(logger_module, "config") as mock_cfg:
      mock_cfg.LOG_LEVEL = "INFO"
      mock_cfg.LOG_TO_FILE = False
      logger_module.setup_logging()
    handlers = logging.getLogger().handlers
    self.assertTrue(
        any(isinstance(h, logging.StreamHandler) for h in handlers),
        "expected a StreamHandler on the root logger",
    )

  def test_attaches_file_handler_when_enabled(self):
    with tempfile.TemporaryDirectory() as td:
      log_path = os.path.join(td, "run.log")
      with patch.object(logger_module, "config") as mock_cfg:
        mock_cfg.LOG_LEVEL = "DEBUG"
        mock_cfg.LOG_TO_FILE = True
        mock_cfg.CURRENT_LOG_FILE = log_path
        logger_module.setup_logging()
      handlers = logging.getLogger().handlers
      self.assertTrue(
          any(isinstance(h, logging.FileHandler) for h in handlers),
          "expected a FileHandler when LOG_TO_FILE=True",
      )

  def test_no_file_handler_when_disabled(self):
    with patch.object(logger_module, "config") as mock_cfg:
      mock_cfg.LOG_LEVEL = "INFO"
      mock_cfg.LOG_TO_FILE = False
      logger_module.setup_logging()
    handlers = logging.getLogger().handlers
    self.assertFalse(any(isinstance(h, logging.FileHandler) for h in handlers))

  def test_idempotent_when_handlers_exist(self):
    """A second call must NOT duplicate handlers (early return on line 13)."""
    with patch.object(logger_module, "config") as mock_cfg:
      mock_cfg.LOG_LEVEL = "INFO"
      mock_cfg.LOG_TO_FILE = False
      logger_module.setup_logging()
      count_before = len(logging.getLogger().handlers)
      logger_module.setup_logging()
      count_after = len(logging.getLogger().handlers)
    self.assertEqual(count_before, count_after)

  def test_sets_level_from_config(self):
    with patch.object(logger_module, "config") as mock_cfg:
      mock_cfg.LOG_LEVEL = "WARNING"
      mock_cfg.LOG_TO_FILE = False
      logger_module.setup_logging()
    self.assertEqual(logging.getLogger().level, logging.WARNING)


if __name__ == "__main__":
  unittest.main()
