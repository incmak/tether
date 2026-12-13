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

# B1362/B1366/B1428/B1436: one --settings flag reaches agy (terminal_input.agy_session_settings).
# Never read settings or binary path from the environment: accept only explicit leading CLI arguments.
agy_bin=agy
if [ "${1-}" = "--tether-agy-binary" ]; then
    if [ "$#" -lt 2 ] || [ -z "${2-}" ]; then
        echo 'Missing value for --tether-agy-binary.' >&2
        exit 1
    fi
    case "$2" in
        /*) ;;
        *)
            echo 'Invalid --tether-agy-binary path.' >&2
            exit 1
            ;;
    esac
    case "$2" in
        */../*|*/..)
            echo 'Invalid --tether-agy-binary path.' >&2
            exit 1
            ;;
    esac
    if [ -L "$2" ] || [ ! -f "$2" ] || [ ! -x "$2" ]; then
        echo 'Invalid --tether-agy-binary executable.' >&2
        exit 1
    fi
    agy_bin=$2
    shift 2
fi
if [ "${1-}" = "--tether-settings" ]; then
    if [ "$#" -lt 2 ] || [ -z "${2-}" ]; then
        echo 'Missing value for --tether-settings.' >&2
        exit 1
    fi
    settings=$2
    shift 2
elif [ "${TETHER_AGY_DEFAULT_MODE-}" = "1" ]; then
    settings='{"modelProvider":"gemini","agentMode":"","showFeedbackSurvey":false}'
else
    settings='{"modelProvider":"gemini","showFeedbackSurvey":false}'
fi
unset TETHER_AGY_DEFAULT_MODE TETHER_AGY_SETTINGS TETHER_AGY_BINARY
GEMINI_API_KEY=$token GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:$port
export GEMINI_API_KEY GOOGLE_GEMINI_BASE_URL

has_settings=0
skip_next=0
for arg in "$@"; do
    if [ "$skip_next" -eq 1 ]; then
        skip_next=0
        continue
    fi
    case "$arg" in
        --) break ;;
        --settings|--settings=*) has_settings=1; break ;;
        -i|--prompt-interactive|-p|--print|--prompt|-r|--resume|--conversation|\
        -m|--add-dir|--agent|--effort|--input-format|--json-schema|--log-file|\
        --mode|--model|--output-format|--print-timeout|--project)
            skip_next=1 ;;
    esac
done
if [ "$has_settings" -eq 0 ]; then
    exec "$agy_bin" --settings "$settings" "$@"
fi
exec python3 -I -c '
import json, os, sys
VALUE_FLAGS = {
    "-i", "--prompt-interactive",
    "-p", "--print", "--prompt",
    "-r", "--resume", "--conversation",
    "-m", "--add-dir", "--agent", "--effort", "--input-format",
    "--json-schema", "--log-file", "--mode", "--model",
    "--output-format", "--print-timeout", "--project",
}
agy_bin = sys.argv[1]
base = json.loads(sys.argv[2])
if not isinstance(base, dict):
    sys.exit("Error: invalid Tether settings payload")
args = sys.argv[3:]
layers = []
rest = []
i = 0
while i < len(args):
    a = args[i]
    if a == "--":
        rest.extend(args[i:])
        break
    if a in VALUE_FLAGS:
        rest.append(a)
        if i + 1 < len(args):
            rest.append(args[i + 1])
            i += 2
        else:
            i += 1
        continue
    if a == "--settings":
        if i + 1 >= len(args):
            sys.exit("Error: --settings requires a value")
        raw = args[i + 1]
        i += 2
    elif a.startswith("--settings="):
        raw = a.split("=", 1)[1]
        i += 1
    else:
        rest.append(a)
        i += 1
        continue
    try:
        text = raw if raw.lstrip().startswith("{") else open(raw, encoding="utf-8-sig").read()
        obj = json.loads(text)
    except Exception as exc:
        sys.exit(f"Error: invalid --settings value: {exc}")
    if not isinstance(obj, dict):
        sys.exit("Error: --settings must be a JSON object")
    layers.append(obj)
merged = dict(base)
for layer in layers:
    for key, value in layer.items():
        if key == "trustedWorkspaces" and isinstance(value, list) and isinstance(merged.get(key), list):
            merged[key] = list(dict.fromkeys([*merged[key], *value]))
        else:
            merged[key] = value
merged["modelProvider"] = "gemini"
merged["showFeedbackSurvey"] = False
argv = [agy_bin, "--settings", json.dumps(merged, separators=(",", ":"), allow_nan=False), *rest]
if "/" in agy_bin:
    os.execv(agy_bin, argv)
os.execvp(agy_bin, argv)
' "$agy_bin" "$settings" "$@"
