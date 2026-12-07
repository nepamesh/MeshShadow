"""One-off: copy a bloated MeshPropagation database into a fresh, compact file.

Older versions stored dead-zone cells as numpy BLOBs, so zone matching never
worked and `dead_zone_cells` grew by ~100k rows per coverage run (hundreds of
millions of rows, tens of GB). This copies every table except that one into a
new database, keeps only active dead zones (plus inactive ones from the last
`--keep-inactive-days`), drops coverage_grid cells left over from older,
larger grids, and turns on incremental auto-vacuum so hourly maintenance can
hand freed pages back to the filesystem from then on.

The source is opened read-only and never modified. Usage, with the app stopped:

    python tools/compact_db.py /app/data/meshprop.db /app/data/meshprop.compact.db

then move the old meshprop.db (and its -wal/-shm) aside, and rename the
compact file to meshprop.db.
"""

import argparse
import os
import sqlite3
import sys
import time

SKIP_TABLES = {"dead_zone_cells", "sqlite_sequence"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--keep-inactive-days", type=int, default=7)
    args = ap.parse_args()

    if os.path.exists(args.dst):
        sys.exit(f"{args.dst} already exists; refusing to overwrite it")

    t0 = time.time()
    src = sqlite3.connect(f"file:{args.src}?mode=ro", uri=True)
    dst = sqlite3.connect(args.dst)
    dst.execute("PRAGMA auto_vacuum=INCREMENTAL")  # must precede the first table
    dst.execute("PRAGMA journal_mode=WAL")
    dst.execute("PRAGMA synchronous=OFF")  # a fresh file: if this crashes, just rerun
    dst.execute("ATTACH DATABASE ? AS src", (f"file:{args.src}?mode=ro",))

    objects = src.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'").fetchall()
    tables = [o for o in objects if o[0] == "table" and o[1] not in SKIP_TABLES]
    others = [o for o in objects if o[0] != "table" and o[2] not in SKIP_TABLES]

    meta = src.execute("SELECT rows, cols FROM grid_metadata WHERE id = 1").fetchone()
    inactive_cutoff = int(time.time()) - args.keep_inactive_days * 86400
    filters = {
        "dead_zones": ("WHERE active = 1 OR last_updated >= ?", (inactive_cutoff,)),
    }
    if meta:
        filters["coverage_grid"] = ("WHERE grid_row < ? AND grid_col < ?", (meta[0], meta[1]))

    with dst:
        for _, name, _, sql in tables:
            dst.execute(sql)
            where, params = filters.get(name, ("", ()))
            cols = ", ".join(f'"{r[1]}"' for r in src.execute(f'PRAGMA table_info("{name}")'))
            n = dst.execute(
                f'INSERT INTO main."{name}" ({cols}) SELECT {cols} FROM src."{name}" {where}',
                params).rowcount
            print(f"  {name}: {n} rows ({time.time() - t0:.0f}s)", flush=True)

        # Carry AUTOINCREMENT counters over, so ids keep increasing.
        has_seq = src.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone()
        if has_seq:
            for name, seq in src.execute("SELECT name, seq FROM sqlite_sequence"):
                if name in SKIP_TABLES:
                    continue
                if dst.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (seq, name)).rowcount == 0:
                    dst.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (name, seq))

        for _, name, _, sql in others:  # indexes (and any triggers/views) after the data
            dst.execute(sql)
        print(f"  indexes built ({time.time() - t0:.0f}s)", flush=True)

    dst.execute("DETACH DATABASE src")
    ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
    dst.execute("PRAGMA optimize")
    dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.close()
    src.close()

    size_mb = os.path.getsize(args.dst) / 1048576
    print(f"integrity_check: {ok}; wrote {size_mb:.1f} MB in {time.time() - t0:.0f}s")
    if ok != "ok":
        sys.exit(1)


if __name__ == "__main__":
    main()
