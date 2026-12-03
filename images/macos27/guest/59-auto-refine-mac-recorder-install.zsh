#!/bin/zsh
# Phase 59 — AutoRefineMacRecorder.app installation.
#
# host/build-base.zsh stages the archive that host/auto-refine-recorder-package.py
# verified against guest/auto-refine-mac-recorder.lock.json, along with its
# SHA-256 and package record. This phase verifies the archive and executable
# digests again, strips quarantine, checks code signature and Gatekeeper
# assessment, removes any legacy /Applications/AutoRefineMacRecorder.app, and
# atomically installs AutoRefineMacRecorder.app and package.json into
# $HOME/Library/Application Support/AutoRefine/.
source "${0:A:h}/lib.zsh"

ARCHIVE=/tmp/payload/auto-refine-mac-recorder.zip
SUM=/tmp/payload/auto-refine-mac-recorder.sha256
PACKAGE=/tmp/payload/auto-refine-mac-recorder-package.json
DEST="$HOME/Library/Application Support/AutoRefine"
APP="$DEST/AutoRefineMacRecorder.app"
LEGACY_APP="/Applications/AutoRefineMacRecorder.app"
BUNDLE_ID="com.wezzard-design.auto-refine.mac.recorder"

[[ -f "$ARCHIVE" && -f "$SUM" && -f "$PACKAGE" ]] \
  || { glog "AutoRefineMacRecorder archive, its SHA-256 or its package record not staged"; exit 1 }

want=$(<"$SUM")
got=$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')
[[ "$got" == "$want" ]] || { glog "AutoRefineMacRecorder archive hashes to $got, staged as $want"; exit 1 }

pkg_sha=$(/usr/bin/python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["sha256"])' "$PACKAGE") \
  || { glog "cannot read sha256 from $PACKAGE"; exit 1 }
[[ "$got" == "$pkg_sha" ]] || { glog "AutoRefineMacRecorder package record names another archive than $got"; exit 1 }

unpacked=$(mktemp -d)
cleanup() { rm -rf "$unpacked"; }
trap cleanup EXIT

/usr/bin/ditto -x -k "$ARCHIVE" "$unpacked" || { glog "failed to extract $ARCHIVE"; exit 1 }
[[ -d "$unpacked/AutoRefineMacRecorder.app" ]] || { glog "AutoRefineMacRecorder.app missing from $ARCHIVE"; exit 1 }

xattr -dr com.apple.quarantine "$unpacked/AutoRefineMacRecorder.app" 2>/dev/null || true

exe_got=$(shasum -a 256 "$unpacked/AutoRefineMacRecorder.app/Contents/MacOS/AutoRefineMacRecorder" | awk '{print $1}')
exe_want=$(/usr/bin/python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["executableSha256"])' "$PACKAGE") \
  || { glog "cannot read executableSha256 from $PACKAGE"; exit 1 }
[[ "$exe_got" == "$exe_want" ]] || { glog "AutoRefineMacRecorder executable hashes to $exe_got, expected $exe_want"; exit 1 }

codesign --verify --deep --strict -R="identifier \"$BUNDLE_ID\" and anchor apple generic" "$unpacked/AutoRefineMacRecorder.app" \
  || { glog "AutoRefineMacRecorder.app failed codesign verification"; exit 1 }
spctl -a -vvv -t exec "$unpacked/AutoRefineMacRecorder.app" \
  || { glog "AutoRefineMacRecorder.app failed spctl Gatekeeper assessment"; exit 1 }

if [[ -e "$LEGACY_APP" || -L "$LEGACY_APP" ]]; then
  rm -rf "$LEGACY_APP" 2>/dev/null || sudo rm -rf "$LEGACY_APP"
  glog "removed legacy $LEGACY_APP"
fi

mkdir -p "$DEST"
rm -rf "$APP.new"
mv "$unpacked/AutoRefineMacRecorder.app" "$APP.new"
rm -rf "$APP"
mv "$APP.new" "$APP"
install -m 644 "$PACKAGE" "$DEST/package.json"

rm -rf "$unpacked" /tmp/payload/auto-refine-mac-recorder*
trap - EXIT
glog "installed AutoRefineMacRecorder.app ($got, exe $exe_got)"
glog "phase 59 done"
