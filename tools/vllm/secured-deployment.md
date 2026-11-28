# Secured vLLM deployment (operator tooling)

This page is for the operator of an attested vLLM endpoint, the kind that hosts
a model for an evaluation that others must be able to trust. It is not needed
to evaluate a model: to serve a model yourself and evaluate it, read the
[vLLM guide](README.md). The tools on this page are not part of the supported
interface of the benchmark, and they may change.

The secured deployment starts vLLM from a profile in a checked-in model file
and a trusted, local server configuration. The controller never accepts a model
path, image, container name, GPU selector, mount, environment variable, or raw
vLLM argument over HTTP. The same commands work on a local GPU machine and on a
GPU server reached through SSH.

The profile `qwen3.6-35b-a3b` requires exactly two configured GPUs. A
single-A40 FP8 profile is also available:

| `--profile_id` | GPUs | Served model / MultiVerse model |
|---|---:|---|
| `qwen3.6-35b-a3b` | 2 | `qwen3.6-35b-a3b` / `vllm/qwen3.6-35b-a3b` |
| `qwen3.6-35b-a3b-fp8-a40` | 1 A40 | `qwen3.6-35b-a3b-fp8` / `vllm/qwen3.6-35b-a3b-fp8` |

To add a model, follow the [vLLM section of the model configuration
guide](../../docs/model-configuration.md#managed-vllm-models-in-the-same-directory).
A profile of the secured deployment is a `deployment` section that has a
`profile_id`, a full commit as its `revision`, and a `tensor_parallel_size`.
The model file format does not demand these; the tools on this page check for
them when they are used and say what is missing. A run selects the attested
endpoint with `--vllm_profile hosted`. Without the option, a vLLM model uses
the user's own server (`local`). A checked-in profile stays a candidate until
its exact GPU deployment passes the live release gate.

Deploy any profile with the generic operator; the shell wrapper used below is a
thin front end that delegates profile validation to the same operator:

```sh
uv run python -m multiverse.vllm_deployment.operator \
  --server_config /path/to/server_config.json deploy --profile_id YOUR_PROFILE_ID \
  --report /secure/deployment-report.json
```

The two uses of the word *profile* are deliberately separate:
`--vllm_profile hosted` selects the benchmark's access and trust policy, while
`--profile_id` selects one concrete model/hardware deployment
on the managed server. Run metadata and result paths include the access profile
and a non-secret routing fingerprint so local and hosted results cannot resume
or overwrite one another.

## Components

- `docker/vllm.Dockerfile`: adds the inference guard to a pinned vLLM base image.
- `multiverse/model_registry/configs/*.json`: model behavior plus a `deployment`
  section, one model per file.
- `multiverse/vllm_deployment/`: `server_config.example.json` (host-owned
  choices) and the prefetch, container, controller, smoke, and `operator`
  modules.
- The operator (`python -m multiverse.vllm_deployment.operator`) is the entry
  point for every step below. It has no option for a raw `podman run`.

## CPU-only container gate

Before using a GPU host, the explicit CPU gate can exercise the production
Docker create, inspect, lifecycle, inference-guard, and ownership-safe cleanup
contracts with a tiny deterministic server. Resolve an already-local base to
its complete immutable ID, then pass that ID rather than its tag:

```bash
docker image inspect --format '{{.Id}}' <local-base-image>
uv run python tools/vllm/cpu_docker_gate.py \
  --base_image sha256:FULL_LOCAL_IMAGE_ID
```

The gate fails rather than skipping when Docker or the exact base image is
unavailable. Its test-only adapter removes exactly the production GPU request;
it does not add a CPU mode to the controller. It creates and deletes only
randomly labelled gate-owned resources and verifies their exact absence before
reporting success.

This check runs without a GPU, so it cannot produce
`MULTIVERSE_VLLM_DEPLOYMENT_REPORT` and does not replace the live GPU smoke and
retained-deployment flow below.

## 1. Build and pin the guarded image

Select an upstream vLLM image by registry digest after checking compatibility
with the GPU host's driver. Never use `latest`.

```bash
VLLM_BASE_IMAGE='vllm/vllm-openai@sha256:FULL_UPSTREAM_DIGEST'
docker build \
  --build-arg "VLLM_BASE_IMAGE=${VLLM_BASE_IMAGE}" \
  --file docker/vllm.Dockerfile \
  --tag multiverse-vllm:qwen3.6-35b-a3b \
  .
docker image inspect --format '{{.Id}}' multiverse-vllm:qwen3.6-35b-a3b
```

Podman image storage is selected by the process's `HOME` and
`XDG_RUNTIME_DIR`. The controller deliberately runs every Podman command with
the exact `podman_home` and `podman_runtime_dir` from server configuration. A
plain `podman build` in a different login environment can therefore succeed
while leaving the controller unable to see the image.

Choose those two paths before pulling or building, create them as the service
account, and use the controller's isolated environment for every image-store
operation:

```bash
VLLM_PODMAN_HOME='/srv/multiverse-vllm/podman-home'
VLLM_PODMAN_RUNTIME='/srv/multiverse-vllm/podman-runtime'
VLLM_BASE_IMAGE='vllm/vllm-openai@sha256:FULL_UPSTREAM_DIGEST'
install -d -m 0700 "${VLLM_PODMAN_HOME}" "${VLLM_PODMAN_RUNTIME}"
VLLM_PODMAN=(/usr/bin/env -i
  PATH='/usr/bin:/bin' LANG='C.UTF-8' LC_ALL='C.UTF-8'
  HOME="${VLLM_PODMAN_HOME}" XDG_RUNTIME_DIR="${VLLM_PODMAN_RUNTIME}"
  /usr/bin/podman)

"${VLLM_PODMAN[@]}" pull "${VLLM_BASE_IMAGE}"
"${VLLM_PODMAN[@]}" build --pull=never \
  --build-arg "VLLM_BASE_IMAGE=${VLLM_BASE_IMAGE}" \
  --file docker/vllm.Dockerfile \
  --tag multiverse-vllm:qwen3.6-35b-a3b \
  .
"${VLLM_PODMAN[@]}" image inspect --format '{{.Id}}' multiverse-vllm:qwen3.6-35b-a3b
```

If the service account must use its existing rootless Podman store instead,
set `podman_home` and `podman_runtime_dir` to that account's actual `HOME` and
`XDG_RUNTIME_DIR`, then pull, build, and inspect with those same values. Do not
mix a login user's default store with separate controller paths.

Put the resulting full `sha256:...` image ID in both `image_ref` and
`expected_image_id` when using a local image. A registry image may instead use
an immutable `name@sha256:...` reference, while `expected_image_id` remains the
full image ID inspected from the controller-visible store.

## 2. Create trusted host configuration

Copy `multiverse/vllm_deployment/server_config.example.json` outside the
repository and edit it on the GPU host. All paths must be absolute. All state,
model, cache, Podman-home, and token paths must be owned by the account that
runs the controller.

For the default profile on Podman/CDI, set:

```json
{
  "container_engine": "podman",
  "profiles": {
    "qwen3.6-35b-a3b": {
      "gpu_ids": ["2", "7"]
    }
  }
}
```

For one A40, select the committed FP8 profile and give that profile exactly one
GPU in the trusted configuration:

```json
{
  "container_engine": "docker",
  "profiles": {
    "qwen3.6-35b-a3b-fp8-a40": {
      "gpu_ids": ["0"]
    }
  }
}
```

Change the two IDs to the actual assigned GPUs if necessary. The profile
requires two distinct IDs because its tensor-parallel size is two. The runtime
turns these trusted values into explicit Podman CDI device arguments. Do not
add a separate shell-level `GPUS`, `TP`, `IMAGE`, `MODEL_ID`, or vLLM-arguments
override.

Existing cache contents do not replace prefetch: the reviewed model revision is
still published beneath
`model_root/qwen3.6-35b-a3b/<revision>` and validated before every start.

Create the configured directories with owner-only permissions. Create distinct
control and inference credentials as protected files; do not place either
secret in JSON, a command line, or the wrapper itself.

```bash
install -d -m 0700 /srv/multiverse-vllm/models
install -d -m 0700 /srv/multiverse-vllm/runtime-cache
install -d -m 0700 /srv/multiverse-vllm/state
install -d -m 0700 /srv/multiverse-vllm/podman-home
install -d -m 0700 /srv/multiverse-vllm/podman-runtime
sudo install -d -m 0700 -o "$(id -un)" -g "$(id -gn)" \
  /etc/multiverse-vllm

umask 077
openssl rand -base64 48 > /etc/multiverse-vllm/control.token
openssl rand -base64 48 > /etc/multiverse-vllm/inference.token
chmod 0600 /etc/multiverse-vllm/control.token
chmod 0600 /etc/multiverse-vllm/inference.token
```

The example `/etc` location may require administrator setup. After creation,
the files must be owned by the controller's service account. If the model is
gated, put the Hugging Face credential in the configured `hf_token_file` with
the same owner and mode. Only the prefetch operation reads it; the serving
container does not receive it.

## 3. Prefetch the exact model revision

Set the path to the trusted server configuration and name the profile:

```bash
export MULTIVERSE_VLLM_SERVER_CONFIG=/etc/multiverse-vllm/server.json
uv run python -m multiverse.vllm_deployment.operator \
  --server_config "$MULTIVERSE_VLLM_SERVER_CONFIG" \
  prefetch --profile_id qwen3.6-35b-a3b
```

On the single-A40 configuration, use the profile
`qwen3.6-35b-a3b-fp8-a40` in this and the following commands.

Any model file in `multiverse/model_registry/configs/` is accepted whose `deployment`
section has a `profile_id`, a full-commit `revision` and a
`tensor_parallel_size`, and whose profile has an entry in the server config.
The wrapper does not auto-detect hardware and does not accept arbitrary model,
image, GPU, or vLLM flags.

Prefetch is idempotent only when the existing snapshot and manifest exactly
match the committed profile. It refuses partial, mismatched, symlinked, or
special-file trees.

## 4. Start the controller

Run the controller in a dedicated terminal or service unit:

```bash
export MULTIVERSE_VLLM_SERVER_CONFIG=/etc/multiverse-vllm/server.json
uv run python -m multiverse.vllm_deployment.operator \
  --server_config "$MULTIVERSE_VLLM_SERVER_CONFIG" \
  controller
```

Both the controller and inference service bind to literal `127.0.0.1`. The
controller holds a single-owner lock and reconciles only containers carrying
its exact ownership and profile labels. Starting a second controller or a
second deployment does not trigger blanket cleanup.

## 5. Smoke or retain a deployment

`smoke` is disposable: it starts the reviewed profile, waits for exact model
identity, runs ten tool-call trials, and removes that exact instance. It does
not accept a report path and leaves no report that the benchmark could mistake
for a live deployment.

```bash
uv run python -m multiverse.vllm_deployment.operator \
  --server_config "$MULTIVERSE_VLLM_SERVER_CONFIG" \
  smoke --profile_id qwen3.6-35b-a3b
```

`deploy` runs the same gate, writes a fresh owner-only report, and retains the
exact verified instance on success. Every failure still removes the instance.

```bash
export MULTIVERSE_VLLM_DEPLOYMENT_REPORT=/srv/multiverse-vllm/state/qwen-deployment.json
uv run python -m multiverse.vllm_deployment.operator \
  --server_config "$MULTIVERSE_VLLM_SERVER_CONFIG" \
  deploy --profile_id qwen3.6-35b-a3b \
  --report "$MULTIVERSE_VLLM_DEPLOYMENT_REPORT"
```

`multiverse eval` reads the report from the path in
`MULTIVERSE_VLLM_DEPLOYMENT_REPORT`.

The report is bound to one live deployment. It contains the
server-generated deployment ID, and it is valid only while that exact retained
instance is still serving. Stopping, replacing, or losing the instance makes
the file stale even if the replacement uses the same model and image. The
benchmark compares the report's deployment identity with the inference guard's
attestation; a stale report must fail preflight.

Every retained deployment requires a new report pathname. The deploy command
refuses to overwrite an older passing report, so a failed redeploy cannot make
stale evidence look current.

The success JSON includes a 32-character `instance_id`. Save that value; it is
the only accepted cleanup target. There is no cleanup-by-name or cleanup-all
operation.

```bash
uv run python -m multiverse.vllm_deployment.operator \
  --server_config "$MULTIVERSE_VLLM_SERVER_CONFIG" \
  stop 0123456789abcdef0123456789abcdef
```

Stop the retained deployment before stopping the controller or terminating the
GPU host. If a connection is interrupted, reconnect to the same controller and
repeat `stop` with the same instance ID. Do not substitute `podman rm` or
`docker rm` by a guessed name. After exact cleanup, archive or remove the stale
report deliberately; it must not be reused for another deployment.

## Remote GPU host: same interface over SSH

Run image build, configuration, prefetch, and the controller on the GPU host.
The services remain loopback-only. Forward both ports from the client machine:

```bash
ssh -NT \
  -L 18000:127.0.0.1:8000 \
  -L 18777:127.0.0.1:8777 \
  -i /path/to/key user@gpu-host
```

The simplest and least secret-bearing option is to run `smoke`, `deploy`, and
`stop` through an SSH shell on the GPU host; the commands are identical to the
local examples. If those client operations must run on the local machine,
keep a non-secret copy of `server.json` and owner-only local copies of the two
token files, then point the same command at the local ends of the forwards:

```bash
export MULTIVERSE_VLLM_SERVER_CONFIG=/secure/local/server.json
export MULTIVERSE_VLLM_DEPLOYMENT_REPORT=/secure/local/qwen-deployment.json
uv run python -m multiverse.vllm_deployment.operator \
  --server_config "$MULTIVERSE_VLLM_SERVER_CONFIG" \
  deploy --profile_id qwen3.6-35b-a3b \
  --report "$MULTIVERSE_VLLM_DEPLOYMENT_REPORT" \
  --controller_url http://127.0.0.1:18000 \
  --control_token_file /secure/local/control.token \
  --inference_url http://127.0.0.1:18777 \
  --inference_token_file /secure/local/inference.token
```

Only literal loopback origins are accepted. Proxy environment variables and
HTTP redirects are ignored. Local and remote operation therefore use the same
controller API and smoke logic; SSH only changes how the services are reached.

For MultiVerse evaluation, forward the inference port for the entire run and
select `--vllm_profile hosted` with the forwarded `/v1` base URL, the retained
deployment's inference credential, and the generated deployment report. The
benchmark preflight checks all three before running a sample.

For example, the single-A40 deployment is selected for evaluation with:

```bash
export HOSTED_VLLM_API_BASE=http://127.0.0.1:18777/v1
export HOSTED_VLLM_API_KEY='the protected inference token value'
export MULTIVERSE_VLLM_DEPLOYMENT_REPORT=/secure/local/qwen-deployment.json
uv run multiverse eval \
  --action_model vllm/qwen3.6-35b-a3b-fp8 \
  --vllm_profile hosted \
  --input hf://datasets/google/MultiVerse@v1.1.0/data/ST \
  --samples TASK_ID
```

Normal benchmark runs may keep these values in the protected `.env`/credential
snapshot rather than exporting them in an interactive shell. The example uses
an explicit dataset and a full sample ID; never select by sample
index.

## Troubleshooting

- Check that the port is listening (`ss -lnt`); cached weights alone do not
  mean the runtime is present. Restore the pinned image instead of installing
  vLLM ad hoc.
- RunPod's `ssh.runpod.io` gateway cannot forward ports; use the pod's direct
  TCP SSH endpoint for `ssh -L`, then confirm the forward with `GET /v1/models`.
