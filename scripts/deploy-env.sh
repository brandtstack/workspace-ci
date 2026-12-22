#!/usr/bin/env bash
# deploy-env.sh --uuid COOLIFY_UUID --version vX.Y.Z --env test|prod --repo OWNER/NAME [--previous vX.Y.Z] [--deployments]
#
# Deploys one Coolify app at one version and waits for the outcome, and records it on the Release (scripts/record.sh).
# Used by promote.yml (per environment) and by release.yml (a single-app contract, as prod). Credentials and endpoints come from the environment, never argv: BEARER, CFID, CFSEC, GH_TOKEN,
# COOLIFY_API (default the public Access-gated endpoint; tests point it at a stub), POLL_INTERVAL (10), POLL_TIMEOUT (600),
# HEALTH_INTERVAL (3) and HEALTH_TIMEOUT (90): how often and for how long the app record is re-read after the deployment finished,
# RECORD_TIMEOUT (60): the most seconds one Release write may take.
#
# Order is load-bearing:
#   1. PATCH /applications/UUID/envs/bulk   APP_VERSION upsert          } stage queued
#   2. PATCH /applications/UUID             docker_registry_image_tag   } stage image   (so /deploy sees the tag:
#   3. POST  /deploy?uuid=UUID                                          } stage queued   /deploy rejects docker_tag
#   4. GET   /deployments/DEP, polled       until terminal               stage deploying  without pull_request_id)
#   5. GET   /applications/UUID             tag and status, re-read until conclusive or HEALTH_TIMEOUT
#                                                                                stages health, version
# The base URL is the public, Cloudflare-Access-gated endpoint: a GitHub-hosted runner cannot reach Coolify's loopback.
#
# Exit 0 only when Coolify's deployment is "finished" AND the app's tag is the version AND the app's
# status starts with "running" and does not contain "unhealthy". Coolify's status lags a container swap by a few
# seconds after the deployment is "finished", so a read that is not yet conclusive (an unhealthy or unreadable status,
# or no tag) is repeated every HEALTH_INTERVAL until HEALTH_TIMEOUT has passed since the first read; the last read
# decides. A moved or malformed tag is conclusive at once. Everything goes through the Coolify API: the app
# itself is never contacted. A tag that is no longer the version means a newer merge took over: superseded, exit 0.
# On failure: exit 1 and "stage=<queued|image|deploying|health|version>" is the LAST line of stdout.
#
# The Release gets scripts/record.sh lines: pending first, then ok, failed or superseded. A write that fails or takes
# longer than RECORD_TIMEOUT is a ::warning:: and changes nothing else: the pending line is written before the first
# Coolify call, and a GitHub call that hangs must not hold up (or prevent) the deploy. A caller that needs the Release
# to be right checks it afterwards. A cancel that lands during a write is handled at once: a pending write is ended
# and replaced by the cancelled line; an outcome write is let finish, after the restore when the deploy had failed.
# On exit 0 the step output "outcome" is ok or superseded (a caller writes its "left" line only for ok).
# --deployments: passed to record.sh (mirrors the outcome as a GitHub Deployment).
# --previous: the version the app ran before (promote.yml reads it first). Arguments are checked before any call:
# --version and --previous must be vX.Y.Z, --uuid 8-64 lowercase letters and digits; anything else exits 2.
#
# A failed or cancelled deploy puts the app's configured tag and APP_VERSION back to --previous: the old container
# keeps serving, and a status tool, a restart or a hand redeploy must not see (or pull) the version that failed. It
# is considered only when this run may have written the APP_VERSION upsert or the image tag PATCH (each flag is set
# just BEFORE its call: a lost response may still have applied) and --previous is a version other than this one.
# The app is then re-read and its tag classified: this version = this run's tag write took, so the tag and
# APP_VERSION are both put back; --previous = the tag write never took (refused, or never sent), so only APP_VERSION
# is put back; anything else, or unreadable = someone else owns the app, nothing is touched. Runs for one app and
# environment are serialised by promote.yml's concurrency group (cancel-in-progress false), so a newer run writing
# APP_VERSION at the same moment is not a case handled here. Best effort: a refused write is a ::warning:: and
# changes nothing else; it never starts a deployment. A superseded deploy restores nothing.
#
# One case restores nothing although the deploy failed: the deployment finished and the last read of the app that
# answered shows this version's tag and a status that starts with "running" (stage health, or a cancel there). Coolify ends a deployment `finished` only after the swap, so
# the container that runs is this version; putting the record back would leave it naming a version that is not the
# one serving, and a later restart would silently start the older image. The failure is still recorded and exit 1
# stands; the record keeps this version and its real status. A finished deployment whose app is not running (exited,
# never readable) or whose tag is absent or malformed is handled as before, so a restart does not pull the version that died.
#
# A cancelled run (GitHub sends SIGINT, then SIGTERM, to the step's process group): once the pending line is written
# and no outcome is recorded yet, a trap records "failed <env> <version> cancelled" (best effort; the Deployment ends
# failure with --deployments) and exits 1 with "stage=<stage it was in>" as the last line. Waits are `sleep & wait`, so
# the trap runs at once and does not sit out the sleep. A cancel that lands while an outcome line (ok, failed,
# superseded) is being written does not add a "cancelled" line: that outcome stands and the script ends with its own
# exit code, stage= line and `outcome` output.
#
# Response bodies can echo env values: only HTTP codes and a sanitised one-line message are ever printed.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
uuid=""; VER=""; env_name=""; repo=""; previous=""; deployments=false
while [ $# -gt 0 ]; do
  case "$1" in
    --uuid|--version|--env|--repo|--previous)
      [ $# -ge 2 ] || { echo "deploy-env.sh: $1 needs a value" >&2; exit 2; }
      case "$1" in --uuid) uuid="$2" ;; --version) VER="$2" ;; --env) env_name="$2" ;; --repo) repo="$2" ;; --previous) previous="$2" ;; esac
      shift 2 ;;
    --deployments) deployments=true; shift ;;
    *) echo "deploy-env.sh: unknown argument $1" >&2; exit 2 ;;
  esac
done
case "$env_name" in test|prod) ;; *) echo "deploy-env.sh: --env must be test or prod" >&2; exit 2 ;; esac
VERSION_RE='^v[0-9]+\.[0-9]+\.[0-9]+$'
[[ "$uuid" =~ ^[a-z0-9]{8,64}$ ]] || { echo "deploy-env.sh: --uuid is missing or not a Coolify uuid (8-64 lowercase letters and digits)" >&2; exit 2; }
[[ "$VER" =~ $VERSION_RE ]] || { echo "deploy-env.sh: --version must look like v1.2.3" >&2; exit 2; }
[ -z "$previous" ] || [[ "$previous" =~ $VERSION_RE ]] || { echo "deploy-env.sh: --previous must look like v1.2.3" >&2; exit 2; }
[ -n "$repo" ] || { echo "deploy-env.sh: --repo is required" >&2; exit 2; }
export GH_REPO="$repo"

# Coolify text reaches the runner's log parser only through this filter: `%` is escaped (the runner decodes
# %0A in ::error:: text), control characters are removed (no second log line), `##[` commands are broken up.
# For display only: it is lossy, so never compare its output. Kept identical to contract/read.sh (tested).
JQ_SAFE='def safe: tostring | .[:300] | gsub("%"; "%25") | gsub("[[:cntrl:]]"; "") | gsub("##\\["; "# #[");'
# Used with `jq -s`: a body holding several JSON documents would otherwise print one line per document.
JQ_DOC='def doc: if length == 1 then .[0] else error("not one document") end;'

if [ -z "${BEARER:-}" ] || [ -z "${CFID:-}" ] || [ -z "${CFSEC:-}" ]; then
  echo "::error::one or more Coolify secrets are missing; nothing was deployed."
  echo "::error::Need COOLIFY_TOKEN, CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET."
  echo "stage=queued"
  exit 1
fi

API="${COOLIFY_API:-https://coolify.brandtstack.com/api/v1}"
POLL_INTERVAL="${POLL_INTERVAL:-10}"
POLL_TIMEOUT="${POLL_TIMEOUT:-600}"
HEALTH_INTERVAL="${HEALTH_INTERVAL:-3}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-90}"
RECORD_TIMEOUT="${RECORD_TIMEOUT:-60}"
T="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/deploy-env.XXXXXX")"
R="$T/coolify.json"
trap 'rm -rf "$T"' EXIT

# ---- the Release record ----
dep_id=""
cur_stage=queued          # the stage now running, for the cancel trap
pending_started=false     # set just before the pending line is written
outcome_kind=""           # ok, failed or superseded: set BEFORE that outcome line is written
outcome_stage=""          # the stage= line of a failed outcome
out_written=false         # the `outcome` output has been written
tag_touched=false         # set just before this run changes the app's image tag
ver_touched=false         # set just before this run upserts APP_VERSION
restore_own=""            # mine, unmoved or no once the tag has been re-read for the restore
tag_write=""              # "", done or failed: the restore's image tag write
ver_write=""              # "", done or failed: the restore's APP_VERSION write
sleeper=""
recorder=""               # the Release write now running, if any
status=""                 # the deployment's terminal status, once known
running=no                # yes when the last app read that answered had this version's tag and a status starting with "running"
kept_said=false
rec() {   # rec KIND [DETAIL]
  local opts=(--repo "$repo")
  if [ "$deployments" = true ]; then opts+=(--deployments); [ -z "$dep_id" ] || opts+=(--deployment-id "$dep_id"); fi
  # In the background and waited for, like the sleeps: a cancel then runs the trap at once and does not sit out a
  # write that hangs. The output goes to a file, so what a write printed before it failed or timed out is still read:
  # a pending write that created the GitHub Deployment and then hung has already printed its id.
  local out rc=0 f="$T/record.out"
  : > "$f"
  timeout "$RECORD_TIMEOUT" bash "$HERE/record.sh" "${opts[@]}" "$1" "$env_name" "$VER" "${2:-}" > "$f" & recorder=$!
  wait "$recorder" || rc=$?
  recorder=""
  out="$(cat "$f")"
  [ -z "$out" ] || printf '%s\n' "$out"
  case "$1" in pending) dep_id="$(printf '%s\n' "$out" | sed -n 's/^deployment_id=\([0-9][0-9]*\)$/\1/p' | tail -n1)" ;; esac
  [ "$rc" = 0 ] || echo "::warning::could not write the Release line"
  return 0
}

version_body() {   # APP_VERSION upsert body, built by jq so no value is ever spliced into JSON text
  jq -nc --arg v "$1" '{data: [{key: "APP_VERSION", value: $v, is_buildtime: false, is_runtime: true, is_preview: false}]}'
}
tag_body() { jq -nc --arg v "$1" '{docker_registry_image_tag: $v}'; }

# Puts the app's tag and APP_VERSION back to --previous after a failed or cancelled deploy (see the header). It may run
# a second time when a cancel lands in the middle of it: each step that is done is not repeated.
restore() {
  if [ "$status" = finished ] && [ "$running" = yes ]; then
    if [ "$kept_said" = false ]; then
      kept_said=true
      echo "the deployment finished and the app is running ${VER}: leaving the app's tag and APP_VERSION on ${VER}"
    fi
    return 0
  fi
  { [ "$tag_touched" = true ] || [ "$ver_touched" = true ]; } && [ -n "$previous" ] && [ "$previous" != "$VER" ] || return 0
  local code own
  if [ -z "$restore_own" ]; then
    code=$(call 15 GET "${API}/applications/${uuid}")
    own=no
    if [ "$code" = 200 ]; then
      own=$(jq -rs --arg v "$VER" --arg p "$previous" 'if length == 1 and (.[0] | type) == "object"
        then (.[0].docker_registry_image_tag as $t | if $t == $v then "mine" elif $t == $p then "unmoved" else "no" end)
        else "no" end' "$R" 2>/dev/null || echo no)
    fi
    restore_own="$own"
    case "$own" in
      mine) ;;
      unmoved) echo "the app's tag is still ${previous}; putting only APP_VERSION back" ;;
      *) echo "the app's tag is neither ${VER} nor ${previous}, or could not be read (HTTP ${code}); not touching it" ;;
    esac
  fi
  case "$restore_own" in mine|unmoved) ;; *) return 0 ;; esac
  if [ "$restore_own" = mine ] && [ -z "$tag_write" ]; then
    code=$(call 30 PATCH "${API}/applications/${uuid}" "$(tag_body "$previous")")
    if [ "$code" = 200 ]; then tag_write=done; else tag_write=failed; echo "::warning::could not put the app's image tag back to ${previous} (HTTP ${code})"; fi
  fi
  if [ -z "$ver_write" ]; then
    code=$(call 30 PATCH "${API}/applications/${uuid}/envs/bulk" "$(version_body "$previous")")
    if [ "$code" = 200 ] || [ "$code" = 201 ]; then ver_write=done; else ver_write=failed; echo "::warning::could not put APP_VERSION back to ${previous} (HTTP ${code})"; fi
  fi
  if [ "$ver_write" = done ]; then
    if [ "$restore_own" = mine ] && [ "$tag_write" = done ]; then echo "restored the app's tag to ${previous}"
    elif [ "$restore_own" = unmoved ]; then echo "restored APP_VERSION to ${previous}"; fi
  fi
}

# The one way out once an outcome is decided; also what a cancel falls into while the outcome line is being written.
settle() {
  case "$outcome_kind" in
    ok|superseded)
      if [ "$out_written" = false ]; then
        out_written=true
        if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "outcome=${outcome_kind}" >> "$GITHUB_OUTPUT"; fi
      fi
      exit 0 ;;
    *)
      restore
      echo "stage=${outcome_stage}"
      exit 1 ;;
  esac
}

fail() {   # fail STAGE: record, restore, print the stage LAST, exit 1
  outcome_kind=failed; outcome_stage="$1"
  rec failed "$1"
  settle
}

on_cancel() {
  trap '' TERM INT   # the second signal of the pair must not cut the record short; children inherit the ignore
  [ -z "$sleeper" ] || kill "$sleeper" 2>/dev/null || true
  echo "::warning::cancelled while in stage ${cur_stage}"
  if [ -n "$recorder" ]; then
    if [ -z "$outcome_kind" ]; then
      kill "$recorder" 2>/dev/null || true   # the pending write: the cancelled line below replaces it
      wait "$recorder" 2>/dev/null || true
      # It may already have created the GitHub Deployment: the cancelled line below must end that one.
      if [ -z "$dep_id" ] && [ -f "$T/record.out" ]; then
        dep_id="$(sed -n 's/^deployment_id=\([0-9][0-9]*\)$/\1/p' "$T/record.out" | tail -n1)"
      fi
    else
      # An outcome line is being written: it is let finish (it ends by itself after RECORD_TIMEOUT at most), but a
      # failed deploy's restore goes first, so a write that hangs cannot keep the app's tag on the failed version.
      [ "$outcome_kind" != failed ] || restore
      wait "$recorder" 2>/dev/null || true
    fi
    recorder=""
  fi
  # An outcome line already started (or written): it stands, no "cancelled" line is added.
  if [ -z "$outcome_kind" ]; then
    outcome_kind=failed; outcome_stage="$cur_stage"
    if [ "$pending_started" = true ]; then rec failed cancelled; fi
  fi
  settle
}
trap on_cancel TERM INT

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

pending_started=true
rec pending

# ---- stage queued: APP_VERSION ----
cur_stage=queued
# SOURCE_COMMIT is not populated for a dockerimage build pack, so the running version has to be injected explicitly.
# /envs/bulk, NOT plain PATCH /envs: the plain endpoint only UPDATES and returns 404 "Environment variable not found."
# when the key does not exist yet, so the very first release of each app would fail. /envs/bulk upserts, verified
# non-destructive (it contains no delete/whereNotIn), so it cannot disturb DATABASE_URL or the ACCESS_* vars.
# The success status is 201, not 200.
ver_touched=true   # before the call: a response lost on the way may still have applied (the restore re-reads the tag)
code=$(call 30 PATCH "${API}/applications/${uuid}/envs/bulk" "$(version_body "$VER")")
echo "APP_VERSION upsert -> ${code}"
if [ "$code" != "200" ] && [ "$code" != "201" ]; then
  msg=$(msg_of)
  echo "::error::Coolify refused the APP_VERSION upsert (HTTP ${code}${msg:+: ${msg}})."
  fail queued
fi

cur_stage=image
# ---- stage image: why two calls: /deploy accepts a docker_tag input but rejects it unless pull_request_id is also
# set ("docker_tag requires pull_request_id", DeployController.php), so the tag must be persisted on the application
# first. A constraint of the API, not a style choice.
tag_touched=true   # before the call: a response lost on the way may still have changed the tag (the restore re-reads it)
code=$(call 30 PATCH "${API}/applications/${uuid}" "$(tag_body "$VER")")
echo "image tag PATCH -> ${code}"
if [ "$code" != "200" ]; then
  msg=$(msg_of)
  echo "::error::Coolify refused the image tag PATCH (HTTP ${code}${msg:+: ${msg}})."
  fail image
fi

# ---- stage queued: the deploy. The only call that touches production. ----
cur_stage=queued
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
cur_stage=deploying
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
  sleep "$POLL_INTERVAL" & sleeper=$!
  wait "$sleeper" || true
  sleeper=""
done

echo "deployment ${DEP} ended: ${status}"
if [ "$status" = "timeout" ]; then
  echo "::error::Coolify deployment ${DEP} did not finish within ${POLL_TIMEOUT}s."
  fail deploying
fi

# ---- the app record: tag (compared raw inside jq; `shown` is for display only) and status ----
cur_stage=health
tag_state=none
shown=""
health=bad
appstatus=""
read_app() {
  tag_state=none; shown=""; health=bad; appstatus=""   # `running` is kept: it changes only when a read succeeds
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
    # Assigned only here, after a read that answered: a cancel that lands during a later read's call must still see
    # what the last completed read said. The tag has to be this version too: it is what says which version runs.
    if [ "$tag_state" = same ]; then
      running=$(jq -rs 'if length == 1 and (.[0] | type) == "object" and (.[0].status | type) == "string" and (.[0].status | startswith("running"))
        then "yes" else "no" end' "$R" 2>/dev/null || echo no)
    else
      running=no
    fi
  fi
}
# After a finished deployment Coolify's status can lag the container swap by a few seconds (it may still say
# unhealthy), so a read that is not conclusive is repeated until HEALTH_TIMEOUT has passed since the first one.
# Conclusive: a moved or malformed tag, or the tag is this version and the status is healthy. When the deployment
# did not finish, the one read only serves the superseded check.
health_deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
while :; do
  read_app
  [ "$status" = "finished" ] || break
  case "$tag_state" in moved|malformed) break ;; esac
  { [ "$tag_state" = same ] && [ "$health" = ok ]; } && break
  [ "$(date +%s)" -lt "$health_deadline" ] || break
  echo "app status '${appstatus:-unreadable}', re-reading in ${HEALTH_INTERVAL}s"
  sleep "$HEALTH_INTERVAL" & sleeper=$!
  wait "$sleeper" || true
  sleeper=""
done
# Only same, or a failed read or absent tag after a finished deploy, may reach the live branch below.
# A deploy that already failed keeps its failure state whatever the app record looks like.
case "$tag_state" in
  same|moved|none) ;;
  *)
    if [ "$status" = "finished" ]; then
      echo "::error::Coolify returned a malformed app record; ${VER} was not marked live."
      fail version
    fi ;;
esac
if [ "$tag_state" = "moved" ]; then
  outcome_kind=superseded
  rec superseded "${shown:-a newer version}"
  echo "deployment ${DEP} ended '${status}'; the app has moved on to ${shown:-a newer version}"
  settle
fi
if [ "$status" != "finished" ]; then
  echo "::error::Coolify deployment ${DEP} ended '${status}'; ${VER} is not in production."
  fail deploying
fi
# Only the Coolify API is asked: the app itself is never contacted.
# This compares the app's configured image tag, which this script itself set in stage image, so it only catches a
# change made from outside (a newer deploy, a hand edit). What proves the new image is the one running is Coolify's
# own rule that a deployment ends `failed` when the new container does not pass its health check (the old container
# keeps serving), plus the `health` stage below.
if [ "$tag_state" != same ]; then
  echo "::error::finished, but the app's image tag could not be confirmed as ${VER}."
  cur_stage=version
  fail version
fi
if [ "$health" != ok ]; then
  echo "::error::finished, but the app's status is '${appstatus:-unreadable}', not running and healthy."
  fail health
fi
outcome_kind=ok
rec ok
settle
