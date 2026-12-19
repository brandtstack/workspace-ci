#!/usr/bin/env bash
# record-left.sh ENV NEW_VERSION [PREVIOUS]
#
# After NEW_VERSION went live in ENV (test or prod), writes "↩ left ENV <ts> (now NEW_VERSION)" (scripts/record.sh) on
# the Release of every version that was live there and is not NEW_VERSION. Needs GH_TOKEN and GH_REPO.
#
# Which Release was live is decided from the Releases themselves, never from the app's configured image tag, because a
# FAILED deploy sets that tag too. A Release is live in ENV when its state block (the leading lines that start with a
# state mark) has a "✅ ENV ..." line (for prod also the legacy "✅ live in production ..." line) that is not followed,
# later in the block, by a "↩ left ENV ..." line.
#
# Candidates: PREVIOUS (the app's configured tag before the deploy; optional) when it has a Release and that Release is
# live; otherwise the newest 30 Releases are scanned. Nothing found is a notice, not a failure, and a failure to write
# a line is a warning: the deploy stands. Always exits 0 unless called wrongly.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
env_name="${1:-}"; NEW="${2:-}"; prev="${3:-}"
case "$env_name" in test|prod) ;; *) echo "record-left.sh: env must be test or prod" >&2; exit 2 ;; esac
[[ "$NEW" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "record-left.sh: version must look like v1.2.3" >&2; exit 2; }
repo="${GH_REPO:-}"
[ -n "$repo" ] || { echo "record-left.sh: GH_REPO is required" >&2; exit 2; }

T="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/record-left.XXXXXX")"
trap 'rm -rf "$T"' EXIT

# is_live TAG: 0 when TAG's Release is live in env_name. Unreadable Release: 1.
is_live() {
  local line live=1
  gh release view "$1" --json body -q .body > "$T/body.md" 2>/dev/null || return 1
  while IFS= read -r line; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^(⏳|✅|❌|❔|⏸|↩) ]] || break
    if [[ "$line" == "✅ ${env_name} "* ]] || { [ "$env_name" = prod ] && [[ "$line" == "✅ live in production"* ]]; }; then
      live=0
    elif [[ "$line" == "↩ left ${env_name} "* ]]; then
      live=1
    fi
  done < "$T/body.md"
  return "$live"
}

targets=()
if [[ "$prev" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] && [ "$prev" != "$NEW" ] && is_live "$prev"; then
  targets=("$prev")
else
  if tags="$(gh release list --json tagName --limit 30 -q '.[].tagName' 2>/dev/null)"; then
    while IFS= read -r tag; do
      [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || continue
      [ "$tag" != "$NEW" ] || continue
      if is_live "$tag"; then targets+=("$tag"); fi
    done <<<"$tags"
  else
    echo "::warning::could not list the Releases; no 'left' line written"
    exit 0
  fi
fi

if [ "${#targets[@]}" -eq 0 ]; then
  echo "::notice::no Release is live in ${env_name} besides ${NEW}; no 'left' line"
  exit 0
fi
for tag in "${targets[@]}"; do
  bash "$HERE/record.sh" --repo "$repo" left "$env_name" "$tag" "$NEW" \
    || echo "::warning::could not write the 'left' line on ${tag}; the deploy stands"
done
exit 0
