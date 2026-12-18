import os
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")


FETCH_INTERVAL_MINUTES = 240

# Add or remove feeds freely — name is what shows up as the outlet label
FEEDS = [
    {"name": "NPR",                 "url": "https://feeds.npr.org/1001/rss.xml"},
    {"name": "AP News",             "url": "https://feedx.net/rss/ap.xml"},
    {"name": "ABC News",            "url": "https://abcnews.com/abcnews/topstories"},
    # Google News search limited to reuters.com — the articles are Reuters, Google only hosts the feed
    {"name": "Reuters",             "url": "https://news.google.com/rss/search?q=site%3Areuters.com&hl=en-US&gl=US&ceid=US%3Aen"},
    {"name": "AP News",             "url": "https://rsshub.app/apnews/topics/apf-topnews"},
    
    {"name": "Bloomberg - Tech",    "url": "https://www.bloomberg.com/feeds/technology/news.rss"},
    
    {"name": "XinHua - World",      "url": "https://www.xinhuanet.com/english/rss/worldrss.xml"},

    # Wider range of outlets (US left/right, UK, Middle East, Asia, business) so the
    # bot can see which stories many outlets are covering. All checked live Dec 2026.
    {"name": "BBC",                 "url": "https://feeds.bbci.co.uk/news/world/rss.xml"},
    {"name": "The Guardian",        "url": "https://www.theguardian.com/world/rss"},
    {"name": "Al Jazeera",          "url": "https://www.aljazeera.com/xml/rss/all.xml"},
    {"name": "New York Times",      "url": "https://rss.nytimes.com/services/xml/rss/nyt/World.xml"},
    {"name": "Fox News",            "url": "https://moxie.foxnews.com/google-publisher/latest.xml"},
    {"name": "CBS News",            "url": "https://www.cbsnews.com/latest/rss/main"},
    {"name": "The Hill",            "url": "https://thehill.com/news/feed/"},
    {"name": "CNBC",                "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114"},
    {"name": "SCMP",                "url": "https://www.scmp.com/rss/91/feed"},
    # {"name": "XinHua - China",      "url": "https://www.xinhuanet.com/english/rss/chinarss.xml"},
    # {"name": "XinHua - Sci & Tech", "url": "http://www.xinhuanet.com/english/rss/scirss.xml"},

]

# Valid categories the LLM may assign.
# Expand this list as you add topic-filtering later.
CATEGORIES = [
    "International Politics",
    "US Politics",
    "China",
    "Middle East",
    "Economics",
    "Technology",
    "Science",
    "Climate",
    "Sports",
    "Other",
]
