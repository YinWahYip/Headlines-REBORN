"""Tag stories collected before the bot started tagging people, places, and topics.

Sends each untagged story's summary and headlines to Claude (the same model the bot
uses) and saves the tags. This costs API credits, so it shows how many stories it
will tag and asks before starting.

    python analysis/backfill_tags.py --days 30
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
import pipeline  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=30, help="tag stories from the last N days (default 30)")
    parser.add_argument("--limit", type=int, default=2000, help="most stories to tag in one run")
    parser.add_argument("--batch", type=int, default=40, help="stories per request")
    parser.add_argument("--yes", action="store_true", help="don't ask before starting")
    args = parser.parse_args()

    db.init_db()  # makes sure the tags table exists
    stories = db.get_untagged_clusters(args.days, args.limit)
    if not stories:
        print("Nothing to tag.")
        return
    batches = [stories[i:i + args.batch] for i in range(0, len(stories), args.batch)]
    print(f"{len(stories)} untagged stories from the last {args.days} days → {len(batches)} requests to {pipeline.MODEL}")
    if not args.yes and input("Continue? [y/N] ").strip().lower() != "y":
        return

    tagged = 0
    for n, batch in enumerate(batches, 1):
        tagged += pipeline.tag_stories(batch)
        print(f"  {n}/{len(batches)} — {tagged} stories tagged so far")
        if n < len(batches):
            time.sleep(pipeline.BATCH_DELAY_SEC)
    print(f"Done: {tagged} of {len(stories)} stories tagged.")


if __name__ == "__main__":
    main()
