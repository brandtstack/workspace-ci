#!/usr/bin/env bash
# in-window.sh WINDOW_JSON [NOW_EPOCH]
#
# Is NOW (epoch seconds, default the clock) inside a prod deploy window? WINDOW_JSON is the contract's window map:
# {"days": "mon-fri", "from": "08:00", "to": "16:30", "tz": "Europe/Oslo"}, or a non-empty list of such maps (one
# range each). `days` is one day or an inclusive range that may wrap (fri-mon); the time test is from <= now < to,
# in the range's own zone. `to` may be 24:00, the end of the day. A range cannot run past midnight (the contract
# rejects from >= to); a from that is not earlier than to matches nothing here.
#
# Exit 0: inside (ANY range matches). Exit 1: outside (every range was evaluated and none matches). Anything that
# cannot be evaluated (an unreadable window, an empty list, an entry that is not a map, a bad field, a zone this
# runner does not know) prints an ::error:: line and exits 0: the guard fails closed, so a window that cannot be read
# is treated as inside, and only `force` gets past it. One range that cannot be evaluated is enough: the others are
# not consulted to excuse it.
#
# `date` silently falls back to UTC for a zone it does not know, so the zone is checked first: a plain name of
# letters, digits, `_`, `+`, `-` and `/` (no `..`, no leading `/`), naming a TZif file under /usr/share/zoneinfo.
set -uo pipefail

closed() { echo "::error::deploy window: $1; treating it as inside"; exit 0; }

w="${1:-}"
now="${2:-}"
[ -n "$now" ] || now="$(date +%s)"
[[ "$now" =~ ^[0-9]+$ ]] || closed "the time given is not an epoch"

names=(mon tue wed thu fri sat sun)
idx() { local i; for i in 0 1 2 3 4 5 6; do [ "${names[$i]}" = "$1" ] && { echo "$i"; return; }; done; }

# check_range RANGE_JSON: exits the script (closed) when the range cannot be evaluated; otherwise returns 0 when
# NOW is inside it and 1 when outside.
check_range() {
  local r="$1"
  field() { jq -er --arg k "$1" '.[$k] | strings | select(length > 0)' <<<"$r" 2>/dev/null; }
  local days from to tz
  days="$(field days)" || closed "the window has no usable days"
  from="$(field from)" || closed "the window has no usable from"
  to="$(field to)" || closed "the window has no usable to"
  tz="$(field tz)" || closed "the window has no usable time zone (tz)"

  local D='(mon|tue|wed|thu|fri|sat|sun)'
  [[ "$days" =~ ^${D}(-${D})?$ ]] || closed "days must be a day or a range like mon-fri"
  local T='([01][0-9]|2[0-3]):[0-5][0-9]'
  [[ "$from" =~ ^${T}$ ]] && { [[ "$to" =~ ^${T}$ ]] || [ "$to" = "24:00" ]; } || closed "from and to must be 24-hour HH:MM"

  local zone_ok=false
  if [[ "$tz" =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$ ]] && [ -f "/usr/share/zoneinfo/$tz" ] \
     && [ "$(head -c4 "/usr/share/zoneinfo/$tz" 2>/dev/null)" = "TZif" ]; then
    zone_ok=true
  fi
  $zone_ok || closed "the time zone '$(printf '%s' "$tz" | tr -c 'A-Za-z0-9_+/.-' '?' | cut -c1-40)' is not a zone this runner knows"

  local today clock i a b
  today="$(TZ="$tz" LC_ALL=C date -d "@${now}" +%a | tr 'A-Z' 'a-z')" || closed "date could not read the time"
  clock="$(TZ="$tz" LC_ALL=C date -d "@${now}" +%H:%M)" || closed "date could not read the time"
  i="$(idx "$today")"
  [ -n "$i" ] || closed "date gave an unknown day '${today}'"
  a="$(idx "${days%%-*}")"
  b="$(idx "${days##*-}")"
  if [ "$a" -le "$b" ]; then
    { [ "$i" -ge "$a" ] && [ "$i" -le "$b" ]; } || return 1
  else
    { [ "$i" -ge "$a" ] || [ "$i" -le "$b" ]; } || return 1
  fi
  [[ ! "$clock" < "$from" && "$clock" < "$to" ]] || return 1
  return 0
}

# One map is a list of one. Anything else (not JSON, an empty list, an entry that is not a map) fails closed.
ranges="$(jq -ec 'if type == "object" then [.] elif type == "array" and length > 0 and all(type == "object") then . else error("no") end' <<<"$w" 2>/dev/null)" \
  || closed "the window is not a map of days, from, to and tz, or a non-empty list of them"

inside=1
while IFS= read -r range; do
  if check_range "$range"; then inside=0; fi   # keep going: a later range that cannot be evaluated still fails closed
done < <(jq -c '.[]' <<<"$ranges")
exit "$inside"
