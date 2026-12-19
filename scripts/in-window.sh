#!/usr/bin/env bash
# in-window.sh WINDOW_JSON [NOW_EPOCH]
#
# Is NOW (epoch seconds, default the clock) inside a prod deploy window? WINDOW_JSON is the contract's window map:
# {"days": "mon-fri", "from": "08:00", "to": "16:30", "tz": "Europe/Oslo"}. `days` is one day or an inclusive range
# that may wrap (fri-mon); the time test is from <= now < to, in the window's zone. `to` may be 24:00, the end of
# the day. A window cannot run past midnight (the contract rejects from >= to); a from that is not earlier than to
# matches nothing here.
#
# Exit 0: inside. Exit 1: outside. Anything that cannot be evaluated (an unreadable window, a zone this runner does
# not know) prints an ::error:: line and exits 0: the guard fails closed, so a window that cannot be read is treated
# as inside, and only `force` gets past it.
#
# `date` silently falls back to UTC for a zone it does not know, so the zone is checked first: a plain name of
# letters, digits, `_`, `+`, `-` and `/` (no `..`, no leading `/`), naming a TZif file under /usr/share/zoneinfo.
set -uo pipefail

closed() { echo "::error::deploy window: $1; treating it as inside"; exit 0; }

w="${1:-}"
now="${2:-}"
[ -n "$now" ] || now="$(date +%s)"
[[ "$now" =~ ^[0-9]+$ ]] || closed "the time given is not an epoch"

field() { jq -er --arg k "$1" '.[$k] | strings | select(length > 0)' <<<"$w" 2>/dev/null; }
days="$(field days)" || closed "the window has no usable days"
from="$(field from)" || closed "the window has no usable from"
to="$(field to)" || closed "the window has no usable to"
tz="$(field tz)" || closed "the window has no usable time zone (tz)"

D='(mon|tue|wed|thu|fri|sat|sun)'
[[ "$days" =~ ^${D}(-${D})?$ ]] || closed "days must be a day or a range like mon-fri"
T='([01][0-9]|2[0-3]):[0-5][0-9]'
[[ "$from" =~ ^${T}$ ]] && { [[ "$to" =~ ^${T}$ ]] || [ "$to" = "24:00" ]; } || closed "from and to must be 24-hour HH:MM"

zone_ok=false
if [[ "$tz" =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$ ]] && [ -f "/usr/share/zoneinfo/$tz" ] \
   && [ "$(head -c4 "/usr/share/zoneinfo/$tz" 2>/dev/null)" = "TZif" ]; then
  zone_ok=true
fi
$zone_ok || closed "the time zone '$(printf '%s' "$tz" | tr -c 'A-Za-z0-9_+/.-' '?' | cut -c1-40)' is not a zone this runner knows"

names=(mon tue wed thu fri sat sun)
idx() { local i; for i in 0 1 2 3 4 5 6; do [ "${names[$i]}" = "$1" ] && { echo "$i"; return; }; done; }
today="$(TZ="$tz" LC_ALL=C date -d "@${now}" +%a | tr 'A-Z' 'a-z')" || closed "date could not read the time"
clock="$(TZ="$tz" LC_ALL=C date -d "@${now}" +%H:%M)" || closed "date could not read the time"
i="$(idx "$today")"
[ -n "$i" ] || closed "date gave an unknown day '${today}'"
a="$(idx "${days%%-*}")"
b="$(idx "${days##*-}")"
if [ "$a" -le "$b" ]; then
  { [ "$i" -ge "$a" ] && [ "$i" -le "$b" ]; } || exit 1
else
  { [ "$i" -ge "$a" ] || [ "$i" -le "$b" ]; } || exit 1
fi
[[ ! "$clock" < "$from" && "$clock" < "$to" ]] || exit 1
exit 0
