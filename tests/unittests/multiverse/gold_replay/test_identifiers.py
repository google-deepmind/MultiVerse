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

"""Tests for multiverse.gold_replay.identifiers."""

import unittest

from multiverse.exceptions import UnscoredExecutionError
from multiverse.gold_replay import identifiers as gold_identifiers
from multiverse.gold_replay.engine import armed_ledger
from multiverse.gold_replay.engine import GoldCall
from multiverse.gold_replay.engine import learn_identifier_bindings

OLD_ID = "11111111-1111-4111-8111-111111111111"
FIRST_ID = "22222222-2222-4222-8222-222222222222"
SECOND_ID = "33333333-3333-4333-8333-333333333333"

FILE_SUITES = (
    (
        "gridwell",
        "gridwell_drive",
        "gridwell_docs",
        "gridwell_slides",
        "gridwell_sheets",
    ),
)


def call(name, arguments=None, response=None):
  return GoldCall(
      name=name,
      arguments=arguments or {},
      batch_index=0,
      call_index=0,
      recorded_response=repr(response),
  )


class TestGoldIdentifierBindingConflicts(unittest.TestCase):

  def test_same_binding_may_recur(self):
    ledger = armed_ledger({})
    for _ in range(2):
      learn_identifier_bindings(repr({"id": OLD_ID}), {"id": FIRST_ID}, ledger)
    self.assertEqual(ledger.bindings, {OLD_ID: FIRST_ID})

  def test_two_live_targets_for_one_recorded_id_fail_closed(self):
    ledger = armed_ledger({})
    learn_identifier_bindings(repr({"id": OLD_ID}), {"id": FIRST_ID}, ledger)
    with self.assertRaises(UnscoredExecutionError) as raised:
      learn_identifier_bindings(repr({"id": OLD_ID}), {"id": SECOND_ID}, ledger)
    self.assertEqual(
        raised.exception.error_kind, "gold_identifier_binding_ambiguous"
    )
    self.assertEqual(ledger.bindings, {OLD_ID: FIRST_ID})

  def test_reordered_records_are_not_conflicting_id_mints(self):
    ledger = armed_ledger({})
    learn_identifier_bindings(repr({"id": OLD_ID}), {"id": FIRST_ID}, ledger)
    learn_identifier_bindings(
        repr([{"id": OLD_ID}, {"id": SECOND_ID}]),
        [{"id": SECOND_ID}, {"id": OLD_ID}],
        ledger,
    )
    self.assertEqual(ledger.bindings, {OLD_ID: FIRST_ID})
    self.assertEqual(ledger.refusals, [])

  def test_initial_state_values_are_refused_before_conflict_detection(self):
    ledger = armed_ledger({"item": {"id": OLD_ID}})
    learn_identifier_bindings(repr({"id": OLD_ID}), {"id": FIRST_ID}, ledger)
    learn_identifier_bindings(repr({"id": OLD_ID}), {"id": SECOND_ID}, ledger)
    self.assertEqual(ledger.bindings, {})
    self.assertEqual(
        [entry.reason for entry in ledger.refusals],
        ["initial_state_value", "initial_state_value"],
    )


class TestFileIdentifiers(unittest.TestCase):

  def test_each_file_service_shares_created_ids_with_its_drive(self):
    for namespace, drive, docs, slides, sheets in FILE_SUITES:
      for name, field in (
          (drive + "_create_file_or_folder", "id"),
          (docs + "_create_document", "documentId"),
          (slides + "_create_presentation", "presentationId"),
          (sheets + "_create_spreadsheet", "spreadsheetId"),
      ):
        with self.subTest(name=name):
          ledger = armed_ledger({})
          gold_identifiers.learn_call(
              call(name, response={field: OLD_ID}), {field: FIRST_ID}, ledger
          )
          self.assertEqual(
              ledger.typed_bindings,
              {namespace + ".file:me": {OLD_ID: FIRST_ID}},
          )
          self.assertEqual(ledger.bindings, {})
          arguments = {"fileId": OLD_ID}
          self.assertEqual(
              gold_identifiers.rebind_call(
                  call(drive + "_get_file_metadata_or_content", arguments),
                  ledger,
                  [],
              ),
              {"fileId": FIRST_ID},
          )
          self.assertEqual(arguments, {"fileId": OLD_ID})

  def test_sheets_snake_case_argument_uses_only_its_typed_file_domain(self):
    for namespace, drive, docs, slides, sheets in FILE_SUITES:
      with self.subTest(namespace=namespace):
        ledger = armed_ledger({})
        gold_identifiers.learn_call(
            call(
                sheets + "_create_spreadsheet",
                response={"spreadsheetId": OLD_ID},
            ),
            {"spreadsheetId": FIRST_ID},
            ledger,
        )
        # A conflicting untyped mapping must not replace a scoped file ID.
        ledger.bindings[OLD_ID] = SECOND_ID
        read = call(sheets + "_get_spreadsheet", {"spreadsheet_id": OLD_ID})
        applied = []
        self.assertEqual(
            gold_identifiers.rebind_call(read, ledger, applied),
            {"spreadsheet_id": FIRST_ID},
        )
        self.assertEqual(len(applied), 1)
        self.assertEqual(
            applied[0].context, "typed-domain:" + namespace + ".file:me"
        )
        self.assertEqual(read.arguments, {"spreadsheet_id": OLD_ID})

  def test_sheets_snake_case_argument_resolves_the_same_parent_as_camel_case(
      self,
  ):
    for namespace, drive, docs, slides, sheets in FILE_SUITES:
      with self.subTest(namespace=namespace):
        ledger = armed_ledger({})
        gold_identifiers.learn_call(
            call(
                sheets + "_create_spreadsheet",
                response={"spreadsheetId": OLD_ID},
            ),
            {"spreadsheetId": FIRST_ID},
            ledger,
        )
        for field in ("spreadsheetId", "spreadsheet_id"):
          read = call(sheets + "_get_spreadsheet", {field: OLD_ID})
          self.assertEqual(gold_identifiers.parent_file(read, ledger), FIRST_ID)
        other = call(sheets + "_get_spreadsheet", {"spreadsheet_id": SECOND_ID})
        self.assertEqual(gold_identifiers.parent_file(other, ledger), SECOND_ID)

  def test_revision_and_object_bindings_follow_the_parent_file(self):
    for namespace, drive, docs, slides, sheets in FILE_SUITES:
      with self.subTest(namespace=namespace):
        ledger = armed_ledger({})
        gold_identifiers.learn_call(
            call(
                slides + "_create_presentation",
                response={
                    "presentationId": OLD_ID,
                },
            ),
            {"presentationId": FIRST_ID},
            ledger,
        )
        gold_identifiers.learn_call(
            call(
                slides + "_get_presentation",
                {"presentationId": OLD_ID},
                {
                    "revisionId": "revision_101",
                    "slides": [{"objectId": "object_101"}],
                },
            ),
            {
                "revisionId": "revision_202",
                "slides": [{"objectId": "object_202"}],
            },
            ledger,
        )
        self.assertEqual(
            ledger.typed_bindings[namespace + ".revision:" + FIRST_ID],
            {"revision_101": "revision_202"},
        )
        self.assertEqual(
            ledger.typed_bindings[namespace + ".object:" + FIRST_ID],
            {"object_101": "object_202"},
        )
        arguments = {
            "presentationId": OLD_ID,
            "writeControl": {"requiredRevisionId": "revision_101"},
            "requests": [
                {"deleteObject": {"objectId": "object_101"}},
                {"createShape": {"objectId": "object_101"}},
            ],
        }
        updated = gold_identifiers.rebind_call(
            call(slides + "_batch_update_presentation", arguments), ledger, []
        )
        self.assertEqual(updated["presentationId"], FIRST_ID)
        self.assertEqual(
            updated["writeControl"]["requiredRevisionId"], "revision_202"
        )
        self.assertEqual(
            updated["requests"][0]["deleteObject"]["objectId"], "object_202"
        )
        self.assertEqual(
            updated["requests"][1]["createShape"]["objectId"], "object_101"
        )
        arguments["presentationId"] = "unrelated_file"
        self.assertEqual(
            gold_identifiers.rebind_call(
                call(slides + "_batch_update_presentation", arguments),
                ledger,
                [],
            ),
            arguments,
        )

  def test_drive_query_uses_suite_and_account_scoped_file_ids(self):
    for namespace, drive, docs, slides, sheets in FILE_SUITES:
      with self.subTest(namespace=namespace):
        ledger = armed_ledger({})
        gold_identifiers.learn_call(
            call(drive + "_create_file_or_folder", response={"id": OLD_ID}),
            {"id": FIRST_ID},
            ledger,
        )
        query = f"'{OLD_ID}' in parents"
        rebound = gold_identifiers.rebind_call(
            call(drive + "_list_user_files", {"q": query}), ledger, []
        )
        self.assertEqual(rebound["q"], f"'{FIRST_ID}' in parents")
        self.assertEqual(
            gold_identifiers.rebind_call(
                call(
                    drive + "_list_user_files", {"q": query, "userId": "other"}
                ),
                ledger,
                [],
            )["q"],
            query,
        )

  def test_unrelated_service_retains_baseline_binding(self):
    ledger = armed_ledger({})
    gold_identifiers.learn_call(
        call("gridwell_calendar_get_event", response={"id": OLD_ID}),
        {"id": FIRST_ID},
        ledger,
    )
    self.assertEqual(ledger.bindings, {OLD_ID: FIRST_ID})
    self.assertEqual(ledger.typed_bindings, {})

  def test_drive_parent_arrays_use_the_scoped_folder_binding(self):
    for namespace, drive, *_ in FILE_SUITES:
      with self.subTest(namespace=namespace):
        ledger = armed_ledger({})
        gold_identifiers.learn_call(
            call(drive + "_create_file_or_folder", response={"id": OLD_ID}),
            {"id": FIRST_ID},
            ledger,
        )
        arguments = {
            "body": {
                "parents": [OLD_ID, "existing_folder"],
                "description": OLD_ID,
                "appProperties": {"parents": [OLD_ID]},
            },
        }
        applied = []
        rebound = gold_identifiers.rebind_call(
            call(drive + "_create_file_or_folder", arguments), ledger, applied
        )
        self.assertEqual(
            rebound["body"]["parents"], [FIRST_ID, "existing_folder"]
        )
        self.assertEqual(rebound["body"]["description"], OLD_ID)
        self.assertEqual(
            rebound["body"]["appProperties"], {"parents": [OLD_ID]}
        )
        self.assertEqual(
            arguments["body"]["parents"], [OLD_ID, "existing_folder"]
        )
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0].path, "body.parents[0]")
        self.assertEqual(
            applied[0].context, "typed-domain:" + namespace + ".file:me"
        )

  def test_drive_parent_lists_replace_complete_ids_and_preserve_whitespace(
      self,
  ):
    for namespace, drive, *_ in FILE_SUITES:
      with self.subTest(namespace=namespace):
        ledger = armed_ledger({})
        ledger.typed_bindings[namespace + ".file:me"] = {"folder_1": "folder_2"}
        arguments = {
            "addParents": "folder_1, folder_10, existing_folder",
            "removeParents": " folder_1 ,folder_1",
        }
        applied = []
        self.assertEqual(
            gold_identifiers.rebind_call(
                call(drive + "_update_file_metadata_or_content", arguments),
                ledger,
                applied,
            ),
            {
                "addParents": "folder_2, folder_10, existing_folder",
                "removeParents": " folder_2 ,folder_2",
            },
        )
        self.assertEqual(len(applied), 3)
        self.assertEqual(arguments["removeParents"], " folder_1 ,folder_1")

  def test_drive_parent_fields_never_use_other_accounts_or_global_bindings(
      self,
  ):
    ledger = armed_ledger({})
    ledger.typed_bindings["gridwell.file:me"] = {OLD_ID: FIRST_ID}
    ledger.bindings[OLD_ID] = SECOND_ID
    arguments = {
        "body": {"parents": [OLD_ID]},
        "addParents": OLD_ID,
        "removeParents": OLD_ID,
    }
    request = dict(arguments, userId="other")
    applied = []
    self.assertEqual(
        gold_identifiers.rebind_call(
            call("gridwell_drive_update_file_metadata_or_content", request),
            ledger,
            applied,
        ),
        request,
    )
    self.assertEqual(applied, [])

  def test_initial_ids_and_conflicting_targets_fail_closed(self):
    name = "gridwell_drive_create_file_or_folder"
    create = call(name, response={"id": OLD_ID})
    protected = armed_ledger({"id": OLD_ID})
    with self.assertRaises(UnscoredExecutionError) as raised:
      gold_identifiers.learn_call(create, {"id": FIRST_ID}, protected)
    self.assertEqual(raised.exception.error_kind, "typed_identifier_protected")
    self.assertEqual(protected.typed_bindings, {})
    ledger = armed_ledger({})
    gold_identifiers.learn_call(create, {"id": FIRST_ID}, ledger)
    with self.assertRaises(UnscoredExecutionError) as raised:
      gold_identifiers.learn_call(create, {"id": SECOND_ID}, ledger)
    self.assertEqual(raised.exception.error_kind, "typed_identifier_ambiguous")


if __name__ == "__main__":
  unittest.main()
