#!/usr/bin/env bash
# Prepare an ISOLATED packaged-acceptance environment for ActionMesh, without launching.
#
# This does everything an authorized packaged acceptance needs up to the launch itself:
# verify the DMG's SHA-256, mount it readonly, copy the .app into a fresh temporary
# directory (never the production Applications folder), make an isolated profile under
# $TMPDIR, and print the exact command to launch it once you authorize that step.
#
# It touches nothing in your real profile, database, or installed application. It only
# reads the DMG and writes under a temp dir it creates. Run it any time; it launches
# nothing. See docs/project/OWNER_ACCEPTANCE.md, OA-01.
#
# Usage: bash scripts/release/packaged_accept_prepare.sh [--dmg PATH]
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DMG="${REPO}/desktop/release/ActionMesh-6.8.0-arm64.dmg"
EXPECTED_SHA="fe85072d4a16ff85cd1b1f0c403d3a2104b9d3a18784c66eb7810b135a0abd23"
# The source commit the artifact must have been built from. Bound so an acceptance run
# cannot silently exercise a different build that merely shares a filename.
EXPECTED_SOURCE="6dacb51c505adef590fd24f563c7cfc576e95386"

while [ $# -gt 0 ]; do
  case "$1" in
    --dmg) DMG="$2"; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ ! -f "$DMG" ]; then echo "FAIL no DMG at $DMG" >&2; exit 1; fi

echo "== 1. verify the artifact checksum =="
ACTUAL_SHA="$(shasum -a 256 "$DMG" | awk '{print $1}')"
echo "   sha256: $ACTUAL_SHA"
if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then
  echo "FAIL checksum does not match the source-bound artifact; refusing to stage it" >&2
  echo "     expected $EXPECTED_SHA" >&2
  exit 1
fi
echo "   OK matches the source-bound artifact"

echo "== 2. verify disk-image integrity =="
hdiutil verify "$DMG" >/dev/null 2>&1 && echo "   OK hdiutil verify VALID"

echo "== 3. stage the .app into an isolated temp dir (not /Applications) =="
WORK="$(mktemp -d "${TMPDIR:-/tmp}/am-pkg-accept.XXXXXX")"
MNT="$(mktemp -d "${TMPDIR:-/tmp}/am-pkg-mnt.XXXXXX")"
hdiutil attach -nobrowse -readonly -mountpoint "$MNT" "$DMG" >/dev/null
trap 'hdiutil detach "$MNT" >/dev/null 2>&1 || true' EXIT
cp -R "$MNT/ActionMesh.app" "$WORK/ActionMesh.app"
PROFILE="$WORK/profile"
mkdir -p "$PROFILE"
echo "   app:     $WORK/ActionMesh.app"
echo "   profile: $PROFILE"

echo "== 4. confirm signing state (as codesign reports it) =="
codesign -dv --verbose=2 "$WORK/ActionMesh.app" 2>&1 | grep -iE "Signature|Authority" | sed 's/^/   /' || true

echo "== 5. confirm the bundled backend is present and current =="
RT="$WORK/ActionMesh.app/Contents/Resources/runtime"
test -x "$RT/python/bin/python3" && echo "   OK bundled CPython present"
"$RT/python/bin/python3" -c "import sys;sys.path.insert(0,'$RT/app');import actionmesh;print('   OK bundled actionmesh', repr(actionmesh.__version__))" 2>/dev/null || echo "   WARN bundled import check failed"

echo "== 6. confirm the embedded source revision matches the expected commit =="
EMBEDDED="$("$RT/python/bin/python3" -c "import json,sys;print(json.load(open(sys.argv[1])).get('source_revision',''))" "$RT/build-manifest.json" 2>/dev/null || true)"
echo "   embedded source_revision: ${EMBEDDED:-<none>}"
echo "   expected:                 $EXPECTED_SOURCE"
if [ "$EMBEDDED" != "$EXPECTED_SOURCE" ]; then
  echo "FAIL the packaged source revision does not match the expected commit; refusing it" >&2
  exit 1
fi
echo "   OK artifact was built from the expected source"

echo "== 7. confirm architecture =="
ARCH="$(file -b "$WORK/ActionMesh.app/Contents/MacOS/ActionMesh")"
case "$ARCH" in *arm64*) echo "   OK arm64";; *) echo "FAIL not arm64: $ARCH" >&2; exit 1;; esac

cat <<EOF

== ready. NOTHING HAS BEEN LAUNCHED. ==

To run the packaged acceptance (needs your explicit authorization — OA-01), launch the
staged candidate with its isolated profile:

  cd "$REPO/desktop" && node scripts/acceptance-launch.js \\
      --app "$WORK/ActionMesh.app" \\
      --profile "$PROFILE" \\
      --app-id com.actionmesh.voiceos

That harness refuses the normal Application Support profile, requires the profile under
a temp dir, and verifies the bundle identity + version before spawning — it will not
touch your installed app. Then exercise PA-01..PA-11 from OWNER_ACCEPTANCE.md.

When finished, remove the isolated staging (contains only the copied app + an empty
profile; no user data):
  rm -rf "$WORK"
EOF