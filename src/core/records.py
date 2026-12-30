"""How a library is stored (data/<kind>/):

    items.json     {"version": 2, "items": {id: record}, "removed": [...], "retired": {id: title}}
                   record = {"label", "favorite", "hidden", "hidden_by": ["duplicate" / "single"], "poster", "meta": {...}}
                   "unlisted" marks details that are kept for a title which is not in the list.
    curation.json  {"version": 2, "groups": {name: [id]}, "decisions": {...ids}, "names": {id: title}}
                   In a set, "=key" stands for a title that is not known any more.

Every title gets an id the first time it is stored and keeps it, also when it is renamed or removed and added again, so groups
and duplicate decisions stay attached to it. In memory everything is still addressed by title; ids exist in the files.
"""
import secrets

from .names import norm_key

VERSION = 2
MARKS = (("duplicate", "hidden"), ("single", "single_hidden"))       # "hidden_by" name -> list in the decisions


def set_id(labels) -> str:
    return "|".join(sorted(norm_key(l) for l in labels))


def empty_decisions() -> dict:
    return {"separate": [], "hidden": [], "manual": [], "apart": [], "singles": {}, "single_hidden": [], "not_single": []}


def copy_decisions(d) -> dict:
    return {"separate": list(d.get("separate", [])), "hidden": list(d.get("hidden", [])), "manual": [list(g) for g in d.get("manual", [])],
            "apart": [{"set": r["set"], "apart": list(r["apart"])} for r in d.get("apart", [])],
            "singles": {k: list(v) for k, v in d.get("singles", {}).items()},
            "single_hidden": list(d.get("single_hidden", [])), "not_single": list(d.get("not_single", []))}


def _newer(data) -> bool:
    """A later format is for the caller to refuse: it must not count as damaged (and be replaced by an older backup)."""
    return isinstance(data, dict) and isinstance(data.get("version"), int) and data["version"] > VERSION


def _titles(value) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _lists(value) -> bool:
    return isinstance(value, list) and all(_titles(x) for x in value)


def valid_items(data) -> bool:
    if _newer(data):
        return True
    if not (isinstance(data, dict) and isinstance(data.get("version"), int) and isinstance(data.get("items"), dict)):
        return False
    spare = data.get("spare_meta", {})
    return (isinstance(data.get("retired", {}), dict) and _titles(data.get("removed", [])) and isinstance(spare, dict)
            and all(isinstance(m, dict) for m in spare.values())
            and all(isinstance(e, dict) and isinstance(e.get("label"), str) and isinstance(e.get("meta", {}), dict)
                    and _titles(e.get("hidden_by", [])) for e in data["items"].values()))


def valid_curation(data) -> bool:
    if _newer(data):
        return True
    if not (isinstance(data, dict) and isinstance(data.get("version"), int) and isinstance(data.get("groups"), dict)):
        return False
    d, names = data.get("decisions", {}), data.get("names", {})
    if not (isinstance(d, dict) and isinstance(names, dict) and all(isinstance(n, str) for n in names.values())):
        return False
    apart, singles = d.get("apart", []), d.get("singles", {})
    return (all(_titles(members) for members in data["groups"].values()) and _lists(d.get("separate", [])) and _lists(d.get("manual", []))
            and _titles(d.get("not_single", [])) and isinstance(singles, dict) and all(_titles(a) for a in singles.values())
            and isinstance(apart, list) and all(isinstance(r, dict) and _titles(r.get("set")) and _titles(r.get("apart")) for r in apart))


def ref(ids: dict, label: str) -> str:
    """The id of a title (ids: {key: [id, title]}), made up the first time."""
    key = norm_key(label)
    if key not in ids:
        ids[key] = [secrets.token_hex(6), label]
    return ids[key][0]


def items_document(items, favs, hidden, removed, by_label, index, decisions, posters, ids) -> dict:
    """`index` says which entry of `by_label` belongs to a key, `posters` is {title: file name}."""
    marks = {}
    for mark, field in MARKS:
        for label in decisions[field]:
            marks.setdefault(norm_key(label), (label, []))[1].append(mark)
    records, written = {}, set()

    def record(label, listed):
        key = norm_key(label)
        if key in written:                                 # two listed titles that only differ in punctuation
            ident = secrets.token_hex(6)
        else:
            ident = ref(ids, label)
            if listed:
                ids[key][1] = label
        written.add(key)
        entry = {"label": label}
        if not listed:
            entry["unlisted"] = True
        elif key in favs:
            entry["favorite"] = True
        if listed and key in hidden:
            entry["hidden"] = True
        if key in marks:
            entry["hidden_by"] = sorted(set(marks[key][1]))
        if label in posters:
            entry["poster"] = posters[label]
        source = index.get(key)
        if source in by_label:
            entry["meta"] = by_label[source]
            if source != label:
                entry["meta_as"] = source
        records[ident] = entry

    for label in items:
        record(label, True)
    for key, label in index.items():
        if key not in written and label in by_label:
            record(label, False)
    for key, (label, _) in marks.items():
        if key not in written:
            record(label, False)
    spare = {l: m for l, m in by_label.items() if index.get(norm_key(l)) != l}
    document = {"version": VERSION, "items": records, "removed": sorted(removed),
                "retired": {ident: label for ident, label in ids.values() if ident not in records}}
    if spare:
        document["spare_meta"] = spare
    return document


def read_items(document) -> dict:
    out = {"items": [], "favs": set(), "hidden": set(), "removed": list(document.get("removed", [])),
           "by_label": dict(document.get("spare_meta", {})),
           "posters": {}, "ids": {}, "marks": {field: [] for _, field in MARKS}}
    records = sorted(document["items"].items(), key=lambda kv: bool(kv[1].get("unlisted")))     # listed titles claim their key first
    for ident, entry in records:
        label = entry["label"]
        key = norm_key(label)
        out["ids"].setdefault(key, [ident, label])
        if not entry.get("unlisted"):
            out["items"].append(label)
            if entry.get("favorite"):
                out["favs"].add(key)
        if entry.get("hidden"):
            out["hidden"].add(key)
        for mark, field in MARKS:
            if mark in entry.get("hidden_by", ()):
                out["marks"][field].append(label)
        if entry.get("poster"):
            out["posters"][key] = entry["poster"]
        if "meta" in entry:
            out["by_label"][entry.get("meta_as", label)] = entry["meta"]
    for ident, label in document.get("retired", {}).items():
        out["ids"].setdefault(norm_key(label), [ident, label])
    return out


def curation_document(groups, decisions, ids) -> dict:
    names = {}

    def of(label):
        ident = ref(ids, label)
        names[ident] = ids[norm_key(label)][1]
        return ident

    def of_key(key):
        if key not in ids:
            return "=" + key
        ident, label = ids[key]
        names[ident] = label
        return ident

    def of_set(sid):
        return [of_key(k) for k in sid.split("|")]

    return {"version": VERSION,
            "groups": {name: [of(l) for l in members] for name, members in groups.items()},
            "decisions": {"separate": [of_set(s) for s in decisions["separate"]],
                          "manual": [[of(l) for l in g] for g in decisions["manual"]],
                          "apart": [{"set": of_set(r["set"]), "apart": [of(l) for l in r["apart"]]} for r in decisions["apart"]],
                          "singles": {of(s): [of(a) for a in albums] for s, albums in decisions["singles"].items()},
                          "not_single": [of(l) for l in decisions["not_single"]]},
            "names": names}


def read_curation(document, ids) -> tuple:
    """(groups, decisions without the hidden lists). Adds ids that items.json does not know (it can be an older backup)."""
    names = document.get("names", {})
    for ident, label in names.items():
        ids.setdefault(norm_key(label), [ident, label])
    current = {ident: label for ident, label in ids.values()}

    def title(ident):
        return current.get(ident) or names.get(ident)

    def titles(idents):
        return [t for t in map(title, idents) if t is not None]

    def set_of(parts):
        known = [(p, p[1:] if p.startswith("=") else title(p)) for p in parts]
        return "|".join(sorted(t if p.startswith("=") else norm_key(t) for p, t in known if t is not None))

    stored, decisions = document.get("decisions", {}), empty_decisions()
    decisions["separate"] = [set_of(s) for s in stored.get("separate", [])]
    decisions["manual"] = [titles(g) for g in stored.get("manual", [])]
    decisions["apart"] = [{"set": set_of(r["set"]), "apart": titles(r["apart"])} for r in stored.get("apart", [])]
    decisions["singles"] = {title(s): titles(a) for s, a in stored.get("singles", {}).items() if title(s) is not None}
    decisions["not_single"] = titles(stored.get("not_single", []))
    return {name: titles(members) for name, members in document["groups"].items()}, decisions
