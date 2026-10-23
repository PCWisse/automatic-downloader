#!/usr/bin/env bash
# Books, audiobooks, comics and magazines: Kavita (reads books/comics/
# magazines), Audiobookshelf (audiobooks) and LazyLibrarian (finds + sorts
# all four, the "Sonarr/Radarr" of this group).
#
# HOST script -- run it on the machine Docker runs on (on Proxmox: inside the
# LXC), NOT inside a container. It has to create the library folders BEFORE
# the containers first start (Docker would otherwise create the bind-mount
# targets as root) and has to stop/start LazyLibrarian around editing its
# config.ini, which a container-based step can't do.
#
#   sudo scripts/setup-books.sh
#
# What it does, each step skipped if already done (safe to re-run):
#   1. creates $MEDIA_ROOT/library/{books,audiobooks,comics,magazines}, 1000:1000
#   2. starts kavita, audiobookshelf, lazylibrarian
#   3. points LazyLibrarian at those folders and at qBittorrent (label
#      "lazylibrarian"), and adds every enabled torrent indexer from Prowlarr
#      as a Torznab provider
#
# Still manual (they all need an admin account that only you should pick):
# Kavita + Audiobookshelf first-run account and library folders -- README
# "Books, audiobooks, comics and magazines".
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$here"

env_get() {
  [ -f "$here/.env" ] || return 0
  grep -E "^$1=" "$here/.env" | tail -1 | cut -d= -f2-
}
step() { printf '\n=== %s ===\n' "$1"; }

MEDIA_ROOT="${MEDIA_ROOT:-$(env_get MEDIA_ROOT)}"
MEDIA_ROOT="${MEDIA_ROOT:-/mnt/media}"
# VPN stack: qBittorrent/Prowlarr live inside gluetun's network namespace and
# are reached as "gluetun". With docker-compose.novpn.yml they are plain
# containers -- run: QBIT_HOST=qbittorrent PROWLARR_HOST=prowlarr sudo -E scripts/setup-books.sh
QBIT_HOST="${QBIT_HOST:-gluetun}"
PROWLARR_HOST="${PROWLARR_HOST:-gluetun}"
QBIT_USER="${QBITTORRENT_USER:-$(env_get QBITTORRENT_USER)}"
QBIT_PASS="${QBITTORRENT_PASSWORD:-$(env_get QBITTORRENT_PASSWORD)}"

# --- 1. folders ---------------------------------------------------------------
step "Library folders"
for d in books audiobooks comics magazines; do
  dir="$MEDIA_ROOT/library/$d"
  if [ -d "$dir" ] && [ "$(stat -c '%u:%g' "$dir")" = "1000:1000" ]; then
    echo "skip: $dir already exists, owned 1000:1000"
  else
    mkdir -p "$dir"
    chown 1000:1000 "$dir"
    echo "ok: created $dir"
  fi
done

# --- 2. containers --------------------------------------------------------------
step "Containers"
docker compose up -d kavita audiobookshelf lazylibrarian

# LazyLibrarian writes its config.ini on first start; wait for it.
for _ in $(seq 1 30); do
  docker exec lazylibrarian test -f /config/config.ini 2>/dev/null && break
  sleep 2
done

# --- 3. LazyLibrarian wiring -------------------------------------------------------
step "LazyLibrarian: folders, qBittorrent, Prowlarr indexers"
PROWLARR_KEY="$(docker exec prowlarr sh -c "sed -n 's:.*<ApiKey>\(.*\)</ApiKey>.*:\1:p' /config/config.xml" 2>/dev/null || true)"

tmp="$(mktemp -d)"
docker cp lazylibrarian:/config/config.ini "$tmp/config.ini"

QBIT_HOST="$QBIT_HOST" QBIT_USER="$QBIT_USER" QBIT_PASS="$QBIT_PASS" \
PROWLARR_HOST="$PROWLARR_HOST" PROWLARR_KEY="$PROWLARR_KEY" CFG="$tmp/config.ini" \
python3 - <<'PY'
import configparser, json, os, urllib.request

cfg_path = os.environ["CFG"]
c = configparser.RawConfigParser(interpolation=None)
c.optionxform = str  # LazyLibrarian writes lower-case keys; leave them as found
c.read(cfg_path)

changed = []


def put(section, key, value):
    if not c.has_section(section):
        c.add_section(section)
    if c.get(section, key, fallback=None) != value:
        c.set(section, key, value)
        changed.append(f"{section}.{key}")


# Destinations. Comics and magazines are absolute paths -- the RELATIVE flags
# would otherwise nest them inside the ebook folder.
put("General", "ebook_dir", "/data/library/books")
put("General", "audio_dir", "/data/library/audiobooks")
put("General", "download_dir", "/data/torrents/complete")
put("General", "ebook_type", "epub, pdf")
put("Comics", "comic_dest_folder", "/data/library/comics/$Title/$Issue")
put("Comics", "comic_relative", "0")
put("Magazines", "mag_dest_folder", "/data/library/magazines/$Title/$IssueDate")
put("Magazines", "mag_relative", "0")

# qBittorrent (behind the VPN) as the only downloader.
put("TORRENT", "tor_downloader_qbittorrent", "1")
put("QBITTORRENT", "qbittorrent_host", os.environ["QBIT_HOST"])
put("QBITTORRENT", "qbittorrent_port", "8090")
put("QBITTORRENT", "qbittorrent_label", "lazylibrarian")
if os.environ["QBIT_USER"]:
    put("QBITTORRENT", "qbittorrent_user", os.environ["QBIT_USER"])
    put("QBITTORRENT", "qbittorrent_pass", os.environ["QBIT_PASS"])

# Prowlarr indexers -> Torznab providers.
key = os.environ["PROWLARR_KEY"]
if not key:
    print("warn: could not read the Prowlarr API key -- add Torznab providers by hand")
else:
    base = f"http://{os.environ['PROWLARR_HOST']}:9696"
    # Prowlarr is behind gluetun; from the host reach it through localhost.
    req = urllib.request.Request("http://127.0.0.1:9696/api/v1/indexer", headers={"X-Api-Key": key})
    try:
        indexers = json.load(urllib.request.urlopen(req, timeout=20))
    except OSError as e:
        print(f"warn: Prowlarr not reachable on 127.0.0.1:9696 ({e}) -- add Torznab providers by hand")
        indexers = []
    have = {c.get(s, "host", fallback="") for s in c.sections() if s.startswith("Torznab_")}
    n = len([s for s in c.sections() if s.startswith("Torznab_")])
    for ix in indexers:
        if not ix.get("enable") or ix.get("protocol") != "torrent":
            continue
        host = f"{base}/{ix['id']}/api"
        if host in have:
            continue
        sec = f"Torznab_{n}"
        n += 1
        c.add_section(sec)
        for k, v in {
            "name": f"Torznab_{n - 1}", "dispname": ix["name"], "enabled": "1",
            "host": host, "api": key, "bookcat": "8000,8010", "magcat": "8030",
            "audiocat": "3030", "comiccat": "8020", "extended": "1",
            "dltypes": "A,C,E,M",
        }.items():
            c.set(sec, k, v)
        changed.append(f"{sec} ({ix['name']})")

if changed:
    with open(cfg_path, "w") as f:
        c.write(f)
    print("changed:", ", ".join(changed))
else:
    print("skip: LazyLibrarian already configured")
open(cfg_path + ".changed", "w").write("1" if changed else "0")
PY

if [ "$(cat "$tmp/config.ini.changed")" = "1" ]; then
  docker stop lazylibrarian >/dev/null
  docker cp "$tmp/config.ini" lazylibrarian:/config/config.ini
  docker start lazylibrarian >/dev/null
  docker exec -u root lazylibrarian chown 1000:1000 /config/config.ini
  echo "ok: config written, lazylibrarian restarted"
fi
rm -rf "$tmp"

step "Done"
echo "Kavita          http://<server>:5000   (first visit: create the admin account)"
echo "Audiobookshelf  http://<server>:13378  (first visit: create the root account)"
echo "LazyLibrarian   http://<server>:5299"
echo "Next steps: README -> 'Books, audiobooks, comics and magazines'"
