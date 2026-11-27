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

"""
LLM Evaluator Package

A Python package for database-state, final-response, and rubric evaluation.
"""

from .diff_calculator import DiffCalculator
from .evaluator import Evaluator
from .prompt_templates import PromptTemplate
from .prompt_templates import SimplePromptTemplate
from .record import VerificationRecord

__version__ = "1.0.0"
__author__ = "LLM Evaluator Team"

__all__ = [
    "Evaluator",
    "VerificationRecord",
    "PromptTemplate",
    "SimplePromptTemplate",
    "DiffCalculator",
]
