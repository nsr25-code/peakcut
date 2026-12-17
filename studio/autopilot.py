"""Autopilot engine: automatically hunts for top-performing viral videos,
queues them in PeakCut, extracts 30-40s viral clips, and auto-posts to YouTube Shorts.

Supports dual dedicated pipelines:
1. GTA Channel: "Hype Drip Clips" (yt_UC5Ds3s_ijysctdQIULSRxOQ) -> GTA V / GTA 6 viral moments
2. Free Fire Channel: "NSR FF LIVE" (yt_UCBfk2Dy1TuLk4Hh4ADzOZqw) -> Garena Free Fire clutches, headshots & funny moments

Core Rules for both channels:
- Strictly 4 clips per day
- Fixed slots: 07:30 AM, 11:30 AM, 03:30 PM, 07:30 PM
- Only score >= 90%
- Immediate local mp4 deletion after YouTube upload
- 4-day rolling buffer ahead
"""
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import httpx

from . import accounts, auth, config, creators, ctx, jobs

_lock = threading.RLock()
_queue_lock = threading.Lock()
_FILE = config.DATA_DIR / "autopilot.json"

# ==========================================
# GTA CONFIGURATION (Hype Drip Clips)
# ==========================================
GTA_ACCOUNT_ID = "yt_UC5Ds3s_ijysctdQIULSRxOQ"
GTA_CREATOR_ID = "viral-podcasts-mindset"

GTA_TARGET_CHANNELS = [
    # US / Western English GTA Creators (strictly US-audience compatible)
    {"name": "GrayStillPlays", "url": "https://www.youtube.com/@GrayStillPlays/videos"},
    {"name": "TGG", "url": "https://www.youtube.com/@TGG_/videos"},
    {"name": "DarkViperAU", "url": "https://www.youtube.com/@DarkViperAU/videos"},
    {"name": "Jelly", "url": "https://www.youtube.com/@Jelly/videos"},
    {"name": "Slogo", "url": "https://www.youtube.com/@slogo/videos"},
    {"name": "Kwebbelkop", "url": "https://www.youtube.com/@kwebbelkop/videos"},
    {"name": "Whatever57010", "url": "https://www.youtube.com/@whatever57010/videos"},
    {"name": "Broughy1322", "url": "https://www.youtube.com/@Broughy/videos"},
]

GTA_SEARCH_QUERIES = [
    "ytsearch20:GTA 6 gameplay chaos funny moments trending 2026",
    "ytsearch20:GTA 5 funny moments best viral clips new",
    "ytsearch20:GTA 5 impossible stunt race challenge 2026",
    "ytsearch20:GTA 5 darkviperau chaos mod best moments",
    "ytsearch20:GTA 5 RP funny police chase escape moments",
    "ytsearch20:GTA 5 myths busted crazy secrets 2026",
    "ytsearch20:GTA 5 jelly funny stunts and fails viral",
    "ytsearch20:GTA 5 graystillplays impossible race challenge",
    "ytsearch20:GTA 5 mega ramp impossible car crash challenge",
    "ytsearch20:GTA 5 5 star police chase funny escape fails",
]

GTA_KEYWORDS = [
    "GTA", "GRAND THEFT AUTO", "GTA5", "GTA 5", "GTA V", "GTAV",
    "GTA6", "GTA 6", "GTA VI", "GTAVI", "GTA ONLINE", "GTA RP",
    "LOS SANTOS", "VICE CITY", "TREVOR", "FRANKLIN", "MICHAEL",
    "LESTER", "CHOP", "LAMAR"
]


_UNSUPPORTED_SCRIPT_RE = re.compile(
    r"[\u0400-\u04FF\u0600-\u06FF\u0980-\u09FF\u0E00-\u0E7F\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]"
)


def is_supported_language_title(title: str) -> bool:
    """Keep English, Hinglish, and Hindi titles; skip Arabic, Bengali, Russian, CJK, etc."""
    return bool(title) and not _UNSUPPORTED_SCRIPT_RE.search(title)


GTA_EXCLUDE_WORDS = (
    "SETUP TOUR", "ROOM TOUR", "UNBOXING", "MEETUP", "Q&A", "CHANNEL UPDATE",
    "REACTING TO MY", "COMPILATION", "TOP 100", "TOP 500",
    "FEATURES", "MECHANICS", "FIXING", "LEAKED", "CONFIRMED", "ANALYZING",
    "EVERYTHING YOU", "TALK ABOUT", "THINGS I WANT", "NEWS", "BREAKDOWN",
    "DISCUSSION", "SPECULATION", "TRAILER BREAKDOWN", "WE NEED TO TALK",
    "PATCH NOTES", "NEW UPDATE", "DLC UPDATE",
    "FEELS NOTHING LIKE", "COMPARISON", "REVIEW", "ESSAY", "EXPLAINED",
    "OPINION", "WORSE THAN", "WHY GTA"
)
_GTA_EXCLUDE_RE = re.compile(r"\b(?:VLOG|VLOGS|HINDI|URDU|BHAI|KAISE|KYA|DEKHO|KYUKI|GAMERZ)\b")
_GTA_INDIA_CREATORS = (
    "TECHNO GAMERZ", "MYTHPAT", "UJJWAL", "LIVE INSAAN", "TRIGGERED INSAAN",
    "CHAPATI", "LOGGY", "TOTAL GAMING", "GAMERFLEET", "HINDUSTANI",
)
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


def _freshness_multiplier(views: float, days_ago: float) -> float:
    """Strongly boost brand-new 0-7d uploads in the 10K-400K sweet spot; penalize old or over-clipped 1.5M+ giants."""
    m = 1.0
    if days_ago <= 1.5:
        m *= 3.5
    elif days_ago <= 3.0:
        m *= 2.4
    elif days_ago <= 7.0:
        m *= 1.5
    elif days_ago <= 14.0:
        m *= 0.6
    else:
        m *= 0.05

    if views > 1_500_000:
        m *= 0.35
    elif 10_000 <= views <= 400_000 and days_ago <= 7.0:
        m *= 2.0
    elif views < 3_000:
        m *= 0.3
    return m


def is_gta_video(title: str) -> bool:
    """Strictly checks whether a video title belongs to English/US-friendly GTA content."""
    if not is_supported_language_title(title) or _DEVANAGARI_RE.search(title or ""):
        return False
    t = (title or "").upper()
    if any(k in t for k in GTA_EXCLUDE_WORDS) or any(k in t for k in _GTA_INDIA_CREATORS) or _GTA_EXCLUDE_RE.search(t):
        return False
    return any(k in t for k in GTA_KEYWORDS)


def gta_public_demand_score(item: dict) -> float:
    """Calculate the public demand, view velocity, and viral interest score of a GTA video."""
    views = float(item.get("views") or 0)
    days_ago = max(0.5, float(item.get("days_ago") or 14))
    velocity = views / (days_ago ** 0.6)
    title = (item.get("title") or "").upper()
    multiplier = _freshness_multiplier(views, days_ago)

    if any(k in title for k in ["GTA 6", "GTA VI", "VICE CITY"]):
        multiplier *= 3.0
    if any(k in (item.get("channel") or "").upper() for k in ["GRAYSTILLPLAYS", "TGG", "DARKVIPERAU", "JELLY", "SLOGO"]):
        multiplier *= 1.4
    if any(k in title for k in ["IMPOSSIBLE", "HARDEST", "WORLD RECORD", "WORLD'S"]):
        multiplier *= 2.0
    if any(k in title for k in ["FUNNY", "FAILS", "MOMENTS", "HILARIOUS", "FIST FIGHT"]):
        multiplier *= 1.8
    if any(k in title for k in ["POLICE", "CHASE", "5 STAR", "BUSTED", "ESCAPE"]):
        multiplier *= 1.6
    if any(k in title for k in ["HEIST", "STEALING", "STOLE", "SUPERCAR", "SECRET", "MYTH"]):
        multiplier *= 1.5

    return velocity * multiplier


# ==========================================
# FREE FIRE CONFIGURATION (NSR FF LIVE)
# ==========================================
FREEFIRE_ACCOUNT_ID = "yt_UCBfk2Dy1TuLk4Hh4ADzOZqw"
FREEFIRE_CREATOR_ID = "freefire-viral-moments"

FREEFIRE_TARGET_CHANNELS = [
    {"name": "Total Gaming", "url": "https://www.youtube.com/@TotalGaming093/videos"},
    {"name": "Desi Gamers", "url": "https://www.youtube.com/@DesiGamers_/videos"},
    {"name": "Gyan Gaming", "url": "https://www.youtube.com/@GyanGaming/videos"},
    {"name": "A_S Gaming", "url": "https://www.youtube.com/@A_S_Gaming/videos"},
    {"name": "Lokesh Gamer", "url": "https://www.youtube.com/@LokeshGamer/videos"},
    {"name": "Raistar", "url": "https://www.youtube.com/@raistar/videos"},
    {"name": "TWO-SIDE GAMERS", "url": "https://www.youtube.com/@TwoSideGamers/videos"},
    {"name": "Badge 99", "url": "https://www.youtube.com/@Badge99/videos"},
    {"name": "Tonde Gamer", "url": "https://www.youtube.com/@TondeGamer/videos"},
    {"name": "UnGraduate Gamer", "url": "https://www.youtube.com/@UnGraduateGamer/videos"},
]

FREEFIRE_SEARCH_QUERIES = [
    "ytsearch20:Free Fire 1v4 clutch gameplay headshot montage",
    "ytsearch20:Free Fire grandmaster rank push funny moments",
    "ytsearch20:Free Fire total gaming best clutch moments",
    "ytsearch20:Free Fire raistar insane fast movement headshot",
    "ytsearch20:Free Fire desi gamers funny gameplay moments",
    "ytsearch20:Free Fire as gaming challenge funny moments",
    "ytsearch20:Free Fire insane tournament clutch highlights",
    "ytsearch20:Free Fire max funny fails and pro moments",
    "ytsearch20:Free Fire Sheru Bhai funny gameplay story Hindi",
    "ytsearch20:Free Fire noob vs pro bhoot funny story Hindi",
    "ytsearch20:Free Fire Tonde Gamer funny prank challenge",
]

FREEFIRE_KEYWORDS = [
    "FREE FIRE", "FREEFIRE", "GARENA", "TOTAL GAMING", "AJJUBHAI",
    "RAISTAR", "DESI GAMERS", "GYAN GAMING", "AS GAMING", "LOKESH GAMER",
    "BADGE 99", "TONDE GAMER", "UNGRADUATE GAMER", "BOOYAH", "FREE FIRE MAX", "FF MAX",
    "SOLO VS SQUAD", "CUSTOM ROOM"
]
FREEFIRE_WORD_TOKENS = {"FF", "AWM", "1V4", "1VS4", "CLUTCH", "HEADSHOT", "GRANDMASTER"}
FREEFIRE_EXCLUDE_WORDS = (
    "COLLECTION", "BUNDLE", "CRATE OPENING", "DIAMOND SPEND", "DIAMONDS SPEND",
    "GIVEAWAY", "Q&A", "FACE REVEAL", "SETUP TOUR", "ROOM TOUR", "UNBOXING",
    "MEETUP", "ID SALE", "ACCOUNT SALE", "REDEEM CODE", "LUCK ROYALE", "MYSTERY SHOP",
    "COMPILATION", "TOP 100", "TOP 500"
)
_FREEFIRE_EXCLUDE_RE = re.compile(r"\b(?:VLOG|VLOGS)\b")


def is_freefire_video(title: str, description: str = "") -> bool:
    """Strictly checks whether a video belongs to Free Fire."""
    if not is_supported_language_title(title):
        return False
    t = (title or "").upper()
    if any(k in t for k in FREEFIRE_EXCLUDE_WORDS) or _FREEFIRE_EXCLUDE_RE.search(t):
        return False
    d = (description or "").upper()
    if any(k in t for k in FREEFIRE_KEYWORDS):
        return True
    words = set(re.findall(r"\b[A-Z0-9]+\b", t))
    if bool(words & FREEFIRE_WORD_TOKENS):
        return True
    if any(k in d for k in ["FREE FIRE", "FREEFIRE", "GARENA", "BOOYAH", "FF MAX", "#FREEFIRE"]):
        return True
    return False


def freefire_public_demand_score(item: dict) -> float:
    """Calculate the public demand and viral interest score of a Free Fire video."""
    views = float(item.get("views") or 0)
    days_ago = max(0.5, float(item.get("days_ago") or 14))
    velocity = views / (days_ago ** 0.6)
    title = (item.get("title") or "").upper()
    multiplier = _freshness_multiplier(views, days_ago)

    if any(k in title for k in ["1V4", "1VS4", "SOLO VS SQUAD", "CLUTCH", "HEADSHOT", "AWM", "BOOYAH"]):
        multiplier *= 2.5
    if any(k in title for k in ["GRANDMASTER", "WORLD RECORD", "FASTEST", "CUSTOM ROOM"]):
        multiplier *= 2.0
    if any(k in title for k in ["HACKER", "BAN", "PRO VS", "VS PRO", "1V1"]):
        multiplier *= 1.9
    if any(k in title for k in ["PRANK", "TROLL", "NOOB", "STORY", "BHOOT", "CHALLENGE", "FUNNY", "FAILS", "RAGE", "FACTORY"]):
        multiplier *= 2.0
    if any(k in title for k in ["AJJUBHAI", "TOTAL GAMING", "RAISTAR", "AMITBHAI", "BADGE 99", "TONDE"]):
        multiplier *= 1.6

    return velocity * multiplier


# ==========================================
# STATE & PERSISTENCE
# ==========================================
def _read_state() -> dict:
    if not _FILE.exists():
        return {"processed_ids": [], "last_run": 0.0, "last_title": "", "last_channel": ""}
    try:
        return json.loads(_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"processed_ids": [], "last_run": 0.0, "last_title": "", "last_channel": ""}


def _save_state(state: dict):
    with _lock:
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(_FILE)


# ==========================================
# CREATOR PROFILES
# ==========================================
def ensure_gta_creator() -> dict:
    """Make sure the GTA Viral Moments creator profile exists and is pinned to Hype Drip Clips."""
    uid = auth.local_user().id
    with ctx.as_user(uid):
        all_c = creators.all_creators()
        found = next((c for c in all_c if c.get("id") == GTA_CREATOR_ID or "gta" in c.get("name", "").lower() or "mindset" in c.get("id", "").lower()), None)
        gta_footer = "\n\n👉 Follow for daily crazy GTA moments & funny gameplay!\n#GTA5 #GTA6 #Gaming #Shorts #GTARoleplay #RockstarGames"
        target_accs = [GTA_ACCOUNT_ID]
        if found:
            updated = False
            if found.get("accounts") != target_accs:
                found["accounts"] = target_accs
                updated = True
            if found.get("game") != "Grand Theft Auto V":
                found["game"] = "Grand Theft Auto V"
                updated = True
            if "GTA" not in found.get("name", ""):
                found["name"] = "GTA Viral Moments & Gaming"
                updated = True
            if found.get("post_footer") != gta_footer:
                found["post_footer"] = gta_footer
                updated = True
            if found.get("post_min_score") != 90 or found.get("min_score") != 90:
                found["post_min_score"] = 90
                found["min_score"] = 90
                updated = True
            if found.get("daily_cap") != 2 or found.get("max_clips") != 4:
                found["daily_cap"] = 2
                found["max_clips"] = 4
                updated = True
            if found.get("min_len") != 11 or found.get("max_len") != 15:
                found["min_len"] = 11
                found["max_len"] = 15
                updated = True
            if found.get("post_gap_min") != 105:
                found["post_gap_min"] = 105
                updated = True
            if not found.get("autopost"):
                found["autopost"] = True
                updated = True
            if found.get("layout") != "zoom":
                found["layout"] = "zoom"
                updated = True
            if updated:
                creators._write(found)
            return found
        c = creators.create({
            "id": GTA_CREATOR_ID,
            "name": "GTA Viral Moments & Gaming",
            "style": "bounce",
            "layout": "zoom",
            "captions": True,
            "min_len": 11,
            "max_len": 15,
            "max_clips": 4,
            "min_score": 90,
            "autopost": True,
            "game": "Grand Theft Auto V",
            "accounts": target_accs,
            "post_min_score": 90,
            "daily_cap": 2,
            "post_gap_min": 105,
            "privacy": "public",
            "post_footer": gta_footer,
        })
        return c


def ensure_freefire_creator() -> dict:
    """Make sure the Free Fire Viral Moments creator profile exists and is pinned to NSR FF LIVE."""
    uid = auth.local_user().id
    with ctx.as_user(uid):
        all_c = creators.all_creators()
        found = next((c for c in all_c if c.get("id") == FREEFIRE_CREATOR_ID or "freefire" in c.get("name", "").lower()), None)
        ff_footer = "\n\n👉 Follow for daily insane Free Fire clutches, 1v4 headshots & funny moments!\n#FreeFire #FFShorts #FreeFireHighlights #GarenaFreeFire #FFClutch #FreeFireMax #FF"
        target_accs = [FREEFIRE_ACCOUNT_ID]
        if found:
            updated = False
            if found.get("accounts") != target_accs:
                found["accounts"] = target_accs
                updated = True
            if found.get("game") != "Garena Free Fire":
                found["game"] = "Garena Free Fire"
                updated = True
            if "Free Fire" not in found.get("name", ""):
                found["name"] = "Free Fire Viral Moments & Highlights"
                updated = True
            if found.get("post_footer") != ff_footer:
                found["post_footer"] = ff_footer
                updated = True
            if found.get("post_min_score") != 90 or found.get("min_score") != 90:
                found["post_min_score"] = 90
                found["min_score"] = 90
                updated = True
            if found.get("daily_cap") != 2 or found.get("max_clips") != 4:
                found["daily_cap"] = 2
                found["max_clips"] = 4
                updated = True
            if found.get("min_len") != 12 or found.get("max_len") != 18:
                found["min_len"] = 12
                found["max_len"] = 18
                updated = True
            if found.get("post_gap_min") != 105:
                found["post_gap_min"] = 105
                updated = True
            if not found.get("autopost"):
                found["autopost"] = True
                updated = True
            if found.get("layout") != "zoom":
                found["layout"] = "zoom"
                updated = True
            if updated:
                creators._write(found)
            return found
        c = creators.create({
            "id": FREEFIRE_CREATOR_ID,
            "name": "Free Fire Viral Moments & Highlights",
            "style": "bounce",
            "layout": "zoom",
            "captions": True,
            "min_len": 12,
            "max_len": 18,
            "max_clips": 4,
            "min_score": 90,
            "autopost": True,
            "game": "Garena Free Fire",
            "accounts": target_accs,
            "post_min_score": 90,
            "daily_cap": 2,
            "post_gap_min": 105,
            "privacy": "public",
            "post_footer": ff_footer,
        })
        return c


# ==========================================
# VIDEO SCRAPING & FETCHING
# ==========================================
def _parse_iso_duration(iso: str) -> float:
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso or "")
    if not m:
        return 0.0
    return float(int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0))


def fresh_search_url(query: str) -> str:
    """Convert ytsearch queries to YouTube 'This Week + Video' search URLs (sp=EgQIAxAB) to avoid stale hits."""
    q = str(query or "").strip()
    if q.lower().startswith("http"):
        return q
    term = re.sub(r"^ytsearch\d*:", "", q, flags=re.I).strip()
    return f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(term)}&sp=EgQIAxAB"


def enrich_and_filter_fresh(items: list, game_type: str = "gta", max_age_days: float = 5.0) -> list:
    """Verify real publishedAt/views/duration via YouTube Data API and strictly drop old/over-clipped videos."""
    if not items:
        return []
    dedup = {}
    for it in items:
        vid = it.get("id")
        if vid and vid not in dedup:
            dedup[vid] = dict(it)
    cands = list(dedup.values())

    vid_meta = {}
    try:
        uid = auth.local_user().id
        tok = None
        with ctx.as_user(uid):
            for acc in accounts._all():
                if acc.get("platform") == "youtube":
                    try:
                        tok = accounts._yt_token(acc)
                        if tok:
                            break
                    except Exception:
                        continue
        if tok:
            headers = {"Authorization": f"Bearer {tok}"}
            ids = [c["id"] for c in cands]
            for i in range(0, len(ids), 50):
                vr = httpx.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"part": "snippet,statistics,contentDetails", "id": ",".join(ids[i:i + 50])},
                    headers=headers,
                    timeout=20,
                )
                if vr.status_code == 200:
                    for it in vr.json().get("items", []):
                        vid_meta[it["id"]] = it
    except Exception:
        pass

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    check_fn = is_freefire_video if game_type == "freefire" else is_gta_video
    fresh_items = []
    fallback_items = []

    for c in cands:
        meta = vid_meta.get(c["id"])
        if meta:
            snip = meta.get("snippet") or {}
            stats = meta.get("statistics") or {}
            cdet = meta.get("contentDetails") or {}
            title = snip.get("title") or c.get("title", "")
            desc = snip.get("description") or ""
            dur = _parse_iso_duration(cdet.get("duration") or "")
            if dur and (dur < 240 or dur > 2400):
                continue
            ok = is_freefire_video(title, desc) if game_type == "freefire" else check_fn(title)
            if not ok:
                continue
            pub_raw = snip.get("publishedAt") or ""
            if pub_raw:
                try:
                    pub_dt = datetime.datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                    c["days_ago"] = round(max(0.2, (now_utc - pub_dt).total_seconds() / 86400.0), 2)
                    c["date_known"] = True
                    c["published_at"] = pub_raw
                except Exception:
                    pass
            c["title"] = title
            c["duration"] = dur or c.get("duration", 0)
            c["views"] = int(stats.get("viewCount") or c.get("views") or 0)
            c["channel"] = snip.get("channelTitle") or c.get("channel", "")
        elif vid_meta:
            # Batch lookup ran cleanly, yet this video ID wasn't returned (deleted/private).
            continue

        days = float(c.get("days_ago") or 999.0)
        views = int(c.get("views") or 0)
        if not c.get("date_known") and vid_meta:
            continue
        if days <= max_age_days and views >= 1500:
            fresh_items.append(c)
        elif days <= 7.0 and views >= 3000:
            fallback_items.append(c)

    return fresh_items if fresh_items else fallback_items


def _parse_ydl_items(stdout: str, game_type: str, order_hint: bool = False) -> list:
    """Parse yt-dlp flat-playlist JSON lines with strict game/language filtering."""
    items = []
    for idx, line in enumerate(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            if d.get("availability") in ("subscriber_only", "needs_auth", "private"):
                continue
            vid = d.get("id")
            title = d.get("title", "")
            desc = d.get("description", "")
            dur = float(d.get("duration") or 0)
            is_match = is_freefire_video(title, desc) if game_type == "freefire" else is_gta_video(title)
            if not (vid and is_match and ((240 <= dur <= 2400) or dur == 0)):
                continue
            ud = str(d.get("upload_date") or "")
            date_known = False
            days_ago = min(7.0, float(idx + 1)) if order_hint else 14.0
            if len(ud) == 8:
                try:
                    days_ago = max(1.0, float((datetime.datetime.now() - datetime.datetime.strptime(ud, "%Y%m%d")).days))
                    date_known = True
                except Exception:
                    pass
            items.append({
                "id": vid,
                "title": title,
                "duration": dur,
                "views": int(d.get("view_count") or 0),
                "days_ago": days_ago,
                "date_known": date_known,
                "channel": d.get("uploader") or d.get("channel") or "",
            })
        except Exception:
            continue
    return items


def fetch_channel_videos(url: str, game_type: str = "gta", limit: int = 5) -> list:
    """Query recent videos from a channel using yt-dlp, filtering strictly for the requested game."""
    cmd = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "-I", f"1:{limit}", "--dump-json", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90, encoding="utf-8", errors="replace")
        return _parse_ydl_items(r.stdout, game_type, order_hint=True) if r.returncode == 0 else []
    except Exception:
        return []


def fetch_search_videos(query: str, game_type: str = "gta", limit: int = 5) -> list:
    """Query 'This Week' search results using yt-dlp, filtering strictly for the requested game."""
    url = fresh_search_url(query)
    cmd = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "-I", f"1:{limit}", "--dump-json", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90, encoding="utf-8", errors="replace")
        return _parse_ydl_items(r.stdout, game_type, order_hint=False) if r.returncode == 0 else []
    except Exception:
        return []


# ==========================================
# BUFFER CHECKER (INDEPENDENT PER ACCOUNT)
# ==========================================
def earliest_open_slot(account_id: str, posts_data: list, buffer_days: int = 2, daily_cap: int = 2) -> float | None:
    """Return the earliest open slot timestamp in the next buffer_days, or None when full."""
    from . import posting
    DAILY_SLOTS = posting.slots_for(account_id)
    now = time.time()
    now_lt = time.localtime(now)
    start_date = datetime.date(now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday)

    for day_offset in range(buffer_days):
        check_date = start_date + datetime.timedelta(days=day_offset)
        date_str = check_date.strftime("%Y-%m-%d")
        day_posts_count = sum(
            1 for p in posts_data
            if p.get("account") == account_id
            and p.get("status") in ("scheduled", "posted", "posting")
            and time.strftime("%Y-%m-%d", time.localtime(
                p.get("target_publish_at") or p.get("scheduled_publish_at") or p.get("due_at") or 0
            )) == date_str
        )
        if day_posts_count >= daily_cap:
            continue
        occupied_count = 0
        first_open = None
        for h, m in DAILY_SLOTS:
            slot_t = time.mktime((check_date.year, check_date.month, check_date.day, h, m, 0, 0, 0, -1))
            is_occ = any(
                p.get("account") == account_id
                and p.get("status") in ("scheduled", "posted", "posting")
                and abs((p.get("target_publish_at") or p.get("scheduled_publish_at") or p.get("due_at") or 0) - slot_t) <= 60 * 60
                for p in posts_data
            )
            if is_occ or (day_offset == 0 and slot_t <= now + 120):
                occupied_count += 1
            elif first_open is None:
                first_open = slot_t
        if occupied_count < daily_cap and first_open is not None:
            return first_open
    return None


def is_account_buffer_full(account_id: str, posts_data: list, buffer_days: int = 2, daily_cap: int = 2) -> bool:
    """Checks whether an account has all daily slots filled for the next buffer_days."""
    return earliest_open_slot(account_id, posts_data, buffer_days=buffer_days, daily_cap=daily_cap) is None


# ==========================================
# AUTOPILOT QUEUE DISPATCHER
# ==========================================
def _active_job_video_ids() -> set:
    ids = set()
    try:
        for j in jobs.list_jobs():
            if j.get("status") in ("error", "cancelled"):
                continue
            url = (j.get("source") or {}).get("url") or ""
            m = re.search(r"[?&]v=([\w\-]{6,})", url)
            if m:
                ids.add(m.group(1))
    except Exception:
        pass
    return ids


def check_and_queue():
    """Checks buffer status for both channels and queues the top viral video for the channel needing clips most."""
    if not _queue_lock.acquire(blocking=False):
        return
    try:
        try:
            from . import community
            community.ensure_daily_polls()
        except Exception:
            pass
        uid = auth.local_user().id
        with ctx.as_user(uid):
            if jobs.busy_count() > 0:
                return  # a video is already rendering, wait for completion
            seen_job_ids = _active_job_video_ids()

        state = _read_state()
        if state.get("paused"):
            return
        processed = set(state.get("processed_ids", [])) | seen_job_ids

        posts_file = config.DATA_DIR / "posts.json"
        posts_data = []
        if posts_file.exists():
            try:
                posts_data = json.loads(posts_file.read_text(encoding="utf-8"))
            except Exception:
                posts_data = []

        gta_gap = earliest_open_slot(GTA_ACCOUNT_ID, posts_data)
        ff_gap = earliest_open_slot(FREEFIRE_ACCOUNT_ID, posts_data)

        last_chan = state.get("last_channel", "")
        # Prioritize whichever channel has a significantly earlier buffer gap (>12h), else round-robin
        if gta_gap is not None and ff_gap is not None and abs(gta_gap - ff_gap) > 43200:
            preferred = ["gta", "freefire"] if gta_gap < ff_gap else ["freefire", "gta"]
        elif last_chan == "gta":
            preferred = ["freefire", "gta"]
        else:
            preferred = ["gta", "freefire"]

        queue_order = []
        for c in preferred:
            if c == "gta" and gta_gap is not None:
                queue_order.append("gta")
            elif c == "freefire" and ff_gap is not None:
                queue_order.append("freefire")

        if not queue_order:
            try:
                from . import researcher
                researcher.scout_idle_trends()
            except Exception as e:
                print(f"[Researcher] Scouting error: {e}", flush=True)
            return

        for target in queue_order:
            if _queue_channel_target(target, uid, state, processed, posts_data):
                return
    finally:
        _queue_lock.release()

_STOPWORDS = {
    "shorts", "short", "game", "gaming", "gameplay", "video", "videos", "free", "fire",
    "garena", "gta5", "gtav", "gta6", "what", "this", "that", "with", "from", "just",
    "ever", "most", "best", "insane", "crazy", "viral", "moments", "funny",
}


def _winner_keywords(account_id: str, posts_data: list) -> tuple[dict, list]:
    """Extract proven view-driving keywords and recent titles from posts.json for feedback scoring."""
    posted = [p for p in posts_data if p.get("account") == account_id and p.get("status") == "posted"]
    posted.sort(key=lambda p: -(p.get("posted_at") or 0))
    recent_titles = [(p.get("title") or "").lower() for p in posted[:10]]
    kw_weights: dict[str, float] = {}
    for p in posted:
        v = int(p.get("views") or 0)
        if v < 5:
            continue
        weight = min(0.6, 0.15 + v / 100.0)
        for tok in re.findall(r"[a-z0-9]{4,}", (p.get("title") or "").lower()):
            if tok not in _STOPWORDS:
                kw_weights[tok] = max(kw_weights.get(tok, 0.0), weight)
    return kw_weights, recent_titles


def _score_with_feedback(item: dict, base_fn, winner_kws: dict, recent_titles: list) -> float:
    """Combine public demand score with channel-specific winning topics and variety cooldown."""
    score = base_fn(item)
    title_l = (item.get("title") or "").lower()
    tokens = {t for t in re.findall(r"[a-z0-9]{4,}", title_l) if t not in _STOPWORDS}
    boost = 1.0 + min(0.6, sum(winner_kws.get(t, 0.0) for t in tokens))
    repeats = sum(1 for rt in recent_titles if len(tokens & set(re.findall(r"[a-z0-9]{4,}", rt))) >= 2)
    variety = 0.85 if repeats >= 2 else 1.0
    return score * boost * variety


def _queue_channel_target(target: str, uid: str, state: dict, processed: set, posts_data: list) -> bool:
    """Select the highest-scoring fresh candidate for a target channel and enqueue a PeakCut job."""
    is_ff = target == "freefire"
    creator = ensure_freefire_creator() if is_ff else ensure_gta_creator()
    account_id = FREEFIRE_ACCOUNT_ID if is_ff else GTA_ACCOUNT_ID
    check_fn = is_freefire_video if is_ff else is_gta_video
    base_score_fn = freefire_public_demand_score if is_ff else gta_public_demand_score
    channels = FREEFIRE_TARGET_CHANNELS if is_ff else GTA_TARGET_CHANNELS
    queries = FREEFIRE_SEARCH_QUERIES if is_ff else GTA_SEARCH_QUERIES
    game_name = "Garena Free Fire" if is_ff else "Grand Theft Auto V"

    candidates = []
    try:
        from . import researcher
        for l in researcher.get_top_leads(target, limit=5):
            if l["id"] not in processed and check_fn(l.get("title", "")):
                l["source_label"] = "Trend Scout Intelligence"
                candidates.append(l)
    except Exception:
        pass
    if not candidates:
        import random
        ch_list = list(channels)
        q_list = list(queries)
        random.shuffle(ch_list)
        random.shuffle(q_list)
        for ch in ch_list:
            for v in fetch_channel_videos(ch["url"], game_type=target, limit=5):
                if v["id"] not in processed:
                    v["source_label"] = ch["name"]
                    candidates.append(v)
            if len(candidates) >= 12:
                break
            time.sleep(0.2)
        if len(candidates) < 12:
            for q in q_list:
                for v in fetch_search_videos(q, game_type=target, limit=3):
                    if v["id"] not in processed:
                        v["source_label"] = v.get("channel") or "Global Search"
                        candidates.append(v)
                if len(candidates) >= 16:
                    break
                time.sleep(0.2)
    candidates = enrich_and_filter_fresh(candidates, game_type=target, max_age_days=5.0)
    candidates = [c for c in candidates if c.get("id") not in processed]
    if not candidates:
        return False

    winner_kws, recent_titles = _winner_keywords(account_id, posts_data)
    prev_ff_clutch = is_ff and bool(recent_titles) and any(
        k in recent_titles[0] for k in ("clutch", "1v4", "headshot", "awm", "grandmaster", "booyah")
    )

    def _rank_candidate(item: dict) -> float:
        sc = _score_with_feedback(item, base_score_fn, winner_kws, recent_titles)
        if prev_ff_clutch:
            tl = (item.get("title") or "").lower()
            if any(k in tl for k in ("funny", "prank", "troll", "noob", "story", "bhoot", "fail", "laugh")):
                sc *= 1.45
        return sc

    candidates.sort(key=_rank_candidate, reverse=True)
    best = candidates[0]
    vid, title, views = best["id"], best["title"], best.get("views", 0)
    source_name = best.get("source_label", "Trending")
    vurl = f"https://www.youtube.com/watch?v={vid}"

    with ctx.as_user(uid):
        jobs.create(
            source={"type": "url", "url": vurl, "name": title},
            options={
                "quality": 720,
                "style": "bounce",
                "layout": "zoom",
                "captions": True,
                "min_len": 12 if is_ff else 11,
                "max_len": 18 if is_ff else 15,
                "max_clips": 3,
                "auto_clips": True,
                "game": game_name,
            },
            creator=creator["id"],
        )
    processed.add(vid)
    state["processed_ids"] = list(processed)[-250:]
    state["last_run"] = time.time()
    state["last_title"] = title
    state["last_channel"] = target
    _save_state(state)
    label = "Free Fire" if is_ff else "GTA"
    print(f"\n[Autopilot] Queued top {label} video ({views:,} views) from {source_name}: {title} ({vurl})\n", flush=True)
    return True


# ==========================================
# DISK CLEANUP & WORKER
# ==========================================
def cleanup_old_sources():
    """Clean up any leftover raw source files (*.src.mp4) and any unused clips to save disk space."""
    try:
        users_dir = config.DATA_DIR / "users"
        if not users_dir.exists():
            return
        freed = 0
        now_ts = time.time()
        for src_file in users_dir.glob("**/clips/*.src.mp4"):
            try:
                jf = src_file.parent.parent / "job.json"
                if jf.exists():
                    jst = json.loads(jf.read_text(encoding="utf-8")).get("status")
                    if jst in ("running", "queued", "downloading", "cutting"):
                        continue
                if now_ts - src_file.stat().st_mtime < 600:
                    continue
                sz = src_file.stat().st_size
                src_file.unlink(missing_ok=True)
                freed += sz
            except Exception:
                pass

        posts_file = config.DATA_DIR / "posts.json"
        scheduled_clips = set()
        finished_clips = set()
        if posts_file.exists():
            try:
                posts_data = json.loads(posts_file.read_text(encoding="utf-8"))
                scheduled_clips = {(p.get("job"), p.get("clip")) for p in posts_data if p.get("status") in ("scheduled", "posting") and p.get("score", 0) >= 90}
                finished_clips = {(p.get("job"), p.get("clip")) for p in posts_data if p.get("status") in ("posted", "failed", "cancelled")}
            except Exception:
                pass

        for jf in users_dir.glob("**/job.json"):
            try:
                job_data = json.loads(jf.read_text(encoding="utf-8"))
                jid = job_data.get("id")
                job_status = job_data.get("status")
                if job_status not in ("done", "error", "cancelled"):
                    continue
                for pat in ("source.*", "*.part", "*.ytdl", "*.wav"):
                    for sf in jf.parent.glob(pat):
                        if sf.is_file():
                            sz = sf.stat().st_size
                            sf.unlink(missing_ok=True)
                            freed += sz
                cdir = jf.parent / "clips"
                dirty = False
                for c in job_data.get("clips", []):
                    cid = c.get("id")
                    score = int(c.get("score") or 0)
                    status = c.get("status")
                    if (jid, cid) in scheduled_clips:
                        continue
                    drop_all = score < 90 or status == "discarded"
                    drop_media = (jid, cid) in finished_clips
                    if drop_all or drop_media:
                        exts = ("mp4", "jpg", "ass", "src.mp4") if drop_all else ("mp4", "ass", "src.mp4")
                        for ext in exts:
                            f = cdir / f"{cid}.{ext}"
                            if f.exists():
                                sz = f.stat().st_size
                                f.unlink(missing_ok=True)
                                freed += sz
                        if drop_all and (status != "discarded" or c.get("file") or c.get("cover")):
                            c["status"] = "discarded"
                            c["file"] = ""
                            c["cover"] = ""
                            dirty = True
                        elif drop_media and c.get("file"):
                            c["file"] = ""
                            dirty = True
                if dirty:
                    jf.write_text(json.dumps(job_data, indent=1), encoding="utf-8")
            except Exception:
                pass

        if freed > 0:
            print(f"[Autopilot] Auto-cleaned unused clips & sources, freed {freed / (1024*1024):.1f} MB", flush=True)
    except Exception:
        pass


def _worker():
    time.sleep(5)
    while True:
        try:
            cleanup_old_sources()
            check_and_queue()
        except Exception as e:
            print(f"[Autopilot] Error checking channels: {e}", flush=True)
        time.sleep(60)


def start():
    if config.env("PEAKCUT_AUTOPILOT", "1") != "0":
        threading.Thread(target=_worker, daemon=True, name="autopilot").start()
