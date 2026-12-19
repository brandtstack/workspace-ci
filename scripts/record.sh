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
#
# The only replacement: ok, failed and superseded replace that env's own "⏳ ENV deploying" line in place when one
# exists (else they append). Nothing else is ever replaced or removed; legacy lines such as "✅ live in production"
# are part of the block and never touched.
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
case "$kind" in pending|ok|failed|left|superseded) ;; *) echo "record.sh: kind must be pending|ok|failed|left|superseded" >&2; exit 2 ;; esac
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
esac
latest=""
if [ "$kind" = ok ] && [ "$env_name" = prod ]; then latest="--latest"; fi

T="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/record.XXXXXX")"
trap 'rm -rf "$T"' EXIT

if ! gh release view "$VER" --json body -q .body > "$T/raw.md" 2>/dev/null; then
  # No Release yet: make it, the way the legacy state writer does, with the line as its first line.
  printf '%s\n' "$line" > "$T/new.md"
  gh release create "$VER" --verify-tag --generate-notes --title "$VER" --latest=false --notes-file "$T/new.md"
  if [ -n "$latest" ]; then gh release edit "$VER" "$latest"; fi
  echo "Release ${VER} (created): ${line}"
else
  # gh adds a trailing newline; drop trailing blank lines so edits never accumulate them
  awk 'NF{for(;n>0;n--)print "";print;next}{n++}' "$T/raw.md" > "$T/body.md"
  mapfile -t lines < "$T/body.md"
  n=${#lines[@]}
  end=0   # lines[0..end) are the state block
  while [ "$end" -lt "$n" ] && [[ "${lines[$end]}" =~ ^(⏳|✅|❌|❔|⏸|↩) ]]; do end=$((end + 1)); done
  replace=-1
  case "$kind" in
    ok|failed|superseded)
      for ((i = 0; i < end; i++)); do
        if [ "${lines[$i]}" = "⏳ ${env_name} deploying" ]; then replace=$i; break; fi
      done ;;
  esac
  {
    for ((i = 0; i < end; i++)); do
      if [ "$i" -eq "$replace" ]; then printf '%s\n' "$line"; else printf '%s\n' "${lines[$i]}"; fi
    done
    if [ "$replace" -lt 0 ]; then printf '%s\n' "$line"; fi
    for ((i = end; i < n; i++)); do printf '%s\n' "${lines[$i]}"; done
  } > "$T/new.md"
  gh release edit "$VER" --notes-file "$T/new.md" ${latest:+"$latest"}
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
    *) exit 0 ;;   # left: no Deployment change
  esac
  id="$dep_id"
  if [ -z "$id" ]; then dep_warn "no --deployment-id, status not set"; exit 0; fi
fi
if ! jq -nc --arg s "$state" '{state: $s}' | gh api -X POST "repos/${repo}/deployments/${id}/statuses" --input - >/dev/null 2>&1; then
  dep_warn "could not set status ${state} on deployment ${id}"
fi
exit 0
