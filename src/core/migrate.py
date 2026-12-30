"""The one-time conversion of a library from library.json + meta.json + groups.json + duplicates.json (format 1) to
items.json + curation.json (format 2, see records.py). The old files are never deleted: they are moved to
data/_backup/before-v2/<kind>/. Nothing is moved until the new files have been read back and found to say the same."""
import time
from pathlib import Path

from .jsonstore import load_precious
from .names import norm_key, old_key, safe_filename, sort_key
from .records import MARKS, empty_decisions

OLD = ("library.json", "meta.json", "groups.json", "duplicates.json")
CACHES = ("cover_hashes.json", "cover_colors.json", "releases.json")          # rebuildable: they move to data/cache/<kind>/
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")


def needed(folder: Path) -> bool:
    return not (folder / "items.json").exists() and any((folder / n).exists() for n in OLD)


def leftovers(folder: Path) -> list:
    return [folder / n for n in OLD + CACHES if (folder / n).exists()]


def read(folder: Path, posters: Path) -> dict:
    """What the old files say, matching titles the way the old version did. A damaged file stops the conversion."""
    none = folder / "_no_backups"
    library, meta, groups, dups = (load_precious(folder / name, none, {}) for name in OLD)
    items = sorted(library.get("items", []), key=sort_key)
    listed = set(items)
    keys = {norm_key(l): l for l in items}
    by_old = {old_key(l): l for l in list(meta) + items}

    def title(label):
        return label if label in listed else keys.get(norm_key(label)) or by_old.get(old_key(label), label)

    def sid(stored):
        return "|".join(sorted(norm_key(by_old[part]) if part in by_old else part for part in stored.split("|")))

    files = {old_key(p.stem): p.name for p in posters.iterdir() if p.suffix.lower() in IMG_EXT} if posters.is_dir() else {}
    found = {}
    for label in items:
        name = files.get(old_key(label)) or files.get(old_key(safe_filename(label)))
        if name:
            found[norm_key(label)] = name
    decisions = empty_decisions()
    decisions["separate"] = [sid(s) for s in dups.get("separate", [])]
    decisions["manual"] = [[title(l) for l in g] for g in dups.get("manual", [])]
    decisions["apart"] = [{"set": sid(r["set"]), "apart": [title(l) for l in r["apart"]]} for r in dups.get("apart", [])]
    spelled = {}
    for single, albums in dups.get("singles", {}).items():
        single = title(single)
        linked = decisions["singles"].setdefault(spelled.setdefault(norm_key(single), single), [])
        linked += [a for a in map(title, albums) if a not in linked]
    decisions["not_single"] = [title(l) for l in dups.get("not_single", [])]
    return {"items": items, "favs": {norm_key(title(l)) for l in library.get("favorites", [])},
            "hidden": {norm_key(title(l)) for l in library.get("hidden", [])}, "removed": list({norm_key(l): l for l in library.get("removed", [])}.values()),
            "by_label": meta, "posters": found, "ids": {},
            "marks": {field: [title(l) for l in dups.get(field, [])] for _, field in MARKS},
            "groups": {name: list(dict.fromkeys(title(l) for l in members)) for name, members in groups.items()}, "decisions": decisions}


def summary(model: dict) -> dict:
    """Everything a model says, in a form two of them can be compared in."""
    keys = {norm_key(l) for l in model["items"]}
    listed = lambda labels: [norm_key(l) for l in labels]
    d = model["decisions"]
    return {"items": list(model["items"]), "favs": model["favs"] & keys, "hidden": model["hidden"] & keys,
            "removed": sorted(model["removed"]), "details": model["by_label"],
            "marks": {field: sorted(set(listed(labels))) for field, labels in model["marks"].items()},
            "groups": [[name, listed(members)] for name, members in model["groups"].items()],
            "separate": d["separate"], "manual": [listed(g) for g in d["manual"]],
            "apart": [[r["set"], listed(r["apart"])] for r in d["apart"]],
            "singles": [[norm_key(s), listed(a)] for s, a in d["singles"].items()], "not_single": listed(d["not_single"])}


def put_away(folder: Path, cache: Path, backup: Path) -> Path:
    """Move the old files out of the way: the data into a backup folder, the caches to their new place."""
    target = backup / folder.name
    for path in leftovers(folder):
        dest = target / path.name
        if path.name in CACHES and not (cache / path.name).exists():
            dest = cache / path.name
        elif dest.exists():
            dest = target / f"{path.stem}.{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.replace(dest)
        except OSError:
            continue
    return target
