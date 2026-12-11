# The local memory server, for the .sh hooks: hooks/local.cjs in bash. Sourced by them, never run.
# The server is found through its address file (~/.spookling/servers/<id>.json, written by address.py), asked on
# 127.0.0.1 with one stamped request, and believed only when its reply carries the server's stamp. No port is assumed
# and SPOOKLING_MEMORY_URL is not read. Any doubt (no file, a dead server, a missing tool, a reply without the stamp)
# means nothing is sent or nothing is printed. The secret never goes on a command line, where `ps` would show it to
# other users: that is why the HMAC is built here from a plain sha256 instead of `openssl dgst -hmac <key>`.

SPK_HOST=127.0.0.1
SPK_USUAL_PORT=7447  # only to choose between several of the user's own servers, never to find one
SPK_BOOT_SLACK=60    # seconds of clock drift allowed when asking "was this file written before the last boot?"

# sha256 of stdin as hex, with whichever tool is here; with none it prints nothing and the caller sends nothing
spk_sha() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -c1-64
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 | cut -c1-64
  elif command -v openssl >/dev/null 2>&1; then openssl dgst -sha256 -r | cut -c1-64
  fi
}

# spk_hmac <secret, 64 hex>: HMAC-SHA256 of stdin as hex. H((key ^ 0x5c) + H((key ^ 0x36) + message)), key zero-padded to 64 bytes.
spk_hmac() {
  local key=$1 zeros ipad='' opad='' inner bytes='' i b
  case "$key" in '' | *[!0-9a-f]*) return 1 ;; esac
  [ ${#key} -eq 64 ] || return 1
  printf -v zeros '%064d' 0
  key=$key$zeros
  for ((i = 0; i < 128; i += 2)); do
    b=$((16#${key:i:2}))
    printf -v ipad '%s\\x%02x' "$ipad" $((b ^ 0x36))
    printf -v opad '%s\\x%02x' "$opad" $((b ^ 0x5c))
  done
  inner=$({ printf '%b' "$ipad"; cat; } | spk_sha)
  [ ${#inner} -eq 64 ] || return 1
  for ((i = 0; i < 64; i += 2)); do bytes="$bytes\\x${inner:i:2}"; done
  { printf '%b' "$opad"; printf '%b' "$bytes"; } | spk_sha
}

# The stamp recipe, as in server/spookling_memory/signing.py; cli/test/fixtures/stamp-vectors.json holds all three to it.
# spk_request_proof <secret> <method> <target> <nonce> <time>, the body on stdin
spk_request_proof() {
  local hash
  hash=$(spk_sha)
  [ ${#hash} -eq 64 ] || return 1
  printf '%s\n%s\n%s\n%s\n%s\n%s' spookling-request-v1 "$(printf %s "$2" | tr '[:lower:]' '[:upper:]')" "$3" "$4" "$5" "$hash" | spk_hmac "$1"
}
# spk_reply_proof <secret> <nonce> <status> <pulse header>, the body on stdin
spk_reply_proof() {
  local hash
  hash=$(spk_sha)
  [ ${#hash} -eq 64 ] || return 1
  printf '%s\n%s\n%s\n%s\n%s' spookling-reply-v1 "$2" "$3" "$4" "$hash" | spk_hmac "$1"
}

# seconds since the epoch at the last boot; nothing when this system does not say (then only the pid is checked)
spk_boot() {
  local up
  if [ -r /proc/uptime ]; then
    read -r up _ < /proc/uptime && echo $(($(date +%s) - ${up%%.*}))
  else
    sysctl -n kern.boottime 2>/dev/null | sed -n 's/^[^0-9]*sec = \([0-9][0-9]*\).*/\1/p'
  fi
}

# one whole-number field of an address file (one line of JSON; a quote inside a JSON string is always escaped,
# so "name": can only be a real key)
spk_number() { sed -n "s/.*\"$1\": *\\([0-9][0-9]*\\).*/\\1/p" "$2" | head -n 1; }

# spk_load <file>: a file worth believing sets spk_port and spk_secret. Ours alone to write, whole, and its server
# alive: a running pid, and written (or last confirmed, `seen`) since the last boot.
spk_load() {
  local f=$1 pid port secret started seen boot
  [ -f "$f" ] && [ -O "$f" ] || return 1
  case "$(ls -ln "$f" 2>/dev/null)" in ?????w* | ????????w*) return 1 ;; -*) ;; *) return 1 ;; esac
  [ "$(spk_number v "$f")" = 1 ] || return 1
  port=$(spk_number port "$f") pid=$(spk_number pid "$f")
  secret=$(sed -n 's/.*"secret": *"\([0-9a-f]\{64\}\)".*/\1/p' "$f" | head -n 1)
  [ -n "$secret" ] && [ -n "$pid" ] && [ -n "$port" ] && [ ${#port} -le 5 ] && [ ${#pid} -le 10 ] || return 1
  [ "$port" -gt 0 ] && [ "$port" -lt 65536 ] && [ "$pid" -gt 0 ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  started=$(spk_number started "$f") seen=$(spk_number seen "$f")
  [ "${seen:-0}" -gt "${started:-0}" ] 2>/dev/null && started=$seen
  boot=$(spk_boot)
  if [ -n "$boot" ]; then [ "${started:-0}" -ge $((boot - SPK_BOOT_SLACK)) ] 2>/dev/null || return 1; fi
  spk_port=$port spk_secret=$secret
}

# The memory folder a hook here means: the project's .memory, else ~/.memory (hooks run in the session's directory)
spk_folder() {
  local d
  for d in "${CLAUDE_PROJECT_DIR:-$PWD}" "$HOME"; do
    [ -e "$d/.memory" ] && { printf %s "$d/.memory"; return 0; }
  done
  return 1
}

# The server for this memory folder, else the user's one running server (as when every project shared the server on
# the usual port), else none: the same order as find() in local.cjs. Sets spk_port and spk_secret.
spk_find() {
  local dir="$HOME/.spookling/servers" folder real id f other n=0 one='' usual=''
  [ -d "$dir" ] || return 1
  folder=$(spk_folder) && real=$(cd "$folder" 2>/dev/null && pwd -P)
  if [ -n "$real" ]; then
    id=$(printf %s "$real" | spk_sha | cut -c1-32)
    [ ${#id} -eq 32 ] && spk_load "$dir/$id.json" && return 0
  fi
  for f in "$dir"/*.json; do
    spk_load "$f" || continue
    # the same folder spelled another way (read here only when the path needs no JSON escapes)
    other=$(sed -n 's/.*"folder": *"\([^"\\]*\)".*/\1/p' "$f" | head -n 1)
    [ -n "$real" ] && [ -n "$other" ] && [ "$real" -ef "$other" ] && return 0
    n=$((n + 1)) one=$f
    [ "$spk_port" = "$SPK_USUAL_PORT" ] && usual=$f
  done
  if [ "$n" -eq 1 ]; then spk_load "$one"; elif [ -n "$usual" ]; then spk_load "$usual"; else return 1; fi
}

# the value of one reply header, as sent
spk_header() {
  awk -v h="$1:" 'BEGIN { n = length(h) } tolower(substr($0, 1, n)) == h { v = substr($0, n + 1); sub(/^[ \t]+/, "", v); sub(/[ \t\r]+$/, "", v); print v; exit }' "$2"
}

# spk_call <route> <seconds>: one stamped POST of stdin to the local memory server. Prints the reply's body when it
# is a 200 that carries the server's stamp, and nothing otherwise. Always returns 0: a hook never fails its host.
spk_call() {
  local route=$1 wait=$2 body nonce at proof tmp status pulse
  command -v curl >/dev/null 2>&1 || return 0
  spk_find || return 0
  body=$(cat; printf x) && body=${body%x}  # the x keeps the trailing newlines $( ) would drop: what is stamped is what is sent
  nonce=$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')
  at=$(date +%s)
  proof=$(printf %s "$body" | spk_request_proof "$spk_secret" POST "$route" "$nonce" "$at")
  [ ${#nonce} -eq 32 ] && [ ${#proof} -eq 64 ] || return 0
  tmp=$(mktemp -d 2>/dev/null) || return 0  # private to this user: the reply waits here until its stamp is checked
  status=$(printf %s "$body" | curl -s --noproxy '*' --connect-timeout 1 --max-time "$wait" \
    -H 'content-type: application/json' -H 'Expect:' -H "x-spookling-nonce: $nonce" -H "x-spookling-time: $at" \
    -H "x-spookling-proof: $proof" --data-binary @- -D "$tmp/head" -o "$tmp/body" -w '%{http_code}' \
    "http://$SPK_HOST:$spk_port$route" 2>/dev/null)
  if [ -f "$tmp/head" ]; then
    [ -f "$tmp/body" ] || : > "$tmp/body"
    pulse=$(spk_header x-spookling-pulse "$tmp/head")
    proof=$(spk_reply_proof "$spk_secret" "$nonce" "$status" "$pulse" < "$tmp/body")
    # each request has a new nonce, so a wrong guess teaches nothing about the next: a plain comparison is enough
    [ ${#proof} -eq 64 ] && [ "$(spk_header x-spookling-proof "$tmp/head")" = "$proof" ] && [ "$status" = 200 ] && cat "$tmp/body"
  fi
  rm -rf "$tmp"
  return 0
}
