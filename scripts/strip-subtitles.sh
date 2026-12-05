#!/usr/bin/env bash
# Drop every subtitle track that isn't your preferred language from a
# Matroska file -- a LOSSLESS remux (mkvmerge just re-packages the streams
# you keep, no re-encode of video/audio), but it PERMANENTLY discards every
# other-language subtitle track in the file.
#
# Why this matters: Jellyfin extracts EVERY embedded subtitle track to its
# own file before it can start transcoding ANY playback session -- this is
# per-SESSION, not cached permanently (confirmed live: the extracted files
# disappear once the session ends). A file with a dozen-plus subtitle
# tracks (common on "international" UHD BluRay remuxes -- one PGS track per
# language) makes every single playback attempt wait through that
# extraction before the video can start. Measured live: Westworld S02E04,
# 18 subtitle tracks in a 15.8GB file, took ~25-30s of pure subtitle
# extraction before the transcode even began -- long enough that some
# clients (observed: Chromecast) give up and show "stuck loading" even
# though the server does eventually finish. Stripping it to just the one
# language you actually use removes that wait at the source, permanently.
#
# Usage:
#   scripts/strip-subtitles.sh --dry-run "/path/to/file.mkv"      # show only
#   scripts/strip-subtitles.sh "/path/to/file.mkv"                 # do it
#   scripts/strip-subtitles.sh --dry-run "/path/to/folder"         # recursive
#   PREF_LANGS=dut,eng,spa,ger scripts/strip-subtitles.sh <path>   # keep this set (ISO 639-2)
#
# Needs:  sudo apt install mkvtoolnix
set -uo pipefail

PREF_LANGS="${PREF_LANGS:-eng}"
DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && { DRY_RUN=1; shift; }
target="${1:?usage: strip-subtitles.sh [--dry-run] <file-or-folder>}"

is_wanted() {
  local lang="$1" IFS=,
  for w in $PREF_LANGS; do [ "$lang" = "$w" ] && return 0; done
  return 1
}

command -v mkvmerge >/dev/null || { echo "missing mkvmerge -- sudo apt install mkvtoolnix" >&2; exit 1; }
command -v python3 >/dev/null || { echo "missing python3" >&2; exit 1; }

strip_one() {
  local f="$1"

  # One row per subtitle track: <mkvmerge track ID> <lang>. The ID must come
  # from mkvmerge itself: its track IDs are numbered across ALL tracks
  # (video 0, audio 1, subtitles 2..), not per type, so ffprobe's per-type
  # order would select the wrong tracks. If mkvmerge can't read the file it
  # couldn't remux it either, so skipping is the right call.
  local info
  info=$(mkvmerge -J "$f" 2>/dev/null | python3 -c '
import json, sys
for t in json.load(sys.stdin).get("tracks", []):
    if t.get("type") == "subtitles":
        print(t["id"], t.get("properties", {}).get("language") or "und")
' 2>/dev/null) || { echo "skip (unreadable): ${f##*/}"; return; }
  [ -n "$info" ] || { echo "skip (no subtitles): ${f##*/}"; return; }

  local total=0 keep=0 tid lang
  local -a keep_tids=()
  while read -r tid lang; do
    total=$((total+1))
    if is_wanted "${lang:-und}"; then
      keep_tids+=("$tid")
      keep=$((keep+1))
    fi
  done <<< "$info"

  if [ "$keep" -eq "$total" ]; then
    echo "skip (already lean, $total subtitle track(s), all wanted): ${f##*/}"
    return
  fi
  if [ "$keep" -eq 0 ]; then
    echo "skip (none of '$PREF_LANGS' found -- not touching): ${f##*/}"
    return
  fi

  local tid_list; tid_list=$(IFS=,; echo "${keep_tids[*]}")
  echo "${f##*/}: $total subtitle track(s) -> keeping $keep ($PREF_LANGS, track IDs $tid_list)"
  [ "$DRY_RUN" = 1 ] && return

  local tmp="${f}.stripped.mkv"
  if mkvmerge -o "$tmp" --subtitle-tracks "$tid_list" "$f" >/dev/null; then
    mv "$tmp" "$f"
    echo "  done."
  else
    echo "  FAILED -- original left untouched: ${f##*/}" >&2
    rm -f "$tmp"
  fi
}

if [ -d "$target" ]; then
  while IFS= read -r -d '' f; do strip_one "$f"; done \
    < <(find "$target" -type f -iname '*.mkv' -print0)
else
  strip_one "$target"
fi
