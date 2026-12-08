#!/usr/bin/env bash
set -euo pipefail

# The default runs the image's reviewed baseline. Supply the two WAVs produced
# by capture-clients.sh for the stricter client-to-transcript check.
[[ $# -le 1 ]]
job=scribe-staging-synthetic-stt
target=(--resource-group cosmaneura-staging --name "$job")
# Verify the reviewed fixture runner, including arguments, before starting it.
image=cosmaneurastagingregistry.azurecr.io/scribe-beta/api@sha256:300b9c21fa0a230753c41f096a0cd17db6d16861f4287656909589a4190695da
az containerapp job show "${target[@]}" --only-show-errors -o json |
  jq -e --arg image "$image" '
    .properties as $p |
    ($p.environmentId | ascii_downcase | endswith("/resourcegroups/cosmaneura-staging/providers/microsoft.app/managedenvironments/cosmaneura-staging-scribe-workers-environment")) and
    ($p.configuration.triggerType == "Manual") and
    ($p.template.containers | length == 1) and
    ($p.template.containers[0] |
      .image == $image and
      .command == ["python", "-m", "cosmaneura_scribe.speech_smoke_runner"] and
      (.args // []) == [])' >/dev/null

launch=()
if [[ $# == 1 ]]; then
  execution_file=$(mktemp)
  trap 'rm -f "$execution_file"' EXIT
  az containerapp job show "${target[@]}" --only-show-errors -o json |
    python3 scripts/scribe_synthetic/prepare_execution.py "$1" > "$execution_file"
  launch=(--yaml "$execution_file")
fi
execution=$(az containerapp job start "${target[@]}" ${launch[@]+"${launch[@]}"} --only-show-errors --query name -o tsv)
[[ "$execution" == "$job-"* ]]
for ((attempt=0; attempt<60; attempt++)); do
  state=$(az containerapp job execution show "${target[@]}" --job-execution-name "$execution" \
    --only-show-errors --query properties.status -o tsv)
  case "$state" in
    Succeeded) echo "Synthetic Speech passed ($execution)."; exit 0 ;;
    Failed|Stopped|Degraded) echo "Synthetic Speech failed ($execution, $state)." >&2; exit 1 ;;
  esac
  sleep 10
done
echo "Synthetic Speech timed out ($execution)." >&2
exit 1
