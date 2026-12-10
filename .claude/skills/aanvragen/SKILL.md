---
name: aanvragen
description: Request a film or series for the home media server (Jellyseerr). Use when the user asks to add, download or "aanvragen" a film or series, or asks whether something is already available.
---

# Film of serie aanvragen

Use the `media` MCP tools. Answer in Dutch.

1. `search_media` with the title the user gave.
2. Pick the match:
   - One clear match (title + year, film vs series as the user meant) → go on.
   - Several plausible matches (remakes, same name, film and series) → show at most
     3 with year and one line each, and ask which one.
3. Check `status`:
   - `available` → tell the user it is already in Jellyfin. Done.
   - `pending` / `processing` / `partially available` → already requested. Run
     `media_status` to say what is still missing and whether it is downloading.
     For a series that is partially there, offer to request the missing seasons.
   - `not requested` → step 4.
4. `request_media`:
   - film: `media_type="movie"`.
   - series: `media_type="tv"`; all seasons unless the user named seasons.
5. Report in one or two sentences: what was requested and that it will show up in
   Jellyfin by itself once downloaded (usually minutes to hours). Offer to check
   with `/mist` later if it doesn't appear.

Several titles at once: do them one by one, then give one short summary list.
