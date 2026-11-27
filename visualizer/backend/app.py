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

"""FastAPI app: sample store, trajectory, env state, diffs, playgrounds."""

import logging

from fastapi import FastAPI
from fastapi import HTTPException
from fastapi import Request
from fastapi import Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import diffs
from . import env_manager
from . import output
from . import playgrounds
from . import samples
from . import settings
from . import view_modes

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
)


def _env(name: str | None):
  try:
    return settings.get_environment(name)
  except (KeyError, RuntimeError) as e:
    raise HTTPException(
        400, output.diagnostic(str(e), "Invalid environment.")
    ) from e


def _env_result_or_409(sample_id: str, apis_dir: str) -> dict:
  result = env_manager.result_for(sample_id, apis_dir)
  if result is None:
    raise HTTPException(
        409, "Environment not computed yet — POST /api/samples/{id}/env first"
    )
  if result.get("error"):
    raise HTTPException(
        502,
        "Env worker failed: "
        + output.diagnostic(result["error"], "Environment preparation failed."),
    )
  return result


def _final_state(sample_id: str, result: dict) -> tuple[dict, str]:
  """Final DB state and its source.

  The sample's gold_db_diff is the annotated ground truth and is
  path-addressed, so applying it onto the initial snapshot is exact and
  deterministic. Replay is only the fallback (samples without a reference
  diff) — it stays as per-step verification, but its final state inherits
  every nondeterminism (random IDs, timestamps) and divergence.
  """
  sample = samples.load(sample_id)
  reference = diffs.parse_reference_diff(sample)
  if reference is not None:
    return (
        diffs.apply_reference_diff(result.get("initial", {}), reference),
        "reference_diff",
    )
  return result.get("final", {}), "replay"


def _state_for(sample_id: str, result: dict, variant: str) -> dict:
  if variant == "final":
    return _final_state(sample_id, result)[0]
  return result.get("initial", {})


def create_app() -> FastAPI:
  settings.validate_security_settings()
  corpus_summaries = None
  app = FastAPI(title="MultiVerse Task Visualizer")
  app.add_middleware(
      CORSMiddleware,
      allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
      allow_methods=["*"],
      allow_headers=["*"],
  )

  @app.exception_handler(RequestValidationError)
  async def invalid_request(_request: Request, exc: RequestValidationError):
    # Pydantic's default response includes the original input and context.
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {
                    "loc": error["loc"],
                    "type": error["type"],
                    "msg": "Invalid request value",
                }
                for error in exc.errors()
            ]
        },
    )

  # --- config ---

  @app.get("/api/config")
  def get_config():
    envs = {}
    for name, env in settings.ENVIRONMENTS.items():
      info = {}
      try:
        manifest = playgrounds.check_bundle(
            env.get("gui_bundle"), env.get("apis_dir")
        )
        info["gui_bundle_ok"] = True
        info["gui_flavor"] = manifest.get("flavor")
      except playgrounds.PlaygroundError as e:
        info["gui_bundle_ok"] = False
        info["gui_bundle_error"] = output.diagnostic(
            str(e), "GUI bundle unavailable."
        )
      envs[name] = info
    config = {"environments": envs}
    if envs:
      config.update(view_modes.configuration())
    from .dataset import public_manifest

    if dataset := public_manifest():
      config["dataset"] = dataset
    if settings.VIZ_READ_ONLY:
      config["read_only"] = True
    return config

  # --- samples ---

  @app.post("/api/samples")
  async def upload_sample(request: Request):
    raw = await request.body()
    if not raw:
      raise HTTPException(400, "Empty body — POST the sample JSON")
    try:
      return samples.save_sample(raw)
    except samples.SampleValidationError as e:
      raise HTTPException(
          422, output.diagnostic(str(e), "Invalid sample.")
      ) from e
    except ValueError as e:
      raise HTTPException(400, "Not valid JSON") from e

  @app.get("/api/samples")
  def get_samples():
    return (
        corpus_summaries
        if corpus_summaries is not None
        else samples.list_samples()
    )

  @app.get("/api/samples/{sample_id}")
  def get_sample(sample_id: str):
    try:
      return samples.summarize(sample_id)
    except FileNotFoundError as e:
      raise HTTPException(
          404, output.diagnostic(str(e), "Resource not found.")
      ) from e

  @app.get("/api/samples/{sample_id}/trajectory")
  def get_trajectory(sample_id: str, index: int = 0):
    from . import trajectory as traj

    try:
      sample = samples.load(sample_id)
    except FileNotFoundError as e:
      raise HTTPException(
          404, output.diagnostic(str(e), "Resource not found.")
      ) from e
    payload = traj.trajectory_payload(sample, index)

    # Merge replay statuses if the env worker has run (any environment).
    for _, env in settings.ENVIRONMENTS.items():
      result = env_manager.result_for(sample_id, env["apis_dir"])
      if result and not result.get("error"):
        by_index = {r["index"]: r for r in result.get("replay_log", [])}
        for step in payload["steps"]:
          if step["kind"] == "tool_call" and step["index"] in by_index:
            r = by_index[step["index"]]
            step["replay_status"] = r.get("status")
            if r.get("error"):
              step["replay_error"] = output.diagnostic(
                  r["error"], "Tool execution failed."
              )
        break
    return payload

  # --- env worker ---

  @app.post("/api/samples/{sample_id}/env")
  def start_env(
      sample_id: str, environment: str | None = None, force: bool = False
  ):
    _, env = _env(environment)
    try:
      samples.load(sample_id)
    except FileNotFoundError as e:
      raise HTTPException(
          404, output.diagnostic(str(e), "Resource not found.")
      ) from e
    return output.environment_status(
        env_manager.start(sample_id, env["apis_dir"], force=force)
    )

  @app.get("/api/samples/{sample_id}/env/status")
  def env_status(sample_id: str, environment: str | None = None):
    _, env = _env(environment)
    status = env_manager.status_of(sample_id, env["apis_dir"])
    if status.get("status") == "done":
      try:
        sample = samples.load(sample_id)
        status["final_source"] = (
            "reference_diff"
            if diffs.parse_reference_diff(sample) is not None
            else "replay"
        )
      except FileNotFoundError:
        pass
    return output.environment_status(status)

  @app.get("/api/samples/{sample_id}/env/replay_log")
  def env_replay_log(sample_id: str, environment: str | None = None):
    _, env = _env(environment)
    return [
        output.replay_record(record)
        for record in _env_result_or_409(sample_id, env["apis_dir"]).get(
            "replay_log", []
        )
    ]

  @app.get("/api/samples/{sample_id}/db/{variant}")
  def get_db(sample_id: str, variant: str, environment: str | None = None):
    if variant not in ("initial", "final"):
      raise HTTPException(400, "variant must be 'initial' or 'final'")
    _, env = _env(environment)
    result = _env_result_or_409(sample_id, env["apis_dir"])
    return _state_for(sample_id, result, variant)

  @app.get("/api/samples/{sample_id}/db_diff")
  def get_db_diff(sample_id: str, environment: str | None = None):
    _, env = _env(environment)
    sample = samples.load(sample_id)
    reference = diffs.parse_reference_diff(sample)
    result = env_manager.result_for(sample_id, env["apis_dir"])
    computed = None
    if (
        result
        and not result.get("error")
        and not result.get("replay_skipped_reason")
    ):
      computed = diffs.compute_db_diff(
          result.get("initial", {}), result.get("final", {})
      )
    return {"computed": computed, "reference": reference}

  # --- playgrounds ---

  @app.post("/api/playgrounds")
  def create_playground(body: dict):
    sample_id = body.get("sample_id")
    variant = body.get("variant", "initial")
    if variant not in ("initial", "final"):
      raise HTTPException(400, "variant must be 'initial' or 'final'")
    env_name, env = _env(body.get("environment"))
    try:
      bundle = view_modes.bundle_for(env, body.get("view_mode"))
    except ValueError as e:
      raise HTTPException(400, str(e)) from e
    try:
      sample = samples.load(sample_id)
    except FileNotFoundError as e:
      raise HTTPException(
          404, output.diagnostic(str(e), "Resource not found.")
      ) from e
    result = _env_result_or_409(sample_id, env["apis_dir"])
    try:
      instance = playgrounds.spawn(
          sample_id=sample_id,
          variant=variant,
          environment=env_name,
          sample_revision=env_manager.cache_key_for(sample_id, env["apis_dir"]),
          state=_state_for(sample_id, result, variant),
          services=samples.services_of(sample),
          apis_dir=env["apis_dir"],
          gui_bundle=bundle,
          current_time=samples.extract_current_time(sample),
      )
      if body.get("view_mode"):
        instance["view_mode"] = body["view_mode"]
      return instance
    except playgrounds.PlaygroundError as e:
      raise HTTPException(
          502, output.diagnostic(str(e), "Playground request failed.")
      ) from e

  @app.get("/api/playgrounds")
  def get_playgrounds():
    return playgrounds.list_instances()

  @app.delete("/api/playgrounds/{instance_id}")
  def delete_playground(instance_id: str):
    playgrounds.stop(instance_id)
    return {"ok": True}

  @app.post("/api/playgrounds/{instance_id}/push")
  def push_playground(instance_id: str, body: dict):
    sample_id = body.get("sample_id")
    variant = body.get("variant", "initial")
    if variant not in ("initial", "final"):
      raise HTTPException(400, "variant must be 'initial' or 'final'")
    env_name, env = _env(body.get("environment"))
    try:
      bundle = view_modes.bundle_for(env, body.get("view_mode"))
    except ValueError as e:
      raise HTTPException(400, str(e)) from e
    result = _env_result_or_409(sample_id, env["apis_dir"])
    try:
      return playgrounds.push_state(
          instance_id,
          _state_for(sample_id, result, variant),
          sample_id=sample_id,
          variant=variant,
          environment=env_name,
          sample_revision=env_manager.cache_key_for(sample_id, env["apis_dir"]),
          apis_dir=env["apis_dir"],
          gui_bundle=bundle,
      )
    except playgrounds.PlaygroundError as e:
      raise HTTPException(
          502, output.diagnostic(str(e), "Playground request failed.")
      ) from e

  @app.post("/api/playgrounds/{instance_id}/heartbeat")
  def playground_heartbeat(instance_id: str):
    try:
      playgrounds.heartbeat(instance_id)
    except playgrounds.PlaygroundError as e:
      raise HTTPException(
          404, output.diagnostic(str(e), "Resource not found.")
      ) from e
    return {"ok": True}

  # Keep playground processes private and expose them through the authenticated
  # visualizer origin. Relative frontend assets and API calls stay below this
  # prefix, including state updates made with PUT.
  @app.api_route(
      "/pg/{instance_id}/{path:path}",
      methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
      include_in_schema=False,
  )
  async def proxy_playground(instance_id: str, path: str, request: Request):
    body = await request.body()
    try:
      status, headers, data = await run_in_threadpool(
          playgrounds.proxy,
          instance_id,
          request.method,
          path,
          request.url.query,
          body,
          dict(request.headers),
      )
    except playgrounds.PlaygroundError as e:
      raise HTTPException(
          502, output.diagnostic(str(e), "Playground request failed.")
      ) from e
    return Response(
        content=b"" if request.method == "HEAD" else data,
        status_code=status,
        headers=dict(headers),
    )

  # --- frontend (built) ---

  dist = settings.VISUALIZER_ROOT / "frontend" / "dist"
  if dist.is_dir():
    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
    dist_root = dist.resolve()

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
      target = (dist_root / path).resolve()
      if not target.is_relative_to(dist_root):
        raise HTTPException(404, "Frontend path not found")
      if path and target.is_file():
        return FileResponse(target)
      return FileResponse(dist_root / "index.html")

  if settings.VIZ_READ_ONLY:
    from .readonly import install_read_only

    published = install_read_only(app)
    # Corpus files are operator-managed and immutable during serving. Avoid
    # reparsing hundreds of megabytes for every visit to the task list.
    corpus_summaries = [
        s for s in samples.list_samples() if s["id"] in published
    ]

  return app


app = create_app()
