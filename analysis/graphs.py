"""Explore what the news bot has collected: stats, topic networks, and outlet networks.

Reads the bot's Postgres database (DATABASE_URL in .env) in read-only mode and writes
interactive HTML graphs (open in a browser) plus .gexf files (open in Gephi) to
analysis/output/.

    python analysis/graphs.py stats   --days 7
    python analysis/graphs.py topics  --days 7 --min-stories 2 --max-nodes 150
    python analysis/graphs.py outlets --days 7

Topic graphs need story tags, which the bot records from this version on. To tag
older stories, run analysis/backfill_tags.py first.
"""
import argparse
import html
import json
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import combinations
from pathlib import Path

import networkx as nx

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = Path(__file__).resolve().parent / "output"

# Same palette the bot uses for categories
CATEGORY_COLORS = {
    "International Politics": "#3498db",
    "US Politics":            "#e74c3c",
    "China":                  "#e67e22",
    "Middle East":            "#9b59b6",
    "Economics":              "#2ecc71",
    "Technology":             "#1abc9c",
    "Science":                "#0099ff",
    "Climate":                "#27ae60",
    "Sports":                 "#f39c12",
    "Other":                  "#95a5a6",
}
COMMUNITY_COLORS = [
    "#4e79a7", "#f28e2b", "#e15759", "#76b7b2", "#59a14f", "#edc948",
    "#b07aa1", "#ff9da7", "#9c755f", "#bab0ac", "#86bcb6", "#d37295",
]
KIND_SHAPES = {"person": "dot", "organization": "square", "place": "triangle", "topic": "diamond"}


# ── Loading ───────────────────────────────────────────────────────────────────

def load_stories(days: int) -> list[dict]:
    """Stories from the last `days` days: id, summary, category, outlets, created_at, tags."""
    import psycopg2
    import psycopg2.extras
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    url = os.getenv("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL is not set — add it to .env in the project folder.")
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()

    conn = psycopg2.connect(url)
    conn.set_session(readonly=True)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, summary, category, outlets, created_at FROM clusters "
                "WHERE created_at >= %s ORDER BY id", (cutoff,))
            stories = [dict(r) for r in cur.fetchall()]
            try:
                cur.execute(
                    "SELECT t.cluster_id, t.kind, t.name FROM cluster_tags t "
                    "JOIN clusters c ON c.id = t.cluster_id WHERE c.created_at >= %s", (cutoff,))
                tag_rows = cur.fetchall()
            except psycopg2.errors.UndefinedTable:
                tag_rows = []  # bot hasn't run the version with tagging yet
    finally:
        conn.close()

    tags = defaultdict(list)
    for r in tag_rows:
        tags[r["cluster_id"]].append((r["kind"], r["name"]))
    for s in stories:
        o = s["outlets"]
        s["outlets"] = json.loads(o) if isinstance(o, str) else list(o or [])
        s["tags"] = tags.get(s["id"], [])
    return stories


# ── Building graphs (pure functions, no database) ─────────────────────────────

def build_topic_graph(stories: list[dict], min_stories: int = 2, max_nodes: int = 150,
                      min_edge: int = 1, kinds: set | None = None) -> nx.Graph:
    """Nodes are people/organizations/places/topics; an edge means they appeared in
    the same story. Node size = number of stories, edge weight = stories shared."""
    node_count = Counter()
    node_cats = defaultdict(Counter)
    node_outlets = defaultdict(Counter)
    edge_count = Counter()

    for s in stories:
        tags = sorted({t for t in s["tags"] if not kinds or t[0] in kinds})
        for t in tags:
            node_count[t] += 1
            node_cats[t][s["category"]] += 1
            node_outlets[t].update(s["outlets"])
        for a, b in combinations(tags, 2):
            edge_count[(a, b)] += 1

    keep = {t for t, n in node_count.most_common(max_nodes) if n >= min_stories}
    G = nx.Graph()
    for (kind, name) in keep:
        n = node_count[(kind, name)]
        top_cats = ", ".join(f"{c} ({k})" for c, k in node_cats[(kind, name)].most_common(3))
        top_outlets = ", ".join(o for o, _ in node_outlets[(kind, name)].most_common(5))
        G.add_node(
            f"{kind}:{name}", label=name, kind=kind, stories=n,
            size=8 + 6 * math.sqrt(n), shape=KIND_SHAPES.get(kind, "dot"),
            title=f"{name} ({kind})\n{n} stories\nCategories: {top_cats}\nOutlets: {top_outlets}",
        )
    for (a, b), w in edge_count.items():
        if a in keep and b in keep and w >= min_edge:
            G.add_edge(f"{a[0]}:{a[1]}", f"{b[0]}:{b[1]}", weight=w, value=w,
                       title=f"{w} shared stor{'y' if w == 1 else 'ies'}")

    _color_communities(G)
    return G


def build_outlet_graph(stories: list[dict]) -> nx.Graph:
    """Nodes are outlets; an edge means both covered the same story.
    Node color = the outlet's most common category."""
    outlet_count = Counter()
    outlet_cats = defaultdict(Counter)
    edge_count = Counter()
    for s in stories:
        outlets = sorted(set(s["outlets"]))
        for o in outlets:
            outlet_count[o] += 1
            outlet_cats[o][s["category"]] += 1
        for a, b in combinations(outlets, 2):
            edge_count[(a, b)] += 1

    G = nx.Graph()
    for o, n in outlet_count.items():
        top_cat = outlet_cats[o].most_common(1)[0][0]
        mix = ", ".join(f"{c} {k / n:.0%}" for c, k in outlet_cats[o].most_common(4))
        G.add_node(o, label=o, stories=n, size=10 + 4 * math.sqrt(n),
                   color=CATEGORY_COLORS.get(top_cat, "#95a5a6"), main_category=top_cat,
                   title=f"{o}\n{n} stories\n{mix}")
    for (a, b), w in edge_count.items():
        G.add_edge(a, b, weight=w, value=w, title=f"{w} stories covered by both")
    return G


def _color_communities(G: nx.Graph):
    """Color nodes by cluster of closely linked topics (Louvain communities)."""
    if G.number_of_edges() == 0:
        return
    communities = nx.community.louvain_communities(G, weight="weight", seed=1)
    for i, members in enumerate(sorted(communities, key=len, reverse=True)):
        for node in members:
            G.nodes[node]["color"] = COMMUNITY_COLORS[i % len(COMMUNITY_COLORS)]
            G.nodes[node]["group"] = i


# ── Output ────────────────────────────────────────────────────────────────────

def write_graph(G: nx.Graph, name: str, heading: str, out_dir: Path = OUTPUT_DIR) -> Path:
    """Write an interactive HTML graph and a .gexf file; returns the HTML path."""
    from pyvis.network import Network

    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / f"{name}.html"
    nx.write_gexf(G, out_dir / f"{name}.gexf")

    # in_line bundles the drawing library into the file, so it opens offline and can be shared
    net = Network(height="90vh", width="100%", cdn_resources="in_line")
    net.from_nx(G)
    net.force_atlas_2based(gravity=-60, spring_length=120)
    page = net.generate_html(notebook=False)
    # pyvis's own heading option prints the title twice, so add it here instead
    title = f'<h3 style="font-family: sans-serif; margin: 8px 12px">{html.escape(heading)}</h3>'
    page = page.replace("<body>", "<body>\n" + title, 1)
    html_path.write_text(page, encoding="utf-8")
    return html_path


def print_stats(stories: list[dict], top: int = 15):
    n = len(stories)
    if not n:
        print("No stories in this time range.")
        return
    multi = sum(len(s["outlets"]) >= 2 for s in stories)
    tagged = sum(bool(s["tags"]) for s in stories)
    print(f"{n} stories · {multi} covered by 2+ outlets ({multi / n:.0%}) · {tagged} tagged\n")

    print("Categories")
    for cat, k in Counter(s["category"] for s in stories).most_common():
        print(f"  {cat:24s} {k:5d}  {k / n:5.0%}")

    print("\nOutlets (stories · top categories)")
    outlet_cats = defaultdict(Counter)
    for s in stories:
        for o in s["outlets"]:
            outlet_cats[o][s["category"]] += 1
    for o, cats in sorted(outlet_cats.items(), key=lambda kv: -sum(kv[1].values())):
        total = sum(cats.values())
        mix = ", ".join(f"{c} {k / total:.0%}" for c, k in cats.most_common(3))
        print(f"  {o:20s} {total:5d}  {mix}")

    for kind in ("person", "organization", "place", "topic"):
        counts = Counter(name for s in stories for k, name in s["tags"] if k == kind)
        if counts:
            print(f"\nTop {kind}s")
            for name, k in counts.most_common(top):
                print(f"  {name:32s} {k:4d}")

    print("\nMost-covered stories")
    for s in sorted(stories, key=lambda s: len(s["outlets"]), reverse=True)[:10]:
        print(f"  [{len(s['outlets'])} outlets] {s['summary'][:110]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["stats", "topics", "outlets"])
    parser.add_argument("--days", type=int, default=7, help="how far back to look (default 7)")
    parser.add_argument("--min-stories", type=int, default=2,
                        help="topics: hide tags seen in fewer stories (default 2)")
    parser.add_argument("--max-nodes", type=int, default=150, help="topics: keep the N most common tags")
    parser.add_argument("--min-edge", type=int, default=1, help="topics: hide links seen fewer times")
    parser.add_argument("--kinds", default="person,organization,place,topic",
                        help="topics: which tag kinds to include, comma-separated")
    args = parser.parse_args()

    kinds = {k.strip() for k in args.kinds.split(",") if k.strip()}
    unknown = kinds - set(KIND_SHAPES)
    if unknown:
        parser.error(f"unknown --kinds {', '.join(sorted(unknown))}; choose from {', '.join(KIND_SHAPES)}")

    stories = load_stories(args.days)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")  # each run gets its own file

    if args.command == "stats":
        print_stats(stories)
        return

    if args.command == "topics":
        if not any(s["tags"] for s in stories):
            print("No tagged stories yet — run analysis/backfill_tags.py, or wait for the bot to tag new ones.")
            return
        G = build_topic_graph(stories, args.min_stories, args.max_nodes, args.min_edge, kinds)
        if G.number_of_nodes() == 0:
            print(f"No tags appear in at least {args.min_stories} stories with these filters — "
                  "try --min-stories 1, more --days, or more --kinds.")
            return
        kind_label = "" if kinds == set(KIND_SHAPES) else "_" + "-".join(sorted(kinds))
        heading = f"Topics, last {args.days} days" + (f" ({', '.join(sorted(kinds))})" if kind_label else "")
        path = write_graph(G, f"topics_{args.days}d{kind_label}_{stamp}", heading)
    else:
        G = build_outlet_graph(stories)
        if G.number_of_nodes() == 0:
            print("No stories in this time range — try more --days.")
            return
        path = write_graph(G, f"outlets_{args.days}d_{stamp}", f"Outlet co-coverage, last {args.days} days")

    print(f"{G.number_of_nodes()} nodes, {G.number_of_edges()} links → {path}")


if __name__ == "__main__":
    main()
