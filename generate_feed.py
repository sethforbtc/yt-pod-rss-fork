#!/usr/bin/env python3
import argparse
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone


ITUNES_NS = "http://www.itunes.com/podcast-1.0.dtd"

ET.register_namespace("atom", "http://www.w3.org/2005/Atom")
ET.register_namespace("itunes", ITUNES_NS)

NAME_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")

# GitHub Pages published sites may be no larger than 1 GB. Keep 100 MB headroom.
PAGES_SITE_LIMIT_BYTES = 1_000_000_000
DEFAULT_PAGES_BUDGET_BYTES = 900_000_000

# Prefer YouTube itag 139 (~48 kbps HE-AAC m4a). Speech stays listenable and
# each episode is far smaller than bestaudio (~128 kbps m4a).
AUDIO_FORMAT = "139/worstaudio[ext=m4a]/bestaudio[abr<=64]/worstaudio/bestaudio"

# Session-level YouTube failures. A successful download run leaves these unset.
_YT_SESSION = {
    "cookies_invalid": False,
    "bot_check": False,
    "rate_limited": False,
}


class SessionBlockedError(RuntimeError):
    """YouTube rejected this session; further downloads will not succeed."""


def reset_youtube_session_state():
    _YT_SESSION["cookies_invalid"] = False
    _YT_SESSION["bot_check"] = False
    _YT_SESSION["rate_limited"] = False


def note_youtube_message(msg):
    """Record cookie, bot-check, and rate-limit signals from yt-dlp output."""
    text = str(msg or "")
    lower = text.lower()
    if "no longer valid" in lower and "cookie" in lower:
        _YT_SESSION["cookies_invalid"] = True
    if "not a bot" in lower or ("sign in to confirm" in lower and "bot" in lower):
        _YT_SESSION["bot_check"] = True
    if "rate-limited" in lower or "rate limited" in lower:
        _YT_SESSION["rate_limited"] = True


def session_blocked_reason():
    if _YT_SESSION["cookies_invalid"]:
        return "YouTube account cookies are no longer valid"
    if _YT_SESSION["bot_check"]:
        return "YouTube returned a bot-check"
    if _YT_SESSION["rate_limited"]:
        return "YouTube rate-limited this session"
    return None


def raise_if_session_blocked():
    reason = session_blocked_reason()
    if reason:
        raise SessionBlockedError(reason)


class YoutubeSessionLogger:
    """Forward yt-dlp warnings/errors and watch for session-blocking messages."""

    def debug(self, msg, *args, **kwargs):
        note_youtube_message(msg)

    def info(self, msg, *args, **kwargs):
        note_youtube_message(msg)

    def warning(self, msg, *args, **kwargs):
        note_youtube_message(msg)
        if msg:
            print(msg, file=sys.stderr)

    def error(self, msg, *args, **kwargs):
        note_youtube_message(msg)
        if msg:
            print(msg, file=sys.stderr)


_YTDLP_LOGGER = YoutubeSessionLogger()


def _ensure_deno_on_path():
    """yt-dlp's JS challenge solver (EJS) needs Deno on PATH. If it's missing,
    look in the standard install locations and prepend it."""
    if shutil.which("deno"):
        return
    candidates = [
        os.path.expanduser(r"~\.deno\bin"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\DenoLand.Deno_Microsoft.Winget.Source_8wekyb3d8bbwe"),
    ]
    for d in candidates:
        exe = os.path.join(d, "deno.exe" if os.name == "nt" else "deno")
        if os.path.isfile(exe):
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            return


_ensure_deno_on_path()

# YouTube channel references inside video descriptions
YT_LINK_RE = re.compile(
    r"https?://(?:www\.|m\.)?youtube\.com/(@[^/\s\"'<>()]+|(?:channel|c|user)/[A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)
HANDLE_RE = re.compile(r"(?<![\w@.])@([A-Za-z0-9][A-Za-z0-9_.\-]{2,30})")


def itunes(tag):
    return f"{{{ITUNES_NS}}}{tag}"


def parse_args():
    parser = argparse.ArgumentParser(description="Generate an RSS 2.0 podcast feed from YouTube channels/playlists.")
    parser.add_argument("url", nargs="?", help="YouTube channel or playlist URL")
    parser.add_argument("-o", "--output", default=None, help="Output RSS file (default: {name}.xml)")
    parser.add_argument("-n", "--num-videos", type=int, default=20, help="Number of recent videos per source (default: 20)")
    parser.add_argument("-c", "--config", default="config.yml", help="Config file (default: config.yml)")
    parser.add_argument("--feed", default=None, help="Process only this feed name from the config")
    parser.add_argument("--test", action="store_true", help="Use sample test data instead of YouTube")
    return parser.parse_args()


def load_config(path):
    if not os.path.exists(path):
        return None
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    except ImportError:
        print("Install pyyaml: pip install pyyaml", file=sys.stderr)
        sys.exit(1)


def validate_name(name):
    if not NAME_RE.match(name):
        print(f"Invalid feed name: {name!r}. Use only letters, digits, hyphens, underscores.", file=sys.stderr)
        sys.exit(1)


def _is_short(entry):
    title = (entry.get("title") or "").lower()
    if "#shorts" in title:
        return True
    duration = entry.get("duration")
    if duration is not None and duration <= 60:
        return True
    return False


def resolve_cookies():
    cookies_path = os.path.join(os.path.dirname(__file__), "cookies.txt")
    if os.path.exists(cookies_path):
        return cookies_path
    env_cookies = os.environ.get("YT_COOKIES")
    if env_cookies:
        tmp = os.path.join(os.path.dirname(__file__), ".cookies_tmp.txt")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(env_cookies)
        return tmp
    return None


def base_opts(player_client=None):
    opts = {
        "quiet": True,
        "remote_components": ["ejs:github"],
        "logger": _YTDLP_LOGGER,
    }
    if player_client:
        opts["extractor_args"] = {"youtube": {"player_client": [player_client]}}
    cookie_file = resolve_cookies()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    return opts


def download_audio(video_id, media_dir, feed_name, player_client=None):
    import yt_dlp

    download_opts = {
        **base_opts(player_client),
        "format": AUDIO_FORMAT,
        "outtmpl": os.path.join(media_dir, "%(id)s.%(ext)s"),
        "nooverwrites": True,
    }
    with yt_dlp.YoutubeDL(download_opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)

    ext = info.get("ext", "m4a")
    filepath = os.path.join(media_dir, f"{video_id}.{ext}")
    if not os.path.exists(filepath):
        from glob import glob
        matches = glob(os.path.join(media_dir, f"{video_id}.*"))
        filepath = matches[0] if matches else filepath

    size = os.path.getsize(filepath)
    mime = "audio/mp4" if ext == "m4a" else f"audio/{ext}"
    rel_path = f"media/{feed_name}/{video_id}.{ext}"
    return info, rel_path, mime, size


def pages_size_budget():
    """Byte budget for published audio + XML + artwork. 0 disables trimming."""
    raw = os.environ.get("PAGES_SIZE_BUDGET")
    if raw is None:
        return DEFAULT_PAGES_BUDGET_BYTES
    raw = raw.strip().lower()
    if raw in ("", "0", "off", "none", "false"):
        return 0
    return int(raw)


def dir_size(path):
    total = 0
    if not os.path.isdir(path):
        return 0
    for root, _, files in os.walk(path):
        for fn in files:
            fp = os.path.join(root, fn)
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def local_audio_path(video):
    rel = video.get("audio_url") or ""
    if not rel:
        return ""
    return os.path.join(os.path.dirname(__file__), rel)


def delete_video_audio(video):
    path = local_audio_path(video)
    if path and os.path.isfile(path):
        os.remove(path)


def prune_feed_media(feed_name, keep_ids):
    media_dir = os.path.join(os.path.dirname(__file__), "media", feed_name)
    if not os.path.isdir(media_dir):
        return
    for fn in os.listdir(media_dir):
        vid = os.path.splitext(fn)[0]
        if vid not in keep_ids:
            fp = os.path.join(media_dir, fn)
            if os.path.isfile(fp):
                os.remove(fp)


def collect_videos(name, media_dir, source_url, num_videos, player_client=None, include_shorts=False, size_budget=0):
    """Fetch up to num_videos entries from one channel or playlist URL and download their audio.

    Channel listings are newest first. When size_budget is set, stop downloading
    older videos once the downloaded audio already fills the budget.
    Stops after num_videos download candidates, including failed ones, so a
    blocked session cannot walk the whole channel listing.
    Returns (source_title, videos).
    """
    import yt_dlp

    url = source_url.strip().rstrip("/")
    is_playlist = "list=" in url
    if is_playlist:
        fetch_url = url
    else:
        fetch_url = url if url.endswith("/videos") else url + "/videos"

    try:
        with yt_dlp.YoutubeDL({**base_opts(player_client), "extract_flat": "in_playlist"}) as ydl:
            info = ydl.extract_info(fetch_url, download=False)
    except SessionBlockedError:
        raise
    except Exception as e:
        note_youtube_message(e)
        raise_if_session_blocked()
        raise

    raise_if_session_blocked()

    channel_title = info.get("channel") or info.get("playlist_title") or info.get("title") or ""
    entries = info.get("entries") or []
    if not entries:
        print(f"  No videos found at {source_url}.", file=sys.stderr)
        return channel_title, []

    videos = []
    candidates = 0
    audio_bytes = 0
    is_playlist = "list=" in url
    for entry in entries:
        # Cap attempts at num_videos, not just successful downloads. Failed
        # downloads used to leave len(videos) unchanged and crawl the listing.
        if candidates >= num_videos or len(videos) >= num_videos:
            break
        raise_if_session_blocked()
        if not include_shorts and _is_short(entry):
            continue

        candidates += 1
        vid = entry["id"]
        print(f"  Downloading {vid}...", file=sys.stderr)
        try:
            vinfo, rel_path, mime, size = download_audio(vid, media_dir, name, player_client)
        except SessionBlockedError:
            raise
        except Exception as e:
            note_youtube_message(e)
            print(f"  Error downloading {vid}: {e}", file=sys.stderr)
            raise_if_session_blocked()
            continue

        raise_if_session_blocked()

        videos.append({
            "title": vinfo.get("title", entry.get("title", "")),
            "description": vinfo.get("description") or entry.get("description", ""),
            "published": vinfo.get("upload_date") or entry.get("upload_date", ""),
            "url": f"https://www.youtube.com/watch?v={vid}",
            "video_id": vid,
            "audio_url": rel_path,
            "audio_type": mime,
            "length": size,
            "channel_title": channel_title,
        })
        audio_bytes += size
        # Channel /videos pages are newest first. Once audio alone fills the
        # budget, older downloads cannot be published.
        if size_budget and not is_playlist and audio_bytes >= size_budget:
            print(
                f"  Size budget: stopping downloads after {len(videos)} episodes "
                f"({audio_bytes} audio bytes).",
                file=sys.stderr,
            )
            break

    if candidates and not videos:
        raise RuntimeError(f"Could not download any videos from {source_url}")

    return channel_title, videos


def process_feed(name, feed_cfg, num_videos, player_client=None, size_budget=0):
    """Process one feed, which may combine multiple channels and playlists into a single feed.

    Accepted source keys (all optional, can be combined):
      channel_url: single channel (legacy config format)
      channels:    list of channel URLs
      playlists:   list of playlist URLs
      include_shorts: if true, keep videos <= 60s (default false)
    """
    media_dir = os.path.join(os.path.dirname(__file__), "media", name)
    os.makedirs(media_dir, exist_ok=True)

    sources = []
    if feed_cfg.get("channel_url"):
        sources.append(feed_cfg["channel_url"])
    sources.extend(feed_cfg.get("channels") or [])
    sources.extend(feed_cfg.get("playlists") or [])
    if not sources:
        print(f"Feed {name} has no sources defined.", file=sys.stderr)
        return [], []

    include_shorts = bool(feed_cfg.get("include_shorts", False))
    client = player_client or feed_cfg.get("player_client") or None

    all_videos = []
    seen_ids = set()
    source_titles = []
    for src in sources:
        src = (src or "").strip()
        if not src:
            continue
        kind = "playlist" if "list=" in src else "channel"
        print(f"  Source ({kind}): {src}", file=sys.stderr)
        try:
            title, vids = collect_videos(
                name, media_dir, src, num_videos, client, include_shorts, size_budget
            )
        except SessionBlockedError:
            raise
        except Exception as e:
            note_youtube_message(e)
            print(f"  Error processing source {src}: {e}", file=sys.stderr)
            raise_if_session_blocked()
            continue
        if title and title not in source_titles:
            source_titles.append(title)
        for v in vids:
            if v["video_id"] in seen_ids:
                continue
            seen_ids.add(v["video_id"])
            all_videos.append(v)

    # Newest first across all sources
    all_videos.sort(key=lambda v: str(v.get("published") or ""), reverse=True)
    return all_videos, source_titles


# Kept for backwards compatibility
def process_channel(name, channel_url, num_videos, player_client=None):
    videos, _ = process_feed(
        name, {"channel_url": channel_url}, num_videos, player_client, pages_size_budget()
    )
    return videos


def load_test_data():
    test_data_path = os.path.join(os.path.dirname(__file__), "test_data.json")
    if not os.path.exists(test_data_path):
        return None
    with open(test_data_path, "r", encoding="utf-8") as f:
        return json.load(f)


def generate_sample_videos(feed_name="sample"):
    return [
        {
            "title": "Understanding Quantum Computing",
            "description": "A deep dive into the world of quantum computing. Feat. @AdaLovelaceLab https://www.youtube.com/@AdaLovelaceLab",
            "published": "20260315",
            "url": "https://www.youtube.com/watch?v=sample1",
            "video_id": "sample1",
            "audio_url": f"media/{feed_name}/sample1.mp3",
            "audio_type": "audio/mpeg",
            "length": 12345678,
            "channel_title": "Sample Channel",
        },
        {
            "title": "Python 3.14 New Features Explained",
            "description": "Exploring the latest features in Python 3.14.",
            "published": "20260310",
            "url": "https://www.youtube.com/watch?v=sample2",
            "video_id": "sample2",
            "audio_url": f"media/{feed_name}/sample2.mp3",
            "audio_type": "audio/mpeg",
            "length": 23456789,
            "channel_title": "Sample Channel",
        },
        {
            "title": "Building CLI Tools in Rust",
            "description": "Step-by-step guide to building CLI tools using Rust.",
            "published": "20260305",
            "url": "https://www.youtube.com/watch?v=sample3",
            "video_id": "sample3",
            "audio_url": f"media/{feed_name}/sample3.mp3",
            "audio_type": "audio/mpeg",
            "length": 34567890,
            "channel_title": "Sample Channel",
        },
        {
            "title": "The Future of AI Assistants",
            "description": "A discussion about AI-powered assistants.",
            "published": "20260228",
            "url": "https://www.youtube.com/watch?v=sample4",
            "video_id": "sample4",
            "audio_url": f"media/{feed_name}/sample4.mp3",
            "audio_type": "audio/mpeg",
            "length": 45678901,
            "channel_title": "Sample Channel",
        },
        {
            "title": "Docker for Beginners",
            "description": "Everything you need to get started with Docker.",
            "published": "20260220",
            "url": "https://www.youtube.com/watch?v=sample5",
            "video_id": "sample5",
            "audio_url": f"media/{feed_name}/sample5.mp3",
            "audio_type": "audio/mpeg",
            "length": 56789012,
            "channel_title": "Sample Channel",
        },
    ]


def parse_pub_date(published):
    if not published:
        return ""
    if isinstance(published, str) and len(published) == 8:
        dt = datetime(int(published[:4]), int(published[4:6]), int(published[6:8]), tzinfo=timezone.utc)
        return dt.strftime("%a, %d %b %Y %H:%M:%S %z")
    if isinstance(published, (int, float)):
        dt = datetime.fromtimestamp(published, tz=timezone.utc)
        return dt.strftime("%a, %d %b %Y %H:%M:%S %z")
    return str(published)


def format_date_prefix(published):
    """Return the publish date as YYYY-MM-DD for use in episode titles, or ''."""
    p = str(published or "")
    if len(p) == 8 and p.isdigit():
        return f"{p[:4]}-{p[4:6]}-{p[6:8]}"
    return ""


def referenced_channels(description):
    """Extract YouTube channel references (links and bare @handles) from a description."""
    if not description:
        return []
    refs = []
    seen = set()

    def add(ref):
        key = ref.lower()
        if key not in seen:
            seen.add(key)
            refs.append(ref)

    for m in YT_LINK_RE.finditer(description):
        add(f"https://www.youtube.com/{m.group(1)}")

    # Bare @handles: search with links removed so URL handles aren't counted twice
    linkless = YT_LINK_RE.sub(" ", description)
    for m in HANDLE_RE.finditer(linkless):
        add(f"https://www.youtube.com/@{m.group(1)}")

    return refs


def resolve_url(path_or_url, site_url):
    if not path_or_url:
        return ""
    if path_or_url.startswith(("http://", "https://")):
        return path_or_url
    if site_url:
        return f"{site_url}/{path_or_url.lstrip('/')}"
    return path_or_url


def generate_rss(videos, channel_url, name, meta=None):
    meta = meta or {}
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    site_url = os.environ.get("SITE_URL", "").rstrip("/")

    channel_title = meta.get("title") or (videos[0]["channel_title"] if videos else name)
    description = meta.get("description") or f"Podcast feed for {channel_title}"
    language = meta.get("language") or "en-us"
    author = meta.get("author") or channel_title
    owner_name = meta.get("owner_name") or author
    owner_email = meta.get("owner_email") or ""
    artwork_url = resolve_url(meta.get("artwork"), site_url)
    feed_url = resolve_url(f"{name}.xml", site_url)

    ET.SubElement(channel, "title").text = channel_title
    ET.SubElement(channel, "link").text = meta.get("link") or channel_url

    atom_link = ET.SubElement(channel, "{http://www.w3.org/2005/Atom}link")
    atom_link.set("href", feed_url)
    atom_link.set("rel", "self")
    atom_link.set("type", "application/rss+xml")

    ET.SubElement(channel, "language").text = language
    ET.SubElement(channel, "lastBuildDate").text = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S %z")
    ET.SubElement(channel, "description").text = description

    ET.SubElement(channel, itunes("author")).text = author
    if owner_email:
        owner = ET.SubElement(channel, itunes("owner"))
        ET.SubElement(owner, itunes("name")).text = owner_name
        ET.SubElement(owner, itunes("email")).text = owner_email

    if artwork_url:
        ET.SubElement(channel, itunes("image"), href=artwork_url)

    category = meta.get("category")
    if category:
        cat = ET.SubElement(channel, itunes("category"), text=category)
        if meta.get("subcategory"):
            ET.SubElement(cat, itunes("category"), text=meta["subcategory"])

    ET.SubElement(channel, itunes("explicit")).text = "true" if meta.get("explicit") else "false"
    ET.SubElement(channel, itunes("type")).text = meta.get("type") or "episodic"

    image = ET.SubElement(channel, "image")
    ET.SubElement(image, "url").text = artwork_url or "https://www.google.com/s2/favicons?domain=youtube.com&sz=128"
    ET.SubElement(image, "title").text = channel_title
    ET.SubElement(image, "link").text = meta.get("link") or channel_url

    for v in videos:
        item = ET.SubElement(channel, "item")

        # Publish date goes in the episode title: "[YYYY-MM-DD] Original Title"
        title_text = v["title"]
        date_prefix = format_date_prefix(v.get("published"))
        if date_prefix:
            title_text = f"[{date_prefix}] {title_text}"
        ET.SubElement(item, "title").text = title_text

        ET.SubElement(item, "link").text = v["url"]
        ET.SubElement(item, "guid", isPermaLink="true").text = v["url"]

        pub_date = parse_pub_date(v.get("published"))
        if pub_date:
            ET.SubElement(item, "pubDate").text = pub_date

        # Episode description = source description + referenced YouTube channels
        desc = v.get("description") or ""
        refs = referenced_channels(desc)
        if refs:
            desc = desc.rstrip() + "\n\nChannels referenced:\n" + "\n".join(f"- {r}" for r in refs)
        if desc:
            ET.SubElement(item, "description").text = desc

        ET.SubElement(item, itunes("explicit")).text = "true" if meta.get("explicit") else "false"

        if v.get("audio_url"):
            enc = ET.SubElement(item, "enclosure")
            audio_url = v["audio_url"]
            if site_url:
                audio_url = f"{site_url}/{audio_url.lstrip('/')}"
            enc.set("url", audio_url)
            enc.set("type", v.get("audio_type", "audio/mpeg"))
            enc.set("length", str(v.get("length", "0")))

    raw = ET.tostring(rss, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + raw


def write_feed(videos, channel_url, name, output_path, meta=None):
    rss_xml = generate_rss(videos, channel_url, name, meta)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(rss_xml)
    print(f"  Written {output_path} with {len(videos)} items.", file=sys.stderr)
    return rss_xml


def trim_to_size_budget(videos, channel_url, name, output_path, meta, size_budget):
    """Keep newest episodes whose audio + XML + artwork fit in size_budget.

    Uses measured downloaded file sizes. Drops older items and deletes their
    audio files so they are not copied into the published site.
    """
    if not size_budget:
        write_feed(videos, channel_url, name, output_path, meta)
        prune_feed_media(name, {v.get("video_id") for v in videos})
        return videos

    artwork_bytes = dir_size(os.path.join(os.path.dirname(__file__), "artwork"))
    kept = list(videos)
    dropped = 0
    while kept:
        rss_xml = generate_rss(kept, channel_url, name, meta)
        xml_bytes = len(rss_xml.encode("utf-8"))
        audio_bytes = sum(int(v.get("length") or 0) for v in kept)
        total = audio_bytes + xml_bytes + artwork_bytes
        if total <= size_budget or len(kept) == 1:
            if total > size_budget:
                print(
                    f"  Size budget: newest episode alone is {total} bytes, "
                    f"over budget {size_budget}.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"  Size budget: keeping {len(kept)} newest episodes, "
                    f"{total} bytes of audio+XML+artwork (budget {size_budget}, "
                    f"Pages limit {PAGES_SITE_LIMIT_BYTES}). Dropped {dropped}.",
                    file=sys.stderr,
                )
            break
        oldest = kept.pop()
        dropped += 1
        print(
            f"  Size budget: dropping older episode {oldest.get('video_id')} "
            f"({oldest.get('length')} bytes).",
            file=sys.stderr,
        )
        delete_video_audio(oldest)

    prune_feed_media(name, {v.get("video_id") for v in kept})
    write_feed(kept, channel_url, name, output_path, meta)
    return kept


def refuse_empty_or_blocked_feed(name, videos):
    """Fail closed so an empty or session-blocked run cannot publish."""
    reason = session_blocked_reason()
    if reason:
        print(
            f"Feed generation failed: {reason}. Refusing to write or publish.",
            file=sys.stderr,
        )
        sys.exit(1)
    if not videos:
        print(
            f"Feed {name} has 0 downloaded items; refusing to write or publish an empty feed.",
            file=sys.stderr,
        )
        sys.exit(1)


def main():
    args = parse_args()
    reset_youtube_session_state()

    if args.test:
        feed_name = args.url or "test"
        videos = generate_sample_videos(feed_name)
        output = args.output or f"{feed_name}.xml"
        channel_url = "https://youtube.com/@test"
        write_feed(videos, channel_url, feed_name, output)
        return

    try:
        if args.url:
            feed_name = "feed"
            output = args.output or f"{feed_name}.xml"
            validate_name(feed_name)
            budget = pages_size_budget()
            videos, _ = process_feed(
                feed_name, {"channel_url": args.url}, args.num_videos, size_budget=budget
            )
            refuse_empty_or_blocked_feed(feed_name, videos)
            trim_to_size_budget(videos, args.url, feed_name, output, {}, budget)
            return

        config = load_config(args.config)
        if not config:
            print(f"No config file found at {args.config}", file=sys.stderr)
            sys.exit(1)

        feeds = config.get("feeds", [])
        if args.feed:
            feeds = [f for f in feeds if f.get("name") == args.feed]
            if not feeds:
                print(f"Feed {args.feed!r} not found in {args.config}", file=sys.stderr)
                sys.exit(1)
        if not feeds:
            print("No feeds defined in config.yml", file=sys.stderr)
            sys.exit(1)

        for feed in feeds:
            name = (feed.get("name") or "").strip()
            url = (feed.get("channel_url") or "").strip()
            if not name or (not url and not feed.get("channels") and not feed.get("playlists")):
                print("Skipping feed with missing name or sources", file=sys.stderr)
                continue
            validate_name(name)
            num = feed.get("num_videos") or args.num_videos
            output = args.output or f"{name}.xml"
            print(f"Processing feed: {name}", file=sys.stderr)
            budget = pages_size_budget()
            videos, source_titles = process_feed(name, feed, num, size_budget=budget)
            refuse_empty_or_blocked_feed(name, videos)
            if source_titles and not feed.get("title"):
                feed["title"] = ", ".join(source_titles)
            trim_to_size_budget(
                videos, url or (feed.get("channels") or [""])[0], name, output, feed, budget
            )
    except SessionBlockedError as e:
        print(
            f"Feed generation failed: {e}. Refusing to write or publish.",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
