#!/usr/bin/env bash
# read-app-tag.sh
#
# Reads the image tag a Coolify app is running now and writes `previous=<vX.Y.Z>` to GITHUB_OUTPUT (stdout when
# unset). The tag counts only when it is exactly a version; anything else (latest, a sha tag, nothing, an unreadable
# or malformed answer) gives `previous=` and, for a failed read, a ::warning::. Never fails the job over the read:
# the tag is only a hint for scripts/record-left.sh, which decides from the Releases which version was really live (a
# failed deploy sets this tag too, so it can name a version that never ran).
#
# Environment: UUID, BEARER, CFID, CFSEC; COOLIFY_API (default the public Access-gated endpoint; tests use a stub).
# The response body is never printed: it embeds the application, env included.
set -euo pipefail

out() { if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "previous=$1" >> "$GITHUB_OUTPUT"; else echo "previous=$1"; fi; }

if [[ ! "${UUID:-}" =~ ^[a-z0-9]{8,64}$ ]]; then
  echo "::error::the Coolify uuid is missing or not a Coolify uuid (8-64 lowercase letters and digits)"
  exit 1
fi
if [ -z "${BEARER:-}" ] || [ -z "${CFID:-}" ] || [ -z "${CFSEC:-}" ]; then
  echo "::error::need COOLIFY_TOKEN, CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET."
  exit 1
fi
API="${COOLIFY_API:-https://coolify.brandtstack.com/api/v1}"
R="$(mktemp "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/app-tag.XXXXXX")"
trap 'rm -f "$R"' EXIT
code=$(curl -sS --max-time 15 -o "$R" -w '%{http_code}' \
  -H "Authorization: Bearer ${BEARER}" \
  -H "CF-Access-Client-Id: ${CFID}" \
  -H "CF-Access-Client-Secret: ${CFSEC}" \
  "${API}/applications/${UUID}" 2>/dev/null || echo 000)
if [ "$code" != "200" ]; then
  echo "::warning::could not read the app's current version (HTTP ${code}); no 'left' line will be written"
  out ""
  exit 0
fi
tag=$(jq -rs 'if length == 1 and (.[0] | type) == "object" and (.[0].docker_registry_image_tag | type) == "string"
  then .[0].docker_registry_image_tag else empty end' "$R" 2>/dev/null || true)
if [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "the app runs ${tag} now"
  out "$tag"
else
  echo "::warning::the app's current image tag is not a version, or could not be read; no 'left' line will be written"
  out ""
fi
