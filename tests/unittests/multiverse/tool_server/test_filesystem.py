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

"""Filesystem admission tests for the MultiVerse tool server."""

import os

import pytest

from multiverse.tool_server import filesystem as filesystem_policy
from multiverse.tool_server.filesystem import activate_agent_file_root
from multiverse.tool_server.filesystem import APPROVED_FILESYSTEM_ARGUMENTS
from multiverse.tool_server.filesystem import APPROVED_FILESYSTEM_RESULTS
from multiverse.tool_server.filesystem import cleanup_brokered_files
from multiverse.tool_server.filesystem import FILESYSTEM_PRODUCERS
from multiverse.tool_server.filesystem import materialize_route_filesystem_result
from multiverse.tool_server.filesystem import normalize_route_filesystem_arguments
from multiverse.tool_server.filesystem import prepare_agent_file_root
from multiverse.tool_server.filesystem import prepare_route_filesystem_arguments
from multiverse.tool_server.filesystem import ProducerSpec
from multiverse.tool_server.filesystem import restore_persisted_filesystem_arguments

_REVIEWED_FILESYSTEM_ROUTES = (
    ("/slick/upload_file", ("/file_path",)),
    ("/gridwell_drive/create_file_or_folder", ("/media_body/filePath",)),
    (
        "/gridwell_drive/update_file_metadata_or_content",
        ("/media_body/filePath",),
    ),
    ("/whatsup/send_audio_message", ("/media_path",)),
    ("/whatsup/send_file", ("/media_path",)),
    ("/zira/add_attachment", ("/file_path",)),
    ("/docfluence/create_content_attachments", ("/file",)),
    ("/docfluence/update_attachment_data", ("/file",)),
)

_REVIEWED_FILESYSTEM_RESULT_ROUTES = (
    (
        "/whatsup/download_media",
        "/file_path",
        ".whatsup_simulation_media_cache",
    ),
)

_REVIEWED_FILESYSTEM_PRODUCERS = (
    ("/zira/download_attachment", ProducerSpec(mode="scratch_cwd")),
    (
        "/whatsup/download_media",
        ProducerSpec(
            mode="rehome_result",
            pointer="/file_path",
            source_root=os.path.join(
                os.path.expanduser("~"),
                ".whatsup_simulation_media_cache",
            ),
        ),
    ),
)


def test_activate_agent_file_root_captures_relative_tool_outputs(
    tmp_path, monkeypatch
):
  monkeypatch.chdir(tmp_path)
  root = activate_agent_file_root(str(tmp_path / "scratch"))

  with open("downloaded.txt", "wb") as file:
    file.write(b"downloaded")

  assert os.getcwd() == root
  assert os.path.samefile(
      os.path.join(root, "downloaded.txt"), "downloaded.txt"
  )


def test_exact_filesystem_pointer_is_confined_to_scratch(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  arguments = {"file_path": "upload.txt", "channel": "C1"}

  normalize_route_filesystem_arguments("/slick/upload_file", arguments, root)

  assert arguments == {
      "file_path": os.path.join(root, "upload.txt"),
      "channel": "C1",
  }


@pytest.mark.parametrize(("route", "pointers"), _REVIEWED_FILESYSTEM_ROUTES)
def test_filesystem_route_has_the_reviewed_pointers(route, pointers):
  assert APPROVED_FILESYSTEM_ARGUMENTS[route] == pointers


def test_filesystem_policy_contains_only_reviewed_routes():
  reviewed_routes = {route for route, _ in _REVIEWED_FILESYSTEM_ROUTES}
  assert set(APPROVED_FILESYSTEM_ARGUMENTS) == reviewed_routes


def test_producer_result_policy_contains_only_reviewed_routes():
  reviewed_routes = {route for route, *_ in _REVIEWED_FILESYSTEM_RESULT_ROUTES}
  assert set(APPROVED_FILESYSTEM_RESULTS) == reviewed_routes
  for route, pointer, root in _REVIEWED_FILESYSTEM_RESULT_ROUTES:
    assert APPROVED_FILESYSTEM_RESULTS[route] == (
        (pointer, os.path.join(os.path.expanduser("~"), root)),
    )


def test_producer_inventory_contains_every_reviewed_local_file_producer():
  assert FILESYSTEM_PRODUCERS == dict(_REVIEWED_FILESYSTEM_PRODUCERS)
  assert {spec.mode for spec in FILESYSTEM_PRODUCERS.values()} <= {
      "scratch_cwd",
      "scratch_path",
      "rehome_result",
      "inline_content",
      "remote_reference",
  }
  assert {
      route: ((spec.pointer, spec.source_root),)
      for route, spec in FILESYSTEM_PRODUCERS.items()
      if spec.mode == "rehome_result"
  } == APPROVED_FILESYSTEM_RESULTS


def _producer_policy(route, producer_root):
  return {route: (("/file_path", str(producer_root)),)}


def test_producer_result_is_materialized_into_scratch(tmp_path):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  source = producer_root / "invoice.pdf"
  source.write_bytes(b"invoice")
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  result = {"success": True, "file_path": str(source), "mime": "pdf"}

  materialized = materialize_route_filesystem_result(
      "/whatsup/download_media",
      result,
      scratch,
      _producer_policy("/whatsup/download_media", producer_root),
  )

  copied = materialized["file_path"]
  assert result["file_path"] == str(source)
  assert copied.startswith(scratch + "/.multiverse-download-")
  assert copied.endswith(".pdf")
  assert open(copied, "rb").read() == b"invoice"
  assert os.stat(copied).st_mode & 0o777 == 0o600
  assert os.stat(copied).st_uid == os.stat(scratch).st_uid
  assert os.stat(copied).st_gid == os.stat(scratch).st_gid
  assert source.read_bytes() == b"invoice"


def test_producer_result_larger_than_64_mib_has_no_policy_cap(tmp_path):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  source = producer_root / "recording.bin"
  size = 64 * 1024 * 1024 + 1
  with open(source, "wb") as file:
    file.seek(size - 1)
    file.write(b"x")
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))

  materialized = materialize_route_filesystem_result(
      "/whatsup/download_media",
      {"file_path": str(source)},
      scratch,
      _producer_policy("/whatsup/download_media", producer_root),
  )

  assert os.path.getsize(materialized["file_path"]) == size


@pytest.mark.parametrize("returned_path", ["downloaded.ogg", "nested/file.ogg"])
def test_producer_result_already_in_scratch_is_validated_in_place(
    tmp_path, returned_path
):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  absolute = os.path.join(scratch, returned_path)
  os.makedirs(os.path.dirname(absolute), exist_ok=True)
  with open(absolute, "wb") as file:
    file.write(b"audio")

  materialized = materialize_route_filesystem_result(
      "/whatsup/download_media",
      {"file_path": returned_path},
      scratch,
      _producer_policy("/whatsup/download_media", producer_root),
  )

  assert materialized == {"file_path": absolute}


def test_optional_producer_result_path_may_be_null(tmp_path):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))

  assert materialize_route_filesystem_result(
      "/whatsup/download_media",
      {"success": False, "file_path": None},
      scratch,
      _producer_policy("/whatsup/download_media", producer_root),
  ) == {"success": False, "file_path": None}


@pytest.mark.parametrize("unsafe_path", ["/proc/1/environ", "/content/key"])
def test_producer_result_rejects_paths_outside_exact_source_root(
    tmp_path, unsafe_path
):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))

  with pytest.raises(ValueError, match="stay inside"):
    materialize_route_filesystem_result(
        "/whatsup/download_media",
        {"file_path": unsafe_path},
        scratch,
        _producer_policy("/whatsup/download_media", producer_root),
    )


def test_producer_result_rejects_symlink_and_special_file(tmp_path):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  target = producer_root / "target.pdf"
  target.write_bytes(b"target")
  symlink = producer_root / "link.pdf"
  symlink.symlink_to(target)
  fifo = producer_root / "pipe"
  os.mkfifo(fifo)
  policy = _producer_policy("/whatsup/download_media", producer_root)

  with pytest.raises(ValueError, match="opened safely"):
    materialize_route_filesystem_result(
        "/whatsup/download_media",
        {"file_path": str(symlink)},
        scratch,
        policy,
    )
  with pytest.raises(ValueError, match="regular file"):
    materialize_route_filesystem_result(
        "/whatsup/download_media",
        {"file_path": str(fifo)},
        scratch,
        policy,
    )


@pytest.mark.parametrize("value", [42, {}, "", "../secret"])
def test_producer_result_rejects_invalid_path_shapes(tmp_path, value):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))

  with pytest.raises(ValueError):
    materialize_route_filesystem_result(
        "/whatsup/download_media",
        {"file_path": value},
        scratch,
        _producer_policy("/whatsup/download_media", producer_root),
    )


def test_producer_result_rolls_back_copies_after_later_failure(tmp_path):
  producer_root = tmp_path / "producer"
  producer_root.mkdir()
  source = producer_root / "first.pdf"
  source.write_bytes(b"first")
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))

  with pytest.raises(ValueError, match="stay inside"):
    materialize_route_filesystem_result(
        "/whatsup/download_media",
        {"file_path": [str(source), "/proc/1/environ"]},
        scratch,
        _producer_policy("/whatsup/download_media", producer_root),
    )

  assert os.listdir(scratch) == []


def test_unlisted_producer_result_path_is_ordinary_data(tmp_path):
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  result = {"file_path": "/content/ordinary-text"}

  assert (
      materialize_route_filesystem_result("/zira/search", result, scratch)
      is result
  )


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "/content/tool_use_metadata.json",
        "/proc/1/environ",
        "../secret",
        "nested/../../secret",
    ],
)
def test_filesystem_pointer_rejects_paths_outside_scratch(
    tmp_path, unsafe_path
):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  with pytest.raises(ValueError):
    normalize_route_filesystem_arguments(
        "/slick/upload_file", {"file_path": unsafe_path}, root
    )


def test_nested_pointer_and_lists_are_normalized(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  arguments = {"media_body": [{"filePath": "one.bin"}, {"filePath": "two.bin"}]}

  normalize_route_filesystem_arguments(
      "/gridwell_drive/create_file_or_folder", arguments, root
  )

  assert arguments["media_body"] == [
      {"filePath": os.path.join(root, "one.bin")},
      {"filePath": os.path.join(root, "two.bin")},
  ]


def test_symlink_cannot_escape_scratch(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  os.symlink("/etc", os.path.join(root, "escape"))

  with pytest.raises(ValueError, match="symlink"):
    normalize_route_filesystem_arguments(
        "/slick/upload_file", {"file_path": "escape/passwd"}, root
    )


def test_path_like_data_on_unlisted_route_is_not_rewritten(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  arguments = {"path": "/business/unit/name"}

  normalize_route_filesystem_arguments("/zira/search", arguments, root)

  assert arguments == {"path": "/business/unit/name"}


def test_broker_copy_is_immutable_and_preserves_semantic_path(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  source = os.path.join(root, "upload.txt")
  with open(source, "wb") as file:
    file.write(b"original")
  arguments = {"file_path": source}

  semantic, brokered = prepare_route_filesystem_arguments(
      "/slick/upload_file", arguments, root
  )
  try:
    assert semantic == {"file_path": source}
    assert arguments["file_path"] != source
    assert not arguments["file_path"].startswith(root + "/")
    with open(source, "wb") as file:
      file.write(b"changed")
    with open(arguments["file_path"], "rb") as file:
      assert file.read() == b"original"
  finally:
    cleanup_brokered_files(brokered)
  assert not os.path.exists(arguments["file_path"])


def test_path_swap_to_symlink_after_normalization_is_rejected(
    tmp_path, monkeypatch
):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  source = os.path.join(root, "upload.txt")
  with open(source, "wb") as file:
    file.write(b"safe")
  original_open = filesystem_policy._open_regular_file_beneath

  def swap_then_open(path, allowed_root):
    os.unlink(path)
    os.symlink("/etc/passwd", path)
    return original_open(path, allowed_root)

  monkeypatch.setattr(
      filesystem_policy, "_open_regular_file_beneath", swap_then_open
  )
  with pytest.raises(ValueError, match="opened safely"):
    prepare_route_filesystem_arguments(
        "/slick/upload_file", {"file_path": source}, root
    )


def test_broker_rejects_special_files(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  fifo = os.path.join(root, "pipe")
  os.mkfifo(fifo)
  with pytest.raises(ValueError, match="regular file"):
    prepare_route_filesystem_arguments(
        "/slick/upload_file", {"file_path": fifo}, root
    )


def test_broker_accepts_regular_file_larger_than_64_mib(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  source = os.path.join(root, "large-upload.bin")
  size = 64 * 1024 * 1024 + 1
  with open(source, "wb") as file:
    file.seek(size - 1)
    file.write(b"x")

  arguments = {"file_path": source}
  semantic, brokered = prepare_route_filesystem_arguments(
      "/slick/upload_file", arguments, root
  )
  try:
    assert semantic == {"file_path": source}
    assert os.path.getsize(arguments["file_path"]) == size
  finally:
    cleanup_brokered_files(brokered)


def test_persisted_media_path_is_restored_before_broker_cleanup(tmp_path):
  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  source = os.path.join(root, "message.mp3")
  with open(source, "wb") as file:
    file.write(b"audio")
  arguments = {"media_path": source}
  semantic, brokered = prepare_route_filesystem_arguments(
      "/whatsup/send_audio_message", arguments, root
  )
  converted = os.path.splitext(arguments["media_path"])[0] + ".ogg"
  with open(converted, "wb") as file:
    file.write(b"converted")

  namespace = {"DB": {"messages": []}}
  exec(
      "def send_audio_message(media_path):\n"
      "  DB['messages'].append({'simulated_local_path': media_path})\n",
      namespace,
  )
  namespace["DB"]["messages"].append({"simulated_local_path": converted})

  try:
    restored = restore_persisted_filesystem_arguments(
        "/whatsup/send_audio_message",
        namespace["send_audio_message"],
        arguments,
        semantic,
    )
    assert restored == 1
    assert namespace["DB"]["messages"] == [{"simulated_local_path": source}]
  finally:
    cleanup_brokered_files(brokered)

  assert not os.path.exists(arguments["media_path"])
  assert not os.path.exists(converted)
