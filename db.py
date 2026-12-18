import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

load_dotenv()


@contextmanager
def get_conn():
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    conn = psycopg2.connect(url)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _fetchall(conn, query, params=()):
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, params)
        return [dict(r) for r in cur.fetchall()]


def _fetchone(conn, query, params=()):
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, params)
        row = cur.fetchone()
        return dict(row) if row else None


def _execute(conn, query, params=()):
    with conn.cursor() as cur:
        cur.execute(query, params)


def _executemany(conn, query, params_list):
    with conn.cursor() as cur:
        cur.executemany(query, params_list)


def init_db():
    with get_conn() as conn:
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id        TEXT PRIMARY KEY,
                digest_limit    INTEGER NOT NULL DEFAULT 10
            )
        """)
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS articles (
                id          SERIAL PRIMARY KEY,
                url         TEXT UNIQUE NOT NULL,
                title       TEXT NOT NULL,
                source      TEXT NOT NULL,
                published_at TEXT,
                seen_at     TEXT NOT NULL
            )
        """)
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS clusters (
                id          SERIAL PRIMARY KEY,
                summary     TEXT NOT NULL,
                category    TEXT NOT NULL,
                outlets     TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                posted      INTEGER DEFAULT 0
            )
        """)
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS cluster_articles (
                cluster_id  INTEGER REFERENCES clusters(id),
                article_id  INTEGER REFERENCES articles(id),
                PRIMARY KEY (cluster_id, article_id)
            )
        """)
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS cluster_tags (
                cluster_id  INTEGER REFERENCES clusters(id),
                kind        TEXT NOT NULL,   -- person | organization | place | topic
                name        TEXT NOT NULL,
                PRIMARY KEY (cluster_id, kind, name)
            )
        """)
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS subscriptions (
                guild_id        TEXT PRIMARY KEY,
                channel_id      TEXT NOT NULL,
                categories      TEXT NOT NULL DEFAULT '[]',
                blacklist       TEXT NOT NULL DEFAULT '[]',
                sources         TEXT NOT NULL DEFAULT '[]',
                digest_limit    INTEGER NOT NULL DEFAULT 10,
                interval_hours  INTEGER NOT NULL DEFAULT 12,
                last_posted_at  TEXT,
                post_time       TEXT,
                tz_name         TEXT NOT NULL DEFAULT 'America/New_York'
            )
        """)
    # Add columns if upgrading from older schema — each in its own transaction
    for col, definition in [
        ("interval_hours", "INTEGER NOT NULL DEFAULT 12"),
        ("last_posted_at", "TEXT"),
        ("blacklist", "TEXT NOT NULL DEFAULT '[]'"),
        ("sources", "TEXT NOT NULL DEFAULT '[]'"),
        ("digest_limit", "INTEGER NOT NULL DEFAULT 10"),
        ("category_cap", "INTEGER"),
        ("post_time", "TEXT"),  # "HH:MM" (24h) in tz_name; NULL = use interval_hours
        ("tz_name", "TEXT NOT NULL DEFAULT 'America/New_York'"),
    ]:
        try:
            with get_conn() as conn:
                _execute(conn, f"ALTER TABLE subscriptions ADD COLUMN {col} {definition}")
        except Exception:
            pass  # column already exists
    # The feed once labelled "Google" is a Google News search for Reuters articles —
    # relabel stored data as Reuters. Safe to run on every startup.
    with get_conn() as conn:
        _execute(conn, "UPDATE articles SET source = 'Reuters' WHERE source = 'Google'")
        for table, col in (("clusters", "outlets"), ("subscriptions", "sources")):
            _execute(conn,
                f"UPDATE {table} SET {col} = REPLACE({col}, %s, %s) WHERE {col} LIKE %s",
                ('"Google"', '"Reuters"', '%"Google"%'),
            )
    # New servers default to a 12h digest (existing servers keep their setting)
    with get_conn() as conn:
        _execute(conn, "ALTER TABLE subscriptions ALTER COLUMN interval_hours SET DEFAULT 12")


# ── Articles ──────────────────────────────────────────────────────────────────

def url_seen(url: str) -> bool:
    with get_conn() as conn:
        row = _fetchone(conn, "SELECT 1 FROM articles WHERE url = %s", (url,))
        return row is not None


def insert_article(url: str, title: str, source: str, published_at: str) -> int:
    with get_conn() as conn:
        _execute(conn,
            "INSERT INTO articles (url, title, source, published_at, seen_at) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (url) DO NOTHING",
            (url, title, source, published_at, datetime.utcnow().isoformat()),
        )
        row = _fetchone(conn, "SELECT id FROM articles WHERE url = %s", (url,))
        return row["id"]


# ── Clusters ──────────────────────────────────────────────────────────────────

def insert_cluster(summary: str, category: str, outlets: list, article_ids: list) -> int:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO clusters (summary, category, outlets, created_at) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (summary, category, json.dumps(outlets), datetime.utcnow().isoformat()),
            )
            cluster_id = cur.fetchone()[0]
        _executemany(conn,
            "INSERT INTO cluster_articles VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [(cluster_id, aid) for aid in article_ids],
        )
        return cluster_id


def get_active_stories(hours: int, limit: int) -> list:
    """Stories that gained an article in the last `hours`, newest first — the list new
    headlines are matched against so one story isn't split across fetches."""
    cutoff = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
    with get_conn() as conn:
        return _fetchall(conn,
            "SELECT id, summary, category, outlets FROM clusters WHERE id IN ("
            "  SELECT ca.cluster_id FROM cluster_articles ca "
            "  JOIN articles a ON a.id = ca.article_id WHERE a.seen_at >= %s"
            ") ORDER BY id DESC LIMIT %s",
            (cutoff, limit),
        )


def add_articles_to_cluster(cluster_id: int, article_ids: list, outlets: list):
    """Attach newly fetched articles to an existing story and update its outlet list."""
    with get_conn() as conn:
        _executemany(conn,
            "INSERT INTO cluster_articles VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [(cluster_id, aid) for aid in article_ids],
        )
        _execute(conn,
            "UPDATE clusters SET outlets = %s WHERE id = %s",
            (json.dumps(outlets), cluster_id),
        )


def add_cluster_tags(cluster_id: int, tags: list):
    """tags: list of (kind, name) — people, organizations, places, and topics in a story."""
    if not tags:
        return
    with get_conn() as conn:
        _executemany(conn,
            "INSERT INTO cluster_tags (cluster_id, kind, name) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            [(cluster_id, kind, name) for kind, name in tags],
        )


def get_untagged_clusters(days: int, limit: int) -> list:
    """For backfilling tags: recent stories with no tags yet, plus their headlines."""
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
    with get_conn() as conn:
        return _fetchall(conn,
            "SELECT c.id, c.summary, "
            "  (SELECT string_agg(a.title, ' | ') FROM cluster_articles ca "
            "   JOIN articles a ON a.id = ca.article_id WHERE ca.cluster_id = c.id) AS titles "
            "FROM clusters c WHERE c.created_at >= %s "
            "AND NOT EXISTS (SELECT 1 FROM cluster_tags t WHERE t.cluster_id = c.id) "
            "ORDER BY c.id DESC LIMIT %s",
            (cutoff, limit),
        )


def get_unposted_clusters(category_filter: str = None, max_age_hours: int = 48) -> list:
    cutoff = (datetime.utcnow() - timedelta(hours=max_age_hours)).isoformat()
    with get_conn() as conn:
        if category_filter:
            return _fetchall(conn,
                "SELECT * FROM clusters WHERE posted = 0 AND created_at >= %s AND LOWER(category) LIKE %s ORDER BY created_at",
                (cutoff, f"%{category_filter.lower()}%"),
            )
        return _fetchall(conn,
            "SELECT * FROM clusters WHERE posted = 0 AND created_at >= %s ORDER BY created_at",
            (cutoff,),
        )


def get_digest_candidates(window_hours: int) -> list:
    """Unposted stories that gained an article in the last window_hours, one row per
    (story, article) with that article's published_at / seen_at, so callers can check
    how fresh each story is. Stories can keep growing across fetches, so this looks at
    when their articles arrived rather than when the story was first created."""
    cutoff = (datetime.utcnow() - timedelta(hours=window_hours)).isoformat()
    with get_conn() as conn:
        return _fetchall(conn,
            "SELECT c.*, a.published_at AS article_published_at, a.seen_at AS article_seen_at "
            "FROM clusters c "
            "JOIN cluster_articles ca ON ca.cluster_id = c.id "
            "JOIN articles a ON a.id = ca.article_id "
            "WHERE c.posted = 0 AND c.id IN ("
            "  SELECT ca2.cluster_id FROM cluster_articles ca2 "
            "  JOIN articles a2 ON a2.id = ca2.article_id WHERE a2.seen_at >= %s"
            ")",
            (cutoff,),
        )


def get_recent_clusters(category_filter: str = None, limit: int = 50) -> list:
    """For manual /digest — returns recent clusters regardless of posted status."""
    with get_conn() as conn:
        if category_filter:
            return _fetchall(conn,
                "SELECT * FROM clusters WHERE LOWER(category) LIKE %s ORDER BY created_at DESC LIMIT %s",
                (f"%{category_filter.lower()}%", limit),
            )
        return _fetchall(conn,
            "SELECT * FROM clusters ORDER BY created_at DESC LIMIT %s", (limit,)
        )


def mark_posted(cluster_ids: list):
    if not cluster_ids:
        return
    with get_conn() as conn:
        _execute(conn,
            f"UPDATE clusters SET posted = 1 WHERE id = ANY(%s)",
            (cluster_ids,),
        )


# ── Subscriptions ─────────────────────────────────────────────────────────────

def upsert_subscription(guild_id: str, channel_id: str, categories: list = None,
                        interval_hours: int = None, blacklist: list = None,
                        sources: list = None, digest_limit: int = None,
                        category_cap: int = None):
    with get_conn() as conn:
        # Build dynamic update based on what's provided
        fields = {"channel_id": channel_id, "categories": json.dumps(categories or [])}
        if interval_hours is not None:
            fields["interval_hours"] = interval_hours
        if blacklist is not None:
            fields["blacklist"] = json.dumps(blacklist)
        if sources is not None:
            fields["sources"] = json.dumps(sources)
        if digest_limit is not None:
            fields["digest_limit"] = digest_limit
        if category_cap is not None:
            fields["category_cap"] = category_cap

        cols = ", ".join(fields.keys())
        placeholders = ", ".join(["%s"] * len(fields))
        updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in fields)
        _execute(conn,
            f"INSERT INTO subscriptions (guild_id, {cols}) VALUES (%s, {placeholders}) "
            f"ON CONFLICT (guild_id) DO UPDATE SET {updates}",
            (guild_id, *fields.values()),
        )


def update_last_posted(guild_id: str, posted_at: datetime | None = None):
    with get_conn() as conn:
        _execute(conn,
            "UPDATE subscriptions SET last_posted_at = %s WHERE guild_id = %s",
            ((posted_at or datetime.utcnow()).isoformat(), guild_id),
        )


def set_schedule(guild_id: str, post_time: str | None, tz_name: str | None = None):
    """Set a daily post time ("HH:MM", 24h) in tz_name, or None to go back to interval mode."""
    with get_conn() as conn:
        if tz_name:
            _execute(conn,
                "UPDATE subscriptions SET post_time = %s, tz_name = %s WHERE guild_id = %s",
                (post_time, tz_name, guild_id),
            )
        else:
            _execute(conn,
                "UPDATE subscriptions SET post_time = %s WHERE guild_id = %s",
                (post_time, guild_id),
            )


def get_subscription(guild_id: str) -> dict | None:
    with get_conn() as conn:
        return _fetchone(conn,
            "SELECT * FROM subscriptions WHERE guild_id = %s", (guild_id,)
        )


def get_cluster_articles(cluster_id: int) -> list:
    with get_conn() as conn:
        return _fetchall(conn,
            "SELECT a.source, a.url FROM articles a "
            "JOIN cluster_articles ca ON ca.article_id = a.id "
            "WHERE ca.cluster_id = %s", (cluster_id,)
        )


def delete_subscription(guild_id: str):
    with get_conn() as conn:
        _execute(conn, "DELETE FROM subscriptions WHERE guild_id = %s", (guild_id,))


# ── Guild settings ────────────────────────────────────────────────────────────

def set_guild_limit(guild_id: str, limit: int):
    with get_conn() as conn:
        _execute(conn,
            "INSERT INTO guild_settings (guild_id, digest_limit) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET digest_limit = EXCLUDED.digest_limit",
            (guild_id, limit),
        )


def get_guild_limit(guild_id: str) -> int:
    with get_conn() as conn:
        row = _fetchone(conn, "SELECT digest_limit FROM guild_settings WHERE guild_id = %s", (guild_id,))
        return row["digest_limit"] if row else 10


def get_all_subscriptions() -> list:
    with get_conn() as conn:
        return _fetchall(conn, "SELECT * FROM subscriptions")
