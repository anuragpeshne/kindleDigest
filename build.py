#!/usr/bin/env python3
"""
Kindle Digest Builder
----------------------
Fetches top Hacker News and Reddit stories, extracts readable article
text (HN only), paginates everything into Kindle-friendly static HTML,
and writes index.html + story{n}_page{p}.html into the output dir.

Requirements:
    pip install requests pyyaml trafilatura jinja2

Usage:
    python build.py [config.yaml]

Run this on a schedule (cron) and point Caddy's `root` at output.dir.
"""

import sys
import os
import shutil
import glob
import html
import re
import logging
import yaml
import requests
from jinja2 import Template

try:
    import trafilatura
    HAVE_TRAFILATURA = True
except ImportError:
    HAVE_TRAFILATURA = False

try:
    import feedparser
    HAVE_FEEDPARSER = True
except ImportError:
    HAVE_FEEDPARSER = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("digest")


# ── Config ────────────────────────────────────────────────────────

def load_config(path="config.yaml"):
    with open(path, "r") as f:
        return yaml.safe_load(f)


# ── Fetchers ──────────────────────────────────────────────────────

def fetch_hn_stories(cfg):
    headers = {"User-Agent": cfg["network"]["user_agent"]}
    timeout = cfg["network"]["request_timeout"]
    n = cfg["sources"]["hackernews"]["num_stories"]
    n_comments = cfg["sources"]["hackernews"]["num_comments"]

    log.info(f"Fetching top {n} Hacker News stories...")
    top_ids = requests.get(
        "https://hacker-news.firebaseio.com/v0/topstories.json",
        headers=headers, timeout=timeout
    ).json()[:n]

    stories = []
    for idx, sid in enumerate(top_ids, start=1):
        item = requests.get(
            f"https://hacker-news.firebaseio.com/v0/item/{sid}.json",
            headers=headers, timeout=timeout
        ).json()
        if not item or item.get("type") != "story":
            log.warning(f"  [{idx}/{len(top_ids)}] item {sid} skipped (not a story)")
            continue

        title = item.get("title", "(untitled)")
        log.info(f"  [{idx}/{len(top_ids)}] HN: {title}")

        url = item.get("url")
        if url:
            article_text = extract_article(url, cfg)
            if article_text:
                log.info(f"      article extracted ({len(article_text.split())} words)")
            else:
                log.warning(f"      could not extract article text from {url}")
        else:
            article_text = item.get("text", "")

        comments = fetch_hn_comments(item.get("kids", []), n_comments, cfg)
        log.info(f"      pulled {len(comments)} comment(s)")

        stories.append({
            "source": "Hacker News",
            "title": item.get("title", "(untitled)"),
            "link": url or f"https://news.ycombinator.com/item?id={sid}",
            "points": item.get("score", 0),
            "num_comments": item.get("descendants", 0),
            "hn_discussion": f"https://news.ycombinator.com/item?id={sid}",
            "text": article_text or "",
            "comments": comments,
            "image": None,
        })
    log.info(f"Hacker News: {len(stories)} stories fetched")
    return stories


def fetch_hn_comments(kid_ids, n, cfg):
    headers = {"User-Agent": cfg["network"]["user_agent"]}
    timeout = cfg["network"]["request_timeout"]
    comments = []
    for cid in kid_ids:
        if len(comments) >= n:
            break
        c = requests.get(
            f"https://hacker-news.firebaseio.com/v0/item/{cid}.json",
            headers=headers, timeout=timeout
        ).json()
        if not c or c.get("deleted") or c.get("dead") or not c.get("text"):
            continue
        comments.append({
            "author": c.get("by", "unknown"),
            "text": strip_html(c["text"]),
        })
    return comments


def extract_article(url, cfg):
    """Pull main readable text from an article URL. Best-effort — returns '' on failure."""
    if not url or not HAVE_TRAFILATURA:
        return ""
    try:
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            return ""
        text = trafilatura.extract(downloaded) or ""
        return text
    except Exception as e:
        log.warning(f"      article fetch failed for {url}: {e}")
        return ""


def fetch_reddit_posts(cfg):
    if not HAVE_FEEDPARSER:
        log.error("feedparser not installed — run `pip install feedparser` to use the Reddit source")
        return []

    n = cfg["sources"]["reddit"]["num_stories"]
    include_images = cfg["sources"]["reddit"]["include_images"]
    headline_only = cfg["sources"]["reddit"].get("headline_only", False)
    ua = cfg["network"]["user_agent"]

    posts = []
    for sub in cfg["sources"]["reddit"]["subreddits"]:
        feed_url = f"https://www.reddit.com/r/{sub}/top/.rss?t=day"
        log.info(f"Fetching top {n} posts from r/{sub} via RSS (today)...")
        try:
            parsed = feedparser.parse(feed_url, request_headers={"User-Agent": ua})
        except Exception as e:
            log.error(f"  r/{sub} RSS fetch failed: {e}")
            continue

        if parsed.bozo and not parsed.entries:
            log.error(f"  r/{sub} RSS parse failed ({parsed.bozo_exception}) — no entries. "
                       f"Feed may be private/banned/rate-limited.")
            continue

        entries = parsed.entries[:n]
        sub_posts = []
        for entry in entries:
            discussion_link = entry.get("link", "")
            title = entry.get("title", "(untitled)")
            summary_html = entry.get("summary", "") or ""

            link = discussion_link
            image = None
            num_comments = None

            if not headline_only:
                # Reddit's RSS <summary> embeds a thumbnail + "[link] [N comments]" html blob.
                # Pull the external article link out of it (falls back to the discussion link
                # itself for self-posts, where there is no separate external link).
                m = re.search(r'href="(https?://(?!www\.reddit\.com)[^"]+)"', summary_html)
                if m:
                    link = html.unescape(m.group(1))

                if include_images:
                    m_img = re.search(r'<img[^>]+src="([^"]+)"', summary_html)
                    if m_img:
                        image = html.unescape(m_img.group(1))

                m_comments = re.search(r'\[(\d+)\s+comments?\]', summary_html)
                if m_comments:
                    num_comments = int(m_comments.group(1))

            sub_posts.append({
                "source": f"r/{sub}",
                "title": title,
                "link": link,
                "points": None,          # not exposed via RSS
                "num_comments": num_comments,
                "hn_discussion": discussion_link,
                "text": "",              # RSS gives no selftext body, only the thumbnail/link blob
                "comments": [],
                "image": image,
            })

        posts.extend(sub_posts)
        log.info(f"  r/{sub}: {len(sub_posts)} posts fetched")

    log.info(f"Reddit: {len(posts)} posts fetched across {len(cfg['sources']['reddit']['subreddits'])} subreddit(s)")
    return posts


def fetch_rss_stories(cfg):
    if not HAVE_FEEDPARSER:
        log.error("feedparser not installed — run `pip install feedparser` to use RSS sources")
        return []

    sources = cfg.get("sources", {}).get("rss_sources", [])
    stories = []

    for src in sources:
        if not src.get("enabled", True):
            log.info(f"RSS source '{src.get('name', src.get('url'))}' disabled, skipping")
            continue

        name = src.get("name", src["url"])
        n = src.get("num_stories", 10)
        log.info(f"Fetching '{name}' RSS ({src['url']})...")

        try:
            parsed = feedparser.parse(src["url"])
        except Exception as e:
            log.error(f"  '{name}' feed fetch failed: {e}")
            continue

        if parsed.bozo and not parsed.entries:
            log.error(f"  '{name}' feed parse failed ({parsed.bozo_exception}) — no entries")
            continue

        entries = parsed.entries[:n]
        for entry in entries:
            image = None
            if "media_content" in entry and entry.media_content:
                image = entry.media_content[0].get("url")
            elif "media_thumbnail" in entry and entry.media_thumbnail:
                image = entry.media_thumbnail[0].get("url")

            summary = strip_html(entry.get("summary", "") or entry.get("description", ""))

            stories.append({
                "source": name,
                "title": entry.get("title", "(untitled)"),
                "link": entry.get("link", ""),
                "points": None,
                "num_comments": None,
                "hn_discussion": entry.get("link", ""),
                "text": summary,   # RSS excerpt — some outlets give full text, some just a teaser
                "comments": [],
                "image": image,
            })
        log.info(f"  '{name}': {len(entries)} stories fetched")

    log.info(f"RSS sources: {len(stories)} stories fetched across {len(sources)} feed(s)")
    return stories


def strip_html(raw):
    """Very small HTML->text cleanup for HN/Reddit comment fields."""
    text = html.unescape(raw)
    text = re.sub(r"<[^>]+>", "", text)
    return text.strip()


# ── Pagination ────────────────────────────────────────────────────

def paginate_text(text, words_per_page, max_pages):
    words = text.split()
    if not words:
        return [], False

    pages = []
    for i in range(0, len(words), words_per_page):
        pages.append(" ".join(words[i:i + words_per_page]))
        if len(pages) >= max_pages:
            break

    clipped = len(words) > max_pages * words_per_page
    return pages, clipped


# ── Templates ─────────────────────────────────────────────────────

INDEX_TEMPLATE = Template("""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ site_title }}</title>
<style>
  body { font-family: Georgia, serif; max-width: 40em; margin: 1em auto; padding: 0 1em; color: #111; }
  h1 { font-size: 1.6em; border-bottom: 2px solid #111; padding-bottom: .3em; }
  ul { list-style: none; padding: 0; }
  li { margin-bottom: 1.1em; line-height: 1.4; }
  a { color: #111; text-decoration: none; font-size: 1.15em; }
  .meta { display: block; font-size: 0.75em; color: #555; margin-top: .2em; }
</style>
</head><body>
<h1>{{ site_title }} — {{ date }}</h1>
<ul>
{% for s in stories %}
  <li>
    <a href="story{{ loop.index }}_page1.html">{{ s.title }}</a>
    <span class="meta">{{ s.source }}{% if s.points is not none %} · {{ s.points }} pts{% endif %}{% if s.num_comments is not none %} · {{ s.num_comments }} comments{% endif %}</span>
  </li>
{% endfor %}
</ul>
</body></html>
""")

STORY_TEMPLATE = Template("""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ story.title }}</title>
<style>
  body { font-family: Georgia, serif; max-width: 38em; margin: 1em auto; padding: 0 1em; color: #111; font-size: 1.15em; line-height: 1.5; }
  h1 { font-size: 1.4em; }
  .meta { color: #555; font-size: 0.8em; margin-bottom: 1em; }
  img { max-width: 100%; height: auto; display: block; margin: 1em 0; }
  .nav { display: flex; justify-content: space-between; margin-top: 2em; font-size: 1.1em; }
  .nav a { text-decoration: none; border: 1px solid #111; padding: .5em 1em; }
  .clipped { font-style: italic; color: #555; margin-top: 1em; }
  .comments { margin-top: 1.5em; border-top: 1px solid #999; padding-top: 1em; }
  .comment { margin-bottom: 1em; }
  .comment .author { font-weight: bold; }
</style>
</head><body>

{% if page_num == 1 %}
  <h1>{{ story.title }}</h1>
  <div class="meta">{{ story.source }}{% if story.points is not none %} · {{ story.points }} pts{% endif %}{% if story.num_comments is not none %} · {{ story.num_comments }} comments{% endif %} ·
    <a href="{{ story.link }}">original link</a>
    {% if story.hn_discussion and story.hn_discussion != story.link %} · <a href="{{ story.hn_discussion }}">discussion</a>{% endif %}
  </div>
  {% if story.image %}<img src="{{ story.image }}" alt="">{% endif %}
{% endif %}

{% if page_text %}
  <p>{{ page_text }}</p>
{% elif page_num == 1 %}
  <p><em>No article preview available — use the original link above.</em></p>
{% endif %}

{% if is_last_page and clipped %}
  <p class="clipped">— Clipped. Read the full piece at the <a href="{{ story.link }}">original link</a>. —</p>
{% endif %}

{% if is_last_page and story.comments %}
  <div class="comments">
    <strong>Top comments</strong>
    {% for c in story.comments %}
      <div class="comment">
        <div class="author">{{ c.author }}</div>
        <div>{{ c.text }}</div>
      </div>
    {% endfor %}
  </div>
{% endif %}

<div class="nav">
  {% if page_num > 1 %}<a href="story{{ story_num }}_page{{ page_num - 1 }}.html">« Prev</a>{% else %}<span></span>{% endif %}
  <a href="index.html">Index</a>
  {% if not is_last_page %}<a href="story{{ story_num }}_page{{ page_num + 1 }}.html">Next »</a>{% else %}<span></span>{% endif %}
</div>

</body></html>
""")


# ── Build ─────────────────────────────────────────────────────────

def build(cfg):
    import datetime

    start = datetime.datetime.now()
    out_dir = cfg["output"]["dir"]
    os.makedirs(out_dir, exist_ok=True)

    old_files = glob.glob(os.path.join(out_dir, "story*_page*.html"))
    for f in old_files:
        os.remove(f)
    log.info(f"Cleared {len(old_files)} stale page(s) from previous run")

    stories = []
    if cfg["sources"]["hackernews"]["enabled"]:
        stories += fetch_hn_stories(cfg)
    else:
        log.info("Hacker News source disabled, skipping")

    if cfg["sources"]["reddit"]["enabled"]:
        stories += fetch_reddit_posts(cfg)
    else:
        log.info("Reddit source disabled, skipping")

    if cfg.get("sources", {}).get("rss_sources"):
        stories += fetch_rss_stories(cfg)
    else:
        log.info("No RSS sources configured, skipping")

    if not stories:
        log.error("No stories fetched from any source — aborting, leaving old site untouched is NOT guaranteed since stale pages were already cleared")
        sys.exit(1)

    words_per_page = cfg["pagination"]["words_per_page"]
    max_pages = cfg["pagination"]["max_pages_per_story"]

    log.info(f"Paginating {len(stories)} stories (max {max_pages} pages each, {words_per_page} words/page)...")
    total_pages_written = 0
    clipped_count = 0

    for i, story in enumerate(stories, start=1):
        pages, clipped = paginate_text(story["text"], words_per_page, max_pages)
        if not pages:
            pages = [""]  # still emit one page (title/meta/link only)
        if clipped:
            clipped_count += 1

        for p_idx, page_text in enumerate(pages, start=1):
            html_out = STORY_TEMPLATE.render(
                story=story,
                story_num=i,
                page_num=p_idx,
                page_text=page_text,
                is_last_page=(p_idx == len(pages)),
                clipped=clipped,
            )
            with open(os.path.join(out_dir, f"story{i}_page{p_idx}.html"), "w") as f:
                f.write(html_out)
            total_pages_written += 1

        log.debug(f"  story{i}: {len(pages)} page(s){' [clipped]' if clipped else ''} — {story['title']}")

    index_html = INDEX_TEMPLATE.render(
        site_title=cfg["output"]["site_title"],
        date=datetime.date.today().isoformat(),
        stories=stories,
    )
    with open(os.path.join(out_dir, "index.html"), "w") as f:
        f.write(index_html)

    elapsed = (datetime.datetime.now() - start).total_seconds()
    log.info(
        f"Done in {elapsed:.1f}s — {len(stories)} stories, {total_pages_written} pages "
        f"({clipped_count} clipped) -> {out_dir}/index.html"
    )


if __name__ == "__main__":
    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"
    cfg = load_config(config_path)
    level_name = cfg.get("logging", {}).get("level", "INFO")
    log.setLevel(getattr(logging, level_name.upper(), logging.INFO))
    build(cfg)
