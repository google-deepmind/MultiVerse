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

"""Dependency-light runtime and Docker resolution for the MultiVerse CLI."""

import contextlib
import datetime
import fcntl
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

import click
from multiverse_cli.api_archive import ApiReleaseError
from multiverse_cli.api_archive import archive_identity
from multiverse_cli.api_archive import build_archive
from multiverse_cli.api_archive import changed_files
from multiverse_cli.api_archive import FILE_LIST_NAME
from multiverse_cli.api_archive import release_file
from multiverse_cli.release import api_content_path
from multiverse_cli.release import API_CONTENT_TAR
from multiverse_cli.release import API_RUNTIME_DIRECTORY
from multiverse_cli.release import api_runtime_directory
from multiverse_cli.release import APPROVED_TOOL_VERSION
from multiverse_cli.release import get_api_version

_DOCKER_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HOST_SYNC_FINGERPRINT_VERSION = 1
_HOST_SYNC_INPUTS = ("uv.lock", "pyproject.toml", "cli/pyproject.toml")
_HOST_SYNC_LOCK_NAME = ".multiverse-venv-sync.lock"
_HOST_SYNC_STAMP_NAME = ".multiverse-venv-sync.stamp"


def _host_sync_fingerprint(repository_root: Path) -> str:
  digest = hashlib.sha256()
  digest.update(
      f"multiverse-host-sync-v{_HOST_SYNC_FINGERPRINT_VERSION}\0".encode()
  )

  for relative_path in _HOST_SYNC_INPUTS:
    content = (repository_root / relative_path).read_bytes()
    digest.update(relative_path.encode())
    digest.update(b"\0")
    digest.update(len(content).to_bytes(8, "big"))
    digest.update(content)

  python_version_path = repository_root / ".python-version"
  python_version = (
      python_version_path.read_bytes() if python_version_path.exists() else None
  )
  digest.update(b".python-version\0")
  if python_version is not None:
    digest.update(len(python_version).to_bytes(8, "big"))
    digest.update(python_version)
  else:
    digest.update(b"absent")

  pyvenv_path = repository_root / ".venv" / "pyvenv.cfg"
  version_line = None
  if pyvenv_path.exists():
    for line in pyvenv_path.read_text(encoding="utf-8").splitlines():
      if line.partition("=")[0].strip() == "version":
        version_line = line
        break
  digest.update(b".venv/pyvenv.cfg:version\0")
  digest.update((version_line or "absent").encode())
  return digest.hexdigest()


@contextlib.contextmanager
def _exclusive_host_sync_lock(repository_root: Path):
  lock_path = repository_root / _HOST_SYNC_LOCK_NAME
  flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  lock_fd = os.open(lock_path, flags, 0o644)
  try:
    lock_stat = os.fstat(lock_fd)
    if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
      raise RuntimeError("Host sync lock is not a safe user-owned file")
    os.fchmod(lock_fd, 0o644)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
      yield
    finally:
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
  finally:
    os.close(lock_fd)


def _write_host_sync_stamp(stamp_path: Path, fingerprint: str) -> None:
  descriptor, temporary_path = tempfile.mkstemp(
      dir=stamp_path.parent,
      prefix=f"{stamp_path.name}.",
  )
  try:
    with os.fdopen(descriptor, "w", encoding="ascii") as stamp_file:
      stamp_file.write(fingerprint + "\n")
      stamp_file.flush()
      os.fsync(stamp_file.fileno())
    os.replace(temporary_path, stamp_path)
  except BaseException:
    try:
      os.unlink(temporary_path)
    except FileNotFoundError:
      pass
    raise


def sync_host_environment(repository_root=".", *, run_command=None) -> bool:
  """Synchronize the shared host venv once per dependency fingerprint.

  Returns true when synchronization ran and false when a fresh, usable venv
  already existed. The repository-scoped lock serializes concurrent launchers.
  """
  repository_root = Path(repository_root).resolve()
  stamp_path = repository_root / _HOST_SYNC_STAMP_NAME
  interpreter_path = repository_root / ".venv" / "bin" / "python"
  run_command = subprocess.run if run_command is None else run_command

  with _exclusive_host_sync_lock(repository_root):
    fingerprint = _host_sync_fingerprint(repository_root)
    try:
      stamp_matches = (
          stamp_path.read_text(encoding="ascii").strip() == fingerprint
      )
    except OSError:
      stamp_matches = False
    if stamp_matches and interpreter_path.exists():
      return False

    run_command(["uv", "sync"], cwd=repository_root, check=True)
    run_command(
        ["uv", "pip", "install", "-e", "cli/"],
        cwd=repository_root,
        check=True,
    )
    _write_host_sync_stamp(
        stamp_path,
        _host_sync_fingerprint(repository_root),
    )
    return True


def _docker_build_lock_path() -> str:
  """Keep this dependency-light path in sync with the runner lock helper."""
  return os.path.join(
      tempfile.gettempdir(), f"multiverse-docker-build-{os.getuid()}.lock"
  )


@contextlib.contextmanager
def _exclusive_docker_build_lock():
  """Serialize Docker builds started by this user's MultiVerse CLIs."""
  flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
  lock_fd = os.open(_docker_build_lock_path(), flags, 0o600)
  try:
    lock_stat = os.fstat(lock_fd)
    if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
      raise RuntimeError("Docker build lock is not a safe user-owned file")
    os.fchmod(lock_fd, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
      yield
    finally:
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
  finally:
    os.close(lock_fd)


def require_docker_image_id(value: str, *, source: str) -> str:
  """Return a validated immutable Docker image ID."""
  image_id = (value or "").strip()
  if not _DOCKER_IMAGE_ID_RE.fullmatch(image_id):
    raise RuntimeError(
        f"Docker did not provide a valid immutable image ID for {source}"
    )
  return image_id


def build_docker_image(build_args: list[str]) -> str:
  """Build an image and return the exact ID written by ``--iidfile``."""
  with _exclusive_docker_build_lock():
    with tempfile.TemporaryDirectory(prefix="multiverse-docker-build-") as tmp:
      iid_path = os.path.join(tmp, "image.iid")
      subprocess.run(
          ["docker", "build", "--iidfile", iid_path, *build_args],
          check=True,
      )
      try:
        with open(iid_path, encoding="utf-8") as fh:
          image_id = fh.read()
      except OSError as exc:
        raise RuntimeError(
            "Docker build did not write its immutable image ID"
        ) from exc
  return require_docker_image_id(image_id, source="docker build")


def inspect_docker_image_id(image_ref: str) -> str:
  inspected = subprocess.run(
      ["docker", "image", "inspect", "--format", "{{.Id}}", image_ref],
      check=True,
      capture_output=True,
      text=True,
  )
  return require_docker_image_id(
      inspected.stdout, source=f"image {image_ref!r}"
  )


def resolve_docker_image_id(image_ref: str) -> str:
  """Resolve a prebuilt reference once, pulling only when it is not local."""
  try:
    return inspect_docker_image_id(image_ref)
  except subprocess.CalledProcessError:
    subprocess.run(["docker", "pull", image_ref], check=True)
    return inspect_docker_image_id(image_ref)


HUB_REFERENCE_PREFIX = "hf://"
INPUT_HELP = (
    "Dataset reference: a Parquet task file, a directory with the Parquet"
    " files of one setting, or"
    " hf://datasets/<repository>[@<revision>]/<path>, for example"
    " hf://datasets/google/MultiVerse@v1.1.0/data/ST."
)


# The released tasks are a Hugging Face dataset with one directory for each
# task setting. A data release is a revision of it named after the version,
# and is selected on its own: it is not tied to the API release.
RELEASED_DATASET = "google/MultiVerse"
TASK_SETTINGS = ("ST", "IF", "MT", "MTIF")
DEFAULT_DATA_VERSION = "v1.1.0"

# The harnesses of `multiverse eval --harness`. The bare harness, a plain loop
# of model calls and tool calls, is the default; the others are the end-user
# harnesses. The evaluation code defines the same names in
# `multiverse.harnesses.common.registry`; this package does not import the
# evaluation code, and a test compares the two.
BARE_HARNESS = "bare"
END_USER_HARNESS_NAMES = ("opencode", "openclaw", "openhands", "hermes")


def eval_name_part(text: str) -> str:
  """Makes a string safe as a part of an evaluation name."""
  return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")


def generated_eval_name(
    action_model: str,
    harness: str | None,
    *,
    dataset: str | None = None,
    vllm_profile: str | None = None,
    instructions_in_user_turn: bool = False,
    today: datetime.date | None = None,
) -> str:
  """Returns the name of an evaluation that was given none.

  The name is `YYMMDD[-{dataset}]-{model}-{harness}[-vllm-{profile}][-diuser]`.
  `multiverse eval` names an evaluation of the released dataset without the
  dataset part, because its task settings are saved inside the name; an
  evaluation of one `--input` dataset has the short name of that dataset.

  Args:
    action_model: The action model as it was given.
    harness: The end-user harness, or None for the bare harness (`bare`).
    dataset: The short name of the one dataset of the evaluation, if any.
    vllm_profile: The access profile of a vLLM model, if the run has one.
    instructions_in_user_turn: Whether developer instructions are placed in
      the user turn. The placement changes instruction-following scores, so
      the name tells the two apart.
    today: The date in UTC, for tests.
  """
  today = today or datetime.datetime.now(datetime.timezone.utc).date()
  harness = eval_name_part(harness or BARE_HARNESS)
  if vllm_profile:
    harness = f"{harness}-vllm-{eval_name_part(vllm_profile)}"
  parts = [
      today.strftime("%y%m%d"),
      eval_name_part(dataset or ""),
      eval_name_part(action_model.replace("/", "_")),
      harness,
      "diuser" if instructions_in_user_turn else "",
  ]
  return "-".join(part for part in parts if part)


# How a command of this program is written wherever one is shown to be run:
# in the hints the commands print and in the docs. `uv run` uses the
# environment of the checkout from any shell, so no command depends on a
# virtual environment having been activated.
PROGRAM = ("uv", "run", "multiverse")

# Exit status of the runner when it ended a run because the model endpoint
# stopped answering. The runner defines the same number in
# `multiverse.benchmark.endpoint_watch`; this package does not import the
# evaluation code, and a test compares the two.
MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE = 74
_DATA_VERSION_RE = re.compile(r"[vV]?(\d+\.\d+\.\d+)")


def normalize_data_version(value: str) -> str:
  """Accept a data release with or without its leading v."""
  match = _DATA_VERSION_RE.fullmatch(str(value).strip())
  if match is None:
    raise ValueError(
        f"{value!r} is not a data release; expected a version such as"
        f" {DEFAULT_DATA_VERSION}"
    )
  return f"v{match[1]}"


def parse_task_settings(values) -> tuple[str, ...]:
  """Read the task settings of `--settings ST MT`, in the order given."""
  values = [str(value).strip() for value in values]
  if any("," in value for value in values):
    raise ValueError(
        "separate task settings with spaces, for example --settings ST MT"
    )
  settings = tuple(value.upper() for value in values)
  unknown = [setting for setting in settings if setting not in TASK_SETTINGS]
  if unknown:
    raise ValueError(
        f"{', '.join(repr(setting) for setting in unknown)} is not a task"
        f" setting; choose from {', '.join(TASK_SETTINGS)}"
    )
  if len(set(settings)) != len(settings):
    raise ValueError("a task setting is named more than once")
  return settings


def released_dataset_reference(setting: str, data_version: str) -> str:
  """The dataset reference of one task setting of a data release."""
  return (
      f"{HUB_REFERENCE_PREFIX}datasets/{RELEASED_DATASET}"
      f"@{data_version}/data/{setting}"
  )


def validate_input_reference(ctx, param, value):
  """Accept a Hugging Face dataset reference or an existing local path."""
  if value is None or str(value).startswith(HUB_REFERENCE_PREFIX):
    return value
  if not os.path.exists(value):
    raise click.BadParameter(f"Path {value!r} does not exist.")
  return value


def normalize_input_reference(input_path: str) -> str:
  """Make a local dataset path absolute; keep a Hub reference as it is."""
  if str(input_path).startswith(HUB_REFERENCE_PREFIX):
    return str(input_path)
  return os.path.abspath(input_path)


def require_explicit_input(input_path: str | None) -> None:
  """Require a dataset reference; no task set is bundled."""
  if not input_path:
    raise click.ClickException(
        "No bundled default dataset; pass --input with a dataset reference,"
        " for example hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    )


def _load_api_manifest(
    repository_root: str | os.PathLike[str] = ".",
    api_version: str | None = None,
) -> dict:
  """Read the selected public API release's provenance without fallback."""
  version = get_api_version(api_version)
  manifest_path = (
      Path(repository_root) / api_runtime_directory(version) / "manifest.json"
  )
  try:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as error:
    raise click.ClickException(
        f"Could not read API release manifest {manifest_path}: {error}"
    ) from error
  if (
      not isinstance(manifest, dict)
      or manifest.get("api_version") != version
      or manifest.get("debranded") is not True
      or manifest.get("archive") != "content.tar"
      or not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get("sha256", "")))
  ):
    raise click.ClickException(
        f"API release manifest must describe debranded {version} with an"
        " archive hash"
    )
  return manifest


def _api_release_directory(
    repository_root: str | os.PathLike[str], version: str
) -> Path:
  release = Path(repository_root) / api_runtime_directory(version)
  if not (release / FILE_LIST_NAME).is_file():
    raise click.ClickException(f"API release files not found: {release}")
  return release


def resolve_content_tar(
    repository_root: str | os.PathLike[str] = ".",
    api_version: str | None = None,
) -> str:
  """Build the selected release's archive from its files; return its path.

  The archive holds exactly the files that the release's file list names. The
  manifest records the reviewed archive hash; files edited for development
  give another hash, which is reported. Unsupported or missing versions never
  fall back.
  """
  version = get_api_version(api_version)
  release = _api_release_directory(repository_root, version)
  manifest = _load_api_manifest(repository_root, version)
  try:
    identity = build_archive(release)
    if identity.sha256 != manifest["sha256"]:
      changed = changed_files(release, identity)
      click.echo(
          f"Warning: the files of API release {version} do not give the"
          f" archive that its manifest records ({len(changed)} of"
          f" {len(identity.files)} listed files differ from the file list)."
          " An image built now holds these files.",
          err=True,
      )
  except (ApiReleaseError, OSError) as error:
    raise click.ClickException(
        f"Could not build the API archive of {release}: {error}"
    ) from error
  return str(Path(repository_root) / api_content_path(version))


def _file_sha256(path: Path) -> str:
  with path.open("rb") as source:
    return hashlib.file_digest(source, "sha256").hexdigest()


def _valid_api_cache(root: Path, version: str, digest: str) -> bool:
  if root.is_symlink() or not root.is_dir():
    return False
  marker = root / ".multiverse-runtime.json"
  try:
    metadata = json.loads(marker.read_text())
    if (
        metadata.get("extraction_version") != 1
        or metadata.get("api_version") != version
        or metadata.get("content_sha256") != digest
    ):
      return False
    files = metadata["files"]
    if not isinstance(files, dict) or not files:
      return False
    for relative, expected in files.items():
      path = root / relative
      if (
          path.is_symlink()
          or not path.is_file()
          or root not in path.resolve().parents
          or _file_sha256(path) != expected
      ):
        return False
    return all(
        (root / part).is_dir() for part in ("APIs", "DBs", "Schemas", "Scripts")
    )
  except (OSError, ValueError, KeyError, TypeError):
    return False


def _copy_api_release(
    release: Path, destination: Path, names
) -> dict[str, str]:
  """Copy the listed regular files only; never follow links."""
  files = {}
  for name in sorted(names):
    target = destination / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with release_file(release, name).open("rb") as payload:
      with target.open("xb") as output:
        shutil.copyfileobj(payload, output)
    target.chmod(0o644)
    files[name] = _file_sha256(target)
  if not all(
      (destination / part).is_dir()
      for part in ("APIs", "DBs", "Schemas", "Scripts")
  ):
    raise click.ClickException(
        "API release must contain APIs, DBs, Schemas and Scripts"
    )
  # Match the container extraction policy: connector-visible times must not
  # depend on either checkout dates or the time this host populated its cache.
  for directory, _, filenames in os.walk(destination, topdown=False):
    for filename in filenames:
      os.utime(Path(directory) / filename, (0, 0))
    os.utime(directory, (0, 0))
  return files


def resolve_api_runtime_root(
    api_version: str | None = None,
    repository_root: str | os.PathLike[str] = ".",
) -> str:
  """Return an atomic, verified copy keyed by the actual archive hash.

  The key is the hash of the archive that the current release files give, so
  files edited for development never reuse the copy of other files.
  """
  version = get_api_version(api_version)
  repository = Path(repository_root).resolve()
  release = _api_release_directory(repository, version)
  manifest = _load_api_manifest(repository, version)
  try:
    identity = archive_identity(release)
  except (ApiReleaseError, OSError) as error:
    raise click.ClickException(
        f"Could not read the API release {release}: {error}"
    ) from error
  digest = identity.sha256
  cache = repository / "api_runtime" / ".cache"
  if cache.is_symlink() or (cache / version).is_symlink():
    raise click.ClickException("Refusing a symlinked API extraction cache")
  cache = cache / version
  cache.mkdir(parents=True, exist_ok=True)
  root = cache / digest
  flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  lock_fd = os.open(cache / f"{digest}.lock", flags, 0o600)
  try:
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    if _valid_api_cache(root, version, digest):
      return str(root)
    if root.is_symlink():
      raise click.ClickException("Refusing a symlinked API runtime directory")
    staging = Path(tempfile.mkdtemp(prefix=f".{digest}-", dir=cache))
    try:
      try:
        files = _copy_api_release(release, staging, identity.files)
      except (ApiReleaseError, OSError) as error:
        raise click.ClickException(
            f"Could not copy the API release {release}: {error}"
        ) from error
      if files != identity.files:
        raise click.ClickException(
            "API release changed while it was copied; retry"
        )
      metadata = {
          "extraction_version": 1,
          "api_version": version,
          "debranded": True,
          "content_sha256": digest,
          "release_sha256": manifest["sha256"],
          "modified_archive": digest != manifest["sha256"],
          "files": files,
      }
      (staging / ".multiverse-runtime.json").write_text(
          json.dumps(metadata, sort_keys=True) + "\n"
      )
      if root.exists():
        shutil.rmtree(root)
      os.replace(staging, root)
    finally:
      if staging.exists():
        shutil.rmtree(staging)
    return str(root)
  finally:
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    os.close(lock_fd)


def resolve_api_source_root(
    api_version: str | None = None,
    repository_root: str | os.PathLike[str] = ".",
) -> str:
  """Resolve the selected API packages for local serving."""
  return str(
      Path(resolve_api_runtime_root(api_version, repository_root)) / "APIs"
  )


def check_uv_installed() -> None:
  """Check if uv is installed and available."""
  if not shutil.which("uv"):
    click.echo(
        "Error: uv is not installed. Please install it first:\n"
        "  curl -LsSf https://astral.sh/uv/install.sh | sh",
        err=True,
    )
    raise SystemExit(1)


def preflight_dataset_or_exit(reference: str) -> None:
  """Stop before an expensive image build when a dataset cannot be read.

  Reading a Hub reference downloads its files into the Hugging Face cache,
  where the evaluation finds them again.
  """
  try:
    project_root = os.getcwd()
    sys.path.insert(0, project_root)
    from multiverse.benchmark import tasks as sample_extraction

    sample_extraction.dataset_files(reference)
  except Exception as error:  # noqa: BLE001
    if type(error).__name__ in ("DatasetUnavailableError", "FileNotFoundError"):
      click.echo(f"Error: {error}", err=True)
      raise SystemExit(1) from None


def preflight_samples_or_exit(samples, input_path) -> None:
  """Reject invalid exact sample selections before an expensive image build."""
  if not samples:
    return
  try:
    project_root = os.getcwd()
    sys.path.insert(0, project_root)
    from multiverse.benchmark import tasks as sample_extraction

    reference = sample_extraction.resolve_input_reference(
        normalize_input_reference(input_path) if input_path else None,
        project_root,
    )
    if not sample_extraction.is_hub_reference(reference) and not os.path.exists(
        reference
    ):
      return
    sample_extraction.preflight_exact_sample_selection(reference, samples)
  except Exception as error:  # noqa: BLE001
    if type(error).__name__ == "SampleSelectionError":
      click.echo(f"Error: --samples preflight failed: {error}", err=True)
      raise SystemExit(1) from None
    if type(error).__name__ == "DatasetUnavailableError":
      click.echo(f"Error: {error}", err=True)
      raise SystemExit(1) from None


def read_model_files() -> None:
  """Read the model files, so that one that cannot be used stops the command.

  The model files are read together: by the runner, and by a test that the
  image build runs. A file that cannot be used would otherwise end the image
  build with the output of that test, far from its cause. Its error is
  raised here, and the `multiverse` command group prints it.
  """
  sys.path.insert(0, os.getcwd())
  try:
    # Importing the registry reads the files. It prints nothing useful here.
    with contextlib.redirect_stdout(io.StringIO()):
      importlib.import_module("multiverse.model_registry.model_config")
  except Exception as error:  # noqa: BLE001
    if type(error).__name__ == "ModelFileError":
      raise


def preflight_evaluation_model_or_exit(
    eval_name, action_model, output=None
) -> None:
  """Stop before the image build when the name holds results of another model.

  `eval_name` is the name of a run of the call, and its evaluation is every
  run under the same --eval_name, in the results of the --output folder
  `output` when one is given. The runner makes the same check before it
  writes anything.
  """
  try:
    sys.path.insert(0, os.getcwd())
    from multiverse import config
    from multiverse.model_registry.model_config import canonical_model_name
    from multiverse.results.run_layout import check_evaluation_model

    # The model registry prints a line for each name it resolves, which the
    # runner prints again when it starts.
    with contextlib.redirect_stdout(io.StringIO()):
      model = canonical_model_name(action_model)
    results_dir = (
        os.path.join(output, "results") if output else config.RESULTS_DIR
    )
    check_evaluation_model(results_dir, eval_name, model)
  except Exception as error:  # noqa: BLE001
    if type(error).__name__ == "RunFolderConflictError":
      click.echo(f"Error: {error}", err=True)
      raise SystemExit(1) from None
