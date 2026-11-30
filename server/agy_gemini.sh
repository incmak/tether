#!/bin/sh
set +x

file=${1-}
if [ ! -L "$file" ] && [ -f "$file" ] && [ -r "$file" ] && GEMINI_API_KEY=$(cat "$file" 2>/dev/null); then
    shift
    export GEMINI_API_KEY
    exec agy --settings '{"modelProvider":"gemini"}' "$@"
fi

echo 'The Gemini API key file is missing or unreadable.' >&2
exit 1
