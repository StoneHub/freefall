#!/bin/bash
# Starts the brain and the Freefall app in the test VM, for the Tart backend
# (`--backend tart --via app`), and waits until the app's session is open.
# Called over ssh once per clone by scripts/e2e/tart.py:
#
#   start_app.sh <provider name in the app> <model> [trace]
#
# The run's environment (the model's key, the provider and decider specs)
# comes in on stdin, one NAME=value per line, and goes to the brain's process
# only: it is never an argument, a file or part of the image.
#
# Like agent_service.sh it runs only inside the test VM (exit 3 elsewhere).
set -u
marker=/etc/freefall-e2e-vm  # fixed on purpose: no variable can point it elsewhere
if ! { [ -f "$marker" ] && [ "$(cat "$marker" 2>/dev/null)" = "freefall-e2e-vm" ]; }; then
  echo "start_app.sh: refusing to run: $marker is missing, so this is not the Freefall e2e test VM" >&2
  exit 3
fi
provider="$1"; model="$2"; trace="${3:-}"
app="$HOME/Applications/Freefall.app"
runs="$HOME/E2E/app-runs"
logs="$HOME/E2E/logs"
py="$HOME/freefall/.venv/bin/python"
mkdir -p "$runs" "$logs"

while IFS= read -r line; do
  case "$line" in
    APP_*=true | APP_*=false) name="${line%%=*}"; defaults write ai.freefall.app "${name#APP_}" -bool "${line#*=}" ;;
    APP_*=*) name="${line%%=*}"; defaults write ai.freefall.app "${name#APP_}" "${line#*=}" ;;
    [A-Z]*=*) export "${line%%=*}=${line#*=}" ;;
  esac
done

answers() { /usr/bin/nc -z 127.0.0.1 8765 >/dev/null 2>&1; }
if answers; then
  echo "start_app.sh: something already serves 127.0.0.1:8765" >&2
  exit 1
fi
defaults write ai.freefall.app provider "$provider"
defaults write ai.freefall.app model "$model"
# The brain asks before risky steps unless both it and the app are told not to.
ask=true; [ "${FREEFALL_CONFIRMATIONS:-true}" = false ] && ask=false
defaults write ai.freefall.app confirmRisky -bool "$ask"
if [ "$trace" = trace ]; then
  set -- "$HOME/E2E/helpers/brain_trace.py"
else
  set -- -m freefall.cli
fi
cd "$HOME/freefall" || exit 1
nohup "$py" "$@" serve --runs-dir "$runs" > "$logs/brain.log" 2>&1 < /dev/null &
for _ in $(seq 1 120); do answers && break; sleep 0.25; done
if ! answers; then
  echo "start_app.sh: the brain did not start: $(tail -n 3 "$logs/brain.log" | tr '\n' ' ')" >&2
  exit 1
fi
open -g "$app" || exit 1
# Ready once the app's session is open: the brain writes its log then.
for _ in $(seq 1 240); do
  if ls "$runs"/*.jsonl >/dev/null 2>&1; then exit 0; fi
  sleep 0.25
done
echo "start_app.sh: the app did not connect to the brain in 60 s" >&2
exit 1
