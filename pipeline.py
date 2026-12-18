import json
import re
import time
import anthropic
from config import ANTHROPIC_API_KEY, CATEGORIES
import db

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0)

MODEL = "claude-haiku-4-5-20251001"
BATCH_SIZE = 50
BATCH_DELAY_SEC = 2

# New headlines are matched against stories that got coverage in this window, so a
# story reported by NPR at 8am and the BBC at noon counts as one story with two outlets.
STORY_LOOKBACK_HOURS = 24
MAX_EXISTING_STORIES = 150

TAG_KINDS = {"person", "organization", "place"}

SYSTEM_PROMPT = f"""You are a news editor. You get a list of EXISTING stories (each with an id like S123) and a numbered list of NEW headlines from multiple outlets. You must:
1. Group the new headlines that cover the same underlying story
2. If a group is about one of the existing stories, attach it to that story instead of creating a new one
3. For each NEW story, assign exactly one category from this list: {', '.join(CATEGORIES)}, and write a 1-2 sentence neutral summary
4. For every group, list the key entities (people, organizations, places) and 1-3 short topic tags

Rules:
- Every new headline index must appear in exactly one group
- Only attach to an existing story if it is clearly the same event or development, not just the same broad subject
- A headline with no match can be its own single-item group
- Entity names: use the common full English name ("Donald Trump", "European Union", "United States"), not abbreviations or surnames alone
- Topic tags: lowercase, 1-3 words, general enough to recur across stories ("inflation", "ceasefire talks", "ai regulation")
- Return ONLY valid JSON — no markdown, no explanation
- The exception is ONN - leave as is

Output format — a JSON array where each element is:
{{
  "indices": [list of new headline indices in this group],
  "story": "S123" if this group belongs to that existing story, otherwise null,
  "category": "one of the allowed categories (new stories only)",
  "summary": "1-2 sentence neutral summary (new stories only)",
  "entities": [{{"name": "...", "type": "person" | "organization" | "place"}}],
  "topics": ["..."]
}}"""

TAG_SYSTEM_PROMPT = """You tag news stories for analysis. For each story, list the key entities (people, organizations, places) and 1-3 short topic tags.

Rules:
- Entity names: use the common full English name ("Donald Trump", "European Union", "United States"), not abbreviations or surnames alone
- Topic tags: lowercase, 1-3 words, general enough to recur across stories ("inflation", "ceasefire talks", "ai regulation")
- Return ONLY valid JSON — no markdown, no explanation

Output format — a JSON array where each element is:
{"story": "S123", "entities": [{"name": "...", "type": "person" | "organization" | "place"}], "topics": ["..."]}"""


def _parse_llm_response(text: str) -> list:
    """Strip markdown fences if present, then parse JSON."""
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```")
        # parts[1] is the content between first pair of fences
        text = parts[1].lstrip("json").strip()
    return json.loads(text)


def _ask(system: str, user: str) -> list | None:
    try:
        response = client.messages.create(
            model=MODEL,
            max_tokens=8192,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
    except Exception as e:
        print(f"[pipeline] LLM error: {e}")
        return None
    text = next((b.text for b in response.content if b.type == "text"), "")
    if response.stop_reason == "max_tokens":
        print("[pipeline] Response hit max_tokens; output is incomplete")
    try:
        data = _parse_llm_response(text)
    except json.JSONDecodeError as e:
        print(f"[pipeline] JSON parse error: {e}")
        print(f"[pipeline] Raw response: {text[:500]}")
        return None
    return data if isinstance(data, list) else None


def _story_id(value) -> int | None:
    """'S123', 123, or '123' → 123; anything else → None."""
    if value is None or isinstance(value, bool):
        return None
    m = re.fullmatch(r"\s*S?(\d+)\s*", str(value), re.I)
    return int(m.group(1)) if m else None


def _clean_tags(item: dict) -> list[tuple[str, str]]:
    """Pull (kind, name) pairs out of an LLM item, normalised and de-duplicated."""
    tags = set()
    for e in item.get("entities") or []:
        if not isinstance(e, dict):
            continue
        name = " ".join(str(e.get("name", "")).split())
        kind = str(e.get("type", "")).strip().lower()
        if name and kind in TAG_KINDS and len(name) <= 80:
            tags.add((kind, name))
    for t in item.get("topics") or []:
        topic = " ".join(str(t).split()).lower()
        if topic and len(topic) <= 40:
            tags.add(("topic", topic))
    return sorted(tags)


def _outlets(story: dict) -> list:
    o = story.get("outlets") or "[]"
    return json.loads(o) if isinstance(o, str) else list(o)


def _process_batch(batch: list[dict]) -> tuple[list[int], list[int]]:
    """Send one batch of articles to the LLM. Returns (new cluster IDs, updated cluster IDs)."""
    existing = db.get_active_stories(STORY_LOOKBACK_HOURS, MAX_EXISTING_STORIES)
    existing_by_id = {s["id"]: s for s in existing}

    stories_block = "\n".join(
        f"S{s['id']}. [{s['category']}] {s['summary']}" for s in existing
    ) or "(none)"
    headlines_block = "\n".join(
        f"{i}. [{a['source']}] {a['title']}"
        for i, a in enumerate(batch)
    )
    clusters_data = _ask(SYSTEM_PROMPT,
        f"EXISTING stories:\n{stories_block}\n\nNEW headlines:\n{headlines_block}")
    if clusters_data is None:
        return [], []

    new_ids, updated_ids = [], []
    for c in clusters_data:
        if not isinstance(c, dict):
            continue
        indices = c.get("indices", [])
        matched = [batch[i] for i in indices if isinstance(i, int) and 0 <= i < len(batch)]
        if not matched:
            continue
        article_ids = [a["id"] for a in matched]
        tags = _clean_tags(c)

        story_id = _story_id(c.get("story"))
        if story_id in existing_by_id:
            story = existing_by_id[story_id]
            outlets = sorted(set(_outlets(story)) | {a["source"] for a in matched})
            db.add_articles_to_cluster(story_id, article_ids, outlets)
            db.add_cluster_tags(story_id, tags)
            story["outlets"] = outlets  # keep in sync if another group joins it too
            updated_ids.append(story_id)
            continue

        category = c.get("category")
        if category not in CATEGORIES:
            category = "Other"
        summary = (c.get("summary") or "").strip() or matched[0]["title"]
        cid = db.insert_cluster(
            summary=summary,
            category=category,
            outlets=sorted({a["source"] for a in matched}),
            article_ids=article_ids,
        )
        db.add_cluster_tags(cid, tags)
        new_ids.append(cid)
    return new_ids, updated_ids


def process_articles(articles: list[dict]) -> list[int]:
    """
    Split articles into batches, run each through the LLM pipeline.
    Pauses between batches to respect rate limits.
    Returns the IDs of stories created or updated.
    """
    if not articles:
        return []

    new_total, updated_total = [], set()
    batches = [articles[i:i + BATCH_SIZE] for i in range(0, len(articles), BATCH_SIZE)]

    for n, batch in enumerate(batches):
        print(f"[pipeline] Batch {n + 1}/{len(batches)} ({len(batch)} articles)...")
        new_ids, updated_ids = _process_batch(batch)
        new_total.extend(new_ids)
        updated_total.update(updated_ids)
        if n < len(batches) - 1:
            time.sleep(BATCH_DELAY_SEC)

    print(f"[pipeline] {len(articles)} articles → {len(new_total)} new stories, "
          f"{len(updated_total)} existing stories gained coverage")
    return new_total + sorted(updated_total)


def tag_stories(stories: list[dict]) -> int:
    """Backfill tags for stories made before tagging existed.
    stories: dicts with id, summary, titles. Returns how many stories got tags."""
    block = "\n".join(
        f"S{s['id']}. {s['summary']}\n   Headlines: {s.get('titles') or ''}" for s in stories
    )
    data = _ask(TAG_SYSTEM_PROMPT, f"Tag these stories:\n\n{block}")
    if data is None:
        return 0
    wanted = {s["id"] for s in stories}
    tagged = 0
    for item in data:
        if not isinstance(item, dict):
            continue
        sid = _story_id(item.get("story"))
        tags = _clean_tags(item)
        if sid in wanted and tags:
            db.add_cluster_tags(sid, tags)
            tagged += 1
    return tagged
