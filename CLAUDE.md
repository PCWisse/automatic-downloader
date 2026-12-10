# Media stack — notes for Claude

Home media server: one Proxmox LXC (192.168.50.80), everything in Docker Compose
from this repo. Media on `/mnt/media` (`/data` inside containers).

## How to talk to the user

- Answer in **Dutch**, short and practical. The user is not a developer.
- **Never `git push`** and never merge into `master` unless asked. Before changing
  anything in the repo, create a branch off the newest one (`V1.<n>-<name>`).

## Use the `media` MCP tools first

The `media-mcp` container (port 8765) exposes the stack as tools: `search_media`,
`request_media`, `list_requests`, `media_status`, `download_queue`,
`find_releases`, `stack_health`, `grab_release`, `remove_from_queue`,
`search_again`, `resume_download`. Prefer them over hand-written curl calls.
Skills: `/aanvragen` (request a film/series), `/mist` (something is missing or stuck).

Ask before `remove_from_queue`, and always before blocklisting.

## Services (host ports)

| Service | Port | Notes |
|---|---|---|
| Jellyfin | 8096 | the player |
| Jellyseerr (`seerr`) | 5055 | requests; API key in its `settings.json` |
| Sonarr / Radarr | 8989 / 7878 | API keys `SONARR_API_KEY` / `RADARR_API_KEY` in `.env` |
| Prowlarr | 9696 | indexers |
| qBittorrent | **8090** | runs inside gluetun (VPN). 8080 is SABnzbd, not qBittorrent |
| media-mcp | 8765 | Bearer `MEDIA_MCP_TOKEN` |

Reading `.env`: don't `source` it (unquoted parentheses) — `grep '^KEY=' .env | cut -d= -f2-`.

## Things that bite

- Sonarr profile `WEB-2160p` accepts **only** 2160p WEB. Sonarr never drops to
  1080p by itself; `speed-monitor` falls back to 1080p after slow 4K attempts,
  or grab a 1080p release by hand with `grab_release`.
- A stopped/dead download still in the queue blocks every other release
  ("Release in queue ..."). So do fake `.exe`/archive releases.
- `speed-monitor` and `media-mcp` run the code from the checked-out branch
  (bind mount). Switching branches and restarting them changes what runs.
- Files edited as root under `recyclarr-config/` must be `chown 1000:1000` after.
- The README is the full reference; troubleshooting table near the end.
