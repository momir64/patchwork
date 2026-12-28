"""Window preferences and group colors (data/ui.json). Each change is applied to the file as it is now, so a change made
elsewhere (an import) is not overwritten."""
import shutil
import time

from .config import BACKUP_DIR, DATA_DIR
from .jsonstore import DataError, backup, load_precious, locked, warnings, write_json

PATH = DATA_DIR / "ui.json"


@locked
def load() -> dict:
    try:
        return load_precious(PATH, BACKUP_DIR, {})
    except DataError:
        aside = PATH.with_name(f"{PATH.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.move(str(PATH), str(aside))
        warnings.append(f"ui.json was damaged, so window settings and group colors start over. The damaged file is kept as {aside.name}.")
        return {}


@locked
def set_value(key, value):
    prefs = load()
    prefs[key] = value
    backup(PATH, BACKUP_DIR)
    write_json(PATH, prefs)
