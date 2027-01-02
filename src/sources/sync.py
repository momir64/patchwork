"""Sync orchestration: pull titles from every configured source into the libraries, then fill posters + metadata."""
import threading
from concurrent.futures import ThreadPoolExecutor

from ..core.groups import Groups
from ..core.library import Library, load_aliases
from ..core.names import norm_key
from . import arr, covers, lastfm, listenbrainz, musicbrainz, punchplay, spotify, spotify_api, spotify_user, tmdb, trakt_user
from .http import download_image
from .trakt import Trakt

SOURCES = ("sonarr", "radarr", "trakt_shows", "trakt_movies", "punchplay_shows", "punchplay_movies", "lastfm", "listenbrainz", "spotify")
STEPS = ("titles", "posters", "metadata", "singles")
KINDS = ("shows", "movies", "albums")


class Cancelled(BaseException):
    """Raised inside the worker when the user cancels. A BaseException so no `except Exception` swallows it."""


class Sync:
    """Pulls titles from the chosen sources, then fills posters / metadata for the chosen media kinds."""

    def __init__(self, cfg, libs: dict, log=print, progress=None, stage=None, cancel=None):
        self.cfg, self.libs = cfg, libs
        self.cancel = cancel or threading.Event()
        raw_log, raw_progress = log, progress or (lambda done, total: None)
        self.stage_cb = stage or (lambda text: None)

        def _log(msg):
            self.check()
            raw_log(msg)

        def _progress(done, total):
            self.check()
            raw_progress(done, total)

        self.log, self.progress = _log, _progress
        self.aliases = load_aliases()
        self.summary = []
        self.seen = {k: [] for k in libs}   # entries found this run, per kind (carry poster urls / tmdb ids)
        self.new_albums = []                # albums added by this run (their artists are checked for singles)
        self.kinds = KINDS
        self.force_meta = False
        spotify_api.should_stop = self.cancel.is_set     # Spotify waits (rate limits) end as soon as the sync is cancelled

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def stage(self, text):
        """Tell the UI which step is running (the percentage then belongs to it)."""
        self.check()
        self.stage_cb(text)
        self.progress(0, 0)                      # until the step reports how far it is, the bar runs instead of staying at the last 100%

    def label(self, title):
        return self.aliases.get(norm_key(title), title)

    # ------------------------------------------------------------ main entry
    def run(self, sources=SOURCES, steps=STEPS, kinds=KINDS, force_meta=False):
        cfg = self.cfg
        self.kinds, self.force_meta = tuple(kinds), force_meta
        plan = []
        if "titles" in steps:
            if "sonarr" in sources:
                plan.append(("Sonarr", "shows", cfg.sonarr_ready, lambda: arr.fetch_sonarr(cfg)))
            if "radarr" in sources:
                plan.append(("Radarr", "movies", cfg.radarr_ready, lambda: arr.fetch_radarr(cfg)))
            if "lastfm" in sources:
                plan.append(("Last.fm", "albums", cfg.lastfm_ready, lambda: lastfm.fetch_albums(cfg, self.log, self.progress)))
            if "listenbrainz" in sources:
                plan.append(("ListenBrainz", "albums", cfg.listenbrainz_ready, lambda: listenbrainz.fetch_albums(cfg, self.log)))
            if "spotify" in sources:
                plan.append(("Spotify", "albums", spotify_user.signed_in(cfg), self._spotify_entries))
            trakt = Trakt(cfg.get("TRAKT_CLIENT_ID"), cfg.get("TRAKT_USER"), lambda: trakt_user.token(cfg))
            for kind in ("shows", "movies"):
                if f"trakt_{kind}" in sources:
                    plan.append((f"Trakt {kind}", kind, cfg.trakt_ready, lambda k=kind: self._trakt_entries(trakt, k)))
            account = punchplay.PunchPlay(cfg)
            for kind in ("shows", "movies"):
                if f"punchplay_{kind}" in sources:
                    plan.append((f"PunchPlay {kind}", kind, punchplay.signed_in(cfg), lambda k=kind: self._punchplay_entries(account, k)))
            if not any(ready for _, _, ready, _ in plan):
                self.log("No selected source is configured - add its connection details in Settings.")

        for name, kind, ready, fetch in plan:
            if not ready:
                self.log(f"[{name}] skipped (not configured)")
                continue
            self.stage(f"Fetching {name}")
            try:
                self._merge(name, kind, fetch())
                self.progress(1, 1)                       # sources without steps of their own (Sonarr, Radarr) finish at 100%
                if name.startswith(("Trakt", "PunchPlay")):
                    self._apply_ratings(name.split()[0], kind)
            except Exception as e:  # one broken source must not stop the others
                self.log(f"[{name}] failed: {e}")
                self.summary.append(f"{name}: failed")
        for lib in self.libs.values():
            lib.save()
        if "posters" in steps:
            self.stage("Downloading posters")
            self._fill_posters()
        if "metadata" in steps:
            self.stage("Fetching metadata")
            self._fill_metadata()
        if "singles" in steps and "albums" in self.kinds:
            self._singles()
        return self.summary

    def _singles(self):
        """Singles that belong to an album you have, for the artists that got new albums in this sync only (the rest of the library
        is the Resolve singles button's job, so a sync never turns into a long lookup). Nothing is hidden here: it only prepares the
        data so Resolve singles opens at once. Spotify ids and release types saved by the steps above save most of the requests."""
        from ..core import singles
        lib = self.libs["albums"]
        only = {singles.artist_of(lib, l) for l in self.new_albums if lib.has(l)}
        if not only or not singles.pending(lib, None, only):
            return
        from . import releases
        self.stage("Looking up singles")
        r = releases.run(lib, self.cfg, self.progress, self.cancel.is_set, self.log, only=only)
        self.summary.append(f"singles: {r['looked']} artists checked")
        self.log(f"Singles: {len(singles.proposals(lib))} waiting in Resolve singles")

    def import_spotify(self, paths, liked=True, playlists=True, min_tracks=3, posters=True, metadata=False, groups=False, history=True):
        """Add albums from Spotify export files, then (optionally) covers and MusicBrainz genres / country."""
        lists = {} if groups and playlists else None
        found = spotify.entries(paths, liked, playlists, min_tracks, lists, history)
        for e in found:
            if "playcount" in e.meta:
                e.meta["playcount"] = max(e.meta["playcount"], self.libs["albums"].meta.get(self.label(e.title)).get("playcount") or 0)
        self._merge("Spotify", "albums", found)
        self.libs["albums"].save()
        if lists:
            self._playlist_groups(found, lists)
        self.kinds = ("albums",)
        if posters:
            self._fill_posters()
        if metadata:
            self._album_metadata()
            self._album_years()
            self.libs["albums"].meta.save()
        return self.summary

    def _playlist_groups(self, found, lists):
        labels = {norm_key(e.title): e.label for e in found if e.label}
        groups, count = Groups(), 0
        with self.libs["albums"].batch():
            for name, albums in lists.items():
                members = {labels[key] for artist, album in albums if (key := norm_key(f"{artist} - {album}")) in labels}
                if members:
                    groups.add("albums", name, members)
                    count += 1
        self.log(f"[Spotify] {count} playlist groups")
        self.summary.append(f"groups: {count}")

    # ------------------------------------------------------------ merging
    def _merge(self, name, kind, entries):
        lib, added = self.libs[kind], 0
        for e in entries:
            label = self.label(e.title)
            if lib.is_removed(label):             # (older data) removed by hand
                continue
            if kind == "albums" and e.album:
                old = lib.canonical(e.album)    # old lists had album names without artist -> upgrade them
                if old and not lib.has(label) and not old.casefold().startswith(f"{e.meta.get('creators')} - ".casefold()):
                    lib.rename(old, label)
            if lib.add(label):
                added += 1
                if kind == "albums":
                    self.new_albums.append(label)
                self.log(f"[{name}] + {label}")
            e.label = lib.canonical(label) or label
            lib.meta.update(e.label, e.meta)
            self.seen[kind].append(e)
        self.log(f"[{name}] {len(entries)} found, {added} new")
        self.summary.append(f"{name}: +{added}")

    def _spotify_entries(self):
        """Albums straight from your Spotify account (saved albums, liked songs, playlists)."""
        cfg = self.cfg
        liked, playlists, top = cfg.flag("SPOTIFY_LIKED"), cfg.flag("SPOTIFY_PLAYLISTS"), cfg.flag("SPOTIFY_TOP")
        saved, lk, pl, tp = spotify_user.library(cfg, liked, playlists, top, self.log, self.progress)
        return spotify.entries_from(saved, lk, pl, liked, playlists, cfg.integer("SPOTIFY_MIN_SONGS", 3), top=tp, facts=dict(spotify_user.facts))

    def _trakt_entries(self, trakt, kind):
        if not trakt_user.signed_in(self.cfg):
            self.log(f"[Trakt {kind}] not signed in, so only the newest 25 entries of each list can be read - sign in under Settings")
        entries, self._ratings = trakt.collect(kind, self.progress)
        return entries

    def _punchplay_entries(self, account, kind):
        entries, self._ratings = account.collect(kind, self.progress)
        return entries

    def _apply_ratings(self, source, kind):
        """Titles you rated highly on Trakt or PunchPlay become favorites."""
        lib, min_rating = self.libs[kind], self.cfg.integer(f"{source.upper()}_FAV_MIN_RATING", 0)
        if not (self.cfg.flag(f"{source.upper()}_SYNC_FAVORITES") and min_rating):
            return
        new = [t for t, r in self._ratings.items() if r >= min_rating and not lib.is_fav(self.label(t))]
        for t in new:
            lib.set_fav(self.label(t), True)
        self.log(f"[{source} {kind}] {len(new)} new favorites (rated >= {min_rating})")

    # ------------------------------------------------------------ posters
    def _pool(self, jobs, work, workers=8):
        done = [0]
        self.progress(0, 0)                              # running bar until the first result is in

        def wrapped(job):
            self.check()
            result = work(job)
            done[0] += 1
            self.progress(done[0], len(jobs))
            return job, result

        ex = ThreadPoolExecutor(workers)
        try:
            yield from ex.map(wrapped, jobs)
        finally:                                        # cancelled / failed: do not wait for the queued jobs or the ones mid-request
            ex.shutdown(wait=False, cancel_futures=True)

    def _fill_posters(self):
        known = {kind: {} for kind in self.libs}
        for kind, entries in self.seen.items():
            for e in entries:    # prefer entries that carry a poster url
                if norm_key(e.label) not in known[kind] or e.poster:
                    known[kind][norm_key(e.label)] = e
        jobs = []
        for kind, lib in self.libs.items():
            if kind not in self.kinds:
                continue
            lib.index_posters()
            jobs += [(kind, lib, label, known[kind].get(norm_key(label))) for label in lib.missing_posters()
                     if not (kind == "albums" and lib.meta.get(label).get("cover_tried") and not known[kind].get(norm_key(label)))]   # misses are not retried every sync
        if not jobs:
            return
        self.log(f"Fetching {len(jobs)} missing posters...")
        key = self.cfg.get("TMDB_API_KEY")

        def work(job):
            kind, lib, label, e = job
            got = download_image(e.poster, e.poster_headers) if e and e.poster else None
            if not got and kind == "albums":                     # e.g. Spotify imports carry no picture
                m = lib.meta.get(label)
                if m.get("creators"):
                    for url in covers.album_cover_urls(self.cfg, m["creators"][0], m.get("title") or "", m.get("ids", {}).get("artist_mbid")):
                        got = download_image(url)               # a source can know the album and still hand out a dead link
                        if got:
                            break
            tid = None
            if not got and key and kind != "albums":
                url, tid = tmdb.poster_url(key, kind, label, (e.tmdb_id if e else None) or lib.meta.get(label).get("ids", {}).get("tmdb"))
                got = download_image(url) if url else None
            return got, tid

        ok = 0
        for (kind, lib, label, _), (got, tid) in self._pool(jobs, work):
            if tid:                                       # remembered, so the metadata step does not search the title again
                lib.meta.update(label, {"ids": {"tmdb": tid}})
            if got:
                lib.set_poster(label, got[0], got[1])
                ok += 1
            else:
                if kind == "albums":
                    lib.meta.update(label, {"cover_tried": True})
                self.log(f"  no poster found: {label}")
        self.summary.append(f"posters: {ok}/{len(jobs)}")
        self.log(f"Posters downloaded: {ok}/{len(jobs)}")

    # ------------------------------------------------------------ metadata
    def _fill_metadata(self):
        """Genres/countries/creators for items that still lack them: TMDB (video) and Last.fm tags (albums)."""
        key = self.cfg.get("TMDB_API_KEY")
        if key:
            jobs = []
            for kind in ("shows", "movies"):
                if kind not in self.kinds:
                    continue
                lib = self.libs[kind]
                jobs += [(kind, lib, l) for l in lib.items
                         if self.force_meta or not (lib.meta.has_details(l) or lib.meta.get(l).get("tmdb_checked"))]
            if jobs:
                self.stage("Fetching details (TMDB)")
                self.log(f"Fetching details for {len(jobs)} titles (TMDB)...")
                work = lambda j: tmdb.details(key, j[0], j[2], j[1].meta.get(j[2]).get("ids", {}).get("tmdb"))
                for (kind, lib, label), meta in self._pool(jobs, work):
                    lib.meta.update(label, meta)
        if "albums" in self.kinds:
            self._album_metadata()
            self._album_years()
        for lib in self.libs.values():
            lib.meta.save()

    def _album_years(self):
        """Release year per album: Spotify first (when its credentials are set), then MusicBrainz (one request per artist),
        then iTunes. An album no source knows is flagged so it is not asked again; network trouble is not flagged."""
        lib = self.libs["albums"]
        left = [l for l in lib.items if lib.meta.get(l).get("creators") and not lib.meta.get(l).get("year") and not lib.meta.get(l).get("year_tried")]
        if not left:
            return
        total, self._year_trouble, found = len(left), set(), {}
        self.stage("Looking up release years")
        if self.cfg.spotify_ready:
            left = self._years_by_album(left, "Spotify", lambda m, t: spotify_api.album_year(self.cfg, m["creators"][0], t), 4, found)
        if left:
            left = self._years_musicbrainz(left, found)
        if left:
            left = self._years_by_album(left, "iTunes", lambda m, t: covers.album_year(m["creators"][0], t), 4, found)
        for l in left:
            if l not in self._year_trouble:
                lib.meta.update(l, {"year_tried": True})
        lib.meta.save()
        got = sum(found.values())
        self.summary.append(f"release years: {got}/{total}")
        self.log("Release years found: " + (", ".join(f"{n} from {src}" for src, n in found.items()) or "none"))

    def _years_by_album(self, labels, source, lookup, workers, found):
        """One search per album. Returns the labels this source could not date."""
        lib = self.libs["albums"]
        self.log(f"Looking up the release year of {len(labels)} albums ({source})...")

        told = []

        def work(l):
            m = lib.meta.get(l)
            try:
                return lookup(m, m.get("title") or l.split(" - ", 1)[-1])
            except Exception as e:
                if not told:                                 # the reason once, not once per album
                    told.append(1)
                    self.log(f"  [{source}] {e}")
                return -1                                    # network trouble: try again next sync

        missed, asked = [], 0
        for n, (l, year) in enumerate(self._pool(labels, work, workers), 1):
            if year == -1:                                   # not looked up (rate limit / network trouble): not counted, not reported
                self._year_trouble.add(l)
                missed.append(l)
                continue
            asked += 1
            if year:
                lib.meta.update(l, {"year": year})
                found[source] = found.get(source, 0) + 1
            else:
                missed.append(l)
            if asked % 50 == 0:
                lib.meta.save()
                self.log(f"Release years ({source}): {n}/{len(labels)} albums done")
        return missed

    def _years_musicbrainz(self, labels, found):
        """MusicBrainz lists every release of an artist in one go, so this is one request per artist, not per album."""
        lib, by_artist = self.libs["albums"], {}
        for l in labels:
            by_artist.setdefault(norm_key(lib.meta.get(l)["creators"][0]), []).append(l)
        self.log(f"Looking up release years of {len(by_artist)} artists (MusicBrainz)...")

        def work(group):
            first = lib.meta.get(group[0])
            try:
                mbid = next((lib.meta.get(l).get("ids", {}).get("artist_mbid") for l in group if lib.meta.get(l).get("ids", {}).get("artist_mbid")), None)
                mbid = mbid or musicbrainz.find_artist_id(first["creators"][0])
                return (musicbrainz.artist_years(mbid), musicbrainz.artist_types(mbid)) if mbid else ({}, {})
            except Exception:
                return None, None                            # network trouble

        missed = []
        for n, (group, (years, types)) in enumerate(self._pool(list(by_artist.values()), work, 1), 1):
            for l in group:
                m = lib.meta.get(l)
                year = musicbrainz.year_of(years, m.get("title") or l.split(" - ", 1)[-1]) if years else None
                if year:
                    lib.meta.update(l, {"year": year})
                    found["MusicBrainz"] = found.get("MusicBrainz", 0) + 1
                else:
                    missed.append(l)
                    if years is None:
                        self._year_trouble.add(l)
                kind = musicbrainz.type_of(types, m.get("title") or l.split(" - ", 1)[-1]) if types else None
                if kind and not m.get("release_type"):                   # the release type comes in the same answer (for singles later)
                    lib.meta.update(l, {"release_type": kind})
            if n % 20 == 0:
                lib.meta.save()
                self.log(f"Release years (MusicBrainz): {n}/{len(by_artist)} artists done")
        return missed

    def _album_metadata(self):
        """Genres + country from MusicBrainz per artist (about one request per second), Last.fm tags as fallback."""
        lib, need, known = self.libs["albums"], {}, {}
        for label in lib.items:
            m = lib.meta.get(label)
            if not m.get("creators"):
                continue
            artist = m["creators"][0]
            if m.get("mb_checked") and not self.force_meta:
                known.setdefault(norm_key(artist), m)           # this artist was already looked up (via another album)
            else:
                need.setdefault(artist, []).append(label)
        for artist in [a for a in need if norm_key(a) in known]:        # a new album of an artist we already have: copy, no request
            src = known[norm_key(artist)]
            info = {k: src[k] for k in ("genres", "countries", "languages", "mb_checked") if src.get(k)}
            if src.get("ids", {}).get("artist_mbid"):
                info["ids"] = {"artist_mbid": src["ids"]["artist_mbid"]}
            for l in need.pop(artist):
                lib.meta.update(l, info)
        if not need:
            return
        mbids = {a: next((lib.meta.get(l).get("ids", {}).get("artist_mbid") for l in ls if lib.meta.get(l).get("ids", {}).get("artist_mbid")), None)
                 for a, ls in need.items()}
        self.stage("Looking up artists (MusicBrainz)")
        self.log(f"Looking up {len(need)} artists on MusicBrainz (about 1 per second, so this takes a while)...")
        for n, ((artist, labels), info) in enumerate(self._pool(list(need.items()), lambda it: musicbrainz.artist_details(it[0], mbids[it[0]]), 1), 1):
            if not info.get("genres") and info.get("mb_checked") and self.cfg.lastfm_ready:
                try:
                    info["genres"] = lastfm.artist_tags(self.cfg, artist)
                except Exception:
                    pass                          # a tag lookup failing must never lose the country / language we found
            for l in labels:
                lib.meta.update(l, info, replace=("genres",) if info.get("genres") else ())
            if n % 10 == 0:
                lib.meta.save()                   # keep progress if the sync is interrupted
                self.log(f"MusicBrainz: {n}/{len(need)} artists done")
        lib.meta.save()


def test_connection(which, cfg) -> str:
    """Short human readable status line for the Settings dialog / CLI."""
    try:
        if which == "sonarr":
            return "OK - Sonarr v" + arr.sonarr(cfg).version()
        if which == "radarr":
            return "OK - Radarr v" + arr.radarr(cfg).version()
        if which == "trakt":
            Trakt(cfg.get("TRAKT_CLIENT_ID"), cfg.get("TRAKT_USER"), lambda: trakt_user.token(cfg)).check()
            who = trakt_user.user_name(cfg)
            return "OK - Trakt profile reachable" + (f", signed in as {who}" if who else ", not signed in yet")
        if which == "punchplay":
            punchplay.PunchPlay(cfg).get("/me")
            return f"OK - PunchPlay, signed in as {punchplay.user_name(cfg)}"
        if which == "lastfm":
            lastfm.check(cfg)
            return "OK - Last.fm user found"
        if which == "listenbrainz":
            listenbrainz.check(cfg)
            return "OK - ListenBrainz user found"
        if which == "spotify":
            spotify_api.check(cfg)
            who = spotify_user.user_name(cfg)
            return "OK - Spotify credentials accepted" + (f", signed in as {who}" if who else ", not signed in yet")
    except Exception as e:
        return f"Failed - {e}"
    return "Unknown source"
