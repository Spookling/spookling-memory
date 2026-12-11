#!/usr/bin/env bash
# Claude Code PreCompact hook (macOS and Linux; the .js is for any OS): one stamped POST of stdin to the local server, print nothing, exit 0.
[ -n "${SPOOKLING_TAGGING:-}" ] && exit 0  # a tagging call the server started
. "$(cd "$(dirname "$0")" && pwd)/local.sh" 2>/dev/null || exit 0  # the server's address file, the stamps
spk_call /v1/hook/pre-compact 60 >/dev/null
exit 0
