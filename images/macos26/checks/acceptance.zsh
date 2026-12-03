#!/bin/zsh
# Acceptance checks for the macOS 26 golden image. Run in-guest; exits nonzero on failure.
# Deliberately NOT set -e: collect every failure in one pass.
# Use the image's real noninteractive environment. Prepending Homebrew here
# selects its transitive Node instead of the explicitly provisioned runtime.
# Runtime-specific checks invoke their manager explicitly rather than repairing PATH.

FAIL=0
ok()  { print -- "PASS  $1" }
bad() { print -- "FAIL  $1"; FAIL=1 }
check() { local desc="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$desc"; else bad "$desc"; fi }

# --- always-on unlocked session (doctrine) ---
if [[ "$(defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null)" == "$USER" ]]; then
  ok "auto-login -> $USER"
else
  bad "auto-login not configured for $USER"
fi
if pmset -g custom | grep -qE ' sleep +0'; then ok "system sleep disabled"; else bad "system sleep not disabled"; fi
if [[ "$(defaults -currentHost read com.apple.screensaver askForPassword 2>/dev/null)" == 0 ]]; then ok "lock screen password disabled"; else bad "lock screen still requires password"; fi
if [[ "$(defaults -currentHost read com.apple.screensaver idleTime 2>/dev/null)" == 0 ]]; then ok "screen saver disabled (idleTime 0)"; else bad "screen saver not disabled"; fi
# display: DISPLAY_W x DISPLAY_H logical @ Retina 2x (px = 2x), 60 Hz
_dw="${DISPLAY_W:-1920}"; _dh="${DISPLAY_H:-1080}"
cat > /tmp/dispchk.swift <<'SWIFT'
import CoreGraphics
let W = Int(CommandLine.arguments[1])!, H = Int(CommandLine.arguments[2])!
let d = CGMainDisplayID()
guard let m = CGDisplayCopyDisplayMode(d) else { exit(1) }
if m.width == W, m.height == H, m.pixelWidth == W*2, Int(m.refreshRate) == 60 { print("OK") }
else { print("\(m.width)x\(m.height) px=\(m.pixelWidth)x\(m.pixelHeight) @\(Int(m.refreshRate))") }
SWIFT
if swiftc /tmp/dispchk.swift -o /tmp/dispchk -framework CoreGraphics 2>/dev/null && [[ "$(/tmp/dispchk $_dw $_dh)" == OK ]]; then
  ok "display ${_dw}x${_dh} HiDPI @ 60Hz"
else
  bad "display not ${_dw}x${_dh} HiDPI @ 60Hz (got: $(/tmp/dispchk $_dw $_dh 2>/dev/null))"
fi
rm -f /tmp/dispchk /tmp/dispchk.swift

# --- disk: the system APFS container fills the virtual disk (phase 00) ---
# Judged by what no partition covers, not by a resize's exit status: on an
# ASIF disk Tart has already grown the container and the guest resize fails.
if [[ "$(sysctl -n kern.hv_vmm_present 2>/dev/null)" == 1 ]]; then
  _store=$(diskutil info -plist / | plutil -extract APFSPhysicalStores.0.APFSPhysicalStore raw -o - - 2>/dev/null)
  _whole=$(diskutil info -plist "$_store" 2>/dev/null | plutil -extract ParentWholeDisk raw -o - - 2>/dev/null)
  _plist=$(diskutil list -plist "$_whole" 2>/dev/null)
  _total=$(diskutil info -plist "$_whole" 2>/dev/null | plutil -extract TotalSize raw -o - - 2>/dev/null)
  _sum=0; _i=0
  while _sz=$(print -r -- "$_plist" | plutil -extract "AllDisksAndPartitions.0.Partitions.$_i.Size" raw -o - - 2>/dev/null); do
    _sum=$(( _sum + _sz )); _i=$(( _i + 1 ))
  done
  if [[ -n "$_store" && -n "$_total" ]] && (( _i > 0 && _total - _sum < 1073741824 )); then
    ok "APFS container on $_store fills $_whole ($(( _total / 1000000000 )) GB disk)"
  else
    bad "APFS container on ${_store:-?} does not fill ${_whole:-?}: $(( (${_total:-0} - _sum) / 1073741824 )) GiB unallocated"
  fi
fi

# --- first-launch dialogs (nothing headless can answer a modal) ---
typeset -a QUARANTINED
QUARANTINED=()
setopt null_glob
for app in /Applications/*.app; do
  if xattr -p com.apple.quarantine "$app" >/dev/null 2>&1; then QUARANTINED+=("${app:t}"); fi
done
unsetopt null_glob
if (( ${#QUARANTINED} == 0 )); then
  ok "no quarantined app bundles in /Applications"
else
  bad "quarantined bundles would prompt Gatekeeper on first launch: ${QUARANTINED[*]}"
fi
_sa_unseen=0
for k in DidSeeCloudSetup DidSeeSiriSetup DidSeePrivacy DidSeeAppearanceSetup DidSeeTouchIDSetup DidSeeScreenTime; do
  if [[ "$(defaults read com.apple.SetupAssistant "$k" 2>/dev/null)" != 1 ]]; then
    _sa_unseen=$(( _sa_unseen + 1 ))
  fi
done
if (( _sa_unseen == 0 )); then
  ok "Setup Assistant onboarding panes marked seen"
else
  bad "Setup Assistant onboarding not suppressed ($_sa_unseen of 6 keys unseen)"
fi
if [[ "$(defaults read com.apple.SetupAssistant PreviousSystemVersion 2>/dev/null)" == "$(sw_vers -productVersion)" ]]; then
  ok "Setup Assistant version gate matches running macOS"
else
  bad "Setup Assistant version gate stale — panes re-show after an OS update"
fi
for m in /var/db/.AppleSetupDone /var/db/.AppleDiagnosticsSetupDone; do
  if [[ -e "$m" ]]; then ok "system setup marker present: ${m:t}"; else bad "system setup marker missing: ${m:t}"; fi
done

# --- no modal is covering the desktop -----------------------------------
# The direct assertion. Every indirect signal (auto-login, console session,
# Dock, Finder) reported healthy on 2026-09-12 while Setup Assistant sat on
# top of the desktop with a Continue button, so check the process itself.
if pgrep -f "Setup Assistant.app/Contents/MacOS" >/dev/null 2>&1; then
  bad "Setup Assistant (MiniBuddy) is running — a modal is covering the desktop"
else
  ok "no Setup Assistant/MiniBuddy modal running"
fi

# --- macOS updates: assert what is enforceable, report what is not ------
# AutomaticCheckEnabled is deliberately NOT asserted. macOS 26 DELETES that key
# on every boot when no configuration profile supplies it (verified 2026-09-12:
# written and read back as 0, absent again after reboot, plist rewritten at boot
# time). A check that can never pass would just be permanently red. The four
# below do persist, and they are the ones that matter: they stop the image
# downloading or installing anything by itself, which is the reproducibility
# guarantee a golden image owes its clones. Checking alone only populates a
# list.
_su=/Library/Preferences/com.apple.SoftwareUpdate
_su_on=0
for k in AutomaticDownload AutomaticallyInstallMacOSUpdates CriticalUpdateInstall ConfigDataInstall; do
  if [[ "$(sudo defaults read "$_su" "$k" 2>/dev/null)" != 0 ]]; then
    _su_on=$(( _su_on + 1 ))
    print -- "        still enabled: $k"
  fi
done
if (( _su_on == 0 )); then
  ok "macOS updates never self-install (4 enforceable switches off)"
else
  bad "macOS update automation partly on ($_su_on of 4) — image can self-update and diverge from its clones"
fi
if [[ "$(sudo defaults read "$_su" AutomaticCheckEnabled 2>/dev/null)" == 0 ]]; then
  print -- "NOTE  update checking also off (survived this boot; macOS usually drops this key)"
else
  print -- "NOTE  update checking is on — macOS drops AutomaticCheckEnabled at boot without an"
  print -- "      MDM profile. Harmless here: checking only lists updates, and the four"
  print -- "      switches above prevent download and install. A queued offer is expected."
fi

# --- terminal & shell ---
check "homebrew" brew --version
check "oh-my-zsh" test -d "$HOME/.oh-my-zsh"
check "ghostty" test -d /Applications/Ghostty.app

# --- languages & tools ---
check "node" node --version
check "pnpm" pnpm --version
check "playwright cli" playwright --version
check "python" python3 --version
check "uv" uv --version
check "rustc" rustc --version
check "cargo" cargo --version
check "ffmpeg" ffmpeg -version
check "gh" gh --version
check "jq" jq --version
check "google chrome" test -d "/Applications/Google Chrome.app"
if brew list --cask blackhole-2ch >/dev/null 2>&1; then ok "blackhole-2ch audio driver"; else bad "blackhole-2ch missing"; fi
if [[ -f "/Library/Application Support/Google/Chrome/External Extensions/lfmkphfpdbjijhpomgecfikhfohaoine.json" ]]; then ok "chrome Perfetto UI extension (external-ext)"; else bad "chrome Perfetto UI extension not configured"; fi

# --- agents ---
check "claude" "$HOME/.local/bin/claude" --version
check "pi" pi --version
check "cua-driver" "$HOME/.local/bin/cua-driver" --version
if [[ -f "$HOME/Library/LaunchAgents/com.trycua.driver.serve.plist" ]]; then ok "cua-driver serve LaunchAgent installed"; else bad "cua-driver serve LaunchAgent missing"; fi
# Grant check needs the daemon up as its own responsible process (LaunchAgent).
# Missing daemon attribution is a build failure, not an optional GUI repair.
if "$HOME/.local/bin/cua-driver" permissions status --json 2>/dev/null | grep -q '"attribution": "driver-daemon"'; then
  granted=$("$HOME/.local/bin/cua-driver" permissions status --json 2>/dev/null | grep -cE '"(accessibility|screen_recording)": true')
  if [[ "$granted" == 2 ]]; then ok "cua-driver TCC grants (accessibility + screen recording)"; else bad "cua-driver TCC grants incomplete ($granted/2)"; fi
else
  bad "cua-driver daemon is not independently attributed in the login session"
fi
# --- Apple Events (Automation) for osascript over SSH (phase 65) --------
# This SSH session's responsible process is sshd-keygen-wrapper, the client
# phase 65 grants, so these probes exercise exactly what clones rely on. A
# timeout IS the consent modal that nothing headless can answer. Only System
# Events and Finder are scripted: they carry no user-facing state, so the base
# stays clean; do not add apps that would be launched by the probe.
_ae_db="$HOME/Library/Application Support/com.apple.TCC/TCC.db"
_ae_rows=$(sqlite3 "$_ae_db" "SELECT count(*) FROM access WHERE service='kTCCServiceAppleEvents' AND client='/usr/libexec/sshd-keygen-wrapper' AND client_type=1 AND auth_value=2;" 2>/dev/null)
if [[ "${_ae_rows:-0}" -gt 0 ]]; then
  ok "Apple Events grant rows for sshd-keygen-wrapper ($_ae_rows targets)"
else
  bad "no Apple Events grant rows for sshd-keygen-wrapper in the user TCC.db"
fi
_ae_missing=""
for _ae_svc in kTCCServiceReminders kTCCServiceAddressBook kTCCServiceCalendar kTCCServicePhotos kTCCServiceMediaLibrary; do
  if [[ "$(sqlite3 "$_ae_db" "SELECT count(*) FROM access WHERE service='$_ae_svc' AND client='/usr/libexec/sshd-keygen-wrapper' AND client_type=1 AND auth_value=2;" 2>/dev/null)" != 1 ]]; then
    _ae_missing="$_ae_missing $_ae_svc"
  fi
done
if [[ -z "$_ae_missing" ]]; then
  ok "data-class grant rows for sshd-keygen-wrapper (Reminders, Contacts, Calendar, Photos, media library)"
else
  bad "data-class grant rows missing for sshd-keygen-wrapper:$_ae_missing — scripting those apps would prompt"
fi
# A relayed command is a launchd job whose first program is /bin/zsh, which
# macOS charges for its Apple Events (vm-service DC-310, DC-332): /bin/zsh holds
# the same rows as sshd-keygen-wrapper, pinned to its designated requirement.
_zs_rows=$(sqlite3 "$_ae_db" "SELECT count(*) FROM access WHERE service='kTCCServiceAppleEvents' AND client='/bin/zsh' AND client_type=1 AND auth_value=2;" 2>/dev/null)
_zs_data=$(sqlite3 "$_ae_db" "SELECT count(*) FROM access WHERE client='/bin/zsh' AND client_type=1 AND auth_value=2 AND service IN ('kTCCServiceReminders','kTCCServiceAddressBook','kTCCServiceCalendar','kTCCServicePhotos','kTCCServiceMediaLibrary');" 2>/dev/null)
if [[ "${_zs_rows:-0}" -gt 0 && "$_zs_rows" == "$_ae_rows" && "$_zs_data" == 5 ]]; then
  ok "Apple Events rows for /bin/zsh ($_zs_rows targets) and data-class rows (5), for relayed commands"
else
  bad "/bin/zsh TCC rows: Apple Events ${_zs_rows:-0} (sshd-keygen-wrapper ${_ae_rows:-0}), data-class ${_zs_data:-0}/5 — relayed osascript would prompt"
fi
for _ae_probe in "System Events:get name of every process" "Finder:get name of startup disk"; do
  _ae_app="${_ae_probe%%:*}"
  if perl -e 'alarm 20; exec @ARGV' osascript -e "tell application \"$_ae_app\" to ${_ae_probe#*:}" >/dev/null 2>&1; then
    ok "osascript -> $_ae_app over SSH (no consent modal, under 20 s)"
  else
    bad "osascript -> $_ae_app over SSH timed out or failed — the Automation consent modal would block clones"
  fi
done
# --- relay agent (phases 62 and 65; docs/relay-agent.md RA-I2, RA-I4, RA-I6) ---
# launchd starts the agent in the Aqua session of the automatic login and keeps
# it there, waiting idle for the configuration machine-service writes at lease
# time. The installed build must carry its signing identifier, the job's label.
_ra_label=com.wezzard.relay-agent
_ra_agent="$HOME/.local/libexec/relay-agent/relay-agent"
_ra_plist="$HOME/Library/LaunchAgents/$_ra_label.plist"
if _ra_version=$("$_ra_agent" --version 2>/dev/null); then ok "relay agent: $_ra_version"; else bad "relay agent missing or broken at $_ra_agent"; fi
if codesign --verify --strict -R="identifier \"$_ra_label\"" "$_ra_agent" >/dev/null 2>&1; then
  ok "relay agent signed with the identifier $_ra_label"
else
  bad "relay agent not signed with the identifier $_ra_label"
fi
_ra_keys="$(plutil -extract ProgramArguments.0 raw -o - "$_ra_plist" 2>/dev/null) $(plutil -extract ProgramArguments.1 raw -o - "$_ra_plist" 2>/dev/null) $(plutil -extract RunAtLoad raw -o - "$_ra_plist" 2>/dev/null) $(plutil -extract KeepAlive raw -o - "$_ra_plist" 2>/dev/null) $(plutil -extract LimitLoadToSessionType raw -o - "$_ra_plist" 2>/dev/null)"
if [[ "$_ra_keys" == "$_ra_agent run true true Aqua" ]]; then
  ok "relay agent LaunchAgent: run, RunAtLoad, KeepAlive, Aqua only"
else
  bad "relay agent LaunchAgent $_ra_plist wrong or missing (got: $_ra_keys)"
fi
_ra_job=""
for _ in {1..30}; do
  _ra_job=$(launchctl print "gui/$(id -u)/$_ra_label" 2>/dev/null)
  [[ "$_ra_job" == *"state = running"* ]] && break
  sleep 2
done
_ra_asid=$(print -r -- "$_ra_job" | awk '$1 == "asid" {print $3; exit}')
_ra_pid=$(print -r -- "$_ra_job" | awk '$1 == "pid" {print $3; exit}')
_ra_domain=$(launchctl print "gui/$(id -u)" 2>/dev/null)
if [[ "$_ra_job" == *"state = running"* && -n "$_ra_pid" && -n "$_ra_asid" ]] \
   && print -r -- "$_ra_domain" | grep -qx $'\tsession = Aqua' \
   && print -r -- "$_ra_domain" | grep -qx $'\t\tasid = '"$_ra_asid"; then
  ok "relay agent job running in gui/$(id -u), the Aqua session (asid $_ra_asid, pid $_ra_pid)"
else
  bad "relay agent job not running in the Aqua session of gui/$(id -u) ($(print -r -- "$_ra_job" | grep -E 'state =|pid =|asid =' | tr -s '\t\n' '  '))"
fi
if [[ -n "$_ra_pid" && "$(ps -o user= -p "$_ra_pid" 2>/dev/null | tr -d ' ')" == "$USER" && "$(ps -o comm= -p "$_ra_pid" 2>/dev/null)" == "$_ra_agent" ]]; then
  ok "relay agent process $_ra_pid runs $_ra_agent as $USER"
else
  bad "relay agent process ${_ra_pid:-none} is not $_ra_agent run by $USER"
fi
if [[ ! -e "$HOME/.config/relay-agent/config.json" ]] && grep -q 'waiting for its configuration' "$HOME/Library/Logs/relay-agent.log" 2>/dev/null; then
  ok "relay agent idle: no configuration, waiting for it"
else
  bad "relay agent is not waiting for its configuration (see ~/Library/Logs/relay-agent.log)"
fi
# The relay agent holds no privacy grant (vm-service DC-309): a relayed command
# is never its child, so a row for it would only widen what it could do.
_ra_rows=$(sqlite3 "$_ae_db" "SELECT count(*) FROM access WHERE client='$_ra_agent';" 2>/dev/null)
if [[ "${_ra_rows:-0}" == 0 ]]; then
  ok "relay agent holds no TCC rows"
else
  bad "relay agent holds $_ra_rows TCC rows; it should hold none (vm-service DC-309)"
fi
if pi list 2>/dev/null | grep -q "pi-web-access"; then ok "pi extensions synced"; else bad "pi extensions not synced"; fi
if "$HOME/.local/bin/claude" mcp list 2>/dev/null | grep -q "cua-driver"; then ok "claude MCP registrations"; else bad "claude MCP registrations"; fi

# --- codex + bundled-browser pinning ---
check "codex" codex --version
if [[ -f "$HOME/.codex/config.toml" ]] && grep -q 'mcp_servers.playwright' "$HOME/.codex/config.toml" && grep -q 'mcp_servers.chrome-devtools' "$HOME/.codex/config.toml" && grep -q 'mcp_servers.cua-driver' "$HOME/.codex/config.toml"; then
  ok "codex MCP servers (playwright + chrome-devtools + cua-driver)"
else
  bad "codex MCP servers not configured"
fi
if ls "$HOME/Library/Caches/ms-playwright/chromium-"*/chrome-mac-arm64/*.app >/dev/null 2>&1; then ok "playwright Chrome for Testing present"; else bad "playwright Chrome for Testing missing"; fi
if ls "$HOME/.cache/puppeteer/chrome/mac_arm-"*/chrome-mac-arm64/*.app >/dev/null 2>&1; then ok "puppeteer Chrome for Testing present"; else bad "puppeteer Chrome for Testing missing"; fi
# Claude Code MCP stays bare (matches host); the browser pinning is Codex-only.
if "$HOME/.local/bin/claude" mcp get playwright 2>/dev/null | grep -q 'executable-path'; then bad "claude playwright unexpectedly pinned (host parity: should be bare)"; else ok "claude playwright bare (host parity)"; fi

# --- updates: a VM never updates itself; a physical Mac refreshes nightly ---
if [[ "$(sysctl -n kern.hv_vmm_present 2>/dev/null)" == 1 ]]; then
  if crontab -l >/dev/null 2>&1; then bad "VM has a crontab (no self-update)"; else ok "VM has no crontab"; fi
  if [[ -e "$HOME/.crontab.d" ]]; then bad "VM still has ~/.crontab.d"; else ok "VM has no ~/.crontab.d"; fi
  if [[ -x "$HOME/.refresh.d/com.wezzard.crontab.dev/cua_driver_update" ]]; then ok "maintenance refresh scripts (~/.refresh.d)"; else bad "maintenance refresh scripts missing"; fi
  if [[ "$(defaults read /Library/Preferences/com.apple.commerce AutoUpdate 2>/dev/null)" == 0 ]]; then ok "App Store auto-update off"; else bad "App Store auto-update not off"; fi
  if zsh -c 'source ~/.zshenv; [[ "${HOMEBREW_NO_AUTO_UPDATE:-}" == 1 && "${PI_SKIP_VERSION_CHECK:-}" == 1 ]]'; then ok "Homebrew auto-update and pi version check off"; else bad "Homebrew auto-update or pi version check not off"; fi
  if python3 -c 'import json,pathlib,sys; s=json.loads((pathlib.Path.home()/".claude/settings.json").read_text()); sys.exit(s.get("env",{}).get("DISABLE_AUTOUPDATER")!="1")' 2>/dev/null; then ok "Claude Code auto-updater off"; else bad "Claude Code auto-updater not off"; fi
  if grep -qx 'check_for_update_on_startup = false' "$HOME/.codex/config.toml" 2>/dev/null; then ok "Codex update check off"; else bad "Codex update check not off"; fi
  if grep -qx 'auto-update = off' "$HOME/.config/ghostty/config" 2>/dev/null; then ok "Ghostty auto-update off"; else bad "Ghostty auto-update not off"; fi
  if [[ "$(/usr/libexec/PlistBuddy -c 'Print :updatePolicies:global:UpdateDefault' '/Library/Managed Preferences/com.google.Keystone.plist' 2>/dev/null)" == 3 ]]; then ok "Chrome updates never applied"; else bad "Chrome update policy missing"; fi
  if grep -q '@latest' "$HOME/.codex/config.toml" 2>/dev/null || "$HOME/.local/bin/claude" mcp get playwright 2>/dev/null | grep -q '@latest' || "$HOME/.local/bin/claude" mcp get chrome-devtools 2>/dev/null | grep -q '@latest'; then
    bad "an npx MCP server still resolves @latest"
  else
    ok "npx MCP servers pinned"
  fi
else
  if crontab -l 2>/dev/null | grep -q "crontab.d"; then ok "update crontab installed (metal)"; else bad "update crontab missing (metal)"; fi
fi

# --- Unity Editor (phase 80; VM image only, metal runs phases 00-60) ---
# The pin is guest/unity.lock: beside the checks in a build's payload, under
# images/macos26/ in an extraction's payload.
if [[ "$(sysctl -n kern.hv_vmm_present 2>/dev/null)" == 1 ]]; then
  _ul=""
  for _c in "${0:A:h}/../guest/unity.lock" /tmp/payload/guest/unity.lock /tmp/payload/images/macos26/guest/unity.lock; do
    if [[ -f "$_c" ]]; then _ul="$_c"; break; fi
  done
  if [[ -n "$_ul" ]] && source "$_ul"; then
    _ue="/Applications/Unity/Hub/Editor/$UNITY_VERSION/Unity.app"
    if [[ -x "$_ue/Contents/MacOS/Unity" ]]; then ok "Unity editor at $_ue"; else bad "Unity editor missing at $_ue"; fi
    _uv=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$_ue/Contents/Info.plist" 2>/dev/null)
    if [[ "$_uv" == "$UNITY_VERSION"* ]]; then ok "Unity editor version $_uv"; else bad "Unity editor version '$_uv' != $UNITY_VERSION"; fi
    if [[ -d "/Applications/Unity/Hub/Editor/$UNITY_VERSION/PlaybackEngines/WebGLSupport" ]]; then ok "Unity WebGL build support"; else bad "Unity WebGL build support missing"; fi
    if [[ -L /Applications/Unity.app && "$(readlink /Applications/Unity.app)" == "$_ue" ]]; then ok "/Applications/Unity.app links to the editor"; else bad "/Applications/Unity.app link missing or wrong"; fi
    if codesign --verify --strict "$_ue" >/dev/null 2>&1; then ok "Unity editor signature"; else bad "Unity editor signature fails codesign --verify"; fi
    if xattr -r /Applications/Unity 2>/dev/null | grep com.apple.quarantine >/dev/null; then bad "quarantine under /Applications/Unity"; else ok "no quarantine under /Applications/Unity"; fi
  else
    bad "unity.lock not staged"
  fi
  if [[ -e "/Applications/Unity Hub.app" ]]; then bad "Unity Hub installed (its updater cannot be disabled)"; else ok "no Unity Hub (self-updating)"; fi
  if pgrep -f 'Unity.Licensing.Client|/Unity.app/Contents/MacOS/Unity' >/dev/null 2>&1; then bad "a Unity process is running in the image"; else ok "no Unity process running"; fi
fi

# --- coding agents (phase 85; VM image only, metal runs phases 00-60) ---
# The pin is guest/coding-agents.lock.json, read the same way as unity.lock. The
# helper prints one PASS/FAIL line per assertion: the pinned version is the one
# installed, its command is on PATH, it prints its version with stdin closed
# (a sign-in prompt is a timeout), and its updater switch is in place.
if [[ "$(sysctl -n kern.hv_vmm_present 2>/dev/null)" == 1 ]]; then
  _cal=""
  for _c in "${0:A:h}/../guest" /tmp/payload/guest /tmp/payload/images/macos26/guest; do
    if [[ -f "$_c/coding-agents.lock.json" && -f "$_c/coding-agents.py" ]]; then _cal="$_c"; break; fi
  done
  if [[ -n "$_cal" ]]; then
    /usr/bin/python3 -I "$_cal/coding-agents.py" verify --lock "$_cal/coding-agents.lock.json" || FAIL=1
  else
    bad "coding-agents.lock.json not staged"
  fi
fi

# --- Xcode (reports SKIP when phase 20 has not run yet) ---
if [[ -d /Applications/Xcode.app ]]; then
  if xcodebuild -version 2>/dev/null | grep -q "${XCODE_VERSION:-26.6}"; then
    ok "xcodebuild ${XCODE_VERSION:-26.6}"
  else
    bad "xcodebuild version mismatch (want ${XCODE_VERSION:-26.6}: $(xcodebuild -version 2>/dev/null | head -1))"
  fi
  for p in iOS watchOS tvOS visionOS; do
    if xcrun simctl list runtimes 2>/dev/null | grep -q "$p"; then ok "simulator runtime: $p"; else bad "simulator runtime: $p"; fi
  done
  print 'kernel void k(){}' > /tmp/probe.metal
  if xcrun -sdk macosx metal -c /tmp/probe.metal -o /tmp/probe.air 2>/dev/null; then
    ok "Metal toolchain compiles"
  else
    bad "Metal toolchain missing or broken"
  fi
  rm -f /tmp/probe.metal /tmp/probe.air
else
  print -- "SKIP  Xcode not installed in this pass (phase 20 pending)"
fi

# --- playwright headless smoke ---
PW_ROOT="$(npm root -g 2>/dev/null)/playwright"
if node -e "const {chromium}=require('$PW_ROOT');(async()=>{const b=await chromium.launch({headless:true,timeout:20000});try{const p=await b.newPage();await p.goto('data:text/html,<title>ok</title>');if(await p.title()!=='ok')throw Error('Unexpected smoke page title');}finally{await b.close();}})().catch(e=>{console.error(e);process.exit(1)})"; then
  ok "playwright chromium headless smoke"
else
  bad "playwright chromium smoke failed"
fi

# --- AutoRefineMacRecorder (phases 59 and 61; VM image only, metal runs phases 00-60) ---
if [[ "$(sysctl -n kern.hv_vmm_present 2>/dev/null)" == 1 ]]; then
  _ar_lock=""
  for _c in "${0:A:h}/../guest/auto-refine-mac-recorder.lock.json" /tmp/payload/guest/auto-refine-mac-recorder.lock.json /tmp/payload/images/macos26/guest/auto-refine-mac-recorder.lock.json; do
    if [[ -f "$_c" ]]; then _ar_lock="$_c"; break; fi
  done
  _ar_dir="$HOME/Library/Application Support/AutoRefine"
  _ar_app="$_ar_dir/AutoRefineMacRecorder.app"
  _ar_pkg="$_ar_dir/package.json"
  if [[ -d "$_ar_app" ]]; then
    ok "AutoRefineMacRecorder.app present at $_ar_app"
    if xattr -r "$_ar_app" 2>/dev/null | grep -q com.apple.quarantine; then
      bad "quarantine xattr present on $_ar_app"
    else
      ok "no quarantine xattr on AutoRefineMacRecorder.app"
    fi
    if codesign --verify --deep --strict -R='identifier "com.wezzard-design.auto-refine.mac.recorder" and anchor apple generic' "$_ar_app" >/dev/null 2>&1; then
      ok "AutoRefineMacRecorder.app codesign verified"
    else
      bad "AutoRefineMacRecorder.app failed codesign verification"
    fi
    if [[ -n "$_ar_lock" ]]; then
      if /usr/bin/python3 -I - "$_ar_lock" "$_ar_app" "$_ar_pkg" <<'PY'; then
import hashlib, json, pathlib, plistlib, sys
lock = json.loads(pathlib.Path(sys.argv[1]).read_text())
app = pathlib.Path(sys.argv[2])
pkg_path = pathlib.Path(sys.argv[3])
info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
if info.get("CFBundleIdentifier") != lock["bundleId"]:
    raise SystemExit(1)
exe_sha = hashlib.sha256((app / "Contents/MacOS/AutoRefineMacRecorder").read_bytes()).hexdigest()
pin = lock["platforms"]["darwin-arm64"]
if exe_sha != pin["executableSha256"]:
    raise SystemExit(1)
pkg = json.loads(pkg_path.read_text())
if (pkg.get("version") != lock["version"]
        or pkg.get("bundleId") != lock["bundleId"]
        or pkg.get("sha256") != pin["sha256"]
        or pkg.get("executableSha256") != pin["executableSha256"]):
    raise SystemExit(1)
PY
        ok "AutoRefineMacRecorder matches pinned lock and package.json"
      else
        bad "AutoRefineMacRecorder does not match pinned lock or package.json"
      fi
    else
      bad "auto-refine-mac-recorder.lock.json not staged"
    fi
    _ar_perm=$(mktemp -t ar-perm.XXXXXX)
    _ar_smoke=$(mktemp -t ar-smoke.XXXXXX)
    rm -f "$_ar_perm" "$_ar_smoke"
    if open -n -g -W "$_ar_app" --args --check-permission "$_ar_perm" >/dev/null 2>&1 && [[ "$(cat "$_ar_perm" 2>/dev/null | tr -d '[:space:]')" == "1" ]]; then
      ok "AutoRefineMacRecorder TCC Screen Recording granted"
    else
      bad "AutoRefineMacRecorder TCC Screen Recording not granted"
    fi
    if open -n -g -W "$_ar_app" --args --smoke-frame "$_ar_smoke" --timeout-sec 2.50 >/dev/null 2>&1 && /usr/bin/python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if d.get("ok") is True else 1)' "$_ar_smoke" 2>/dev/null; then
      ok "AutoRefineMacRecorder ScreenCaptureKit smoke frame (no consent modal)"
    else
      bad "AutoRefineMacRecorder ScreenCaptureKit smoke frame failed (consent modal or capture error)"
    fi
    rm -f "$_ar_perm" "$_ar_smoke"
  else
    bad "AutoRefineMacRecorder.app missing at $_ar_app"
  fi
fi

print --
print -- "Manual doctrine checks before promoting (wall-clock, cannot be scripted):"
print -- "  - reboot -> lands in unlocked desktop without password"
print -- "  - idle past the former/default timeout -> session still unlocked"
print -- "  - Capture must pass the application extension without interactive permission repair"
exit $FAIL
