"""Custom groups ("Sci-fi", "Metal", "Horror night").

A group belongs to exactly one category (shows, movies or albums). The groups of a category are part of its library
({name: [titles]} in memory, ids in data/<kind>/curation.json).
"""
from .jsonstore import locked
from .library import Library
from .names import sort_key


class Groups:
    """A view of the libraries' groups; every change made here is saved at once."""

    def refresh(self):
        pass                                                    # the libraries notice themselves when their files change

    def _load(self, kind) -> dict:
        return Library.open(kind).groups

    def _replace(self, kind, groups):
        Library.open(kind).groups = groups

    def _save(self, kind):
        Library.open(kind).save_curation()                      # the order of the file is the order you arranged

    def names(self, kind):
        return list(self._load(kind))

    def exists(self, kind, name):
        return name in self._load(kind)

    def members(self, kind, name):
        return list(self._load(kind).get(name, []))

    @locked
    def add(self, kind, name, labels):
        """Creates the group if needed. Returns how many titles were actually added."""
        d = self._load(kind)
        cur = set(d.get(name, []))
        new = cur | set(labels)
        d[name] = sorted(new, key=sort_key)
        self._save(kind)
        return len(new) - len(cur)

    @locked
    def remove_items(self, kind, name, labels):
        d = self._load(kind)
        d[name] = sorted(set(d.get(name, [])) - set(labels), key=sort_key)
        self._save(kind)

    @locked
    def delete(self, kind, name):
        self._load(kind).pop(name, None)
        self._save(kind)

    @locked
    def rename(self, kind, old, new):
        d = self._load(kind)
        if new in d or old not in d:
            return False
        self._replace(kind, {(new if n == old else n): m for n, m in d.items()})     # keeps its place in the order
        self._save(kind)
        return True

    @locked
    def move(self, kind, name, target, after=False):
        """Put `name` right before (or after) the group `target`."""
        d = self._load(kind)
        if name == target or name not in d or target not in d:
            return
        order = [n for n in d if n != name]
        order.insert(order.index(target) + (1 if after else 0), name)
        self._replace(kind, {n: d[n] for n in order})
        self._save(kind)

    def groups_of(self, kind, label):
        return [n for n, members in self._load(kind).items() if label in set(members)]

    @locked
    def replace_member(self, kind, old, new):
        """An item was renamed: keep it in all its groups."""
        for n in self.groups_of(kind, old):
            self.remove_items(kind, n, [old])
            self.add(kind, n, [new])

    @locked
    def remove_member(self, kind, label):
        """An item was deleted: drop it from every group of its category."""
        for n in self.groups_of(kind, label):
            self.remove_items(kind, n, [label])
