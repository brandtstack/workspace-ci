#!/usr/bin/env bash
# deploy-env.sh --uuid COOLIFY_UUID --version vX.Y.Z --env test|prod --repo OWNER/NAME [--record legacy|append] [--deployments]
#
# Deploys one Coolify app at one version and waits for the outcome: the logic release.yml's four Coolify steps used
# to hold inline. Credentials and endpoints come from the environment, never argv: BEARER, CFID, CFSEC, GH_TOKEN,
# COOLIFY_API (default the public Access-gated endpoint; tests point it at a stub), POLL_INTERVAL (10), POLL_TIMEOUT (600).
#
# Order is load-bearing and is the order the inline steps had:
#   1. PATCH /applications/UUID/envs/bulk   APP_VERSION upsert          } stage queued
#   2. PATCH /applications/UUID             docker_registry_image_tag   } stage image   (so /deploy sees the tag:
#   3. POST  /deploy?uuid=UUID                                          } stage queued   /deploy rejects docker_tag
#   4. GET   /deployments/DEP, polled       until terminal               stage deploying  without pull_request_id)
#   5. GET   /applications/UUID             tag (and, in append mode, status)   stages health, version
# The base URL is the public, Cloudflare-Access-gated endpoint: a GitHub-hosted runner cannot reach Coolify's loopback.
#
# Exit 0 only when Coolify's deployment is "finished" AND the app's tag is the version AND, in append mode, the app's
# status starts with "running" and does not contain "unhealthy". Everything goes through the Coolify API: the app
# itself is never contacted. A tag that is no longer the version means a newer merge took over: superseded, exit 0.
# On failure: exit 1 and "stage=<queued|image|deploying|health|version>" is the LAST line of stdout.
#
# --record legacy: the single-target Release text exactly as release.yml wrote it (replace the first line, --latest
#   on success); the status field is not consulted. Failures before the deployment is queued write nothing: the
#   workflow's own "deploy never started" step labels those.
# --record append: scripts/record.sh lines, one per env.
# --deployments: passed to record.sh (append mode only).
#
# Response bodies can echo env values: only HTTP codes and a sanitised one-line message are ever printed.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
uuid=""; VER=""; env_name=""; repo=""; mode=legacy; deployments=false
while [ $# -gt 0 ]; do
  case "$1" in
    --uuid) uuid="${2:?--uuid needs a value}"; shift 2 ;;
    --version) VER="${2:?--version needs a value}"; shift 2 ;;
    --env) env_name="${2:?--env needs a value}"; shift 2 ;;
    --repo) repo="${2:?--repo needs a value}"; shift 2 ;;
    --record) mode="${2:?--record needs a value}"; shift 2 ;;
    --deployments) deployments=true; shift ;;
    *) echo "deploy-env.sh: unknown argument $1" >&2; exit 2 ;;
  esac
done
case "$mode" in legacy|append) ;; *) echo "deploy-env.sh: --record must be legacy or append" >&2; exit 2 ;; esac
case "$env_name" in test|prod) ;; *) echo "deploy-env.sh: --env must be test or prod" >&2; exit 2 ;; esac
[[ "$uuid" =~ ^[A-Za-z0-9]+$ ]] || { echo "deploy-env.sh: --uuid is missing or not a Coolify uuid" >&2; exit 2; }
[ -n "$VER" ] || { echo "deploy-env.sh: --version is required" >&2; exit 2; }
[ -n "$repo" ] || { echo "deploy-env.sh: --repo is required" >&2; exit 2; }
export GH_REPO="$repo"

# Coolify text reaches the runner's log parser only through this filter: `%` is escaped (the runner decodes
# %0A in ::error:: text), control characters are removed (no second log line), `##[` commands are broken up.
# For display only: it is lossy, so never compare its output. Kept identical to contract/read.sh (tested).
JQ_SAFE='def safe: tostring | .[:300] | gsub("%"; "%25") | gsub("[[:cntrl:]]"; "") | gsub("##\\["; "# #[");'
# Used with `jq -s`: a body holding several JSON documents would otherwise print one line per document.
JQ_DOC='def doc: if length == 1 then .[0] else error("not one document") end;'

if [ -z "${BEARER:-}" ] || [ -z "${CFID:-}" ] || [ -z "${CFSEC:-}" ]; then
  echo "::error::coolify-app-uuid was set but one or more Coolify secrets are missing."
  echo "::error::Need COOLIFY_TOKEN, CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET."
  echo "stage=queued"
  exit 1
fi

API="${COOLIFY_API:-https://coolify.brandtstack.com/api/v1}"
POLL_INTERVAL="${POLL_INTERVAL:-10}"
POLL_TIMEOUT="${POLL_TIMEOUT:-600}"
T="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/deploy-env.XXXXXX")"
R="$T/coolify.json"
trap 'rm -rf "$T"' EXIT

# ---- the Release record ----
dep_id=""
rec() {   # rec KIND [DETAIL]: append mode only
  [ "$mode" = append ] || return 0
  local opts=(--repo "$repo")
  if [ "$deployments" = true ]; then opts+=(--deployments); [ -z "$dep_id" ] || opts+=(--deployment-id "$dep_id"); fi
  local out
  out="$(bash "$HERE/record.sh" "${opts[@]}" "$1" "$env_name" "$VER" "${2:-}")" || { echo "::warning::could not write the Release line"; return 0; }
  printf '%s\n' "$out"
  case "$1" in pending) dep_id="$(printf '%s\n' "$out" | sed -n 's/^deployment_id=\([0-9][0-9]*\)$/\1/p' | tail -n1)" ;; esac
}

set_state() {   # legacy: set_state LINE [--latest]: replace the Release's state line (or prepend one), keep the notes.
  if ! gh release view "$VER" --json body -q .body > "$T/raw.md" 2>/dev/null; then
    # The Create step failed: make the Release here, so a good deploy is still recorded.
    printf '%s\n' "$1" > "$T/new.md"
    gh release create "$VER" --verify-tag --generate-notes --title "$VER" \
      --latest=false --notes-file "$T/new.md"
    if [ -n "${2:-}" ]; then gh release edit "$VER" "$2"; fi
    echo "Release ${VER} (created late): $1"
    return 0
  fi
  # gh adds a trailing newline; drop trailing blank lines so edits never accumulate them
  awk 'NF{for(;n>0;n--)print "";print;next}{n++}' "$T/raw.md" > "$T/body.md"
  if head -n1 "$T/body.md" | grep -qE '^(⏳|✅|❌|❔|⏸|↩)'; then
    tail -n +2 "$T/body.md" > "$T/rest.md"
  else
    cp "$T/body.md" "$T/rest.md"
  fi
  { printf '%s\n' "$1"; cat "$T/rest.md"; } > "$T/new.md"
  gh release edit "$VER" --notes-file "$T/new.md" ${2:+"$2"}
  echo "Release ${VER}: $1"
}

fail() {   # fail STAGE [LEGACY_STATE_LINE]: record, print the stage LAST, exit 1
  if [ "$mode" = append ]; then rec failed "$1"
  elif [ -n "${2:-}" ]; then set_state "$2"
  fi
  echo "stage=$1"
  exit 1
}

msg_of() { jq -rs "$JQ_SAFE$JQ_DOC"'doc | (.message // empty) | strings | safe' "$R" 2>/dev/null || true; }

call() {   # call MAXTIME METHOD URL [BODY]: prints the HTTP code, body goes to $R; a transport failure is 000
  local max="$1" method="$2" url="$3" body="${4:-}"
  rm -f "$R"   # a transport failure writes nothing: never read the previous call's body as this one's
  curl -sS --max-time "$max" -o "$R" -w '%{http_code}' -X "$method" \
    -H "Authorization: Bearer ${BEARER}" \
    -H "CF-Access-Client-Id: ${CFID}" \
    -H "CF-Access-Client-Secret: ${CFSEC}" \
    ${body:+-H 'Content-Type: application/json' -d "$body"} "$url" 2>/dev/null || echo 000
}

rec pending

# ---- stage queued: APP_VERSION ----
# SOURCE_COMMIT is not populated for a dockerimage build pack, so the running version has to be injected explicitly.
# /envs/bulk, NOT plain PATCH /envs: the plain endpoint only UPDATES and returns 404 "Environment variable not found."
# when the key does not exist yet, so the very first release of each app would fail. /envs/bulk upserts, verified
# non-destructive (it contains no delete/whereNotIn), so it cannot disturb DATABASE_URL or the ACCESS_* vars.
# The success status is 201, not 200.
code=$(call 30 PATCH "${API}/applications/${uuid}/envs/bulk" \
  "{\"data\":[{\"key\":\"APP_VERSION\",\"value\":\"${VER}\",\"is_buildtime\":false,\"is_runtime\":true,\"is_preview\":false}]}")
echo "APP_VERSION upsert -> ${code}"
if [ "$code" != "200" ] && [ "$code" != "201" ]; then
  msg=$(msg_of)
  echo "::error::Coolify refused the APP_VERSION upsert (HTTP ${code}${msg:+: ${msg}})."
  fail queued
fi

# ---- stage image: why two calls: /deploy accepts a docker_tag input but rejects it unless pull_request_id is also
# set ("docker_tag requires pull_request_id", DeployController.php), so the tag must be persisted on the application
# first. A constraint of the API, not a style choice.
code=$(call 30 PATCH "${API}/applications/${uuid}" "{\"docker_registry_image_tag\":\"${VER}\"}")
echo "image tag PATCH -> ${code}"
if [ "$code" != "200" ]; then
  msg=$(msg_of)
  echo "::error::Coolify refused the image tag PATCH (HTTP ${code}${msg:+: ${msg}})."
  fail image
fi

# ---- stage queued: the deploy. The only call that touches production. ----
code=$(call 30 POST "${API}/deploy?uuid=${uuid}")
msg=$(jq -rs "$JQ_SAFE$JQ_DOC"'doc | (.message // .deployments[0]?.message // empty) | strings | safe' "$R" 2>/dev/null || true)
echo "deploy -> ${code}${msg:+: ${msg}}"
if [ "$code" != "200" ]; then
  echo "::error::Coolify refused the deploy (HTTP ${code}${msg:+: ${msg}})."
  fail queued
fi
echo "deployment queued for ${uuid}"
if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "queued=true" >> "$GITHUB_OUTPUT"; fi
DEP=$(jq -rs "$JQ_DOC"'doc | .deployments[0].deployment_uuid // empty' "$R" 2>/dev/null || true)
# It goes into GITHUB_OUTPUT and a URL, so only an id-shaped value is accepted.
if ! [[ "$DEP" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "::error::/deploy returned no usable deployment_uuid; cannot confirm the deploy."
  fail queued
fi
if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "deployment_uuid=${DEP}" >> "$GITHUB_OUTPUT"; fi

# ---- stage deploying: poll until Coolify reports a terminal status. A non-200 poll (Access edge, Coolify
# restarting) is retried until the timeout. Response bodies are never printed: the deployment record embeds the
# application, env included.
status=timeout
deadline=$(( $(date +%s) + POLL_TIMEOUT ))
while :; do
  code=$(call 15 GET "${API}/deployments/${DEP}")
  if [ "$code" = "200" ]; then
    # Matched raw inside jq: a shell substitution would drop a trailing newline from the status.
    s=$(jq -rs "$JQ_DOC"'doc | .status as $s
      | if any(("finished", "failed", "cancelled-by-user", "error"); . == $s) then $s else empty end' "$R" 2>/dev/null || true)
    case "$s" in
      finished|failed|cancelled-by-user|error) status="$s"; break ;;
    esac
    echo "deployment ${DEP}: $(jq -rs "$JQ_SAFE$JQ_DOC"'doc | (.status // "unknown") | safe' "$R" 2>/dev/null || echo unknown)"
  else
    echo "deployment poll -> HTTP ${code}, retrying"
  fi
  [ "$(date +%s)" -lt "$deadline" ] || break
  sleep "$POLL_INTERVAL"
done

echo "deployment ${DEP} ended: ${status}"
if [ "$status" = "timeout" ]; then
  echo "::error::Coolify deployment ${DEP} did not finish within ${POLL_TIMEOUT}s."
  fail deploying "❔ deploy state unknown (timeout)"
fi

# ---- the app record: tag (compared raw inside jq; `shown` is for display only) and, in append mode, status ----
tag_state=none
shown=""
health=bad
appstatus=""
if [ "$(call 15 GET "${API}/applications/${uuid}")" = "200" ]; then
  # A 200 must be one JSON object whose tag is absent or a non-empty string; anything else is malformed.
  tag_state=$(jq -rs --arg v "$VER" 'if length != 1 or (.[0] | type) != "object" then "malformed"
    else .[0].docker_registry_image_tag as $t
      | if $t == null then "none"
        elif ($t | type) != "string" or $t == "" then "malformed"
        elif $t == $v then "same" else "moved" end end' "$R" 2>/dev/null || echo malformed)
  shown=$(jq -rs "$JQ_SAFE$JQ_DOC"'doc | (.docker_registry_image_tag // empty) | safe' "$R" 2>/dev/null || true)
  health=$(jq -rs 'if length == 1 and (.[0] | type) == "object"
    then (.[0].status as $s | if ($s | type) == "string" and ($s | startswith("running")) and (($s | contains("unhealthy")) | not) then "ok" else "bad" end)
    else "bad" end' "$R" 2>/dev/null || echo bad)
  appstatus=$(jq -rs "$JQ_SAFE$JQ_DOC"'doc | (.status // "none") | safe' "$R" 2>/dev/null || echo unknown)
fi
# Only same, or a failed read or absent tag after a finished deploy, may reach the live branch below.
# A deploy that already failed keeps its failure state whatever the app record looks like.
case "$tag_state" in
  same|moved|none) ;;
  *)
    if [ "$status" = "finished" ]; then
      echo "::error::Coolify returned a malformed app record; ${VER} was not marked live."
      fail version "❔ deploy state unknown (malformed app record)"
    fi ;;
esac
if [ "$tag_state" = "moved" ]; then
  if [ "$mode" = append ]; then rec superseded "${shown:-a newer version}"; else set_state "⏸ superseded by ${shown:-a newer version}"; fi
  echo "deployment ${DEP} ended '${status}'; the app has moved on to ${shown:-a newer version}"
  exit 0
fi
if [ "$status" != "finished" ]; then
  echo "::error::Coolify deployment ${DEP} ended '${status}'; ${VER} is not in production."
  fail deploying "❌ deploy failed (${status})"
fi
if [ "$mode" = append ]; then
  # Only the Coolify API is asked: the app itself is never contacted.
  if [ "$tag_state" != same ]; then
    echo "::error::finished, but the app's image tag could not be confirmed as ${VER}."
    fail version
  fi
  if [ "$health" != ok ]; then
    echo "::error::finished, but the app's status is '${appstatus:-unreadable}', not running and healthy."
    fail health
  fi
  rec ok
  exit 0
fi
# A failed read or absent tag after a finished deploy is still a finished deploy.
[ "$tag_state" != "none" ] || echo "::warning::could not read the app's image tag; marking ${VER} live"
set_state "✅ live in production $(date -u +%Y-%m-%dT%H:%M:%SZ)" --latest
exit 0
