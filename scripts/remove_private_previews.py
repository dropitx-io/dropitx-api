"""Remove the stored public previews of shares that are private today (NEX-157).

One-off, hand-run against a live environment. Wired into nothing: no startup
hook, no timer, no deploy step, and no import from app/.

    python scripts/remove_private_previews.py            # dry run (default)
    python scripts/remove_private_previews.py --apply    # remove for real

The dry run lists the preview keys it would remove and removes nothing.
--apply removes each key; the first storage error stops the run (a failing
sweep must not half-delete across an outage), and it is safe to re-run.
Only the derived public/thumbnails/*_thumb.jpg objects go; the shares' own
objects stay, so a wrong removal is recoverable by re-upload.
"""

from __future__ import annotations

import argparse
import sys

from core.supabase import get_admin_client
from core.thumbnail import thumbnail_key


def plan_removals(table) -> list[str]:
    """The preview keys of every private share that has a stored path."""
    rows = table.select("id, storage_path").eq("is_private", True).execute().data or []
    keys = [
        thumbnail_key(row["storage_path"])
        for row in rows
        if row.get("storage_path")
    ]
    return list(dict.fromkeys(keys))


def apply_removals(table, storage) -> int:
    """Remove the planned previews; the first storage error stops the run."""
    keys = plan_removals(table)
    for key in keys:
        try:
            storage.remove([key])
        except Exception as exc:
            print(f"storage error at {key}: stopping the run here", file=sys.stderr)
            raise SystemExit(2) from exc
    return len(keys)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Remove the stored public previews of private shares (NEX-157).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="remove for real (default: dry run, removes nothing)",
    )
    args = parser.parse_args(argv)

    client = get_admin_client()
    table = client.table("shares")
    storage = client.storage.from_("html-files")

    keys = plan_removals(table)
    print(f"{len(keys)} preview(s) on private shares")
    for key in keys:
        print(f"  {key}")
    if not args.apply:
        print("dry run: nothing removed (pass --apply)")
        return 0
    removed = apply_removals(table, storage)
    print(f"removed {removed} preview(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
