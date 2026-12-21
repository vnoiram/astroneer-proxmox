#!/bin/sh
# Build local/astroneer-upstream:0.18 with Docker or Podman (rootless works).
# Engine: ASTRO_ENGINE=docker|podman, or automatic: Docker if installed (and its daemon
# answers when Podman is also installed), otherwise Podman.
# Optional build values come from the environment, never from .env:
#   BASE_IMAGE=debian:trixie-slim@sha256:...  WINE_VERSION=...  STEAMCMD_SHA256=...
# With Docker, `docker compose build --pull` (README §1) gives the same image.
set -eu
image=local/astroneer-upstream:0.18
[ $# -eq 0 ] || { echo 'Usage: [ASTRO_ENGINE=docker|podman] build-image.sh' >&2; exit 1; }
cd -- "$(dirname -- "$0")"
is_podman_shim() { docker --version 2>/dev/null | grep -qi podman; }
engine=${ASTRO_ENGINE:-}
case "$engine" in
  docker|podman) command -v "$engine" >/dev/null 2>&1 || { echo "ASTRO_ENGINE=$engine but $engine is not installed" >&2; exit 1; };;
  '')
    # With both installed, use Docker only when its daemon answers.
    if command -v docker >/dev/null 2>&1 && ! is_podman_shim && { ! command -v podman >/dev/null 2>&1 || docker version --format '{{.Server.Version}}' >/dev/null 2>&1; }; then engine=docker
    elif command -v podman >/dev/null 2>&1; then engine=podman
    else echo 'Neither Docker nor Podman found' >&2; exit 1
    fi;;
  *) echo 'ASTRO_ENGINE must be docker or podman' >&2; exit 1;;
esac
if [ "$engine" = docker ] && is_podman_shim; then echo 'This docker command runs Podman; use ASTRO_ENGINE=podman' >&2; exit 1; fi

# Values are passed as single arguments (no shell evaluation); still refuse typos early.
valid() { case "$2" in *'
'*) return 1;; esac; printf '%s\n' "$2" | grep -Eqx "$1"; }
set --
base=${BASE_IMAGE:-}
if [ -n "$base" ]; then
  valid '[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}' "$base" || { echo 'Invalid BASE_IMAGE' >&2; exit 1; }
fi
# Podman may refuse short names such as debian:trixie-slim when no short-name alias or
# search registry is configured, so give it the Docker Hub name Docker would use.
if [ "$engine" = podman ]; then
  case "${base:=debian:trixie-slim}" in */*) ;; *) base=docker.io/library/$base;; esac
fi
[ -z "$base" ] || set -- "$@" --build-arg "BASE_IMAGE=$base"
if [ -n "${WINE_VERSION:-}" ]; then
  valid '[A-Za-z0-9][A-Za-z0-9.+~:-]{0,63}' "$WINE_VERSION" || { echo 'Invalid WINE_VERSION' >&2; exit 1; }
  set -- "$@" --build-arg "WINE_VERSION=$WINE_VERSION"
fi
if [ -n "${STEAMCMD_SHA256:-}" ]; then
  valid '[A-Fa-f0-9]{64}' "$STEAMCMD_SHA256" || { echo 'Invalid STEAMCMD_SHA256' >&2; exit 1; }
  set -- "$@" --build-arg "STEAMCMD_SHA256=$STEAMCMD_SHA256"
fi

if [ "$engine" = docker ]; then
  docker build --pull --platform linux/amd64 "$@" -t "$image" .
else
  # Docker image format keeps the Dockerfile's SHELL (bash -o pipefail) as with Docker.
  # --no-hosts: Podman would otherwise leave an empty /etc/hosts in the image; without it,
  # Debian's netbase writes its standard localhost-only file during the build.
  podman build --pull=always --format docker --no-hosts --platform linux/amd64 "$@" -t "$image" .
fi
meta=$("$engine" image inspect --format '{{.Architecture}} {{.Config.User}}' "$image") || { echo 'Built image not in the local image store (a non-default buildx builder needs --load)' >&2; exit 1; }
[ "$meta" = 'amd64 10000:10000' ] || { echo "Unexpected image architecture/user: $meta" >&2; exit 1; }
echo "Built $image ($engine)"
