import threading
import time
import webbrowser

from ..core.config import TRAKT_AUTH_PATH
from ..core.jsonstore import read_json, write_json
from .http import TIMEOUT, session
from .trakt import Trakt

AUTH_URL = "https://auth.trakt.tv/oauth"
AUTH_FILE = TRAKT_AUTH_PATH
FAILURES = {404: "Trakt does not know this code, try again", 409: "This code was already used, try again",
            410: "The code expired, try again", 418: "The sign-in was denied"}
_lock = threading.Lock()


class NotSignedIn(RuntimeError):
    pass


def _saved(cfg) -> dict:
    data = read_json(AUTH_FILE, {})
    return data if data.get("refresh_token") and data.get("client_id") == cfg.get("TRAKT_CLIENT_ID") else {}


def signed_in(cfg) -> bool:
    return bool(_saved(cfg))


def user_name(cfg) -> str:
    saved = _saved(cfg)
    return saved.get("name") or ("Trakt user" if saved else "")


def sign_out():
    try:
        AUTH_FILE.unlink()
    except OSError:
        pass


def _store(client_id, data, name):
    write_json(AUTH_FILE, dict(client_id=client_id, name=name, access_token=data["access_token"], refresh_token=data["refresh_token"],
                               expires_at=time.time() + int(data.get("expires_in", 86400))))


def sign_in(cfg, show, cancel=None) -> str:
    cancel = cancel or threading.Event()
    cid = cfg.get("TRAKT_CLIENT_ID")
    if not cid:
        raise RuntimeError("Client ID is needed")
    r = session.post(f"{AUTH_URL}/device/code", json={"client_id": cid}, timeout=TIMEOUT)
    if r.status_code >= 400:
        raise RuntimeError("Trakt did not accept the Client ID")
    code = r.json()
    show(code["user_code"], code["verification_url"])
    webbrowser.open(code["verification_url"])
    end, interval = time.time() + code["expires_in"], code["interval"]
    while time.time() < end:
        if cancel.wait(interval):
            raise RuntimeError("cancelled")
        r = session.post(f"{AUTH_URL}/device/token", json={"code": code["device_code"], "client_id": cid}, timeout=TIMEOUT)
        if r.status_code == 200:
            break
        if r.status_code == 429:
            interval += 1
        elif r.status_code != 400:
            raise RuntimeError(FAILURES.get(r.status_code, f"Trakt sign-in failed (HTTP {r.status_code})"))
    else:
        raise RuntimeError(FAILURES[410])
    data = r.json()
    try:
        me = Trakt(cid, "me", lambda: data["access_token"]).get("/users/me") or {}
    except Exception:
        me = {}
    name = me.get("username") or "Trakt user"
    _store(cid, data, name)
    return name


def token(cfg):
    with _lock:
        saved = _saved(cfg)
        if not saved:
            return None
        if time.time() < saved.get("expires_at", 0) - 3600:
            return saved["access_token"]
        r = session.post(f"{AUTH_URL}/token", timeout=TIMEOUT, json={
            "grant_type": "refresh_token", "refresh_token": saved["refresh_token"], "client_id": saved["client_id"]})
        if r.status_code in (400, 401) and "invalid_grant" in r.text:
            sign_out()
            raise NotSignedIn("The Trakt sign-in expired, sign in again in Settings")
        r.raise_for_status()
        data = r.json()
        _store(saved["client_id"], data, saved.get("name", ""))
        return data["access_token"]
