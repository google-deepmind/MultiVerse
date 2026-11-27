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

"""Tests for utils.file_utils — small I/O helpers."""

import json
import os
import tempfile
import unittest

from multiverse.utils.file_utils import read_file
from multiverse.utils.file_utils import read_json_file


class TestReadFile(unittest.TestCase):

  def test_reads_existing_file(self):
    with tempfile.TemporaryDirectory() as td:
      path = os.path.join(td, "x.txt")
      with open(path, "w") as f:
        f.write("hello world")
      self.assertEqual(read_file(path), "hello world")

  def test_missing_file_returns_none(self):
    self.assertIsNone(read_file("/no/such/path/xyz.txt"))


class TestReadJsonFile(unittest.TestCase):

  def test_reads_valid_json(self):
    with tempfile.TemporaryDirectory() as td:
      path = os.path.join(td, "x.json")
      with open(path, "w") as f:
        json.dump({"k": "v", "n": 42}, f)
      data = read_json_file(path)
      self.assertEqual(data, {"k": "v", "n": 42})

  def test_missing_file_returns_none(self):
    self.assertIsNone(read_json_file("/no/such/path/xyz.json"))

  def test_invalid_json_returns_none(self):
    with tempfile.TemporaryDirectory() as td:
      path = os.path.join(td, "bad.json")
      with open(path, "w") as f:
        f.write("not { valid")
      self.assertIsNone(read_json_file(path))


if __name__ == "__main__":
  unittest.main()
