# deploy

Container images and the compose file for the Iris stubs (phase A4-S3). The
binaries are stubs: they print a line and exit 0. `fleet/` holds the fleet
cutover record and has its own README.

## Layout

```
deploy/
  compose.yaml              every service; images from ${IRIS_REGISTRY}/iris/<name>:${IRIS_TAG}
  compose.no-devices.yaml   override for hosts without audio or the Gochi serial port
  compose.env.example       the variables compose reads
  images/<name>/Containerfile   irisd, iris-api, iris-bridge, speaker-id
  images/check-image.sh     size, static-link and start check for a Rust image
  fleet/                    fleet cutover record and failover script
```

Build context is always the repo root, because the Rust images need the whole
Cargo workspace.

## What the images are

- `irisd`, `iris-api`, `iris-bridge`: multi-stage. The builder is `rust:1-slim`
  with the `x86_64-unknown-linux-musl` target; the final stage is `scratch`
  holding one static binary, run as uid 65532. The build fails if `ldd` does not
  report the binary as static. Each image is well under the 30 MB limit.
- `speaker-id`: `python:3.12-slim`, `python/speaker-id/requirements.txt`
  installed (TensorFlow pinned there), non-root user, entrypoint `train.py`.
  It is training only and never runs on the box's hot path. The image is large
  because of TensorFlow, so the size limit does not apply to it.

If a Rust crate gains a C dependency, the builder stage needs `musl-tools`.

## Build locally

No toolchain is needed on the host, only Docker.

```
docker buildx build --load -f deploy/images/irisd/Containerfile -t iris/irisd:dev .
deploy/images/check-image.sh iris/irisd:dev irisd
```

Repeat with `iris-api` and `iris-bridge`. The script `deploy/images/check-image.sh`
(arguments: image, binary name) fails if
the image is 30 MB or larger, if `ldd` on the extracted binary does not say
statically linked, or if the container does not exit 0. It needs `docker` and
`ldd` on the machine running it.

`speaker-id` builds the same way with `-f deploy/images/speaker-id/Containerfile`
and runs with `docker run --rm iris/speaker-id:dev`.

Or let compose build all of them under the names compose uses:

```
docker compose -f deploy/compose.yaml build
```

## Run with compose

```
cp deploy/compose.env.example deploy/compose.env    # then edit; *.env is gitignored
docker compose -f deploy/compose.yaml --env-file deploy/compose.env up -d --pull never
docker compose -f deploy/compose.yaml logs
docker compose -f deploy/compose.yaml down
```

On a host without the audio device or the serial port (a dev machine), Docker
refuses to start a container whose mapped device is missing. Add the override,
and `irisd` logs "not present" for both:

```
docker compose -f deploy/compose.yaml -f deploy/compose.no-devices.yaml up -d --pull never
```

The stubs exit 0 straight away, and `restart: unless-stopped` restarts them,
so `docker compose ps -a` shows them as `Restarting (0)`. That is expected
until the binaries run as daemons.

The training image is behind a profile and is not started by `up`:

```
docker compose -f deploy/compose.yaml --profile training run --rm speaker-id
```

Validate the file with
`docker compose -f deploy/compose.yaml --env-file deploy/compose.env.example config`.

### Variables

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_REGISTRY` | `localhost` | registry host (and optional path prefix) images are pulled from |
| `IRIS_TAG` | `dev` | image tag; CI pushes git shas |
| `IRIS_AUDIO_DEVICE` | `/dev/snd` | host audio device mapped to `/dev/snd` in `irisd` |
| `IRIS_SERIAL_DEVICE` | `/dev/ttyACM0` | host Gochi serial device mapped to `/dev/ttyACM0` in `irisd` |
| `IRIS_AUDIO_GID` | `29` | group that owns the audio device on the host (`audio`) |
| `IRIS_SERIAL_GID` | `20` | group that owns the serial device on the host (`dialout`) |

Only `irisd` gets devices. Every service has a read-only root filesystem,
`no-new-privileges` and all capabilities dropped. Any published port must bind
`127.0.0.1`; the stubs listen on none yet, so none are published.

## What CI does

`.github/workflows/ci.yml` has two jobs for this:

- `image <name>` (one per image, built with `docker buildx`): builds the image
  without pushing, runs `check-image.sh` for the Rust images (size under 30 MB,
  static, exits 0) or starts the container for `speaker-id`. On a push to
  `master` it then tags the image with the git sha and pushes it to
  `vars.IRIS_REGISTRY`. If that variable is unset the step logs a notice and
  skips, because the on-prem registry (A4-S4) does not exist yet. Optional
  secrets `IRIS_REGISTRY_USER` and `IRIS_REGISTRY_PASSWORD` log in first.
- `duplicate code`: `tests/duplicate-code-test.sh` runs `jscpd` over `bins/` and
  `crates/` (thresholds in `.jscpd.json`: clones of 6 or more lines and 40 or
  more tokens, 0 percent allowed). Run it locally with
  `tests/duplicate-code-test.sh`; it re-runs itself in `node:lts-slim` when `npx`
  is not installed.
