#!/bin/zsh
# Phase 61 — Screen Recording grant for AutoRefineMacRecorder.app, headless.
#
# The recorder is a GUI app, so phase 60's cua-driver strategy is reused in the
# two parts that apply to it:
#   1. A kTCCServiceScreenCapture row in the USER TCC store
#      (~/Library/Application Support/com.apple.TCC/TCC.db on macOS 26), where
#      a decision for an app run in the image account's GUI session lives. It
#      is pinned to the bundle's designated requirement, which names its
#      identifier and team, not one build: an unsigned or differently signed
#      bundle does not inherit the grant, while a rebuild signed by the same
#      team under the same CFBundleIdentifier does. Valid only because the
#      image has SIP disabled.
#   2. replayd's once-per-app screen-capture approval pre-recorded, as phase 60
#      does for cua-driver: macOS shows its UserNotificationCenter screen-capture
#      prompt once per app until that approval record exists, and it lives in
#      replayd's approvals, not in TCC. The recorder reports that state as
#      system_consent_modal_present (doctor exit 15);
#      direct_capture_consent_required is cua-driver's own code, not this app's.
# No LaunchAgent: a GUI app launched by the user is its own TCC responsible
# process, so it needs no `serve` daemon counterpart. The bundle must already
# be installed; this phase never installs it, and fails closed when it is absent.
source "${0:A:h}/lib.zsh"

APP="$HOME/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app"
SERVICE=kTCCServiceScreenCapture
APPROVALS="$HOME/Library/Group Containers/group.com.apple.replayd/ScreenCaptureApprovals.plist"

if [[ ! -d "$APP" ]]; then
  glog "required $APP is missing; install the recorder before this phase"
  exit 1
fi

if ! csrutil status 2>/dev/null | grep -qi 'disabled'; then
  glog "SIP is not confirmed disabled; headless TCC provisioning is unsupported"
  exit 1
fi

BID=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$APP/Contents/Info.plist" 2>/dev/null) || BID=""
[[ -n "$BID" ]] || { glog "$APP has no CFBundleIdentifier"; exit 1 }
[[ "$BID" != *[^A-Za-z0-9._-]* ]] || { glog "unusable bundle id: $BID"; exit 1 }
CSREQ=$(csreq_hex "$APP") || { glog "cannot compute the designated requirement of $APP"; exit 1 }
DB="$HOME/Library/Application Support/com.apple.TCC/TCC.db"
[[ -f "$DB" ]] || { glog "no user TCC database at $DB"; exit 1 }

# --- schema gate --------------------------------------------------------------
# Refuse to write unless every column this phase fills exists and no other
# NOT NULL column lacks a default.
typeset -a WRITES
WRITES=(service client client_type auth_value auth_reason auth_version csreq
        flags last_modified)
SCHEMA=$(sqlite3 "$DB" 'PRAGMA table_info(access);') || { glog "cannot read the access table schema of $DB"; exit 1 }
[[ -n "$SCHEMA" ]] || { glog "no access table in $DB"; exit 1 }
typeset -A PRESENT
while IFS='|' read -r _cid name _type notnull dflt pk; do
  PRESENT[$name]=1
  if [[ "$notnull" == 1 && -z "$dflt" && "$pk" == 0 ]] && (( ! ${WRITES[(Ie)$name]} )); then
    glog "TCC access schema changed: NOT NULL column '$name' has no default and is not written here"
    exit 1
  fi
done <<< "$SCHEMA"
for col in "${WRITES[@]}"; do
  [[ -n "${PRESENT[$col]:-}" ]] || { glog "TCC access schema changed: column '$col' missing"; exit 1 }
done

# --- TCC row ------------------------------------------------------------------
# client            bundle id, client_type 0
# auth_value 2      allowed; auth_reason 2 user consent; auth_version 1
# csreq             the bundle's designated requirement
sqlite3 "$DB" "INSERT OR REPLACE INTO access \
  (service,client,client_type,auth_value,auth_reason,auth_version,csreq,flags,last_modified) \
  VALUES ('$SERVICE','$BID',0,2,2,1,X'$CSREQ',0,strftime('%s','now'));" \
  || { glog "writing the $SERVICE row to $DB failed"; exit 1 }
# The user tccd caches decisions; restart it so the row applies to this session.
launchctl kickstart -k "gui/$(id -u)/com.apple.tccd" 2>/dev/null || killall tccd 2>/dev/null || true
sleep 2
ROWS=$(sqlite3 "$DB" "SELECT count(*) FROM access WHERE service='$SERVICE' AND client='$BID' AND client_type=0 AND auth_value=2 AND hex(csreq)=upper('$CSREQ');")
(( ROWS == 1 )) || { glog "expected 1 verified $SERVICE row for $BID, found $ROWS"; exit 1 }
glog "TCC grant written and verified for $BID ($SERVICE)"

# --- replayd screen-capture approval ------------------------------------------
# Both key forms replayd itself writes, as phase 60 records them: the bundle id
# and the bundle's file URL. The URL is built by NSURL, the encoder that writes
# replayd's keys, so every character in the path is escaped the way replayd
# escapes it; NSURL adds the trailing slash because the bundle is a directory.
URL=$(osascript -l JavaScript -e 'function run(argv) { return $.NSURL.fileURLWithPath(argv[0]).absoluteString.js }' "$APP") \
  || { glog "cannot build the file URL of $APP"; exit 1 }
[[ "$URL" == file:///*.app/ ]] || { glog "unexpected file URL for $APP: $URL"; exit 1 }
mkdir -p "${APPROVALS:h}"
for key in "$BID" "$URL"; do
  defaults write "$APPROVALS" "$key" -dict \
    kScreenCaptureApprovalLastAlerted -date "3024-01-01 00:00:00 +0000" \
    kScreenCaptureApprovalLastUsed -date "3024-01-01 00:00:00 +0000"
  defaults read "$APPROVALS" "$key" 2>/dev/null | grep -q kScreenCaptureApprovalLastAlerted \
    || { glog "screen-capture approval for $key was not stored"; exit 1 }
done
killall -HUP replayd 2>/dev/null || true
glog "screen-capture approval recorded for $BID and $URL"

glog "phase 61 done"
