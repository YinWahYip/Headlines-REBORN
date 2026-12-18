# Headlines Reborn

Discord bot that pulls RSS headlines from multiple news sources, uses an LLM to deduplicate, categorize, and summarize them, then delivers stories via slash commands or automatic digests.

## How it works

1. Every 4 hours the bot fetches new articles from a wide range of RSS feeds (up to 15 per outlet)
2. New headlines are sent to Claude Haiku in batches along with the stories from the last 24 hours. Claude attaches each headline to an existing story when it's the same event, or starts a new story with a category and short summary — so a story reported by NPR in the morning and the BBC at noon counts as one story covered by two outlets
3. Each story is also tagged with the people, organizations, places, and topics it involves (used for the analysis graphs)
4. Stories are stored in a Postgres database. Automatic digests post the stories covered by the most outlets since the last digest; slash commands let you browse too

---

## Commands

### `/digest`
Fetch the latest stories manually.

| Option | Description |
|--------|-------------|
| `category` | Filter by topic, e.g. `Economics` or `China` |
| `limit` | Number of stories to show (default 5, max 20) |

Examples:
```
/digest
/digest category:Technology limit:10
```

---

### `/setup`
Register the current channel to receive automatic digests. Requires **Manage Channels** permission.

---

### `/setinterval`
Set how often the bot auto-posts a digest to the registered channel. Default is 12 hours. Also turns off a daily time set with `/settime`.

| Option | Description |
|--------|-------------|
| `hours` | Interval in hours (1–168) |

Example:
```
/setinterval hours:6
```

---

### `/settime`
Post the digest once a day at a set time instead of every N hours. Timezones are handled properly, including daylight saving. Defaults to Eastern (ET).

| Option | Description |
|--------|-------------|
| `time` | e.g. `7am`, `7:30 PM`, `19:30` — or `off` to go back to `/setinterval` |
| `timezone` | Optional. `ET`, `CT`, `MT`, `PT`, `UTC`, or any name like `Europe/London` (autocompletes) |

Examples:
```
/settime time:7am
/settime time:6:30 PM timezone:PT
/settime time:off
```

If the bot is offline at the set time, it posts when it comes back if that's within an hour; otherwise it waits for the next day.

---

### `/categories`
List all available topic categories. Categories that are in your current focus are marked with ✓.

---

### `/focus`
Whitelist specific categories — only those topics will appear in digests.

| Option | Description |
|--------|-------------|
| `topics` | Comma-separated category names, or `all` to reset |

Examples:
```
/focus topics:Economics, Technology
/focus topics:all
/focus                     ← shows current focus
```

---

### `/blacklist`
Block specific categories from appearing in digests. Applies on top of focus.

| Option | Description |
|--------|-------------|
| `topics` | Comma-separated category names, or `clear` to remove all blocks |

Examples:
```
/blacklist topics:Sports, Other
/blacklist topics:clear     ← Clears blacklist filters
/blacklist                  ← shows current blacklist
```

---

### `/sources`
List all available news sources and which ones are active for this server.

Sources are configured in `config.py` (see [Adding news sources](#adding-news-sources)). Currently: NPR, ABC News, Reuters (via Google News), Bloomberg Tech, Xinhua, BBC, The Guardian, Al Jazeera, New York Times, Fox News, CBS News, The Hill, CNBC, and the South China Morning Post.

---

### `/setsources`
Choose which news sources to include in digests. Default is all sources.

| Option | Description |
|--------|-------------|
| `names` | Comma-separated source names, or `all` to reset |

Examples:
```
/setsources names:BBC, NPR  ← Only BBC, NPR will show in digest
/setsources names:all       ← All Sources
/setsources                 ← shows current sources
```

---

### `/status`
Show bot status: last fetch time, next scheduled digest, current focus, blacklist, and sources.

---

## Categories

| Category | Description |
|----------|-------------|
| International Politics | Global geopolitics and diplomacy |
| US Politics | Domestic US political news |
| China | News related to China |
| Middle East | Regional news and conflicts |
| Economics | Markets, trade, and economic policy |
| Technology | Tech industry and innovation |
| Science | Research and scientific developments |
| Climate | Environment and climate news |
| Sports | Sports news |
| Other | Everything else |

---

## Filter logic

Filters are applied in this order:
1. **Blacklist** — always excluded, regardless of other settings
2. **Focus (whitelist)** — if set, only these categories are shown
3. **Sources** — if set, only stories from these outlets are shown

The automatic digest only posts stories that haven't been sent yet, and only stories with an article published since the previous digest (the last N hours, or the last 24 hours with `/settime`). Stories covered by more outlets come first, then the most recent. `/digest` always shows the most recent stories regardless of whether they've been auto-posted.

---

## Analysis and graphs

The `analysis/` folder has scripts for exploring what the bot has collected. They only read the database and don't affect the bot.

```bash
pip install -r requirements.txt -r analysis/requirements.txt
python analysis/graphs.py stats   --days 7   # categories, outlets, top people/places/topics, most-covered stories
python analysis/graphs.py topics  --days 7   # network of people/organizations/places/topics that appear in the same stories
python analysis/graphs.py outlets --days 7   # network of outlets that covered the same stories
```

Graphs are saved to `analysis/output/` as an interactive `.html` file (open in any browser; hover for details, drag to rearrange) and a `.gexf` file for [Gephi](https://gephi.org/). In the topic graph, node size is how many stories mention it, shape is the kind (● person, ■ organization, ▲ place, ◆ topic), color groups topics that tend to appear together, and line thickness is how many stories they share.

Useful options for `topics`: `--min-stories 3` hides rare tags, `--max-nodes 80` keeps the graph readable, `--kinds person,place` shows only some kinds.

Stories collected before tagging was added have no tags. To tag them (uses Claude API credits, asks first):

```bash
python analysis/backfill_tags.py --days 30
```

These scripts need `DATABASE_URL` (and `ANTHROPIC_API_KEY` for the backfill) in `.env`.

---

## Self-hosting

### Requirements
- Python 3.10+
- A Discord bot token ([Discord Developer Portal](https://discord.com/developers/applications))
- An Anthropic API key ([console.anthropic.com](https://console.anthropic.com))
- A Postgres database (e.g. Railway)

### Setup
```bash
git clone https://github.com/YinWahYip/Headlines-REBORN
cd Headlines-REBORN
pip install -r requirements.txt
cp .env.example .env
# Fill in your keys in .env
python main.py
```

### Environment variables
```
DISCORD_TOKEN=your_discord_bot_token
ANTHROPIC_API_KEY=your_anthropic_api_key
DATABASE_URL=postgresql://...
```

### Adding news sources
Edit `config.py` and add entries to the `FEEDS` list:
```python
FEEDS = [
    {"name": "BBC",  "url": "https://feeds.bbci.co.uk/news/rss.xml"},
    {"name": "NPR",  "url": "https://feeds.npr.org/1001/rss.xml"},
]
```
Any valid RSS feed URL works.
