#!/usr/bin/env bash
# Claude Code UserPromptSubmit hook (macOS and Linux; the .js is for any OS): print the server's stamped reply, exit 0.
[ -n "${SPOOKLING_TAGGING:-}" ] && exit 0  # a tagging call the server started
# cloud mode (install.json says so): the node hook asks the cloud first, then the local server
if grep -qs '"mode": *"cloud"' "$HOME/.spookling/install.json" && command -v node >/dev/null 2>&1; then
  exec node "$(cd "$(dirname "$0")" && pwd)/user-prompt-submit.js"
fi
. "$(cd "$(dirname "$0")" && pwd)/local.sh" 2>/dev/null || exit 0  # the server's address file, the stamps
spk_call /v1/hook/user-prompt-submit 15
exit 0
