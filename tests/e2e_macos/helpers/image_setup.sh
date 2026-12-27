#!/bin/bash
# Sets up the base image of the e2e suite, inside the VM (README, "Building
# the base image"). scripts/e2e/tart_image.py copies the files this needs to
# ~/E2E and ~/freefall and runs it over ssh; it can run again on the same VM.
#
#   image_setup.sh system   as the test user, with sudo: power, Python, privacy
#                           grants, LaunchAgents, the app's settings
#   image_setup.sh seed     the suite's start state (seed.sh), Safari's and the
#                           apps' first-run state
#   image_setup.sh finish   a clean desktop (no windows, banners or widgets),
#                           then shuts the VM down
#
# It grants the app its permissions by writing the VM's own privacy database,
# which works only where System Integrity Protection is off, as in the public
# test images. It must never run on a real Mac, nor on a virtual one with
# another job (a CI runner): it stops (exit 3) unless the machine is virtual
# and has the marker tart_image.py writes into the VM it has just made.
set -eu
marker=/etc/freefall-e2e-vm  # fixed on purpose: no variable can point it elsewhere
if ! { [ -f "$marker" ] && [ "$(cat "$marker" 2>/dev/null)" = "freefall-e2e-vm" ]; }; then
  echo "image_setup.sh: refusing to run: $marker is missing, so this is not the Freefall e2e test VM" >&2
  exit 3
fi
case "$(sysctl -n hw.model)" in
  VirtualMac*) ;;
  *) echo "image_setup.sh: refusing to run: this is not a virtual Mac" >&2; exit 3 ;;
esac

grant() {  # grant <service> <client type: 0 bundle id, 1 path> <client> [target bundle id]: its SQL
  local target="'UNUSED'" kind=NULL
  if [ -n "${4:-}" ]; then target="'$4'"; kind=0; fi
  printf '%s\n' "INSERT OR REPLACE INTO access (service, client_type, client, auth_value, auth_reason, auth_version, indirect_object_identifier_type, indirect_object_identifier) VALUES ('$1', $2, '$3', 2, 0, 1, $kind, $target);"
}

user_db() {
  # macOS 27 keeps the user's database in a per-user container: take the one tccd has open.
  local db="$HOME/Library/Application Support/com.apple.TCC/TCC.db"
  if [ "$(sw_vers -productVersion | cut -d. -f1)" -ge 27 ]; then
    db="$(sudo lsof -a -u "$(id -u)" -c tccd -Fn | sed -n 's/^n//p' | grep 'com.apple.TCC/TCC.db$' | sort -u | head -1)"
  fi
  [ -n "$db" ] && sudo test -f "$db" || { echo "image_setup.sh: no user privacy database found" >&2; return 1; }
  printf '%s\n' "$db"
}

system() {
  # The screen never sleeps, locks or changes by itself, and nothing updates.
  sudo pmset -a sleep 0 displaysleep 0 disksleep 0
  defaults -currentHost write com.apple.screensaver idleTime -int 0
  sudo softwareupdate --schedule off >/dev/null 2>&1 || true
  sudo defaults write /Library/Preferences/com.apple.SoftwareUpdate AutomaticDownload -bool false
  defaults write com.apple.CrashReporter DialogType none

  # Python for the brain and the helpers.
  local uv
  uv="$(command -v uv || ls /opt/homebrew/bin/uv 2>/dev/null || true)"
  [ -n "$uv" ] || { NONINTERACTIVE=1 /opt/homebrew/bin/brew install --quiet uv; uv=/opt/homebrew/bin/uv; }
  cd "$HOME/freefall"
  [ -x .venv/bin/python ] || "$uv" venv --quiet --python 3.13 .venv
  "$uv" pip install --quiet --python .venv/bin/python -e .

  # The app: Drive mode, its own brain off (start_app.sh runs one), first run done.
  local d=ai.freefall.app
  defaults write $d onboarded -bool true
  defaults write $d mode drive
  defaults write $d driveConsent -bool true
  defaults write $d autoStartBrain -bool false
  defaults write $d updateDailyCheck -bool false
  defaults write $d disclosureRecipients -array Anthropic Google OpenAI OpenRouter TypeSafe
  mkdir -p "$HOME/.config/freefall"
  printf '%s\n' 'decider = "local"' 'drive_allowed = true' 'log_sessions = true' > "$HOME/.config/freefall/config.toml"

  local all="/Library/Application Support/com.apple.TCC/TCC.db" mine db s a
  mine="$(user_db)"
  for db in "$all" "$mine"; do
    {
    # The app itself: what a user turns on in System Settings.
    for s in Accessibility ScreenCapture PostEvent ListenEvent; do grant "kTCCService$s" 0 ai.freefall.app; done
    # The harness: ssh commands and the agent service's shell.
    for a in /usr/libexec/sshd-keygen-wrapper /bin/bash /usr/bin/osascript; do
      for s in Accessibility ScreenCapture PostEvent SystemPolicyAllFiles; do grant "kTCCService$s" 1 "$a"; done
      for s in com.apple.systemevents com.apple.finder com.apple.Safari com.apple.mail com.apple.Notes \
        com.apple.iCal com.apple.TextEdit com.apple.systempreferences com.apple.calculator com.apple.Terminal; do
        grant kTCCServiceAppleEvents 1 "$a" "$s"
      done
      grant kTCCServiceCalendar 1 "$a"
    done
    } | sudo sqlite3 -bail -cmd '.timeout 20000' "$db"  # tccd may hold the database
  done
  sudo killall tccd 2>/dev/null || true
  capture_approvals

  mkdir -p "$HOME/Library/LaunchAgents" "$HOME/E2E/logs"
  agent ai.freefall.e2e.site "$HOME/freefall/.venv/bin/python" "$HOME/E2E/helpers/site_server.py" "$HOME/E2E/site"
  agent ai.freefall.e2e.service /bin/bash "$HOME/E2E/helpers/agent_service.sh"
}

capture_approvals() {
  # macOS also asks again every month whether an allowed app may record the
  # screen ("bypass the system private window picker"); that sheet would sit
  # on top of a case. Answered here, for this VM only, for years ahead.
  local dir="$HOME/Library/Group Containers/group.com.apple.replayd"
  mkdir -p "$dir"
  # An app's key is its file URL, a command's its path.
  /usr/bin/python3 - "$dir/ScreenCaptureApprovals.plist" \
    "file://$HOME/Applications/Freefall.app/" /usr/libexec/sshd-keygen-wrapper /bin/bash <<'PY'
import datetime, plistlib, sys
path, *clients = sys.argv[1:]
later = datetime.datetime(2099, 1, 1)
row = {"kScreenCaptureAlertableUsageCount": 1, "kScreenCaptureApprovalLastAlerted": later,
       "kScreenCaptureApprovalLastUsed": later, "kScreenCapturePrivacyHintDate": later,
       "kScreenCapturePrivacyHintPolicy": 2592000}
with open(path, "wb") as fh:
    plistlib.dump({c: row for c in clients}, fh)
PY
  killall replayd 2>/dev/null || true
}

agent() {  # agent <label> <program> <args...>: a LaunchAgent that stays up
  local label="$1" plist="$HOME/Library/LaunchAgents/$1.plist"
  shift
  /usr/bin/python3 - "$label" "$plist" "$HOME/E2E/logs/$label.log" "$@" <<'PY'
import plistlib, sys
label, path, log, *argv = sys.argv[1:]
with open(path, "wb") as fh:
    plistlib.dump({"Label": label, "ProgramArguments": argv, "RunAtLoad": True, "KeepAlive": True,
                   "LimitLoadToSessionType": "Aqua", "StandardOutPath": log, "StandardErrorPath": log}, fh)
PY
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$plist"
}

seed() {
  # Safari answers the page checks, and its first page is the test site's.
  defaults write com.apple.Safari AllowJavaScriptFromAppleEvents -bool true
  defaults write com.apple.Safari IncludeDevelopMenu -bool true
  # Apps' first-run sheets (Notes: "Welcome to Notes", then "Turn On iCloud")
  # would cover every case: they come back until their button is pressed.
  for app in Notes Calendar Safari TextEdit; do
    open -a "$app"; sleep 8
    for button in Continue Cancel; do
      osascript -e "tell application \"System Events\" to tell sheet 1 of window 1 of process \"$app\"" \
        -e "if exists button \"$button\" then click button \"$button\"" -e 'end tell' >/dev/null 2>&1 || true
      sleep 2
    done
  done
  osascript -e 'tell application "Calendar"' \
    -e 'repeat with n in {"Work", "Home"}' \
    -e 'if not (exists calendar (n as text)) then make new calendar with properties {name:(n as text)}' \
    -e 'end repeat' -e 'end tell'
  bash "$HOME/E2E/seed.sh"
  date +%F > "$HOME/E2E/seeded_on"
}

finish() {
  # Desktop widgets show the weather where this Mac is: not in a public video.
  defaults write com.apple.WindowManager StandardHideWidgets -bool true
  # "App Background Activity" banners (the LaunchAgents above) stay on screen
  # until someone closes them, and come back at every login.
  launchctl disable "gui/$(id -u)/com.apple.backgroundtaskmanagement.agent"
  sqlite3 -cmd '.timeout 20000' "$HOME/Library/Group Containers/group.com.apple.usernoted/db2/db" \
    'DELETE FROM record; DELETE FROM delivered;'
  for app in Notes Calendar Safari TextEdit Terminal; do
    osascript -e "tell application \"$app\" to quit saving no" || true
  done
  osascript -e 'tell application "Finder" to close every window'
  sleep 2
  # Not shutdown(8): that ends the login session unsaved, and the next login
  # opens the windows of an earlier one again.
  osascript -e 'tell application "System Events" to shut down'
}

case "${1:-}" in
  system) system ;;
  seed) seed ;;
  finish) finish ;;
  *) echo "usage: image_setup.sh system|seed|finish" >&2; exit 2 ;;
esac
