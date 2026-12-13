"""Select the installation layout before Django opens a SQLite connection."""

import os

STORES = ("repos", "spaces", "hybrid", "staging")


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def initialize(legacy, database, *, upgrade):
    data = legacy.parent
    for name in STORES:
        root = data / name
        if root.is_symlink():
            raise RuntimeError("Storage directories must be local and independent.")
        root.mkdir(mode=0o700, exist_ok=True)
        if root.stat().st_dev != data.stat().st_dev:
            raise RuntimeError("Use one filesystem for all stores.")

    database.parent.mkdir(mode=0o700)
    sync(data)
    if upgrade:
        legacy.rename(database)
    else:
        database.touch(mode=0o600, exist_ok=False)
    sync(database)
    sync(database.parent)
    # Older releases must fail to open this path, even on a fresh install.
    legacy.mkdir(mode=0o700)
    sync(data)
    marker = database.parent / "ready"
    marker.touch(mode=0o600, exist_ok=False)
    sync(marker)
    sync(database.parent)


def hybrid_enabled(legacy, database):
    directory = database.parent
    if not os.path.lexists(directory) and not os.path.lexists(legacy):
        # A missing database beside retained work is not a new installation.
        if any(
            os.path.lexists(str(legacy) + suffix) for suffix in ("-wal", "-shm", "-journal")
        ) or any(
            root.is_symlink() or (root.exists() and any(root.iterdir()))
            for root in (legacy.parent / name for name in STORES)
        ):
            raise RuntimeError("Missing database. Restore the complete offline backup.")
        initialize(legacy, database, upgrade=False)
    if not os.path.lexists(directory) and legacy.is_file() and not legacy.is_symlink():
        return False
    marker = directory / "ready"
    if (
        directory.is_symlink()
        or not database.is_file()
        or database.is_symlink()
        or not legacy.is_dir()
        or legacy.is_symlink()
        or not marker.is_file()
        or marker.is_symlink()
    ):
        raise RuntimeError(
            "Incomplete Hybrid installation. Restore the offline backup before starting."
        )
    return True
