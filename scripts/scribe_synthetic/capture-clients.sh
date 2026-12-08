#!/usr/bin/env bash
# Produce one synthetic short visit WAV through each pinned production client.
set -euo pipefail
output=${1:?Pass a new output directory}
mkdir -m 700 "$output"
output=$(cd "$output" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
revision=$(python3 -c 'from scripts.scribe_runtime_pin import SCRIBE_SOURCE_REVISION; print(SCRIBE_SOURCE_REVISION)')
git init -q "$work/source"
git -C "$work/source" fetch -q --depth=1 https://github.com/CosmaNeura/cosmaneura-scribe.git "$revision"
git -C "$work/source" checkout -q --detach FETCH_HEAD
[[ $(git -C "$work/source" rev-parse HEAD) == "$revision" ]]
source_dir="$work/source"
# esbuild and its platform binary are locked by the reviewed Scribe revision.
(cd "$source_dir" && npm ci --ignore-scripts --no-audit --no-fund)
"$source_dir/node_modules/.bin/esbuild" scripts/scribe_synthetic/client-audio.mjs \
  --bundle --platform=node --format=esm --alias:scribe="$source_dir" \
  --alias:@cosmaneura-scribe/capture-protocol="$source_dir/packages/capture-protocol/src/generated.ts" \
  --outfile="$work/capture.mjs"
node "$work/capture.mjs" "$source_dir/services/api/src/cosmaneura_scribe/speech_smoke_fixtures" "$output"
