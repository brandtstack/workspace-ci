#!/usr/bin/env bash
# record.sh [--repo OWNER/NAME] [--deployments] [--deployment-id N] KIND ENV VERSION [DETAIL]
#
# Appends one deploy line to the state block of the GitHub Release for VERSION. The state block is the run of
# leading Release lines that start with one of the state marks; new lines go at its END, so it reads oldest
# first, above the generated notes. Needs GH_TOKEN, and the repository from --repo or GH_REPO.
#
#   KIND       line written
#   pending    "⏳ ENV deploying"
#   ok         "✅ ENV <ts>"                           (ok prod also marks the Release --latest)
#   failed     "❌ ENV deploy failed <ts> (DETAIL)"    (DETAIL: the stage)
#   left       "↩ left ENV <ts> (now DETAIL)"          (DETAIL: the version that replaced it)
#   superseded "⏸ ENV superseded by DETAIL"            (DETAIL: the tag now on the app)
#   unrecorded "❔ ENV deploy outcome not recorded <ts>" (a deploy ran, or may have, and wrote no outcome)
#
# Replacement: pending replaces an existing "⏳ ENV deploying" line of the same env in place (a cancelled run leaves
# one behind; a second is never added). ok, failed, superseded and unrecorded replace the FIRST such line in place and remove any
# further "⏳ ENV deploying" lines of that env. Nothing else is ever replaced or removed; legacy lines such as
# "✅ live in production" are part of the block and never touched. A carriage return at the end of a state-block line
# (a body saved through the web editor has CRLF line ends) is dropped when reading; lines are written with LF.
#
# The edit is an unlocked read-modify-write, so after writing, the body is read again: the line must be there, and for
# an outcome no "⏳ ENV deploying" line of that env may remain. If not (another job edited the same Release at the
# same moment), the whole read-modify-write is redone, up to 3 attempts, RECORD_RETRY_SLEEP seconds apart (default 2).
# After the last attempt the script fails with an error; callers turn that into a warning where appropriate.
#
# --deployments (off by default; needs a token with deployments: write) mirrors the outcome as a GitHub Deployment:
# pending creates one for the tag and prints "deployment_id=<n>"; pass that back as --deployment-id on the later
# calls. Without the flag no Deployments API call is made. A Deployments failure is a warning: the Release line is
# the record and is already written.
set -euo pipefail

repo="${GH_REPO:-}"
deployments=false
dep_id=""
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) repo="${2:?--repo needs a value}"; shift 2 ;;
    --deployments) deployments=true; shift ;;
    --deployment-id) dep_id="${2:?--deployment-id needs a value}"; shift 2 ;;
    --) shift; break ;;
    -*) echo "record.sh: unknown option $1" >&2; exit 2 ;;
    *) break ;;
  esac
done
kind="${1:-}"; env_name="${2:-}"; VER="${3:-}"; detail="${4:-}"
case "$kind" in pending|ok|failed|left|superseded|unrecorded) ;; *) echo "record.sh: kind must be pending|ok|failed|left|superseded|unrecorded" >&2; exit 2 ;; esac
case "$env_name" in test|prod) ;; *) echo "record.sh: env must be test or prod" >&2; exit 2 ;; esac
[ -n "$VER" ] || { echo "record.sh: version required" >&2; exit 2; }
if [ -n "$dep_id" ] && [[ ! "$dep_id" =~ ^[0-9]+$ ]]; then echo "record.sh: --deployment-id must be a number" >&2; exit 2; fi
if [ -n "$repo" ]; then export GH_REPO="$repo"; fi

ts="$(date -u +%Y-%m-%dT%H:%MZ)"
case "$kind" in
  pending)    line="⏳ ${env_name} deploying" ;;
  ok)         line="✅ ${env_name} ${ts}" ;;
  failed)     line="❌ ${env_name} deploy failed ${ts} (${detail})" ;;
  left)       line="↩ left ${env_name} ${ts} (now ${detail})" ;;
  superseded) line="⏸ ${env_name} superseded by ${detail:-a newer version}" ;;
  unrecorded) line="❔ ${env_name} deploy outcome not recorded ${ts}" ;;
esac
latest=""
if [ "$kind" = ok ] && [ "$env_name" = prod ]; then latest="--latest"; fi

T="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/record.XXXXXX")"
trap 'rm -rf "$T"' EXIT
RETRY_SLEEP="${RECORD_RETRY_SLEEP:-2}"
MARKS='^(⏳|✅|❌|❔|⏸|↩)'
pend="⏳ ${env_name} deploying"

# load_block FILE: lines[] = the file's lines with trailing blank lines dropped; end = length of the state block,
# whose lines lose a trailing carriage return.
load_block() {
  awk 'NF{for(;n>0;n--)print "";print;next}{n++}' "$1" > "$1.trim"
  mapfile -t lines < "$1.trim"
  n=${#lines[@]}
  end=0
  while [ "$end" -lt "$n" ] && [[ "${lines[$end]}" =~ $MARKS ]]; do
    lines[$end]="${lines[$end]%$'\r'}"
    end=$((end + 1))
  done
}

# landed: is the body now in GitHub's hands the way this call meant it?
landed() {
  gh release view "$VER" --json body -q .body > "$T/check.md" 2>/dev/null || return 1
  load_block "$T/check.md"
  local i seen=0 pends=0
  for ((i = 0; i < end; i++)); do
    if [ "${lines[$i]}" = "$line" ]; then seen=1; fi
    if [ "${lines[$i]}" = "$pend" ]; then pends=$((pends + 1)); fi
  done
  [ "$seen" -eq 1 ] || return 1
  case "$kind" in ok|failed|superseded|unrecorded) [ "$pends" -eq 0 ] || return 1 ;; esac
  return 0
}

if ! gh release view "$VER" --json body -q .body > "$T/raw.md" 2>/dev/null; then
  # No Release yet: make it, the way the legacy state writer does, with the line as its first line.
  printf '%s\n' "$line" > "$T/new.md"
  gh release create "$VER" --verify-tag --generate-notes --title "$VER" --latest=false --notes-file "$T/new.md"
  if [ -n "$latest" ]; then gh release edit "$VER" "$latest"; fi
  echo "Release ${VER} (created): ${line}"
else
  attempt=1
  while :; do
    load_block "$T/raw.md"
    replace=-1
    case "$kind" in
      pending|ok|failed|superseded|unrecorded)
        for ((i = 0; i < end; i++)); do
          if [ "${lines[$i]}" = "$pend" ]; then replace=$i; break; fi
        done ;;
    esac
    {
      for ((i = 0; i < end; i++)); do
        if [ "$i" -eq "$replace" ]; then
          printf '%s\n' "$line"
        elif [ "$replace" -ge 0 ] && [ "${lines[$i]}" = "$pend" ]; then
          :   # a further stale pending line of this env: dropped
        else
          printf '%s\n' "${lines[$i]}"
        fi
      done
      if [ "$replace" -lt 0 ]; then printf '%s\n' "$line"; fi
      for ((i = end; i < n; i++)); do printf '%s\n' "${lines[$i]}"; done
    } > "$T/new.md"
    if gh release edit "$VER" --notes-file "$T/new.md" ${latest:+"$latest"} && landed; then break; fi
    if [ "$attempt" -ge 3 ]; then
      echo "record.sh: the line did not land on Release ${VER} after ${attempt} attempts (another edit kept replacing it)" >&2
      exit 1
    fi
    echo "record.sh: the edit of Release ${VER} did not hold; trying again" >&2
    attempt=$((attempt + 1))
    sleep "$RETRY_SLEEP"
    gh release view "$VER" --json body -q .body > "$T/raw.md" 2>/dev/null || { echo "record.sh: could not read Release ${VER}" >&2; exit 1; }
  done
  echo "Release ${VER}: ${line}"
fi

[ "$deployments" = true ] || exit 0

# ---- GitHub Deployments (opt-in) ----
dep_warn() { echo "::warning::GitHub Deployments: $1 (the Release line is written)"; }
if [ -z "$repo" ]; then dep_warn "no repository given"; exit 0; fi
if [ "$kind" = pending ]; then
  if [ "$env_name" = prod ]; then genv=production; prod=true; else genv=test; prod=false; fi
  body="$(jq -nc --arg ref "$VER" --arg env "$genv" --argjson prod "$prod" \
    '{ref: $ref, environment: $env, auto_merge: false, required_contexts: [], production_environment: $prod, transient_environment: false}')"
  if ! created="$(printf '%s' "$body" | gh api -X POST "repos/${repo}/deployments" --input - 2>/dev/null)"; then
    dep_warn "could not create the deployment"; exit 0
  fi
  id="$(printf '%s' "$created" | jq -r '.id // empty' 2>/dev/null || true)"
  case "$id" in ''|*[!0-9]*) dep_warn "no usable deployment id in the answer"; exit 0 ;; esac
  state=in_progress
  echo "deployment_id=${id}"
else
  case "$kind" in
    ok) state=success ;; failed) state=failure ;; superseded) state=inactive ;;
    *) exit 0 ;;   # left, unrecorded: no Deployment change
  esac
  id="$dep_id"
  if [ -z "$id" ]; then dep_warn "no --deployment-id, status not set"; exit 0; fi
fi
if ! jq -nc --arg s "$state" '{state: $s}' | gh api -X POST "repos/${repo}/deployments/${id}/statuses" --input - >/dev/null 2>&1; then
  dep_warn "could not set status ${state} on deployment ${id}"
fi
exit 0
