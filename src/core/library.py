"""A Library = one media kind (shows / movies / albums): titles, favorites, hidden / removed titles, details, groups, decisions
and posters. There is one object per kind in a running program, so the window, a sync and an import all change the same data
and none of them can save over what another did. How it is stored is described in records.py."""
import contextlib
import json
import re
import time
import shutil
from pathlib import Path

from . import lock, migrate, records
from .config import ALIASES_PATH, BACKUP_DIR, cache_dir, ensure_dirs, kind_dir
from .jsonstore import LOCK, DataError, backup, backups_of, load_precious, locked, warnings, write_json, write_text
from .meta import Meta
from .names import norm_key, safe_filename, sort_key

KINDS = {"shows": "Shows", "movies": "Movies", "albums": "Albums"}       # the synced media types
LIBRARIES = {**KINDS, "images": "Images"}                                  # plus your own images, which nothing syncs
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")


notices = []                                                              # worth a line in the log, nothing to act on


def read_aliases() -> dict:
    return load_precious(ALIASES_PATH, BACKUP_DIR, {})


def _write_aliases(pairs):
    backup(ALIASES_PATH, BACKUP_DIR)
    write_json(ALIASES_PATH, pairs)


def load_aliases() -> dict:
    """data/aliases.json: {'name from Sonarr/file': 'name in my list'} -> {normalized source: target}."""
    return {norm_key(a): b for a, b in read_aliases().items()}


@locked
def add_alias(source: str, target: str):
    """Remember 'source => target' so later syncs map the original name onto the renamed item."""
    if norm_key(source) == norm_key(target):
        return
    pairs = {a: b for a, b in read_aliases().items() if norm_key(a) != norm_key(source)}
    pairs = {a: (target if norm_key(b) == norm_key(source) else b) for a, b in pairs.items()}      # keep chains pointing at what exists
    pairs[source] = target
    _write_aliases(pairs)


@locked
def remove_alias(source: str):
    """Forget the alias for `source` (that name is its own title again)."""
    pairs = read_aliases()
    kept = {a: b for a, b in pairs.items() if norm_key(a) != norm_key(source)}
    if len(kept) != len(pairs):
        _write_aliases(kept)


def title_from_label(kind: str, label: str) -> str:
    """What a card shows as the title for a label: albums drop the artist, movies drop the year tag."""
    if kind == "albums":
        return label.split(" - ", 1)[-1]
    if kind == "movies":
        return re.sub(r"\s*\(\d{4}\)\s*$", "", label)
    return label


def migrate_names(libs: dict):
    """Older data kept a hand-chosen title as `title` + `title_locked`. It now lives in its own field, `name`."""
    for lib in libs.values():
        changed = False
        for l in lib.items:
            m = lib.meta.get(l)
            if m.get("title_locked"):
                if m.get("title"):
                    m["name"] = m["title"]
                m.pop("title_locked", None)
                changed = True
        if changed:
            lib.meta.dirty = True
            lib.meta.save()


class Library:
    _open = {}                                                            # folder -> the one object for it

    def __new__(cls, kind: str):
        with LOCK:
            return cls._open.get(str(kind_dir(kind))) or super().__new__(cls)

    def __init__(self, kind: str):
        with LOCK:
            folder = kind_dir(kind)
            if Library._open.get(str(folder)) is not self:
                ensure_dirs()
                self.kind, self.title = kind, LIBRARIES[kind]
                self.folder = folder
                self.json_path = folder / "items.json"
                self.curation_path = folder / "curation.json"
                self.poster_dir = folder / "posters"
                self._stamp, self._written, self._stored, self._posters, self._files = None, {}, {}, {}, {}
                self._batches, self._unsaved = 0, set()
            self.load()
            Library._open[str(folder)] = self

    @classmethod
    def open(cls, kind: str):
        """The shared object, without looking through the posters again."""
        with LOCK:
            lib = cls._open.get(str(kind_dir(kind)))
            if lib is None:
                return cls(kind)
            lib._refresh()
            return lib

    # ---- persistence
    def load(self):
        with LOCK:
            self._refresh()
            self.index_posters()

    def _disk_stamp(self):
        stamps = []
        for path in (self.json_path, self.curation_path):
            try:
                st = path.stat()
                stamps.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamps.append(None)
        return tuple(stamps)

    def _texts(self) -> dict:
        return {p: p.read_text(encoding="utf-8") for p in (self.json_path, self.curation_path) if p.exists()}

    def _refresh(self):
        """Read the files again only when somebody else changed them; what is in memory is otherwise the newer one.
        Another program touching them (a sync folder, a backup tool) without changing a thing does not count."""
        stamp = self._disk_stamp()
        if stamp == self._stamp:
            return
        try:
            if self._stamp is not None and self._texts() == self._written:
                self._stamp = stamp
                return
        except (OSError, UnicodeDecodeError):
            pass
        self._read()

    def _load_file(self, path, valid, expected=False):
        data = load_precious(path, BACKUP_DIR / self.kind, None, valid, expected)
        if data and data["version"] > records.VERSION:
            raise DataError(f"{path} was written by a newer Patchwork. Update the app to open it.")
        return data

    def _read_files(self):
        in_use = self.curation_path.exists() or migrate.needed(self.folder)        # then items.json has to be there
        document = self._load_file(self.json_path, records.valid_items, in_use)
        model = records.read_items(document) if document else records.read_items({"items": {}})
        curation = self._load_file(self.curation_path, records.valid_curation)
        groups, decisions = records.read_curation(curation, model["ids"]) if curation else ({}, records.empty_decisions())
        return model, groups, decisions

    def _adopt(self, model, groups, decisions):
        self.items = sorted(model["items"], key=sort_key)
        self._keys = {norm_key(i): i for i in self.items}
        self.favs, self.hidden = set(model["favs"]), set(model["hidden"])
        self.removed_labels = {norm_key(f): f for f in model["removed"]}
        self.removed = set(self.removed_labels)
        self.ids = model["ids"]
        self._stored = dict(model["posters"])
        self.groups = groups
        self.decisions = dict(decisions, **{field: sorted(labels) for field, labels in model["marks"].items()})
        self.meta = Meta(self.kind, model["by_label"], self)

    def _read(self):
        if migrate.needed(self.folder) and not backups_of(self.json_path, BACKUP_DIR / self.kind):       # never converted before
            return self._migrate()
        self._adopt(*self._read_files())
        if self.json_path.exists() and migrate.leftovers(self.folder):
            self._put_away_leftovers()
        self._written = self._texts()
        self._stamp = self._disk_stamp()

    def _put_away_leftovers(self):
        """Files of the old format next to the new ones: a conversion that stopped half way, or an older version was run."""
        try:
            lock.acquire()
        except lock.Busy:
            return
        data = [p.name for p in migrate.leftovers(self.folder) if p.name in migrate.OLD]
        target = migrate.put_away(self.folder, cache_dir(self.kind), BACKUP_DIR / "before-v2")
        if data:
            notices.append(f"Old {self.kind} files ({', '.join(data)}) were moved to {target}")

    def _migrate(self):
        lock.acquire()
        self.index_posters()
        model = migrate.read(self.folder, self.poster_dir)
        self._adopt(model, model["groups"], model["decisions"])
        self._stamp, self._written = None, {}
        before = migrate.summary(dict(model, by_label=self.meta.by_label))
        try:
            self._write(curation_first=True)                     # items.json is written last: it says the conversion is done
            read, groups, decisions = self._read_files()
            after = migrate.summary(dict(read, by_label=Meta(self.kind, read["by_label"], self).by_label, groups=groups, decisions=decisions))
            differ = [name for name in before if before[name] != after[name]]
            if differ:
                raise DataError(f"Converting the {self.kind} did not give the same data back ({', '.join(differ)}).")
        except BaseException:
            self.json_path.unlink(missing_ok=True)
            self.curation_path.unlink(missing_ok=True)
            self._stamp = None
            raise
        target = migrate.put_away(self.folder, cache_dir(self.kind), BACKUP_DIR / "before-v2")
        notices.append(f"Your {self.kind} were converted to the new storage format; the old files are in {target}")

    @contextlib.contextmanager
    def batch(self):
        """Many changes, written once at the end."""
        with LOCK:
            self._batches += 1
            try:
                yield
            finally:
                self._batches -= 1
                if not self._batches and self._unsaved:
                    wanted, self._unsaved = self._unsaved, set()
                    self._write(items="items" in wanted, curation="curation" in wanted)

    @locked
    def _write(self, items=True, curation=True, curation_first=False):
        lock.acquire()
        if self._batches:
            self._unsaved.update(name for name, wanted in (("items", items), ("curation", curation)) if wanted)
            return
        documents = {}
        if curation:
            known = len(self.ids)
            for label in self.items:                          # the titles get their ids before anything points at them
                records.ref(self.ids, label)
            documents[self.curation_path] = records.curation_document(self.groups, self.decisions, self.ids)
            items = items or len(self.ids) != known or not self.json_path.exists()
        if items:
            posters = {l: p.name for l in self.items if (p := self.poster(l))}
            removed = [self.removed_labels[k] for k in self.removed if k in self.removed_labels]
            known = len(self.ids)
            documents[self.json_path] = records.items_document(self.items, self.favs, self.hidden, removed, self.meta.by_label,
                                                               self.meta._index, self.decisions, posters, self.ids)
        changed_elsewhere = self._stamp is not None and self._stamp != self._disk_stamp()
        order = (self.curation_path, self.json_path) if curation_first else (self.json_path, self.curation_path)
        try:
            for path in order:
                if path not in documents:
                    continue
                text = json.dumps(documents[path], ensure_ascii=False, indent=1)
                if text == self._written.get(path) and path.exists() and not changed_elsewhere:
                    continue
                backup(path, BACKUP_DIR / self.kind)
                write_text(path, text)
                self._written[path] = text
        finally:
            self._stamp = self._disk_stamp()          # also after a failed write: what is in memory stays the newer one

    @locked
    def save(self):
        self.items = sorted(self.items, key=sort_key)
        self._write()
        self.meta.dirty = False

    def save_curation(self):
        self._write(items=False)

    @locked
    def set_decisions(self, decisions):
        marked = any(decisions[field] != self.decisions[field] for _, field in records.MARKS)
        self.decisions = records.copy_decisions(decisions)
        self._write(items=marked)

    @locked
    def index_posters(self):
        posters, files = {}, {}
        if self.poster_dir.is_dir():
            for p in self.poster_dir.iterdir():
                if p.suffix.lower() in IMG_EXT:
                    posters[norm_key(p.stem)] = files[p.name] = p
        self._posters, self._files = posters, files

    # ---- queries
    def has(self, label: str) -> bool:
        return norm_key(label) in self._keys

    def canonical(self, label: str):
        return self._keys.get(norm_key(label))

    def poster(self, label: str):
        key = norm_key(label)                                                      # the stored file name first
        return self._files.get(self._stored.get(key)) or self._posters.get(key) or self._posters.get(norm_key(safe_filename(label)))     # (very long names are stored shortened)

    def is_fav(self, label: str) -> bool:
        return norm_key(label) in self.favs

    def favorites(self):
        return [i for i in self.items if self.is_fav(i)]

    def is_hidden(self, label: str) -> bool:
        return norm_key(label) in self.hidden

    def hidden_items(self):
        return [i for i in self.items if self.is_hidden(i)]

    def shown_items(self):
        return [i for i in self.items if not self.is_hidden(i)]

    # ---- changes (call save() afterwards)
    @locked
    def add(self, label: str) -> bool:
        label = label.strip()
        if not label or self.has(label):
            return False
        self.items.append(label)
        self._keys[norm_key(label)] = label
        self.meta.stamp_added(label)
        return True

    @locked
    def add_file(self, path: Path) -> str:
        """Add an image file of your own (kind 'images'): the file name becomes its label, made unique when it is taken."""
        base = path.stem.strip() or "image"
        label, n = base, 2
        while self.has(label):
            label, n = f"{base} ({n})", n + 1
        self.unforget(label)
        self.add(label)
        self.set_poster(label, path)
        return label

    @locked
    def remove(self, label: str):
        k = norm_key(label)
        self.items = [i for i in self.items if norm_key(i) != k]
        self._keys.pop(k, None)
        self.favs.discard(k)
        self.hidden.discard(k)
        self.meta.remove(label)

    @locked
    def set_fav(self, label: str, value: bool):
        (self.favs.add if value else self.favs.discard)(norm_key(label))

    @locked
    def forget(self, label: str):
        """The user removed this title: it is deleted completely (list entry, details, poster file). Nothing is remembered,
        so a later sync may add it again - hide a title instead to keep it out of sight."""
        p = self.poster(label)
        self.remove(label)
        self._posters.pop(norm_key(label), None)
        self._stored.pop(norm_key(label), None)
        if p:
            self._files.pop(p.name, None)
            try:
                p.unlink()
            except OSError:
                pass

    @locked
    def unforget(self, label: str):
        self.removed.discard(norm_key(label))
        self.removed_labels.pop(norm_key(label), None)

    def is_removed(self, label: str) -> bool:
        return norm_key(label) in self.removed

    @locked
    def set_hidden(self, label: str, value: bool):
        newly = value and norm_key(label) not in self.hidden
        (self.hidden.add if value else self.hidden.discard)(norm_key(label))
        if newly and not self.meta.get(label).get("hidden_at"):      # when it was hidden (for the Hidden tab's sort)
            self.meta.update(label, {"hidden_at": time.time()})
        elif not value:
            self.meta.drop(label, "hidden_at")

    def name(self, label: str) -> str:
        """What the app shows for an item: the name you chose, else what the source calls it, else the plain label.
        (The label itself never changes: it is the item's permanent handle for posters, groups and syncs.)"""
        m = self.meta.get(label)
        return m.get("name") or m.get("title") or title_from_label(self.kind, label)

    @locked
    def rename(self, old: str, new: str):
        """Change the handle itself (only for upgrading old data, e.g. album names that had no artist yet)."""
        new = new.strip()
        ok, nk = norm_key(old), norm_key(new)
        if not new or (nk != ok and nk in self._keys):
            return False
        was_fav, was_hidden = ok in self.favs, ok in self.hidden
        p = self.poster(old)
        ident = self.ids.pop(ok, None)
        self.meta.rename(old, new)
        self.remove(old)
        self.add(new)
        self.set_fav(new, was_fav)
        self.set_hidden(new, was_hidden)
        if ident:
            self.ids[nk] = [ident[0], new]
        self._relabel(ok, new)
        if p:
            dest = p.with_name(safe_filename(new) + p.suffix)
            if dest != p:
                p.replace(dest)
            self._posters.pop(ok, None)
            self._stored.pop(ok, None)
            self._files.pop(p.name, None)
            self._posters[nk] = self._files[dest.name] = dest
            self._stored[nk] = dest.name
        return True

    def _relabel(self, ok: str, new: str):
        """Groups, decisions and aliases follow a title whose handle changed."""
        swap = lambda labels: [new if norm_key(l) == ok else l for l in labels]
        resid = lambda sid: "|".join(sorted(norm_key(new) if k == ok else k for k in sid.split("|")))
        self.groups = {name: swap(members) for name, members in self.groups.items()}
        d = self.decisions
        for field in ("hidden", "single_hidden", "not_single"):
            d[field] = swap(d[field])
        d["manual"] = [swap(g) for g in d["manual"]]
        d["apart"] = [{"set": resid(r["set"]), "apart": swap(r["apart"])} for r in d["apart"]]
        d["separate"] = [resid(s) for s in d["separate"]]
        d["singles"] = {(new if norm_key(s) == ok else s): swap(albums) for s, albums in d["singles"].items()}
        aliases = read_aliases()
        if any(norm_key(b) == ok for b in aliases.values()):
            _write_aliases({a: (new if norm_key(b) == ok else b) for a, b in aliases.items()})

    @locked
    def set_poster(self, label: str, source: Path | bytes, ext: str = ".jpg"):
        """Store a poster from a file path or raw bytes (replacing any old one)."""
        old = self.poster(label)
        self.poster_dir.mkdir(parents=True, exist_ok=True)
        dest = self.poster_dir / (safe_filename(label) + (source.suffix.lower() if isinstance(source, Path) else ext))
        if isinstance(source, Path):
            shutil.copy2(source, dest)
        else:
            dest.write_bytes(source)
        if old and old != dest and old.exists():
            old.unlink()
            self._files.pop(old.name, None)
        self._posters[norm_key(label)] = self._files[dest.name] = dest
        self._stored[norm_key(label)] = dest.name
        return dest

    _ok_cache: dict = {}

    def has_poster(self, label: str) -> bool:
        """A poster file that really is a readable image (an empty or broken file counts as missing)."""
        p = self.poster(label)
        if not p:
            return False
        try:
            st = p.stat()
        except OSError:
            return False
        key = (str(p), st.st_mtime_ns, st.st_size)
        ok = Library._ok_cache.get(key)
        if ok is None:
            try:
                from PIL import Image
                with Image.open(p) as im:
                    im.verify()
                ok = st.st_size > 0
            except Exception:
                ok = False
            Library._ok_cache[key] = ok
        return ok

    def missing_posters(self):
        return [i for i in self.items if not self.has_poster(i)]
