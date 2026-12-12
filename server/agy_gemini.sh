#!/bin/sh
set +x

file=${1-}
if [ -L "$file" ] || [ ! -f "$file" ] || [ ! -r "$file" ]; then
    echo 'The Gemini API key file is missing or unreadable.' >&2
    exit 1
fi
shift

fail() {
    echo 'Could not start the local Gemini proxy.' >&2
    exit 1
}

unset GOOGLE_API_KEY GEMINI_API_KEY
# Tether's spend ledger folder for the cost guard; agy itself does not get the variable.
ledger=${TETHER_GEMINI_LEDGER-}
unset TETHER_GEMINI_LEDGER
dir=$(mktemp -d) || fail
fifo=$dir/handoff
if ! mkfifo -m 600 "$fifo"; then
    rmdir "$dir"
    fail
fi

python3 -I "$(dirname "$0")/gemini_proxy.py" "$file" "$$" ${ledger:+"$ledger"} >"$fifo" 2>/dev/null </dev/null &
proxy=$!
IFS=' ' read -r port token <"$fifo" || port=
rm -f "$fifo"
rmdir "$dir"

bad_handoff() {
    kill "$proxy" 2>/dev/null
    fail
}

case "$port" in
    ''|*[!0123456789]*) bad_handoff ;;
esac
case "$token" in
    *[!abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-]*) bad_handoff ;;
esac
[ "${#token}" -eq 43 ] || bad_handoff

# B1362: no feedback survey in Tether tabs (terminal_input.AGY_TAB_SETTINGS).
settings='{"modelProvider":"gemini","showFeedbackSurvey":false}'
if [ "${TETHER_AGY_DEFAULT_MODE-}" = "1" ]; then
    settings='{"modelProvider":"gemini","agentMode":"","showFeedbackSurvey":false}'
fi
unset TETHER_AGY_DEFAULT_MODE
GEMINI_API_KEY=$token GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:$port
export GEMINI_API_KEY GOOGLE_GEMINI_BASE_URL
exec agy --settings "$settings" "$@"
