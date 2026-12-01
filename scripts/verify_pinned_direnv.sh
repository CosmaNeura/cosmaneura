#!/usr/bin/env bash

set -euo pipefail

# Verify the direnv binary mise installed against the official GitHub release
# digests for v2.37.1. mise downloads direnv without a checksum check, so a
# truncated/XML storage-error page can land as the "binary". On mismatch we
# re-download from the official release a few times, then fail loudly.
#
# Digests source (GitHub Release asset digests for tag v2.37.1):
# https://github.com/direnv/direnv/releases/tag/v2.37.1
# Confirmed via the release API `assets[].digest` fields and a local sha256sum
# of the downloaded linux-amd64 asset.
DIRENV_VERSION="2.37.1"
DIRENV_LINUX_AMD64_SHA256="1f1b93dd6f38523fde26dfac96151ef9d31a374e3005cd3345fb93555ae0c9b5"
DIRENV_LINUX_ARM64_SHA256="2a9cef8d73521d6a3ec3f2871c4b747b8c4cc038628c1b57a7efa42b393a2d82"
DIRENV_MAX_ATTEMPTS="${DIRENV_MAX_ATTEMPTS:-3}"

if [[ "${1:-}" == "--assert-rejects-wrong-hash" ]]; then
  self_check_file="$(mktemp)"
  trap 'rm -f -- "${self_check_file}"' EXIT
  printf 'corrupt-direnv-fixture\n' >"${self_check_file}"
  if printf '%s  %s\n' "${DIRENV_LINUX_AMD64_SHA256}" "${self_check_file}" |
    sha256sum --check --strict >/dev/null 2>&1; then
    echo "direnv pin self-check failed: a wrong hash was accepted" >&2
    exit 1
  fi
  echo "direnv pin self-check ok: wrong hash rejected"
  exit 0
fi

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "Pinned direnv verification supports only Linux CI/staging runners." >&2
  exit 1
fi

case "$(uname -m)" in
  x86_64)
    expected_sha256="${DIRENV_LINUX_AMD64_SHA256}"
    asset="direnv.linux-amd64"
    platform_label="linux-amd64"
    ;;
  aarch64 | arm64)
    expected_sha256="${DIRENV_LINUX_ARM64_SHA256}"
    asset="direnv.linux-arm64"
    platform_label="linux-arm64"
    ;;
  *)
    echo "No pinned direnv digest for architecture: $(uname -m)" >&2
    exit 1
    ;;
esac

url="https://github.com/direnv/direnv/releases/download/v${DIRENV_VERSION}/${asset}"
mise_direnv_path="${HOME}/.local/share/mise/installs/direnv/${DIRENV_VERSION}/direnv"

resolve_direnv_path() {
  if [[ -e "${mise_direnv_path}" ]]; then
    printf '%s\n' "${mise_direnv_path}"
    return 0
  fi
  if command -v direnv >/dev/null 2>&1; then
    command -v direnv
    return 0
  fi
  return 1
}

verify_file() {
  local path="$1"
  local digest
  digest="$(sha256sum "${path}" | awk '{print $1}')"
  [[ "${digest}" == "${expected_sha256}" ]]
}

log_verified() {
  local path="$1"
  local digest
  digest="$(sha256sum "${path}" | awk '{print $1}')"
  echo "Verified direnv ${DIRENV_VERSION} checksum sha256:${digest} (${platform_label}) at ${path}"
}

install_verified_download() {
  local download="$1"
  local target_dir
  target_dir="$(dirname -- "${mise_direnv_path}")"
  mkdir -p "${target_dir}"
  install -m 0755 "${download}" "${mise_direnv_path}"
  # Prefer the mise-managed path on PATH for later steps in this job.
  mkdir -p "${HOME}/.local/bin"
  ln -sfn "${mise_direnv_path}" "${HOME}/.local/bin/direnv"
  if [[ -n "${GITHUB_PATH:-}" ]]; then
    printf '%s\n' "${HOME}/.local/bin" >>"${GITHUB_PATH}"
  fi
}

direnv_path=""
if direnv_path="$(resolve_direnv_path)"; then
  if verify_file "${direnv_path}"; then
    log_verified "${direnv_path}"
    exit 0
  fi
  echo "direnv ${DIRENV_VERSION} at ${direnv_path} failed checksum verification; re-downloading from the official release." >&2
else
  echo "direnv ${DIRENV_VERSION} is missing; downloading from the official release." >&2
fi

tmp_dir="$(mktemp -d)"
trap 'rm -rf -- "${tmp_dir}"' EXIT
download="${tmp_dir}/${asset}"

attempt=1
while ((attempt <= DIRENV_MAX_ATTEMPTS)); do
  echo "Downloading direnv ${DIRENV_VERSION} (${platform_label}) attempt ${attempt}/${DIRENV_MAX_ATTEMPTS} from ${url}"
  if curl \
    --proto '=https' \
    --tlsv1.2 \
    --fail \
    --location \
    --silent \
    --show-error \
    --retry 3 \
    --retry-all-errors \
    --retry-delay 2 \
    --output "${download}" \
    "${url}" &&
    printf '%s  %s\n' "${expected_sha256}" "${download}" | sha256sum --check --strict; then
    install_verified_download "${download}"
    log_verified "${mise_direnv_path}"
    exit 0
  fi

  echo "direnv download attempt ${attempt}/${DIRENV_MAX_ATTEMPTS} failed checksum or transfer checks." >&2
  rm -f -- "${download}"
  attempt=$((attempt + 1))
done

cat >&2 <<EOF
ERROR: Failed to install a checksum-verified direnv ${DIRENV_VERSION} (${platform_label}) after ${DIRENV_MAX_ATTEMPTS} attempts.
Expected sha256:${expected_sha256} from ${url}
(source: https://github.com/direnv/direnv/releases/tag/v${DIRENV_VERSION}).
A corrupt or non-binary download (for example an XML storage-error page) is not acceptable.
EOF
exit 1
