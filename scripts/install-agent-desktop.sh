#!/usr/bin/env bash
# Install agent-desktop (github.com/vercel-labs/agent-desktop), which lets the
# Jev desktop loop press controls inside native applications through the
# AT-SPI accessibility tree. User-level: no sudo; needs npm to fetch it.
set -euo pipefail

VERSION="1.0.2"
PREFIX="${XDG_DATA_HOME:-$HOME/.local/share}/omarchy-ai/agent-desktop"
LAUNCHER="$HOME/.local/bin/agent-desktop"

case "$(uname -m)" in
  x86_64) binary_name=agent-desktop-linux-x64 ;;
  aarch64) binary_name=agent-desktop-linux-arm64 ;;
  *) echo "    agent-desktop has no build for $(uname -m); in-app control stays off" >&2; exit 0 ;;
esac

if ! command -v npm >/dev/null 2>&1; then
  echo "    npm not found; skipping agent-desktop (in-app control stays off)" >&2
  exit 0
fi

echo "==> Installing agent-desktop $VERSION in $PREFIX"
mkdir -p "$PREFIX"
# The native binary ships in the package; its postinstall only re-fetches it.
npm install --prefix "$PREFIX" --ignore-scripts --no-fund --no-audit --loglevel=error \
  "agent-desktop@$VERSION" >/dev/null

package_bin="$PREFIX/node_modules/agent-desktop/bin"
expected="$(tr -d '[:space:]' <"$package_bin/$binary_name.sha256")"
actual="$(sha256sum "$package_bin/$binary_name" | cut -d' ' -f1)"
if [[ "$expected" != "$actual" ]]; then
  echo "agent-desktop checksum mismatch for $binary_name" >&2
  exit 1
fi
chmod +x "$package_bin/$binary_name"

mkdir -p "$(dirname "$LAUNCHER")"
if [[ -e "$LAUNCHER" && ! -L "$LAUNCHER" ]]; then
  echo "    Leaving existing non-symlink $LAUNCHER alone" >&2
else
  ln -sfn "$package_bin/$binary_name" "$LAUNCHER"
fi
"$LAUNCHER" version >/dev/null
echo "==> Verified agent-desktop $VERSION"
