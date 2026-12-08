#!/usr/bin/env bash
# Update and install apt packages from the Ubuntu archive sources only.
# Usage (as root): apt-install.sh "<apt options>" "<space-separated packages>"
# The runner image's third-party repos are skipped: Dir::Etc::sourceparts
# points at a temp dir holding only the Ubuntu deb822 file (24.04), or at an
# empty dir with Dir::Etc::sourcelist=/etc/apt/sources.list (22.04 one-line).
set -euo pipefail
read -r -a apt_opts <<<"${1:-}"
read -r -a packages <<<"${2:-}"
if [[ ${#packages[@]} -eq 0 ]]; then
  echo "::error::apt-install.sh: no packages requested." >&2
  exit 1
fi
# APT_ETC exists for the inert unit test; sudo's env_reset drops it in CI.
etc=${APT_ETC:-/etc/apt}
parts=$(mktemp -d)
trap 'rm -rf "$parts"' EXIT
list=/dev/null
if [[ -f "$etc/sources.list.d/ubuntu.sources" ]]; then
  cp "$etc/sources.list.d/ubuntu.sources" "$parts/ubuntu.sources"
elif grep -qE '^[[:space:]]*deb[[:space:]]' "$etc/sources.list" 2>/dev/null; then
  list="$etc/sources.list"
else
  echo "::error::apt-install.sh: no Ubuntu apt sources found." >&2
  exit 1
fi
src_opts=(-o "Dir::Etc::sourcelist=$list" -o "Dir::Etc::sourceparts=$parts")
echo "apt sources: sourcelist=$list sourceparts=$parts ($(ls "$parts"))"
apt-get "${apt_opts[@]}" "${src_opts[@]}" update -qq
apt-get "${apt_opts[@]}" "${src_opts[@]}" install -y --no-install-recommends "${packages[@]}"
