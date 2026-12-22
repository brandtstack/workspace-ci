#!/usr/bin/env bash
# sync-coolify.sh
#
# Writes a Coolify app's port and health check from the contract's family, then reads them back. Run by promote.yml
# (per environment) and by release.yml's "Sync Coolify from build.yml" step (a single-app contract), in both before
# anything is deployed. Values are fixed per family, never contract fields. Coolify's settings must be right before
# the deploy that starts the image listening on 80. go: Coolify's own check runs through CMD-SHELL and distroless has
# no shell, so it stays off and the image's exec-form HEALTHCHECK does the job. Response bodies are never printed.
#
# Environment: UUID, FAMILY (next|spa|go|custom), TOOLCHAIN (node|go; read for custom only), BEARER, CFID, CFSEC;
# COOLIFY_API (default the public Access-gated endpoint; tests use a stub).
set -euo pipefail

JQ_SAFE='def safe: tostring | .[:300] | gsub("%"; "%25") | gsub("[[:cntrl:]]"; "") | gsub("##\\["; "# #[");'
JQ_DOC='def doc: if length == 1 then .[0] else error("not one document") end;'

if [[ ! "${UUID:-}" =~ ^[a-z0-9]{8,64}$ ]]; then
  echo "::error::the Coolify uuid is missing or not a Coolify uuid (8-64 lowercase letters and digits)"
  exit 1
fi
if [ -z "${BEARER:-}" ] || [ -z "${CFID:-}" ] || [ -z "${CFSEC:-}" ]; then
  echo "::error::need COOLIFY_TOKEN, CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET."
  exit 1
fi
FAMILY="${FAMILY:-}"
TOOLCHAIN="${TOOLCHAIN:-}"
case "$FAMILY" in
  custom) kind="$TOOLCHAIN" ;;
  go) kind=go ;;
  next|spa) kind=node ;;
  *) kind="" ;;
esac
case "$kind" in
  node)
    want='{"ports_exposes":"80","health_check_enabled":true,"health_check_type":"http","health_check_scheme":"http","health_check_method":"GET","health_check_host":"127.0.0.1","health_check_port":"80","health_check_path":"/healthz","health_check_return_code":200,"health_check_interval":5,"health_check_timeout":5,"health_check_retries":10,"health_check_start_period":5}' ;;
  go)
    want='{"ports_exposes":"80","health_check_enabled":false}' ;;
  *) echo "::error::no Coolify settings for family '${FAMILY}' with toolchain '${TOOLCHAIN}'"; exit 1 ;;
esac
API="${COOLIFY_API:-https://coolify.brandtstack.com/api/v1}/applications/${UUID}"
R="$(mktemp "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/coolify-sync.XXXXXX")"
trap 'rm -f "$R"' EXIT
call() {   # $1 = method, $2 = body or ''; prints the HTTP code, body goes to $R
  rm -f "$R"
  curl -sS --max-time 30 -o "$R" -w '%{http_code}' -X "$1" \
    -H "Authorization: Bearer ${BEARER}" \
    -H "CF-Access-Client-Id: ${CFID}" \
    -H "CF-Access-Client-Secret: ${CFSEC}" \
    -H 'Content-Type: application/json' \
    ${2:+-d "$2"} "$API" 2>/dev/null || echo 000
}
code=$(call PATCH "$want")
echo "settings PATCH -> ${code}"
if [ "$code" != "200" ]; then
  msg=$(jq -rs "$JQ_SAFE$JQ_DOC"'doc | (.message // empty) | strings | safe' "$R" 2>/dev/null || true)
  echo "::error::Coolify refused the settings PATCH (HTTP ${code}${msg:+: ${msg}}). 401/403 means COOLIFY_TOKEN cannot write applications. Nothing was deployed; a re-run retries."
  exit 1
fi
code=$(call GET '')
if [ "$code" != "200" ]; then
  echo "::error::could not read the app back (HTTP ${code}); nothing was deployed."
  exit 1
fi
# Compare as strings; Coolify may store a bool as 1/0 and a port as a number.
diff=$(jq -rs --argjson want "$want" "$JQ_SAFE$JQ_DOC"'
  def norm: if . == true or . == 1 then "true" elif . == false or . == 0 then "false" else tostring end;
  doc as $got | $want | to_entries[]
  | (if (.value | type) == "boolean" then (.value | norm) else (.value | tostring) end) as $w
  | (if (.value | type) == "boolean" then ($got[.key] | norm) else ($got[.key] | tostring) end) as $g
  | select($w != $g) | "\(.key): want \($w), Coolify has \($g)" | safe' "$R" 2>/dev/null) || diff="read-back is not JSON"
if [ -n "$diff" ]; then
  printf '%s\n' "$diff" | while IFS= read -r l; do echo "::error::$l"; done
  echo "::error::Coolify did not store the contract settings; nothing was deployed."
  exit 1
fi
echo "Coolify ${UUID} matches build.yml (family ${FAMILY}, toolchain ${kind}): $(jq -c 'keys' <<<"$want")"
