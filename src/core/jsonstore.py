"""Reading and writing the data files.

Every write is atomic (temporary file, flushed, then swapped in). Files that hold your own data are read with `load_precious`:
a damaged one is never treated as empty. It is put aside and replaced by the newest backup, or the app stops and says so.
Also here: the one-time move of the old txt data files to JSON; they are moved to data/_txt_backup/ and never read again.
"""
import functools
import json
import os
import shutil
import threading
import time
from pathlib import Path

LOCK = threading.RLock()            # held while the in-memory data changes or is turned into text for a file
KEEP_BACKUPS = 5
BACKUP_EVERY = 12 * 3600
ATTEMPTS = 40                       # an antivirus or indexer can hold a file for a moment on Windows
warnings = []                       # things the user has to be told about (a damaged file that was restored)
_backed_up = {}


class DataError(RuntimeError):
    pass


def locked(method):
    @functools.wraps(method)
    def held(*args, **kwargs):
        with LOCK:
            return method(*args, **kwargs)
    return held


def _retry(work):
    for attempt in range(ATTEMPTS):
        try:
            return work()
        except PermissionError:
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(0.025 * min(attempt + 1, 8))


def read_json(path: Path, default):
    """For caches and sign-ins: anything unreadable counts as not there."""
    try:
        return json.loads(_retry(lambda: Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return default


def write_text(path: Path, text: str):
    """Atomic: a crash while saving can never leave a half-written file behind."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _retry(lambda: os.replace(tmp, path))
    finally:
        if tmp.exists():
            tmp.unlink()


def write_json(path: Path, obj):
    write_text(path, json.dumps(obj, ensure_ascii=False, indent=1))


def _parse(path: Path, valid):
    data = json.loads(_retry(lambda: path.read_text(encoding="utf-8-sig")))
    if not valid(data):
        raise ValueError("unexpected content")
    return data


def backups_of(path: Path, folder: Path) -> list:
    """Newest first."""
    return sorted(folder.glob(f"{path.stem}.????????-??????{path.suffix}"), reverse=True)


def backup(path: Path, folder: Path, valid=lambda data: True):
    """Copy the file as it is now, before it gets overwritten: once per run, and again after half a day."""
    if not path.is_file() or time.time() - _backed_up.get(str(path), 0) < BACKUP_EVERY:
        return
    try:
        _parse(path, valid)
    except (OSError, ValueError):
        return                              # never push a good backup out with a broken file
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, folder / f"{path.stem}.{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}")
    _backed_up[str(path)] = time.time()
    for old in backups_of(path, folder)[KEEP_BACKUPS:]:
        old.unlink(missing_ok=True)


def load_precious(path: Path, folder: Path, default, valid=lambda data: isinstance(data, dict), expected=False):
    """The content of a file with your data; `default` only when there is no such file and none is `expected`."""
    path = Path(path)
    aside = None
    if not path.exists():
        if not expected:
            return default
        problem = "is missing"
    else:
        try:
            return _parse(path, valid)
        except ValueError as e:
            problem = f"is damaged ({e})"
            aside = path.with_name(f"{path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
        except OSError as e:
            raise DataError(f"{path} could not be read ({e}). Nothing was changed.") from e
    for candidate in backups_of(path, folder):
        try:
            data = _parse(candidate, valid)
        except (OSError, ValueError):
            continue
        if aside:
            shutil.copy2(path, aside)
        write_text(path, candidate.read_text(encoding="utf-8-sig"))
        warnings.append(f"{path.name} in {path.parent.name} {problem.split(' (')[0].replace('is ', 'was ')}, so the backup from "
                        f"{candidate.stem.rsplit('.', 1)[-1]} was restored." + (f" The damaged file is kept as {aside.name}." if aside else ""))
        return data
    raise DataError(f"{path} {problem} and there is no backup of it. Nothing was changed: repair or restore it, then start again.")


def _lines(path: Path):
    if not path.is_file():
        return []
    return [l.strip() for l in path.read_text(encoding="utf-8-sig").splitlines() if l.strip()]


def migrate_txt(data_dir: Path, kinds):
    """Turn the old txt files into JSON (once). Safe to call on every start: it does nothing when there is nothing to move."""
    backup_dir = data_dir / "_txt_backup"

    def keep(p: Path):
        dest = backup_dir / p.relative_to(data_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(dest))

    for kind in kinds:
        d = data_dir / kind
        lib_json = d / "library.json"
        if not (d / "items.json").exists() and not lib_json.exists() and (d / "list.txt").exists():
            write_json(lib_json, {"items": _lines(d / "list.txt"), "favorites": _lines(d / "favorites.txt"),
                                  "hidden": _lines(d / "hidden.txt"), "removed": _lines(d / "removed.txt")})
            for n in ("list.txt", "favorites.txt", "hidden.txt", "removed.txt"):
                if (d / n).exists():
                    keep(d / n)
        dup_json = d / "duplicates.json"
        if not (d / "items.json").exists() and not dup_json.exists() and ((d / "not_duplicates.txt").exists() or (d / "duplicate_hidden.txt").exists()):
            write_json(dup_json, {"separate": _lines(d / "not_duplicates.txt"), "hidden": _lines(d / "duplicate_hidden.txt")})
            for n in ("not_duplicates.txt", "duplicate_hidden.txt"):
                if (d / n).exists():
                    keep(d / n)
        gdir = d / "groups"
        if not (d / "items.json").exists() and not (d / "groups.json").exists() and gdir.is_dir() and any(gdir.glob("*.txt")):
            write_json(d / "groups.json", {p.stem: _lines(p) for p in sorted(gdir.glob("*.txt"), key=lambda p: p.stem.casefold())})
            for p in list(gdir.glob("*.txt")):
                keep(p)
    old = data_dir / "aliases.txt"
    if old.exists() and not (data_dir / "aliases.json").exists():
        pairs = {}
        for line in _lines(old):
            if "=>" in line and not line.startswith("#"):
                a, b = line.split("=>", 1)
                pairs[a.strip()] = b.strip()
        write_json(data_dir / "aliases.json", pairs)
        keep(old)
