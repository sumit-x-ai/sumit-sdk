#!/usr/bin/env bash
# Builds the release (wheel + sdist) from a clean checkout of a git ref - never from the working
# folder: setuptools packages every module under sumit_sdk/, tracked or not, so local untracked
# files (scripts, private settings) would be published too. The wheel is checked: every file of
# the package in it must be tracked in git at that ref.
#
# usage:  ./build_release.sh [ref]          e.g. ./build_release.sh v1.3.0   (default: HEAD)
#         -> dist/   (then: twine check dist/* ; twine upload dist/*)
# needs:  pip install build   (PYTHON=... to use another interpreter)
set -euo pipefail
REF=${1:-HEAD}
PYTHON=${PYTHON:-python3}
ROOT=$(git rev-parse --show-toplevel)
SHA=$(git -C "$ROOT" rev-parse --verify "$REF^{commit}")
TMP=$(mktemp -d)
cleanup() {
    git -C "$ROOT" worktree remove --force "$TMP/src" >/dev/null 2>&1 || true
    rm -rf "$TMP"
}
trap cleanup EXIT

git -C "$ROOT" worktree add --detach "$TMP/src" "$SHA" >/dev/null
(cd "$TMP/src" && "$PYTHON" -m build --outdir "$TMP/dist")

tracked=$(git -C "$ROOT" ls-tree -r --name-only "$SHA" -- sumit_sdk)
untracked=$("$PYTHON" - "$TMP"/dist/*.whl <<'EOF'
import sys, zipfile
for name in zipfile.ZipFile(sys.argv[1]).namelist():
    if name.startswith("sumit_sdk/"):
        print(name)
EOF
)
bad=$(grep -vxF -f <(printf '%s\n' "$tracked") <<<"$untracked" || true)
if [ -n "$bad" ]; then
    echo "the wheel holds files that are not tracked in git at $REF - not releasing:" >&2
    echo "$bad" >&2
    exit 1
fi

mkdir -p "$ROOT/dist"
cp "$TMP"/dist/* "$ROOT/dist/"
echo "built from $REF ($SHA):"
ls -l "$TMP"/dist
