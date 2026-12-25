#!/bin/sh
# Rebuilds static/js/vendor/lucide-icons.min.js, the subset of the Lucide icon
# library that the pages load, from the names in
# static/js/vendor/lucide-icons.txt (one per line, sorted).
#
#   sh scripts/build-icon-subset.sh
#
# Needs Node.js, npm and the network for one `npm pack lucide@<version>` into
# a temporary folder; nothing is installed and no package or lock file is
# written. Only a developer runs it: the image and the tests never do. The
# upstream file must have the pinned SHA-256 before anything is built.
# tests/test_ui_assets.py checks the names against the icons the templates
# and scripts use, and the notices row against the built file.
set -eu

VERSION=0.468.0
UPSTREAM_SHA256=3411692820cb8d47543f69496aa25fd603a358f4498046f41c508a5a3342210e

ROOT=$(cd "$(dirname "$0")/.." && pwd)
NAMES=$ROOT/static/js/vendor/lucide-icons.txt
OUT=$ROOT/static/js/vendor/lucide-icons.min.js

for tool in node npm tar mktemp; do
  command -v "$tool" >/dev/null 2>&1 || { echo "build-icon-subset: $tool is required" >&2; exit 1; }
done
if command -v sha256sum >/dev/null 2>&1; then
  sha256() { sha256sum "$1" | cut -d ' ' -f 1; }
elif command -v shasum >/dev/null 2>&1; then
  sha256() { shasum -a 256 "$1" | cut -d ' ' -f 1; }
else
  echo "build-icon-subset: sha256sum or shasum is required" >&2; exit 1
fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/icon-subset.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

(cd "$WORK" && npm pack --silent "lucide@$VERSION" >/dev/null)
tar -xzf "$WORK/lucide-$VERSION.tgz" -C "$WORK" package/dist/umd/lucide.min.js
UPSTREAM=$WORK/package/dist/umd/lucide.min.js

got=$(sha256 "$UPSTREAM")
if [ "$got" != "$UPSTREAM_SHA256" ]; then
  echo "build-icon-subset: lucide.min.js $VERSION has SHA-256 $got, expected $UPSTREAM_SHA256; nothing built" >&2
  exit 1
fi

node "$ROOT/scripts/build-icon-subset.mjs" "$UPSTREAM" "$NAMES" "$OUT"
