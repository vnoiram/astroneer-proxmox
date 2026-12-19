#!/bin/sh
set -eu
umask 077
[ $# -le 1 ] || { echo 'Usage: export-oci.sh [output.tar]' >&2; exit 1; }
out=${1:-astroneer-upstream-0.14.oci.tar}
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
[ ! -e "$out" ] && [ ! -L "$out" ] && [ ! -e "$out.sha256" ] && [ ! -L "$out.sha256" ] || { echo 'Output already exists' >&2; exit 1; }
if command -v docker >/dev/null 2>&1; then
  meta=$(docker image inspect --format '{{.Architecture}} {{.Config.User}}' local/astroneer-upstream:0.14) || { echo 'Local image not found; build first' >&2; exit 1; }
  [ "$meta" = 'amd64 10000:10000' ] || { echo "Unexpected image architecture/user: $meta" >&2; exit 1; }
fi
tmp=$(mktemp -d -- "$dir/.astro-oci.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
skopeo copy docker-daemon:local/astroneer-upstream:0.14 "oci-archive:$tmp/$base:0.14"
[ -s "$tmp/$base" ]
(cd -- "$tmp" && sha256sum -- "$base" > "$base.sha256")
# Hard links are atomic and refuse overwrites; staging is on the same filesystem.
ln -T -- "$tmp/$base" "$out"
# If the checksum cannot be published, remove the archive we just published
# so a retry with the same name is not blocked by a lone .tar.
if ! ln -T -- "$tmp/$base.sha256" "$out.sha256"; then rm -f -- "$out"; echo 'Checksum publish failed; archive withdrawn' >&2; exit 1; fi
