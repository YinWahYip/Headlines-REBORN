import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import feedparser

EST = ZoneInfo("America/New_York")

import discord
from discord import app_commands
from discord.ext import commands, tasks

import db
import digest_schedule as sched
import fetcher
import pipeline
from config import DISCORD_TOKEN, FETCH_INTERVAL_MINUTES, CATEGORIES, FEEDS

# ── Bot setup ─────────────────────────────────────────────────────────────────

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

last_fetched_at: datetime | None = None


# ── Formatting ────────────────────────────────────────────────────────────────

CATEGORY_COLORS = {
    "International Politics": 0x3498db,
    "US Politics":            0xe74c3c,
    "China":                  0xe67e22,
    "Middle East":            0x9b59b6,
    "Economics":              0x2ecc71,
    "Technology":             0x1abc9c,
    "Science":                0x0099ff,
    "Climate":                0x27ae60,
    "Sports":                 0xf39c12,
    "Other":                  0x95a5a6,
}




# Discord limits: a field value may be at most 1,024 characters, and all embeds in one
# message together at most 6,000. Going over either rejects the whole message.
EMBED_FIELD_LIMIT = 1024
MESSAGE_EMBED_BUDGET = 5800  # a little under 6,000 for headroom
MAX_EMBEDS_PER_MESSAGE = 10


def _links_field(articles: list) -> str | None:
    """One link per outlet, joined, kept under Discord's field limit; any that don't
    fit become "+N more". (Reuters links via Google News run ~300 characters each.)"""
    seen, links = set(), []
    for a in articles:
        if a["source"] not in seen:
            seen.add(a["source"])
            links.append(f"[{a['source']}]({a['url']})")
    reserve = len("  ·  +99 more")
    parts = []
    for link in links:
        if len("  ·  ".join(parts + [link])) + reserve > EMBED_FIELD_LIMIT:
            break
        parts.append(link)
    value = "  ·  ".join(parts)
    if len(parts) < len(links):
        value += ("  ·  " if value else "") + f"+{len(links) - len(parts)} more"
    return value or None


def make_embed(cluster: dict) -> discord.Embed:
    outlets = json.loads(cluster["outlets"]) if isinstance(cluster["outlets"], str) else cluster["outlets"]
    color = CATEGORY_COLORS.get(cluster["category"], 0x95a5a6)

    # Weight indicator — more outlets = more prominent label
    n = len(outlets)
    if n >= 4:
        weight = f"{n} sources"
    elif n >= 2:
        weight = f"{n} sources"
    else:
        weight = None

    author = cluster["category"].upper()
    if weight:
        author = f"{author}  ·  {weight}"

    embed = discord.Embed(description=cluster["summary"], color=color)
    embed.set_author(name=author)

    # Add per-source article links
    links = _links_field(db.get_cluster_articles(cluster["id"]))
    if links:
        embed.add_field(name="Read more", value=links, inline=False)

    # Timestamp: when the cluster was processed
    created_at = cluster.get("created_at")
    footer_parts = ["  ·  ".join(outlets)]
    if created_at:
        try:
            dt = datetime.fromisoformat(created_at).replace(tzinfo=timezone.utc).astimezone(EST)
            footer_parts.append(dt.strftime("Pulled %b %d %I:%M %p ET"))
        except ValueError:
            pass
    embed.set_footer(text="  ·  ".join(footer_parts))
    return embed


def apply_filters(clusters: list, sub: dict) -> list:
    """Apply category blacklist, category whitelist (focus), source filter, and per-category cap."""
    blacklist = json.loads(sub.get("blacklist") or "[]")
    whitelist = json.loads(sub.get("categories") or "[]")
    allowed_sources = json.loads(sub.get("sources") or "[]")
    category_cap = sub.get("category_cap") or 3

    result = clusters
    if blacklist:
        result = [c for c in result if c["category"] not in blacklist]
    if whitelist:
        result = [c for c in result if c["category"] in whitelist]
    if allowed_sources:
        def has_allowed_source(c):
            outlets = json.loads(c["outlets"]) if isinstance(c["outlets"], str) else c["outlets"]
            return any(o in allowed_sources for o in outlets)
        result = [c for c in result if has_allowed_source(c)]

    # Cap stories per category for variety
    seen: dict[str, int] = {}
    capped = []
    for c in result:
        cat = c["category"]
        seen[cat] = seen.get(cat, 0) + 1
        if seen[cat] <= category_cap:
            capped.append(c)
    return capped


def pack_embeds(items: list) -> list[list]:
    """Group (cluster, embed) pairs into messages that fit Discord's limits:
    at most 10 embeds and MESSAGE_EMBED_BUDGET characters of embeds per message."""
    batches, current, size = [], [], 0
    for item in items:
        n = len(item[1])
        if current and (len(current) == MAX_EMBEDS_PER_MESSAGE or size + n > MESSAGE_EMBED_BUDGET):
            batches.append(current)
            current, size = [], 0
        current.append(item)
        size += n
    if current:
        batches.append(current)
    return batches


async def send_clusters(channel: discord.TextChannel, clusters: list, header: str = None) -> list:
    """Send clusters as embeds, split across as many messages as Discord's size limits
    need. The header rides in the first message, so a rejected message never leaves a
    lone header behind. Returns the clusters actually delivered; raises only if
    nothing could be delivered."""
    if not clusters:
        await channel.send("No new stories right now.")
        return []
    batches = pack_embeds([(c, make_embed(c)) for c in clusters])
    sent = []
    for i, batch in enumerate(batches):
        content = f"**{header}**" if header and i == 0 else None
        try:
            await channel.send(content=content, embeds=[e for _, e in batch])
        except discord.HTTPException as e:
            if not sent:
                raise
            print(f"[send] stopped after {len(sent)} of {len(clusters)} stories: {e}")
            break
        sent.extend(c for c, _ in batch)
    return sent


# ── Lifecycle ─────────────────────────────────────────────────────────────────

# @bot.event
# async def on_ready():
#     db.init_db()
#     await bot.tree.sync()
#     fetch_loop.start()
#     digest_loop.start()
#     print(f"[bot] Ready as {bot.user} — fetch every {FETCH_INTERVAL_MINUTES}min, digest check every hour")
@bot.event
async def on_ready():
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, db.init_db)
    # Sync per-guild for instant propagation
    for guild in bot.guilds:
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
    # Clear stale global commands from Discord (doesn't affect local tree)
    await bot.http.bulk_upsert_global_commands(bot.application_id, [])
    fetch_loop.start()
    digest_loop.start()
    print(f"[bot] Ready as {bot.user} — fetch every {FETCH_INTERVAL_MINUTES}min, digest check every minute")

# ── Background tasks ──────────────────────────────────────────────────────────

def _fetch_and_process():
    """Blocking fetch + pipeline — runs in a thread pool."""
    articles = fetcher.fetch_new_articles()
    if articles:
        pipeline.process_articles(articles)
    return articles


@tasks.loop(minutes=FETCH_INTERVAL_MINUTES)
async def fetch_loop():
    global last_fetched_at
    try:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _fetch_and_process)
        last_fetched_at = datetime.utcnow()
    except Exception as e:
        print(f"[fetch_loop] Error (will retry next cycle): {e}")


# If a digest can't be posted, try again after a pause, and after a few tries skip it
# until the next scheduled digest — never retry every minute (that spammed the channel).
DIGEST_RETRY_AFTER = timedelta(minutes=30)
DIGEST_MAX_ATTEMPTS = 3
_digest_failures: dict[str, tuple[int, datetime]] = {}  # guild_id -> (failed attempts, next try)


@tasks.loop(minutes=1)
async def digest_loop():
    """Check every minute whether any guild is due for a digest."""
    try:
        await _digest_tick()
    except Exception as e:  # an uncaught error would stop the loop for good
        print(f"[digest_loop] Error (will retry next minute): {e}")


async def _digest_tick():
    loop = asyncio.get_event_loop()
    now = datetime.utcnow()
    subs = await loop.run_in_executor(None, db.get_all_subscriptions)

    for sub in subs:
        # Either every N hours or daily at a set local time — see digest_schedule.py
        try:
            posted_at = sched.due_post_time(sub, now)
        except Exception as e:
            print(f"[digest_loop] guild {sub['guild_id']}: bad schedule ({e})")
            continue
        if posted_at is None:
            continue  # not yet
        guild = sub["guild_id"]
        failed, next_try = _digest_failures.get(guild, (0, None))
        if next_try and now < next_try:
            continue  # waiting before retrying a failed digest

        channel = bot.get_channel(int(sub["channel_id"]))
        if not channel:
            continue

        window = sched.window_hours(sub)
        rows = await loop.run_in_executor(None, db.get_digest_candidates, window)
        clusters = sched.pick_stories(rows, window, now)
        filtered = apply_filters(clusters, sub)

        print(f"[digest_loop] guild {sub['guild_id']}: {len(clusters)} unposted clusters, {len(filtered)} after filters")

        if not filtered:
            continue

        digest_limit = await loop.run_in_executor(None, db.get_guild_limit, sub["guild_id"])
        to_send = filtered[:digest_limit]
        try:
            sent = await send_clusters(channel, to_send, header=f"News Digest ({sched.describe(sub)})")
        except discord.HTTPException as e:  # includes Forbidden (no permission)
            failed += 1
            if failed >= DIGEST_MAX_ATTEMPTS:
                print(f"[digest_loop] guild {guild}: giving up on this digest after {failed} attempts: {e}")
                _digest_failures.pop(guild, None)
                # count it as done so the next try is the next scheduled digest
                await loop.run_in_executor(None, db.update_last_posted, guild, posted_at)
            else:
                print(f"[digest_loop] guild {guild}: couldn't post ({e}); retrying in "
                      f"{int(DIGEST_RETRY_AFTER.total_seconds() // 60)} min (attempt {failed}/{DIGEST_MAX_ATTEMPTS})")
                _digest_failures[guild] = (failed, now + DIGEST_RETRY_AFTER)
            continue
        _digest_failures.pop(guild, None)
        await loop.run_in_executor(None, db.update_last_posted, guild, posted_at)
        await loop.run_in_executor(None, db.mark_posted, [c["id"] for c in sent])


# ── Slash commands ────────────────────────────────────────────────────────────

@bot.tree.command(name="digest", description="Get the latest news stories")
@app_commands.describe(
    category="Optional topic filter, e.g. Economics or China",
    limit="How many stories to show (uses your server's saved limit if not set, max 50)",
)
async def cmd_digest(interaction: discord.Interaction, category: str = None, limit: int = None):
    await interaction.response.defer()

    async def _run():
        sub = db.get_subscription(str(interaction.guild_id))
        saved_limit = db.get_guild_limit(str(interaction.guild_id))
        effective_limit = limit if limit is not None else saved_limit
        effective_limit = max(1, min(effective_limit, 50))
        clusters = db.get_recent_clusters(category_filter=category)
        if sub and not category:
            clusters = apply_filters(clusters, sub)
        header = f"Latest: {category}" if category else "Latest Stories"
        await send_clusters(interaction.channel, clusters[:effective_limit], header=header)
        await interaction.followup.send("Done.", ephemeral=True)

    try:
        await asyncio.wait_for(_run(), timeout=10)
    except asyncio.TimeoutError:
        await interaction.followup.send("Timed out — try again in a moment.", ephemeral=True)


@bot.tree.command(name="stopdigest", description="Stop automatic digests for this server")
async def cmd_stopdigest(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return
    loop = asyncio.get_event_loop()
    sub = await loop.run_in_executor(None, db.get_subscription, str(interaction.guild_id))
    if not sub:
        await interaction.response.send_message("No digest is set up for this server.", ephemeral=True)
        return
    await loop.run_in_executor(None, db.delete_subscription, str(interaction.guild_id))
    await interaction.response.send_message(
        "Auto-digest stopped. Run `/setup` to re-enable it.", ephemeral=True
    )


@bot.tree.command(name="setup", description="Set this channel to receive the automatic digest")
async def cmd_setup(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return
    db.upsert_subscription(str(interaction.guild_id), str(interaction.channel_id))
    await interaction.response.send_message(
        "This channel will receive the automatic digest. "
        "Use `/settime` to post daily at a set time, `/setinterval` to post every N hours, "
        "`/focus` to filter by topic.",
        ephemeral=True,
    )

@bot.tree.command(
    name = "onn", 
    description="America's Finest News Source", 
)
async def cmd_onn(interaction: discord.Interaction, limit: int= 5):
    await interaction.response.defer()
    ONN_URL = "https://www.theonion.com/rss"
    header = f"The REAL News"
    parsed = feedparser.parse(ONN_URL)
    entries = parsed.entries[:limit]
    embeds = []
    for entry in entries:
        embed = discord.Embed(description = entry.title, color = 0x006b3a)
        embed.set_author(name = "TRUSTED NEWS")
        embed.add_field(name="Read more", value=f"[The Onion]({entry.link})", inline=False)
        embeds.append(embed)

    await interaction.channel.send(f"**{header}**")
    await interaction.channel.send(embeds=embeds)
    await interaction.followup.send(".", ephemeral=True)
    


@bot.tree.command(name="categories", description="List available topic categories")
async def cmd_categories(interaction: discord.Interaction):
    sub = db.get_subscription(str(interaction.guild_id))
    focused = json.loads(sub["categories"]) if sub else []

    lines = []
    for c in CATEGORIES:
        if c in focused:
            lines.append(f"• {c} ✓")
        else:
            lines.append(f"• {c}")

    header = "**Available categories** (✓ = in your focus):" if focused else "**Available categories:**"
    await interaction.response.send_message(
        header + "\n" + "\n".join(lines),
        ephemeral=True,
    )


@bot.tree.command(name="focus", description="Set topic focus for this server's digest (comma-separated, or 'all')")
@app_commands.describe(topics="e.g. 'Economics, Technology' or 'all' to reset")
async def cmd_focus(interaction: discord.Interaction, topics: str = None):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return

    sub = db.get_subscription(str(interaction.guild_id))
    if not sub:
        await interaction.response.send_message(
            "No digest channel set. Run `/setup` first.", ephemeral=True
        )
        return

    # No arg — show current focus
    if topics is None:
        current = json.loads(sub["categories"])
        if current:
            await interaction.response.send_message(
                f"Current focus: **{', '.join(current)}**\nUse `/focus all` to receive everything.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "No focus set — receiving all categories. Use `/focus <topics>` to narrow it.",
                ephemeral=True,
            )
        return

    # 'all' clears the filter
    if topics.strip().lower() == "all":
        db.upsert_subscription(str(interaction.guild_id), sub["channel_id"], categories=[])
        await interaction.response.send_message("Focus cleared — digest will show all categories.", ephemeral=True)
        return

    # Parse comma-separated topics, validate against known categories
    requested = [t.strip() for t in topics.split(",") if t.strip()]
    valid = [t for t in requested if t in CATEGORIES]
    invalid = [t for t in requested if t not in CATEGORIES]

    if not valid:
        await interaction.response.send_message(
            f"None of those matched. Use `/categories` to see valid options.", ephemeral=True
        )
        return

    db.upsert_subscription(str(interaction.guild_id), sub["channel_id"], categories=valid)

    msg = f"Focus set to: **{', '.join(valid)}**"
    if invalid:
        msg += f"\nIgnored (not recognised): {', '.join(invalid)}"
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="blacklist", description="Block categories from appearing in digests (comma-separated, or 'clear')")
@app_commands.describe(topics="e.g. 'Sports, Other' or 'clear' to remove all blocks")
async def cmd_blacklist(interaction: discord.Interaction, topics: str = None):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return

    sub = db.get_subscription(str(interaction.guild_id))
    if not sub:
        await interaction.response.send_message("No digest channel set. Run `/setup` first.", ephemeral=True)
        return

    # No arg — show current blacklist
    if topics is None:
        current = json.loads(sub.get("blacklist") or "[]")
        if current:
            await interaction.response.send_message(
                f"Currently blocked: **{', '.join(current)}**\nUse `/blacklist clear` to unblock all.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "No categories blocked. Use `/blacklist <topics>` to block some.", ephemeral=True
            )
        return

    if topics.strip().lower() == "clear":
        db.upsert_subscription(str(interaction.guild_id), sub["channel_id"], blacklist=[])
        await interaction.response.send_message("Blacklist cleared — all categories allowed.", ephemeral=True)
        return

    requested = [t.strip() for t in topics.split(",") if t.strip()]
    valid = [t for t in requested if t in CATEGORIES]
    invalid = [t for t in requested if t not in CATEGORIES]

    if not valid:
        await interaction.response.send_message(
            "None matched. Use `/categories` to see valid options.", ephemeral=True
        )
        return

    db.upsert_subscription(str(interaction.guild_id), sub["channel_id"], blacklist=valid)
    msg = f"Blocked: **{', '.join(valid)}** — these won't appear in digests."
    if invalid:
        msg += f"\nIgnored (not recognised): {', '.join(invalid)}"
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="status", description="Show bot status and last fetch time")
async def cmd_status(interaction: discord.Interaction):
    sub = db.get_subscription(str(interaction.guild_id))
    lines = []

    if last_fetched_at:
        et = last_fetched_at.replace(tzinfo=timezone.utc).astimezone(EST)
        lines.append(f"Last fetch: {et.strftime('%b %d %I:%M %p ET')}")
    else:
        lines.append("Last fetch: not yet (restarts clear this)")

    if sub:
        tz_name = sub.get("tz_name") or sched.DEFAULT_TZ
        last_posted = sub.get("last_posted_at")
        lines.append(f"Digest schedule: {sched.describe(sub)}")
        try:
            if last_posted:
                lines.append(f"Last digest posted: {sched.format_local(datetime.fromisoformat(last_posted), tz_name)}")
            next_post = sched.next_post_at(sub, datetime.utcnow())
            if next_post:
                lines.append(f"Next digest: {sched.format_local(next_post, tz_name)}")
        except ValueError:
            pass
        lines.append(f"Current digest limit: {sub.get('digest_limit') or 10}")
        blacklisted = json.loads(sub.get("blacklist") or "[]")
        focused = json.loads(sub.get("categories") or "[]")
        if blacklisted:
            lines.append(f"Blocked: {', '.join(blacklisted)}")
        if focused:
            lines.append(f"Focus: {', '.join(focused)}")
    else:
        lines.append("⚠️ No digest channel set — run `/setup`")

    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="sources", description="List available news sources and which ones are active for this server")
async def cmd_sources(interaction: discord.Interaction):
    sub = db.get_subscription(str(interaction.guild_id))
    active = json.loads(sub.get("sources") or "[]") if sub else []

    lines = []
    for feed in FEEDS:
        name = feed["name"]
        check = "✓" if (not active or name in active) else "✗"
        lines.append(f"• {check} {name}")

    header = "**News sources** (✓ = included in your digest):"
    if active:
        header += f"\nUsing {len(active)} of {len(FEEDS)} sources. Use `/setsources all` to reset."
    await interaction.response.send_message(header + "\n" + "\n".join(lines), ephemeral=True)


@bot.tree.command(name="setsources", description="Choose which news sources to include (comma-separated, or 'all')")
@app_commands.describe(names="e.g. 'BBC, NPR' or 'all' to include everything")
async def cmd_setsources(interaction: discord.Interaction, names: str = None):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return

    sub = db.get_subscription(str(interaction.guild_id))
    if not sub:
        await interaction.response.send_message("No digest channel set. Run `/setup` first.", ephemeral=True)
        return

    # No arg — show current
    if names is None:
        current = json.loads(sub.get("sources") or "[]")
        if current:
            await interaction.response.send_message(
                f"Active sources: **{', '.join(current)}**\nUse `/setsources all` to include everything.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "All sources are included. Use `/setsources <names>` to narrow it.", ephemeral=True
            )
        return

    if names.strip().lower() == "all":
        db.upsert_subscription(str(interaction.guild_id), sub["channel_id"], sources=[])
        await interaction.response.send_message("Reset — all sources included.", ephemeral=True)
        return

    available = {f["name"].lower(): f["name"] for f in FEEDS}
    requested = [n.strip() for n in names.split(",") if n.strip()]
    valid = [available[n.lower()] for n in requested if n.lower() in available]
    invalid = [n for n in requested if n.lower() not in available]

    if not valid:
        source_list = ", ".join(f["name"] for f in FEEDS)
        await interaction.response.send_message(
            f"None matched. Available sources: {source_list}", ephemeral=True
        )
        return

    db.upsert_subscription(str(interaction.guild_id), sub["channel_id"], sources=valid)
    msg = f"Now pulling from: **{', '.join(valid)}**"
    if invalid:
        msg += f"\nNot recognised: {', '.join(invalid)}"
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="setcap", description="Set max stories per category per digest (default 3, 0 = no cap)")
@app_commands.describe(count="Max stories per category (0–10)")
async def cmd_setcap(interaction: discord.Interaction, count: int):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return
    if count < 0 or count > 10:
        await interaction.response.send_message("Count must be between 0 and 10.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    loop = asyncio.get_event_loop()
    sub = await loop.run_in_executor(None, db.get_subscription, str(interaction.guild_id))
    if not sub:
        await interaction.followup.send("No digest channel set. Run `/setup` first.", ephemeral=True)
        return
    await loop.run_in_executor(None, lambda: db.upsert_subscription(
        str(interaction.guild_id), sub["channel_id"], category_cap=count if count > 0 else None
    ))
    if count == 0:
        await interaction.followup.send("Category cap removed — no limit per category.", ephemeral=True)
    else:
        await interaction.followup.send(f"Max **{count}** stories per category per digest.", ephemeral=True)


@bot.tree.command(name="setlimit", description="Set how many stories the digest posts each time (default 10)")
@app_commands.describe(count="Number of stories per digest (1–50)")
async def cmd_setlimit(interaction: discord.Interaction, count: int):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return
    if count < 1 or count > 50:
        await interaction.response.send_message("Count must be between 1 and 50.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, db.set_guild_limit, str(interaction.guild_id), count)
    await interaction.followup.send(
        f"Digest will now show up to **{count}** stories per run.", ephemeral=True
    )

# @bot.tree.command(name"History", description="Today in History...")


@bot.tree.command(name="forcedigest", description="Immediately trigger the auto-digest for this server (for testing)")
async def cmd_forcedigest(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    loop = asyncio.get_event_loop()
    sub = await loop.run_in_executor(None, db.get_subscription, str(interaction.guild_id))
    if not sub:
        await interaction.followup.send("No digest channel set. Run `/setup` first.", ephemeral=True)
        return
    window = sched.window_hours(sub)
    rows = await loop.run_in_executor(None, db.get_digest_candidates, window)
    clusters = sched.pick_stories(rows, window, datetime.utcnow())
    filtered = apply_filters(clusters, sub)
    digest_limit = await loop.run_in_executor(None, db.get_guild_limit, str(interaction.guild_id))
    to_send = filtered[:digest_limit]
    channel = bot.get_channel(int(sub["channel_id"]))
    try:
        sent = await send_clusters(channel, to_send, header=f"News Digest (limit {digest_limit})")
    except discord.HTTPException as e:
        await interaction.followup.send(f"Couldn't post the digest: {e}", ephemeral=True)
        return
    await loop.run_in_executor(None, db.update_last_posted, sub["guild_id"])
    await loop.run_in_executor(None, db.mark_posted, [c["id"] for c in sent])
    await interaction.followup.send(f"Done — posted {len(sent)} stories.", ephemeral=True)


@bot.tree.command(name="setinterval", description="Set how often the digest posts automatically (in hours)")
@app_commands.describe(hours="Posting interval in hours, e.g. 6, 12 (default), or 24")
async def cmd_setinterval(interaction: discord.Interaction, hours: int):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return

    sub = db.get_subscription(str(interaction.guild_id))
    if not sub:
        await interaction.response.send_message(
            "No digest channel set. Run `/setup` first.", ephemeral=True
        )
        return

    if hours < 1 or hours > 168:
        await interaction.response.send_message(
            "Interval must be between 1 and 168 hours (1 week).", ephemeral=True
        )
        return

    cats = json.loads(sub["categories"])
    db.upsert_subscription(str(interaction.guild_id), sub["channel_id"], categories=cats, interval_hours=hours)
    db.set_schedule(str(interaction.guild_id), None)  # switch off daily-time mode
    await interaction.response.send_message(
        f"Digest will now post every **{hours} hour{'s' if hours != 1 else ''}**.", ephemeral=True
    )


@bot.tree.command(name="settime", description="Post the digest once a day at a set time (default timezone: Eastern)")
@app_commands.describe(
    time="e.g. 7am, 7:30 PM, or 19:30 — or 'off' to go back to /setinterval",
    timezone="Defaults to Eastern (ET). e.g. ET, PT, UTC, Europe/London",
)
async def cmd_settime(interaction: discord.Interaction, time: str, timezone: str = None):
    if not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
        return

    guild_id = str(interaction.guild_id)
    sub = db.get_subscription(guild_id)
    if not sub:
        await interaction.response.send_message("No digest channel set. Run `/setup` first.", ephemeral=True)
        return

    if time.strip().lower() in ("off", "none", "clear"):
        db.set_schedule(guild_id, None)
        await interaction.response.send_message(
            f"Daily time cleared — digest posts every **{sub.get('interval_hours') or sched.DEFAULT_INTERVAL_HOURS}h** again.",
            ephemeral=True,
        )
        return

    post_time = sched.parse_time(time)
    if not post_time:
        await interaction.response.send_message(
            "Couldn't read that time. Try something like `7am`, `7:30 PM`, or `19:30`.", ephemeral=True
        )
        return

    # Keep the server's current timezone unless a new one is given
    tz_name = sched.parse_timezone(timezone) if timezone else (sub.get("tz_name") or sched.DEFAULT_TZ)
    if not tz_name:
        await interaction.response.send_message(
            f"Unknown timezone `{timezone}`. Try `ET`, `PT`, `UTC`, or a name like `Europe/London`.",
            ephemeral=True,
        )
        return

    db.set_schedule(guild_id, post_time, tz_name)
    updated = {**sub, "post_time": post_time, "tz_name": tz_name}
    next_post = sched.next_post_at(updated, datetime.utcnow())
    await interaction.response.send_message(
        f"Digest will now post **{sched.describe(updated)}** ({tz_name}).\n"
        f"Next digest: {sched.format_local(next_post, tz_name)}",
        ephemeral=True,
    )


@cmd_settime.autocomplete("timezone")
async def settime_timezone_autocomplete(interaction: discord.Interaction, current: str):
    q = current.strip().lower()
    choices = [(label, tz) for label, tz in sched.COMMON_TIMEZONES if q in label.lower() or q in tz.lower()]
    if q:
        common = {tz for _, tz in choices}
        choices += [(tz, tz) for tz in sched.all_timezones() if q in tz.lower() and tz not in common]
    return [app_commands.Choice(name=label, value=tz) for label, tz in choices[:25]]


# ── Dev utilities ─────────────────────────────────────────────────────────────

@bot.command(name="sync")
@commands.is_owner()
async def cmd_sync(ctx: commands.Context):
    """Sync slash commands to this guild instantly (owner only)."""
    bot.tree.copy_global_to(guild=ctx.guild)
    synced = await bot.tree.sync(guild=ctx.guild)
    await ctx.send(f"Synced {len(synced)} commands to this server.", delete_after=10)


# ── Entry point ───────────────────────────────────────────────────────────────

def run():
    bot.run(DISCORD_TOKEN)
