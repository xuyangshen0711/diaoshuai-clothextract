#!/usr/bin/env python3
"""Backfill exact hashes of external gallery originals. Existing records and photos are preserved."""
import argparse
import json
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true", help="Show coverage without opening images")
    parser.add_argument("--limit", type=int, help="Maximum pending originals to inspect in this run")
    parser.add_argument("--after", default="", help="Continue a bounded run after this record ID")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src import catalog, external_image_index

    if args.status:
        with catalog.read_database() as conn:
            total = conn.execute("SELECT COUNT(*) FROM external_image_digests").fetchone()[0]
            pending = external_image_index.pending_count(conn)
        print(json.dumps({"total": total, "indexed": total - pending, "pending": pending}))
        return 0
    result = external_image_index.backfill(limit=args.limit, after=args.after)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
