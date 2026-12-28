from urllib.parse import quote

from .entry import Entry
from .http import TIMEOUT, session

API = "https://api.listenbrainz.org/1"
MOST = 1000
RANGES = {"overall": "all_time", "7day": "week", "1month": "month", "3month": "quarter", "6month": "half_yearly", "12month": "year"}


def _get(cfg, path, **params):
    user = cfg.get("LISTENBRAINZ_USER")
    r = session.get(API + path.format(user=quote(user, safe="")), params=params, timeout=60)
    if r.status_code == 404:
        raise RuntimeError(f"ListenBrainz user '{user}' not found")
    r.raise_for_status()
    return None if r.status_code == 204 else r.json()["payload"]


def check(cfg):
    _get(cfg, "/user/{user}/listen-count")


def fetch_albums(cfg, log=print) -> list:
    log("[ListenBrainz] reading your top albums...")
    limit = min(cfg.integer("LISTENBRAINZ_LIMIT", MOST) or MOST, MOST)
    data = _get(cfg, "/stats/user/{user}/release-groups", count=limit, range=RANGES.get(cfg.get("LISTENBRAINZ_PERIOD"), "all_time"))
    if data is None:
        log("[ListenBrainz] no statistics for this period yet")
        return []
    out = []
    for a in data["release_groups"]:
        artist, album = a.get("artist_name"), a.get("release_group_name")
        if not artist or not album:
            continue
        cover = (f"https://coverartarchive.org/release/{a['caa_release_mbid']}/{a['caa_id']}-500.jpg"
                 if a.get("caa_release_mbid") and a.get("caa_id") else None)
        meta = dict(title=album, creators=artist, playcount=a.get("listen_count") or 0,
                    ids=dict(mbid=a.get("release_group_mbid"), artist_mbid=next(iter(a.get("artist_mbids") or []), None)))
        out.append(Entry(f"{artist} - {album}", meta, cover, album=album))
    return out
