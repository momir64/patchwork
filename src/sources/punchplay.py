import threading
import time
import webbrowser

from ..core.config import PUNCHPLAY_AUTH_PATH
from ..core.jsonstore import read_json, write_json
from .entry import Entry
from .http import TIMEOUT, session
from .lookups import movie_label
from .tmdb import IMG

API = "https://punchplay.tv/api/platform/v1"
SCOPES = "profile:read history:read ratings:read collection:read"
AUTH_FILE = PUNCHPLAY_AUTH_PATH
_lock = threading.Lock()


class NotSignedIn(RuntimeError):
    pass


def _saved(cfg) -> dict:
    data = read_json(AUTH_FILE, {})
    return data if data.get("refresh_token") and data.get("client_id") == cfg.get("PUNCHPLAY_CLIENT_ID") else {}


def signed_in(cfg) -> bool:
    return bool(_saved(cfg))


def user_name(cfg) -> str:
    saved = _saved(cfg)
    return saved.get("name") or ("PunchPlay user" if saved else "")


def _revoke(client_id, token):
    try:
        session.post(f"{API}/oauth/revoke", json={"client_id": client_id, "token": token}, timeout=TIMEOUT)
    except Exception:
        pass


def _forget():
    try:
        AUTH_FILE.unlink()
    except OSError:
        pass


def sign_out():
    data = read_json(AUTH_FILE, {})
    _forget()
    if data.get("refresh_token") and data.get("client_id"):
        threading.Thread(target=_revoke, args=(data["client_id"], data["refresh_token"])).start()


def _store(client_id, data, name):
    write_json(AUTH_FILE, dict(client_id=client_id, name=name, access_token=data["access_token"], refresh_token=data["refresh_token"],
                               expires_at=time.time() + int(data.get("expires_in", 3600))))


def _error(r) -> str:
    try:
        return r.json().get("error") or ""
    except ValueError:
        return ""


def sign_in(cfg, show, cancel=None) -> str:
    cancel = cancel or threading.Event()
    cid = cfg.get("PUNCHPLAY_CLIENT_ID")
    if not cid:
        raise RuntimeError("Client ID is needed")
    r = session.post(f"{API}/auth/device/code", json={"client_id": cid, "scope": SCOPES}, timeout=TIMEOUT)
    if r.status_code >= 400:
        raise RuntimeError("PunchPlay did not accept the app" + (f" ({_error(r)})" if _error(r) else ""))
    code = r.json()
    show(code["user_code"], code["verification_uri"])
    webbrowser.open(code.get("verification_uri_complete") or code["verification_uri"])
    end, interval = time.time() + code["expires_in"], 5
    while time.time() < end:
        if cancel.wait(interval):
            raise RuntimeError("cancelled")
        r = session.post(f"{API}/auth/device/token", json={"client_id": cid, "device_code": code["device_code"], "device_name": "Patchwork"},
                         timeout=TIMEOUT)
        if r.status_code == 200:
            break
        if r.status_code == 429:
            interval = max(interval, int(r.headers.get("Retry-After", interval)))
        elif _error(r) != "authorization_pending":
            raise RuntimeError(f"PunchPlay sign-in failed ({_error(r) or r.status_code})")
    else:
        raise RuntimeError("The code expired, try again")
    data = r.json()
    try:
        me = session.get(f"{API}/me", headers={"Authorization": f"Bearer {data['access_token']}"}, timeout=TIMEOUT).json()
        name = me.get("username") or (me.get("user") or {}).get("username")
    except Exception:
        name = None
    name = name or data.get("username") or "PunchPlay user"
    old = read_json(AUTH_FILE, {})
    _store(cid, data, name)
    if old.get("refresh_token") and old.get("client_id"):
        _revoke(old["client_id"], old["refresh_token"])
    return name


def token(cfg, rejected=None) -> str:
    with _lock:
        saved = _saved(cfg)
        if not saved:
            raise NotSignedIn("Not signed in to PunchPlay")
        if saved.get("access_token") != rejected and time.time() < saved.get("expires_at", 0) - 60:
            return saved["access_token"]
        r = session.post(f"{API}/auth/refresh", json={"client_id": saved["client_id"], "refresh_token": saved["refresh_token"]}, timeout=TIMEOUT)
        if r.status_code in (400, 401) and _error(r) == "invalid_grant":
            _forget()
            raise NotSignedIn("The PunchPlay sign-in expired, sign in again in Settings")
        r.raise_for_status()
        data = r.json()
        _store(saved["client_id"], data, saved.get("name", ""))
        return data["access_token"]


class PunchPlay:
    def __init__(self, cfg):
        self.cfg, self.lists = cfg, {}

    def get(self, path, **params):
        used = token(self.cfg)
        r = session.get(f"{API}{path}", params=params, headers={"Authorization": f"Bearer {used}"}, timeout=60)
        if r.status_code == 401:
            r = session.get(f"{API}{path}", params=params, headers={"Authorization": f"Bearer {token(self.cfg, used)}"}, timeout=60)
        if r.status_code in (401, 403):
            raise RuntimeError("PunchPlay refused access - sign in again in Settings and check the scopes of your app")
        r.raise_for_status()
        return r.json()

    def cursor(self, path, on_page):
        items, params = [], {"limit": 100}
        while True:
            data = self.get(path, **params)
            items += data["items"]
            on_page()
            if not data.get("nextCursor"):
                return items
            params["cursor"] = data["nextCursor"]

    def paged(self, path, on_page, **params):
        items, page = [], 1
        while True:
            data = self.get(path, page=page, pageSize=100, **params)
            items += data["items"]
            on_page()
            if not data.get("hasMore") or not data["items"]:
                return items
            page += 1

    def collect(self, kind, progress=None):
        single = "show" if kind == "shows" else "movie"
        entries, ratings, done = {}, {}, [0]

        def step():
            if progress:
                progress(done[0], 5)

        def once(key, fetch):
            if key not in self.lists:
                self.lists[key] = fetch()
            done[0] += 1
            step()
            return self.lists[key]

        def put(item, tmdb_id, source_id):
            title, year = item.get("title"), item.get("year")
            if not title:
                return None
            label = title if single == "show" else movie_label(title, year)
            tmdb = tmdb_id if item.get("mediaSource") != "tvdb" else None
            ids = dict(tmdb=tmdb, tvdb=source_id if item.get("mediaSource") == "tvdb" else None)
            path = item.get("posterPath")
            poster = (path if path.startswith("http") else IMG + path) if path else None
            entries.setdefault(label, Entry(label, dict(title=title, year=year, ids=ids), poster, tmdb_id=tmdb))
            return label

        def interaction(item):
            if str(item.get("kind")).lower() == single:
                return put(item, item.get("tmdbId"), item.get("sourceId"))
            return None

        for it in once("history", lambda: self.cursor("/me/history", step)):
            if single == "movie" and it["type"] == "movie":
                put(it, it.get("tmdbId"), it.get("sourceId"))
            elif single == "show" and it["type"] == "episode":
                put(it, it.get("showTmdbId"), it.get("showSourceId"))
        for it in once("watched", lambda: self.paged("/me/watch-status", step, status="WATCHED")):
            interaction(it)
        for it in once("ratings", lambda: self.paged("/me/ratings", step, scope="title")):
            label = interaction(it)
            if label and it.get("rating"):
                ratings[label] = it["rating"]
        planned = {it.get("tmdbId") for it in once("planning", lambda: self.paged("/me/watch-status", step, status="PLANNING"))
                   if str(it.get("kind")).lower() == single}
        watched = {e.meta["ids"]["tmdb"] for e in entries.values()}
        for it in once("collection", lambda: self.cursor("/me/collection", step)):
            unwatched_plan = it.get("tmdbId") in planned and it.get("tmdbId") not in watched
            if it.get("kind") == single and it.get("status", "owned") == "owned" and not unwatched_plan:
                put(it, it.get("tmdbId"), it.get("sourceId"))
        return list(entries.values()), ratings
