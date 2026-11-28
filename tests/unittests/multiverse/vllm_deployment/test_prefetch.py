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

"""Tests for multiverse.vllm_deployment.prefetch."""

import json
import os
from pathlib import Path

import pytest

from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.config import ServerConfig
from multiverse.vllm_deployment.prefetch import MANIFEST_NAME
from multiverse.vllm_deployment.prefetch import prefetch_profile
from multiverse.vllm_deployment.prefetch import PrefetchError
from multiverse.vllm_deployment.prefetch import snapshot_destination
from multiverse.vllm_deployment.prefetch import STAGING_DIRECTORY

REVISION = "a" * 40
DIGEST = "1" * 64
PROFILE_ID = "example-8b"


def _registry():
  return ProfileRegistry.model_validate({
      "schema_version": 1,
      "profiles": {
          PROFILE_ID: {
              "repository": "Example/Model-8B",
              "revision": REVISION,
              "served_model_name": "example-8b",
              "tensor_parallel_size": 1,
              "max_model_len": 262144,
              "gpu_memory_utilization": 0.9,
              "max_num_seqs": 16,
              "max_num_batched_tokens": 65536,
              "dtype": "auto",
              "disable_custom_all_reduce": True,
              "enable_prefix_caching": True,
              "stream_interval": 20,
              "language_model_only": True,
              "enable_auto_tool_choice": True,
              "tool_call_parser": "hermes",
              "reasoning_parser": "deepseek_r1",
          }
      },
  })


def _runtime():
  return {
      "gpu_ids": ["0"],
      "shared_memory_bytes": 64 * 1024 * 1024,
      "tmpfs_bytes": 1024 * 1024,
      "pids_limit": 32,
      "log_max_size_bytes": 64 * 1024,
      "inference_max_body_bytes": 384 * 1024,
      "startup_timeout_seconds": 30,
  }


def _config(tmp_path: Path, *, with_hf_token: bool = False):
  model_root = tmp_path / "models"
  model_root.mkdir(mode=0o700)
  token_path = tmp_path / "secrets" / "huggingface.token"
  payload = {
      "schema_version": 1,
      "container_engine": "docker",
      "image_ref": f"registry.example.invalid/multiverse/vllm@sha256:{DIGEST}",
      "expected_image_id": f"sha256:{'2' * 64}",
      "expected_platform": "linux/amd64",
      "model_root": str(model_root),
      "runtime_cache_root": str(tmp_path / "cache"),
      "state_dir": str(tmp_path / "state"),
      "controller_id_file": str(tmp_path / "state" / "controller-id"),
      "state_file": str(tmp_path / "state" / "deployment.json"),
      "lock_file": str(tmp_path / "state" / "controller.lock"),
      "control_token_file": str(tmp_path / "secrets" / "control.token"),
      "inference_token_file": str(tmp_path / "secrets" / "inference.token"),
      "hf_token_file": str(token_path) if with_hf_token else None,
      "podman_home": None,
      "podman_runtime_dir": None,
      "controller_host": "127.0.0.1",
      "controller_port": 8000,
      "inference_host": "127.0.0.1",
      "inference_port": 8777,
      "container_port": 8000,
      "profiles": {PROFILE_ID: _runtime()},
  }
  config = ServerConfig.model_validate(payload)
  if with_hf_token:
    token_path.parent.mkdir(mode=0o700)
    token_path.write_text("hf_scoped_read_only_token\n", encoding="ascii")
    token_path.chmod(0o600)
  return config


def _successful_downloader(calls: list[dict] | None = None):
  def download(**kwargs):
    if calls is not None:
      calls.append(kwargs)
    destination = Path(kwargs["local_dir"])
    (destination / "config.json").write_text("{}\n", encoding="utf-8")
    weights = destination / "model.safetensors"
    weights.write_bytes(b"not-real-weights")
    return destination

  return download


def test_prefetch_downloads_exact_revision_and_publishes_manifest(tmp_path):
  registry = _registry()
  config = _config(tmp_path, with_hf_token=True)
  calls = []

  manifest = prefetch_profile(
      PROFILE_ID,
      registry,
      config,
      downloader=_successful_downloader(calls),
  )

  destination = snapshot_destination(PROFILE_ID, registry, config)
  assert destination.is_dir()
  assert manifest.path == str(destination)
  assert manifest.repository == "Example/Model-8B"
  assert manifest.revision == REVISION
  assert manifest.profile_hash == registry.profile_hash(PROFILE_ID)
  assert calls == [{
      "repo_id": "Example/Model-8B",
      "revision": REVISION,
      "local_dir": (
          config.model_root
          / STAGING_DIRECTORY
          / f"{PROFILE_ID}-{REVISION}.partial"
      ),
      "token": "hf_scoped_read_only_token",
  }]

  manifest_path = destination / MANIFEST_NAME
  manifest_json = json.loads(manifest_path.read_text(encoding="utf-8"))
  assert manifest_json == manifest.model_dump(mode="json")
  assert "hf_scoped_read_only_token" not in manifest_path.read_text(
      encoding="utf-8"
  )
  assert (manifest_path.stat().st_mode & 0o777) == 0o600
  assert not any((config.model_root / STAGING_DIRECTORY).iterdir())


def test_public_prefetch_explicitly_disables_ambient_hf_credentials(
    tmp_path, monkeypatch
):
  monkeypatch.setenv("HF_TOKEN", "ambient-token-must-not-be-used")
  calls = []
  prefetch_profile(
      PROFILE_ID,
      _registry(),
      _config(tmp_path),
      downloader=_successful_downloader(calls),
  )
  assert calls[0]["token"] is False


def test_exact_existing_snapshot_is_idempotent(tmp_path):
  registry = _registry()
  config = _config(tmp_path)
  first = prefetch_profile(
      PROFILE_ID, registry, config, downloader=_successful_downloader()
  )

  def must_not_download(**kwargs):
    raise AssertionError(f"unexpected download: {kwargs}")

  second = prefetch_profile(
      PROFILE_ID, registry, config, downloader=must_not_download
  )
  assert second == first


def test_mismatched_existing_snapshot_is_refused_without_overwrite(tmp_path):
  registry = _registry()
  config = _config(tmp_path)
  first = prefetch_profile(
      PROFILE_ID, registry, config, downloader=_successful_downloader()
  )
  destination = Path(first.path)
  manifest_path = destination / MANIFEST_NAME
  payload = json.loads(manifest_path.read_text(encoding="utf-8"))
  payload["repository"] = "Attacker/Different"
  manifest_path.write_text(json.dumps(payload), encoding="utf-8")

  with pytest.raises(PrefetchError, match="does not match"):
    prefetch_profile(
        PROFILE_ID,
        registry,
        config,
        downloader=lambda **kwargs: pytest.fail("must not redownload"),
    )
  assert (destination / "model.safetensors").read_bytes() == b"not-real-weights"


def test_existing_directory_without_manifest_is_refused(tmp_path):
  registry = _registry()
  config = _config(tmp_path)
  destination = snapshot_destination(PROFILE_ID, registry, config)
  destination.parent.mkdir(mode=0o700)
  destination.mkdir(mode=0o700)
  (destination / "partial.bin").write_bytes(b"partial")

  with pytest.raises(PrefetchError, match="manifest"):
    prefetch_profile(
        PROFILE_ID,
        registry,
        config,
        downloader=lambda **kwargs: pytest.fail("must not redownload"),
    )


def test_leftover_partial_snapshot_is_refused_for_operator_review(tmp_path):
  registry = _registry()
  config = _config(tmp_path)
  staging = config.model_root / STAGING_DIRECTORY
  staging.mkdir(mode=0o700)
  partial = staging / f"{PROFILE_ID}-{REVISION}.partial"
  partial.mkdir(mode=0o700)
  (partial / "untrusted.partial").write_bytes(b"partial")

  with pytest.raises(PrefetchError, match="partial snapshot already exists"):
    prefetch_profile(
        PROFILE_ID,
        registry,
        config,
        downloader=lambda **kwargs: pytest.fail("must not download"),
    )
  assert partial.exists()


def test_failed_download_is_sanitized_and_current_stage_is_cleaned(tmp_path):
  registry = _registry()
  config = _config(tmp_path, with_hf_token=True)
  secret = "hf_scoped_read_only_token"

  def fail(**kwargs):
    Path(kwargs["local_dir"], "partial.bin").write_bytes(b"partial")
    raise RuntimeError(f"provider reflected {secret}")

  with pytest.raises(PrefetchError, match="snapshot download failed") as caught:
    prefetch_profile(PROFILE_ID, registry, config, downloader=fail)
  assert secret not in str(caught.value)
  partial = (
      config.model_root / STAGING_DIRECTORY / f"{PROFILE_ID}-{REVISION}.partial"
  )
  assert not partial.exists()


def test_empty_and_out_of_root_downloads_are_refused(tmp_path):
  registry = _registry()
  config = _config(tmp_path)

  with pytest.raises(PrefetchError, match="empty"):
    prefetch_profile(
        PROFILE_ID,
        registry,
        config,
        downloader=lambda **kwargs: kwargs["local_dir"],
    )

  outside = tmp_path / "outside"
  outside.mkdir()
  (outside / "model.bin").write_bytes(b"outside")
  with pytest.raises(PrefetchError, match="outside its staging root"):
    prefetch_profile(
        PROFILE_ID,
        registry,
        config,
        downloader=lambda **kwargs: outside,
    )


def test_downloaded_symlinks_are_refused_and_never_published(tmp_path):
  registry = _registry()
  config = _config(tmp_path)
  outside = tmp_path / "outside-secret"
  outside.write_text("secret", encoding="utf-8")

  def symlink_download(**kwargs):
    destination = Path(kwargs["local_dir"])
    (destination / "config.json").write_text("{}", encoding="utf-8")
    (destination / "weights").symlink_to(outside)
    return destination

  with pytest.raises(PrefetchError, match="must not contain symlinks"):
    prefetch_profile(PROFILE_ID, registry, config, downloader=symlink_download)
  assert not snapshot_destination(PROFILE_ID, registry, config).exists()


def test_model_root_must_be_owned_nonwritable_and_not_a_symlink(tmp_path):
  registry = _registry()
  config = _config(tmp_path)
  config.model_root.chmod(0o777)
  with pytest.raises(PrefetchError, match="group- or world-writable"):
    prefetch_profile(
        PROFILE_ID, registry, config, downloader=_successful_downloader()
    )

  config.model_root.chmod(0o700)
  real = config.model_root
  alias = tmp_path / "model-alias"
  alias.symlink_to(real, target_is_directory=True)
  payload = config.model_dump(mode="json")
  payload["model_root"] = str(alias)
  symlink_config = ServerConfig.model_validate(payload)
  with pytest.raises(PrefetchError, match="must not contain symlinks"):
    prefetch_profile(
        PROFILE_ID,
        registry,
        symlink_config,
        downloader=_successful_downloader(),
    )


def test_unknown_or_unconfigured_profile_fails_before_download(tmp_path):
  config = _config(tmp_path)
  with pytest.raises((ValueError, PrefetchError)):
    prefetch_profile(
        "unknown", _registry(), config, downloader=_successful_downloader()
    )


def _registry_with_revision(revision):
  profile = _registry().profiles[PROFILE_ID].model_dump(mode="json")
  profile["revision"] = revision
  return ProfileRegistry.model_validate(
      {"schema_version": 1, "profiles": {PROFILE_ID: profile}}
  )


@pytest.mark.parametrize(
    ("revision", "found"),
    [
        (None, "it is not set"),
        ("main", "it is 'main'"),
        ("v1.0", "it is 'v1.0'"),
        ("995ad96", "it is '995ad96'"),
        ("A" * 40, f"it is '{'A' * 40}'"),
    ],
)
def test_prefetch_names_the_pinned_commit_it_needs(tmp_path, revision, found):
  """The model schema accepts a branch, a tag or no revision; prefetch
  publishes one immutable snapshot per commit and says so itself."""
  registry = _registry_with_revision(revision)
  config = _config(tmp_path)
  calls = []

  for use in (
      lambda: prefetch_profile(
          PROFILE_ID, registry, config, downloader=_successful_downloader(calls)
      ),
      lambda: snapshot_destination(PROFILE_ID, registry, config),
  ):
    with pytest.raises(PrefetchError) as error:
      use()
    message = str(error.value)
    assert message.startswith(
        f"{PROFILE_ID}: the secured deployment needs deployment.revision to"
        " be a full 40-character lowercase commit"
    )
    assert found in message
    assert "one immutable snapshot per commit" in message

  # Refused before any download and before any directory is created.
  assert calls == []
  assert list(config.model_root.iterdir()) == []


def test_prefetch_says_why_a_profile_is_unknown_or_unconfigured(tmp_path):
  config = _config(tmp_path)
  calls = []
  with pytest.raises(PrefetchError) as unknown:
    prefetch_profile(
        "unknown", _registry(), config, downloader=_successful_downloader(calls)
    )
  assert "unknown or unconfigured profile: unknown" in str(unknown.value)
  assert "no model file has that deployment.profile_id" in str(unknown.value)
  assert "self-hosted recipe" in str(unknown.value)

  other = _registry().profiles[PROFILE_ID].model_dump(mode="json")
  registry = ProfileRegistry.model_validate({
      "schema_version": 1,
      "profiles": {
          PROFILE_ID: other,
          "not-enabled": {**other, "served_model_name": "not-enabled"},
      },
  })
  with pytest.raises(PrefetchError) as unconfigured:
    prefetch_profile(
        "not-enabled",
        registry,
        config,
        downloader=_successful_downloader(calls),
    )
  assert "unknown or unconfigured profile: not-enabled" in str(
      unconfigured.value
  )
  assert "server configuration does not enable it" in str(unconfigured.value)
  assert calls == []
