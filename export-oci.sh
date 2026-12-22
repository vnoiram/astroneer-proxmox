#!/bin/sh
# Write the locally built image as an OCI archive (for Proxmox) plus a .sha256 file.
# Engine: ASTRO_ENGINE=docker|podman, or automatic: Docker if installed (and its daemon
# answers when Podman is also installed), otherwise Podman.
# Docker: checked with `docker image inspect`, copied with skopeo from the Docker daemon.
# Podman (rootless or root): checked and copied with Podman itself; skopeo is not needed.
set -eu
umask 077
image=local/astroneer-upstream:0.21
tag=0.21
[ $# -le 1 ] || { echo 'Usage: export-oci.sh [output.tar]' >&2; exit 1; }
out=${1:-astroneer-upstream-0.21.oci.tar}
case "$out" in *.tar) ;; *) echo 'Output must end with .tar' >&2; exit 1;; esac
case "$out" in *:*|*'
'*) echo 'Unsupported output path' >&2; exit 1;; esac
dir=$(dirname -- "$out")
base=$(basename -- "$out")
dir=$(cd -- "$dir" && pwd -P)
out=$dir/$base
case "$out" in *:*|*'
'*) echo 'Unsupported output path' >&2; exit 1;; esac
# Do not follow existing links or overwrite an earlier archive/checksum.
if [ -e "$out" ] || [ -L "$out" ] || [ -e "$out.sha256" ] || [ -L "$out.sha256" ]; then echo 'Output already exists' >&2; exit 1; fi

# Pick the engine. The podman-docker package installs a `docker` command that runs
# Podman; skopeo cannot read a Docker daemon there, so treat it as Podman.
is_podman_shim() { docker --version 2>/dev/null | grep -qi podman; }
engine=${ASTRO_ENGINE:-}
case "$engine" in
  docker|podman) command -v "$engine" >/dev/null 2>&1 || { echo "ASTRO_ENGINE=$engine but $engine is not installed" >&2; exit 1; };;
  '')
    # With both installed, use Docker only when its daemon answers.
    if command -v docker >/dev/null 2>&1 && ! is_podman_shim && { ! command -v podman >/dev/null 2>&1 || docker version --format '{{.Server.Version}}' >/dev/null 2>&1; }; then engine=docker
    elif command -v podman >/dev/null 2>&1; then engine=podman
    else echo 'Neither Docker nor Podman found; install one and build the image first' >&2; exit 1
    fi;;
  *) echo 'ASTRO_ENGINE must be docker or podman' >&2; exit 1;;
esac
if [ "$engine" = docker ] && is_podman_shim; then echo 'This docker command runs Podman; use ASTRO_ENGINE=podman' >&2; exit 1; fi

if [ "$engine" = docker ]; then
  command -v skopeo >/dev/null 2>&1 || { echo 'skopeo is required to export from Docker' >&2; exit 1; }
  meta=$(docker image inspect --format '{{.Architecture}} {{.Config.User}}' "$image") || { echo 'Local image not found; build first' >&2; exit 1; }
else
  # Inspect once and export that exact image ID, so a re-tag in between cannot swap it.
  # Podman stores the unqualified name under localhost/.
  meta=$(podman image inspect --format '{{.Architecture}} {{.Config.User}} {{.Id}}' "localhost/$image") || { echo 'Local image not found; build first (Podman: export as the same user that built it)' >&2; exit 1; }
  id=${meta##* }
  meta=${meta% *}
  case "$id" in *[!0-9a-f]*|'') echo 'Unexpected image ID' >&2; exit 1;; esac
  [ ${#id} -eq 64 ] || { echo 'Unexpected image ID' >&2; exit 1; }
fi
[ "$meta" = 'amd64 10000:10000' ] || { echo "Unexpected image architecture/user: $meta" >&2; exit 1; }

tmp=$(mktemp -d -- "$dir/.astro-oci.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
if [ "$engine" = docker ]; then
  skopeo copy "docker-daemon:$image" "oci-archive:$tmp/$base:$tag"
else
  podman image push --quiet --format oci "$id" "oci-archive:$tmp/$base:$tag"
fi
[ -s "$tmp/$base" ]
# Podman writes the archive world-readable; keep it private like the skopeo path.
chmod 0600 -- "$tmp/$base"
(cd -- "$tmp" && sha256sum -- "$base" > "$base.sha256")
# Hard links are atomic and refuse overwrites; staging is on the same filesystem.
ln -T -- "$tmp/$base" "$out"
# If the checksum cannot be published, remove the archive we just published
# so a retry with the same name is not blocked by a lone .tar.
if ! ln -T -- "$tmp/$base.sha256" "$out.sha256"; then rm -f -- "$out"; echo 'Checksum publish failed; archive withdrawn' >&2; exit 1; fi
echo "Wrote $out ($engine)"
