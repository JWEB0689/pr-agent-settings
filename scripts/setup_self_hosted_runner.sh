#!/usr/bin/env bash
# Register a GitHub Actions self-hosted runner on a PRIVATE repository so
# recurring builds/autoposts consume 0 billed GitHub Actions minutes forever.
#
# Usage:
#   ./scripts/setup_self_hosted_runner.sh OWNER/REPO [RUNNER_NAME] [LABELS]
#
# Security: Refuses public repositories (untrusted PRs must never run on your
# own machine).

set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 OWNER/REPO [RUNNER_NAME] [LABELS]" >&2
  exit 2
fi

REPO="$1"
RUNNER_NAME="${2:-$(hostname -s)-runner}"
LABELS="${3:-self-hosted,budget-saver}"

if [[ "$REPO" != */* ]]; then
  echo "Error: repository must be in OWNER/REPO format (got: '$REPO')." >&2
  exit 2
fi

for cmd in gh jq curl tar uname; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: required command '$cmd' not found on PATH." >&2
    exit 1
  fi
done

echo "Checking visibility of ${REPO}..."
IS_PRIVATE="$(gh repo view "$REPO" --json isPrivate --jq '.isPrivate')"
if [[ "$IS_PRIVATE" != "true" ]]; then
  echo "Error: Refusing to attach a self-hosted runner to PUBLIC repo '${REPO}'." >&2
  echo "Public repositories can execute untrusted fork PRs on self-hosted runners," >&2
  echo "and standard GitHub-hosted runners are already free on public repos." >&2
  exit 1
fi

RAW_OS="$(uname -s)"
RAW_ARCH="$(uname -m)"

case "$RAW_OS" in
  Linux)
    RUNNER_OS="linux"
    ;;
  Darwin)
    RUNNER_OS="osx"
    ;;
  *)
    echo "Error: unsupported OS '$RAW_OS' (expected Linux or Darwin)." >&2
    exit 1
    ;;
esac

case "$RAW_ARCH" in
  x86_64|amd64)
    RUNNER_ARCH="x64"
    ;;
  arm64|aarch64)
    RUNNER_ARCH="arm64"
    ;;
  *)
    echo "Error: unsupported architecture '$RAW_ARCH' (expected x86_64 or arm64)." >&2
    exit 1
    ;;
esac

INSTALL_DIR="${HOME}/actions-runner-${REPO##*/}"
echo "Target install directory: ${INSTALL_DIR}"
echo "Platform: ${RUNNER_OS}-${RUNNER_ARCH}"

LATEST_TAG="$(gh api repos/actions/runner/releases/latest --jq '.tag_name')"
RUNNER_VERSION="${LATEST_TAG#v}"
ARCHIVE="actions-runner-${RUNNER_OS}-${RUNNER_ARCH}-${RUNNER_VERSION}.tar.gz"
DOWNLOAD_URL="https://github.com/actions/runner/releases/download/${LATEST_TAG}/${ARCHIVE}"

mkdir -p "$INSTALL_DIR"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "Downloading official actions/runner ${LATEST_TAG} (${ARCHIVE})..."
curl -fsSL "$DOWNLOAD_URL" -o "${TMP_DIR}/${ARCHIVE}"
tar -xzf "${TMP_DIR}/${ARCHIVE}" -C "$INSTALL_DIR"

echo "Requesting short-lived registration token for ${REPO}..."
REG_TOKEN="$(gh api -X POST "repos/${REPO}/actions/runners/registration-token" --jq '.token')"

echo "Configuring runner '${RUNNER_NAME}' with labels '${LABELS}'..."
(
  cd "$INSTALL_DIR"
  ./config.sh \
    --url "https://github.com/${REPO}" \
    --token "$REG_TOKEN" \
    --name "$RUNNER_NAME" \
    --labels "$LABELS" \
    --unattended \
    --replace
)

echo ""
echo "Runner configured successfully in ${INSTALL_DIR}!"
echo ""
echo "Next steps:"
echo "  1. Install and start as a background service:"
echo "       cd \"${INSTALL_DIR}\""
echo "       sudo ./svc.sh install   # On macOS, omit sudo: ./svc.sh install"
echo "       sudo ./svc.sh start     # On macOS, omit sudo: ./svc.sh start"
echo "     (Or run foreground once to test: cd \"${INSTALL_DIR}\" && ./run.sh)"
echo ""
echo "  2. Update your private repo workflow job to use the self-hosted runner:"
echo "       runs-on: [self-hosted, budget-saver]"
echo ""
echo "  3. Confirm it is online at: https://github.com/${REPO}/settings/actions/runners"
echo "     Jobs routed here consume 0 GitHub Actions minutes."
