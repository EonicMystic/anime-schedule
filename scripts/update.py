"""Build the anime schedule data for the previous, current and next season.

Runs daily from GitHub Actions. Uses only the Python standard library.

Output
- data/seasons/<year>-<season>.json for the previous, current and next season,
  rebuilt every run.
- data/index.json says which season is previous, current and next, and lists
  every older season file as the archive. Archived files are never rewritten.

Sources
- AniList (no key): every TV/ONA anime in each season and its streaming services.
- MyAnimeList (optional, MAL_CLIENT_ID secret): cross-reference that adds shows
  AniList is missing, official English titles, and extra title spellings.
- AnimeSchedule.net (needs the ANIMESCHEDULE_TOKEN secret): US sub and dub
  release dates and times.

Only US streaming release times are written, all in CST (UTC-6) year-round.
"""

import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

# Every time is written in CST (UTC-6) all year, with no switch to daylight time.
TZ = timezone(timedelta(hours=-6), "CST")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
SEASONS_DIR = os.path.join(DATA_DIR, "seasons")

ANILIST_URL = "https://graphql.anilist.co"
AS_URL = "https://animeschedule.net/api/v3/timetables/sub"

SEASONS = ["WINTER", "SPRING", "SUMMER", "FALL"]
SEASON_START_MONTH = {"WINTER": 1, "SPRING": 4, "SUMMER": 7, "FALL": 10}

# US streaming services the page shows. Edit services.json to add one.
with open(os.path.join(ROOT, "services.json"), encoding="utf-8") as _f:
    SERVICE_LIST = json.load(_f)
YT_LOG = []  # YouTube links counted, printed in the run log
LOOKUP_LOG = []  # what each service lookup found or why it failed, saved to data/lookup-log.txt


def note(msg):
    """Print a lookup result and keep it for data/lookup-log.txt (readable in the repo without opening the run log)."""
    print(msg)
    LOOKUP_LOG.append(msg.strip())
UNLISTED = {}  # service name -> number of shows, for ones not in services.json


def service_key(name):
    """services.json key for a streaming service name, or None if it isn't listed."""
    n = (name or "").strip().lower()
    if not n:
        return None
    if re.search(r"\bstore\b|\bitunes\b", n):
        return None  # a store where you buy episodes (Apple TV Store), not streaming
    for svc in SERVICE_LIST:
        if any(re.search(r"\b" + re.escape(m.lower()) + r"\b", n) for m in svc["match"]):
            return svc["key"]
    UNLISTED[name.strip()] = UNLISTED.get(name.strip(), 0) + 1
    return None


UA = {"User-Agent": "anime-schedule-site (github.com/EonicMystic)"}


def season_for(d: date):
    """Season name and year that contain date d."""
    return SEASONS[(d.month - 1) // 3], d.year


def shift(season, year, n):
    """The season n seasons after (or before, if negative) the given one."""
    i = SEASONS.index(season) + year * 4 + n
    return SEASONS[i % 4], i // 4


def season_key(season, year):
    return f"{year}-{season.lower()}"


def season_label(season, year):
    return f"{season.title()} {year}"


def season_start(season, year):
    return date(year, SEASON_START_MONTH[season], 1)


def post_json(url, payload, headers=None, tries=4, timeout=30):
    body = json.dumps(payload).encode()
    h = {"Content-Type": "application/json", "Accept": "application/json", **UA, **(headers or {})}
    for attempt in range(tries):
        req = urllib.request.Request(url, data=body, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < tries - 1:
                wait = int(e.headers.get("Retry-After", "30"))
                print(f"AniList rate limit, waiting {wait}s")
                time.sleep(wait + 1)
                continue
            raise


def get_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


QUERY = """
query ($season: MediaSeason, $year: Int, $page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    media(season: $season, seasonYear: $year, type: ANIME, format_in: [TV, ONA],
          isAdult: false, sort: POPULARITY_DESC) {
      id
      idMal
      countryOfOrigin
      genres
      tags { name rank }
      siteUrl
      format
      episodes
      duration
      status
      title { english romaji native }
      synonyms
      coverImage { medium }
      startDate { year month day }
      endDate { year month day }
      nextAiringEpisode { airingAt episode }
      airingSchedule(perPage: 3) { nodes { airingAt episode } }
      externalLinks { site type url language notes }
    }
  }
}
"""


def fetch_anilist(season, year):
    out, page = [], 1
    while True:
        data = post_json(ANILIST_URL, {"query": QUERY, "variables": {"season": season, "year": year, "page": page}})
        if "errors" in data:
            raise RuntimeError(f"AniList error: {data['errors']}")
        p = data["data"]["Page"]
        out.extend(p["media"])
        if not p["pageInfo"]["hasNextPage"]:
            return out
        page += 1
        time.sleep(1)


def ct(ts):
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# YouTube channels that only stream to Asia (blocked in the US).
ASIA_ONLY = re.compile(r"\basia\b|museasia|ani-?one|anione|aniplus|muse ?indonesia|muse ?thailand|muse ?vietnam|muse ?india", re.I)
ASIA_LANGS = {"chinese", "korean", "thai", "vietnamese", "indonesian", "malay", "tagalog", "hindi"}


def asia_only(link):
    """True for a YouTube link from a channel that's blocked in the US.
    AniList marks region-only links with a language: Japanese means a channel for Japan (no English subs, often blocked here)."""
    text = " ".join(str(link.get(k) or "") for k in ("site", "url", "notes"))
    if ASIA_ONLY.search(text):
        return True
    lang = (link.get("language") or "").lower()
    if lang == "japanese":
        return not YT_FULL.search(text)  # a known worldwide channel still counts
    return lang in ASIA_LANGS


# YouTube channels that post whole series worldwide, not just a free first episode.
YT_FULL = re.compile(r"bilibili|bushiroad|cardfight|bandai ?namco|gundam ?info|pok[eé]mon|duel ?masters|takara ?tomy", re.I)
# Services that post only a first episode or a trailer on their own YouTube channel.
YT_PROMO = re.compile(r"crunchyroll|netflix|hidive|disney|hulu|prime ?video|amazon", re.I)


def yt_full(links, minutes=None, check=True):
    """True when one of the show's YouTube links carries the whole series and plays in the US.
    Only a playlist counts here (this decides whether YouTube shows next to another service): an official channel's
    long videos can be older seasons or specials (Tokyo Revengers' channel), not this season's episodes."""
    return any((l.get("type") or "").upper() == "STREAMING" and service_key_quiet(l.get("site")) == "yt"
               and "list=" in (l.get("url") or "") and yt_verdict(l, minutes, check) == "full" for l in links or [])


def main_services(keys, full=False):
    """Keep YouTube next to another service only when it has the whole series; otherwise it's a free first episode or a trailer."""
    others = [k for k in keys if k != "yt"]
    if "iq" in keys:
        return others  # on iQIYI: show its website and app, not its YouTube channel
    return list(keys) if full or not others else others


# ---- YouTube check: open the link the way a US viewer would (the update runs on US servers) ----
# A YouTube link counts as "the whole series on YouTube" only when its videos play in the US, run episode length,
# and aren't posted by one of the other services in services.json (Crunchyroll's free first episodes, say).
YT_CACHE = {}
YT_BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
              "Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1"}
YT_DOWN = [0]  # failures in a row; after a few, stop trying for this run


def get_text(url, timeout=10):
    req = urllib.request.Request(url, headers=YT_BROWSER)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                time.sleep(20)  # asked to slow down: wait once, then try again
                continue
            raise


def yt_video(vid):
    """{'ok': plays in the US, 'secs': length, 'owner': channel name} for one video, or None if the page couldn't be read."""
    html = get_text(f"https://www.youtube.com/watch?v={vid}&hl=en&gl=US")
    st = re.search(r'"playabilityStatus":\{"status":"(\w+)"', html)
    if not st or st.group(1) == "LOGIN_REQUIRED":
        return None  # page not readable, or YouTube asked to sign in (age check or a bot check), so it says nothing
    secs = re.search(r'"lengthSeconds":"(\d+)"', html)
    owner = re.search(r'"ownerChannelName":"((?:[^"\\]|\\.)*)"', html)
    return {"ok": st.group(1) == "OK", "secs": int(secs.group(1)) if secs else 0, "owner": owner.group(1) if owner else ""}


def yt_videos(url):
    """(video ids, single video?) for a YouTube link, or None for a link this can't read."""
    u = url or ""
    one = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([\w-]{11})", u)
    if one and "list=" not in u:
        return [one.group(1)], True
    lst = re.search(r"list=([\w-]+)", u)
    if lst:
        page = f"https://www.youtube.com/playlist?list={lst.group(1)}&hl=en&gl=US"
    elif re.search(r"youtube\.com/(@|channel/|c/|user/)", u):
        page = re.sub(r"[?#].*$", "", u).rstrip("/")
        page = re.sub(r"/(videos|featured|playlists|streams|shorts)$", "", page) + "/videos?hl=en&gl=US"
    else:
        return None
    ids = []
    for v in re.findall(r'"videoId":"([\w-]{11})"', get_text(page)):
        if v not in ids:
            ids.append(v)
    return ids[:6], False


# YouTube Data API (official, free key in the YOUTUBE_API_KEY secret). Used instead of opening pages when the key is set:
# YouTube answers GitHub's servers with "Too Many Requests" for pages, but not for the API.
YT_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
YT_API = "https://www.googleapis.com/youtube/v3/"


def yt_api(path, **params):
    q = urllib.parse.urlencode({**params, "key": YT_KEY})
    return get_json(YT_API + path + "?" + q, timeout=15)


def iso_secs(d):
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    dd, h, mi, se = (int(x or 0) for x in m.groups())
    return ((dd * 24 + h) * 60 + mi) * 60 + se


def yt_api_videos(url):
    """(video ids, single video?) through the API, or None for a link it can't read."""
    u = url or ""
    one = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/|/live/)([\w-]{11})", u)
    if one and "list=" not in u:
        return [one.group(1)], True
    lst = re.search(r"list=([\w-]+)", u)
    if not lst:
        ch = None
        m = re.search(r"youtube\.com/channel/(UC[\w-]+)", u)
        h = re.search(r"youtube\.com/@([^/?#]+)", u)
        usr = re.search(r"youtube\.com/(?:user|c)/([^/?#]+)", u)
        if m:
            ch = yt_api("channels", part="contentDetails", id=m.group(1))
        elif h:
            ch = yt_api("channels", part="contentDetails", forHandle="@" + urllib.parse.unquote(h.group(1)))
        elif usr:
            ch = yt_api("channels", part="contentDetails", forUsername=usr.group(1))
        items = (ch or {}).get("items") or []
        if not items:
            return None
        pid = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    else:
        pid = lst.group(1)
    d = yt_api("playlistItems", part="contentDetails", playlistId=pid, maxResults=15)
    return [i["contentDetails"]["videoId"] for i in d.get("items") or []], False


def yt_api_infos(ids):
    d = yt_api("videos", part="contentDetails,snippet,status", id=",".join(ids[:15]))
    out = []
    for v in d.get("items") or []:
        rr = (v.get("contentDetails") or {}).get("regionRestriction") or {}
        us = ("US" in rr["allowed"]) if "allowed" in rr else ("US" not in (rr.get("blocked") or []))
        public = (v.get("status") or {}).get("privacyStatus", "public") == "public"
        out.append({"ok": us and public, "secs": iso_secs((v.get("contentDetails") or {}).get("duration")),
                    "owner": (v.get("snippet") or {}).get("channelTitle", "")})
    return out


def yt_check(url, minutes=None):
    """"full" (episodes that play in the US), "episode" (one episode, usually a free first one), "promo" (another service's
    channel, or only trailers), "blocked" (doesn't play in the US), or None when YouTube couldn't be read."""
    if url in YT_CACHE:
        return YT_CACHE[url]
    if YT_DOWN[0] >= 4:
        return None
    result = None
    try:
        got = yt_api_videos(url) if YT_KEY else yt_videos(url)
        if got and got[0]:
            ids, single = got
            # Shortest video that counts as an episode: most of the show's own episode length, so a 2-minute short
            # still counts; 5 minutes when the length isn't known (trailers and clips are shorter).
            need = max(60, int(minutes * 60 * 0.6)) if minutes else 5 * 60
            infos = []
            if YT_KEY:
                infos = yt_api_infos(ids)  # one request covers up to 15 videos
            else:
                for vid in ids[:4]:
                    info = yt_video(vid)
                    time.sleep(1)
                    if info:
                        infos.append(info)
                        if info["ok"] and info["secs"] >= need:
                            break
            if infos:
                owner = next((i["owner"] for i in infos if i["owner"]), "")
                if owner and service_key_quiet(owner) not in (None, "yt"):
                    result = "promo"
                elif sum(i["ok"] and i["secs"] >= need for i in infos) >= (1 if single else min(2, len(infos))):
                    result = "episode" if single else "full"
                elif not any(i["ok"] for i in infos):
                    result = "blocked"
                else:
                    result = "promo"
        YT_DOWN[0] = 0
    except Exception as e:
        YT_DOWN[0] += 1
        note(f"  YouTube check failed for {url}: {e}")
    YT_CACHE[url] = result
    return result


def service_key_quiet(name):
    """service_key without counting the name as an unlisted service."""
    n = (name or "").strip().lower()
    for svc in SERVICE_LIST:
        if any(re.search(r"\b" + re.escape(m.lower()) + r"\b", n) for m in svc["match"]):
            return svc["key"]
    return None


def yt_verdict(link, minutes=None, check=True):
    """The YouTube check for a link, falling back to the channel-name rules when YouTube couldn't be read
    (or isn't checked: shows more than a month from starting only have trailers so far)."""
    v = yt_check(link.get("url"), minutes) if check and link.get("url") else None
    if v is None:
        if asia_only(link):
            return "blocked"
        text = " ".join(str(link.get(k) or "") for k in ("url", "notes"))
        if YT_PROMO.search(text):
            return "promo"
        return "full" if YT_FULL.search(text) else "unknown"
    return v


def services_from_links(links, title="", minutes=None, check=True, urls=None):
    """Service keys from streaming links. With urls (a dict), also keeps each service's link to the show."""
    keys = []
    for l in links or []:
        if (l.get("type") or "").upper() != "STREAMING":
            continue
        k = service_key(l.get("site"))
        if k == "yt" and re.search(r"iqiyi", " ".join(str(l.get(x) or "") for x in ("url", "notes")), re.I):
            k = "iq"  # iQIYI's YouTube channel: list iQIYI (its website and app) instead
        if k == "yt":
            v = yt_verdict(l, minutes, check)
            YT_LOG.append(f"{title}: {v} - " + " ".join(str(l.get(x) or "") for x in ("url", "language", "notes")).strip())
            if v in ("blocked", "promo"):
                continue  # doesn't play in the US, or it's only trailers or another service's free episode
            if v == "unknown" and not check and "list=" not in (l.get("url") or ""):
                continue  # a show weeks from starting: its official channel only has trailers so far
        if k and k not in keys:
            keys.append(k)
        if k and urls is not None and l.get("url") and k not in urls and re.match(r"https?://", l["url"]):
            if not (k == "iq" and "youtu" in l["url"]):  # iQIYI found through its YouTube channel: no iQIYI address
                urls[k] = l["url"]
    return keys


def started_soon(sd):
    """True if an AniList startDate is known and within a month (or past): only then are YouTube links worth checking."""
    if not (sd or {}).get("year"):
        return False
    try:
        d = date(sd["year"], sd.get("month") or 12, sd.get("day") or 28)
    except ValueError:
        return False
    return d <= datetime.now(TZ).date() + timedelta(days=30)


def build_show(m):
    title = m["title"]["english"] or m["title"]["romaji"]
    soon = started_soon(m.get("startDate"))
    links = {}
    nodes = sorted((m.get("airingSchedule") or {}).get("nodes") or [], key=lambda n: n["episode"])
    first = next((n for n in nodes if n["episode"] == 1), None)
    show = {
        "id": m["id"],
        "malId": m.get("idMal"),
        "title": title,
        "romaji": m["title"]["romaji"],
        "country": m.get("countryOfOrigin"),  # JP, CN, KR, TW...
        "genres": m.get("genres") or [],
        # Made for kids: AniList's "Kids" tag (when it's a main part of the show), or MyAnimeList's Kids genre (below).
        "kids": any(t.get("name") == "Kids" and (t.get("rank") or 0) >= 50 for t in m.get("tags") or []),
        "url": m["siteUrl"],
        "episodes": m.get("episodes"),
        "length": m.get("duration"),  # minutes per episode
        "cover": (m.get("coverImage") or {}).get("medium"),
        # Episodes out so far (as of this run), for "new episode" badges on tracked shows.
        "aired": (m.get("episodes") if m.get("status") == "FINISHED"
                  else (m["nextAiringEpisode"]["episode"] - 1 if m.get("nextAiringEpisode") else None)),
        "services": services_from_links(m.get("externalLinks"), m["title"]["english"] or m["title"]["romaji"], m.get("duration"), soon, urls=links),
        "links": links,        # service key -> the show's page on that service, when a source gives one
        "_ytFull": yt_full(m.get("externalLinks"), m.get("duration"), soon),
        "premiere": None,      # YYYY-MM-DD in CST
        "jpTime": None,        # HH:MM CST, Japanese broadcast
        "weekday": None,       # 0=Monday ... 6=Sunday, in CST
        "usTime": None,        # HH:MM CST, US sub release (AnimeSchedule)
        "usWeekday": None,
        "dub": None,           # {"premiere": YYYY-MM-DD, "time": HH:MM or None} when an English dub is announced
        "note": None,
    }
    slot = first or (m.get("nextAiringEpisode")) or (nodes[0] if nodes else None)
    if first:
        t = ct(first["airingAt"])
        show["premiere"] = t.strftime("%Y-%m-%d")
    elif nodes and nodes[0]["episode"] > 1:
        # AniList's airing schedule only lists episodes that air one at a time. If its first entry is on the premiere
        # day, the earlier episodes came out together with it: e.g. episodes 1-3 on day one is a 3-episode premiere.
        # Otherwise the earlier episodes came out some other way (before the schedule began), so say where it picks up.
        n0, d0 = nodes[0]["episode"], ct(nodes[0]["airingAt"]).date()
        sd = m.get("startDate") or {}
        start = date(sd["year"], sd["month"], sd["day"]) if sd.get("year") and sd.get("month") and sd.get("day") else None
        if start and abs((d0 - start).days) <= 1:
            show["premiere"] = d0.strftime("%Y-%m-%d")
            # AniList's schedule follows the show's home broadcast; a US service can release those episodes on its own
            # schedule (Crunchyroll often puts out Chinese shows one a week), so name where it happened.
            home = {"JP": "", "CN": " in China", "KR": " in Korea", "TW": " in Taiwan"}.get(m.get("countryOfOrigin"), " at home")
            show["note"] = f"{n0}-episode premiere{home}"
            if not home:
                show["premiereEps"] = n0  # episodes out on day one (Japan's premiere is the US one too)
        else:
            show["note"] = f"Weekly from episode {n0}"
    if slot:
        t = ct(slot["airingAt"])
        show["jpTime"] = t.strftime("%H:%M")
        show["weekday"] = t.weekday()
    if not show["premiere"]:
        sd = m.get("startDate") or {}
        if sd.get("year") and sd.get("month") and sd.get("day"):
            show["premiere"] = f"{sd['year']:04d}-{sd['month']:02d}-{sd['day']:02d}"
            show["weekday"] = show["weekday"] if show["weekday"] is not None else date.fromisoformat(show["premiere"]).weekday()
    # Two episodes on the premiere day means a double premiere.
    if first and len(nodes) > 1 and nodes[1]["episode"] == 2 and nodes[1]["airingAt"] - first["airingAt"] < 6 * 3600:
        show["note"] = "2-episode premiere"
        show["premiereEps"] = 2
    names = {norm(m["title"]["english"]), norm(m["title"]["romaji"])} | {norm(s) for s in m.get("synonyms") or []}
    show["_names"] = {n for n in names if n}
    show["_native"] = re.sub(r"\s+", "", (m.get("title") or {}).get("native") or "")
    ed = m.get("endDate") or {}
    show["_end"] = date(ed["year"], ed["month"], ed["day"]) if ed.get("year") and ed.get("month") and ed.get("day") else None
    show["_status"] = m.get("status")
    # Every episode on one day (a Netflix-style drop): the start and end dates are the same,
    # or the first episodes on the airing schedule all share one release time.
    sd, eps_n = m.get("startDate") or {}, m.get("episodes") or 0
    same_day = bool(show["_end"]) and all(sd.get(k) for k in ("year", "month", "day")) and \
        date(sd["year"], sd["month"], sd["day"]) == show["_end"]
    same_time = len(nodes) >= min(3, eps_n) >= 2 and len({n["airingAt"] for n in nodes[:3]}) == 1
    show["_drop"] = eps_n > 1 and (same_day or same_time)
    if show["_drop"]:
        show.pop("premiereEps", None)
    # Only the first 3 scheduled episodes come with the season list, so a big premiere (7 episodes on day one, then
    # weekly) looks the same as a full drop. check_drops() looks at the whole schedule for these.
    show["_sametime"] = same_time and not same_day and eps_n > 3
    if show["_drop"] and show["note"] == "2-episode premiere":
        show["note"] = None  # it's every episode, not two
    return show


def check_drops(shows):
    """For shows whose first scheduled episodes all share one release time, read the whole airing schedule: if only
    some episodes come out that day (then weekly), it's an N-episode premiere, not every episode at once."""
    todo = [s for s in shows if s.get("_sametime") and (s.get("id") or 0) > 0]
    for i in range(0, len(todo), 10):
        chunk = todo[i:i + 10]
        try:
            data = post_json(ANILIST_URL, {"query": "query($ids:[Int]){Page(perPage:50){media(id_in:$ids,type:ANIME){id episodes "
                                                     "airingSchedule(perPage:50){nodes{airingAt episode}}}}}",
                                           "variables": {"ids": [s["id"] for s in chunk]}})
        except Exception as e:
            print(f"  Full schedule check failed: {e}")
            return
        by_id = {m["id"]: m for m in (((data or {}).get("data") or {}).get("Page") or {}).get("media") or []}
        for s in chunk:
            m = by_id.get(s["id"])
            nodes = sorted(((m or {}).get("airingSchedule") or {}).get("nodes") or [], key=lambda n: n["episode"])
            if not nodes: continue
            first_t = nodes[0]["airingAt"]
            day_one = [n for n in nodes if n["airingAt"] - first_t < 6 * 3600]
            later = [n for n in nodes if n["airingAt"] - first_t >= 6 * 3600]
            if later:
                s["_drop"], s["_notdrop"] = False, True
                if nodes[0]["episode"] == 1:
                    # AniList's schedule is the home broadcast; only Japan's premiere is also the US one (a US service
                    # can put a Chinese show's premiere episodes out one at a time, like Star Gate on Crunchyroll).
                    home = {"JP": "", "CN": " in China", "KR": " in Korea", "TW": " in Taiwan"}.get(s.get("country") or "JP", " at home")
                    s["note"] = f"{len(day_one)}-episode premiere{home}"
                    if not home:
                        s["premiereEps"] = len(day_one)  # episodes out on day one; weekly after that
                    else:
                        s.pop("premiereEps", None)
                LOOKUP_LOG.append(f"  {s['title']}: {len(day_one)} episodes on day one, then weekly (not a full drop)")
        time.sleep(1)


# ---------- first seasons ----------
# For a sequel, follow its prequels back to the start (keeping every season along the way); for a spin-off, go to the show it comes from,
# then back to that show's start. Lets the schedule offer "add the first season to your Watchlist".
REL_QUERY = """
query ($ids: [Int]) {
  Page(perPage: 25) {
    media(id_in: $ids, type: ANIME) {
      id idMal siteUrl format episodes title { english romaji } coverImage { medium } startDate { year month day }
      relations { edges { relationType(version: 2) node { id type format startDate { year month day } } } }
    }
  }
}
"""
REL = {}  # AniList id -> info and prequel/parent links, shared across seasons in one run
REL_PREF = ["TV", "ONA", "TV_SHORT", "MOVIE", "OVA", "SPECIAL"]
MAIN = ("TV", "ONA", "TV_SHORT")  # seasons; movies, OVAs and specials go in the extras list


def _start(d):
    d = d or {}
    return (d.get("year") or 9999, d.get("month") or 12, d.get("day") or 31)


def fetch_rel(ids):
    ids = [i for i in dict.fromkeys(ids) if i and i > 0 and i not in REL]
    for i in range(0, len(ids), 25):
        chunk = ids[i:i + 25]
        data = post_json(ANILIST_URL, {"query": REL_QUERY, "variables": {"ids": chunk}})
        if "errors" in data:
            raise RuntimeError(f"AniList error: {data['errors']}")
        for m in data["data"]["Page"]["media"]:
            links = {"PREQUEL": [], "SEQUEL": [], "PARENT": [], "SPIN_OFF": [], "SIDE_STORY": []}
            for e in (m.get("relations") or {}).get("edges") or []:
                n = e["node"]
                if e["relationType"] in links and n.get("type") == "ANIME" and n.get("format") in REL_PREF:
                    links[e["relationType"]].append((n["id"], n["format"], _start(n.get("startDate"))))
            REL[m["id"]] = {
                "id": m["id"], "malId": m.get("idMal"), "url": m.get("siteUrl"), "format": m.get("format"),
                "episodes": m.get("episodes"), "title": m["title"]["english"] or m["title"]["romaji"],
                "cover": (m.get("coverImage") or {}).get("medium"), "start": _start(m.get("startDate")), "links": links,
            }
        for x in chunk:
            REL.setdefault(x, None)  # not found: don't ask again
        time.sleep(1)


def _best(cands):
    """The main prequel or parent when there are several: a TV series over a movie or special, then the earliest."""
    if not cands:
        return None
    return min(cands, key=lambda c: (REL_PREF.index(c[1]), c[2]))[0]


MAL_DETAIL_URL = "https://api.myanimelist.net/v2/anime/{id}?fields=related_anime"


def mal_prequels(shows, client_id):
    """Shows only MyAnimeList has (AniList hasn't put them in a season yet): their prequel, or for a spin-off the
    show it comes from, from MAL's own links, turned into AniList ids. {malId: ([AniList ids], kind)}"""
    want = {}
    for s in shows:
        if (s.get("id") or 0) > 0 or not s.get("malId"):
            continue
        try:
            d = get_json(MAL_DETAIL_URL.format(id=s["malId"]), {"X-MAL-CLIENT-ID": client_id})
        except Exception as e:
            print(f"  MyAnimeList links for {s['title']} failed: {e}")
            continue
        rel = d.get("related_anime") or []
        pre = [r["node"]["id"] for r in rel if r.get("relation_type") == "prequel"]
        par = [r["node"]["id"] for r in rel if r.get("relation_type") == "parent_story"]
        if pre or par:
            want[s["malId"]] = (pre or par, "sequel" if pre else "spinoff")
        time.sleep(0.4)
    ids = sorted({m for v in want.values() for m in v[0]})
    to_al = {}
    for i in range(0, len(ids), 50):
        data = post_json(ANILIST_URL, {"query": "query($ids:[Int]){Page(perPage:50){media(idMal_in:$ids,type:ANIME){id idMal}}}",
                                       "variables": {"ids": ids[i:i + 50]}})
        for m in ((data.get("data") or {}).get("Page") or {}).get("media") or []:
            to_al[m["idMal"]] = m["id"]
        time.sleep(1)
    out = {}
    for mal, (cands, kind) in want.items():
        al = [to_al[c] for c in cands if c in to_al]
        if al:
            out[mal] = (al, kind)
    return out


def add_first_seasons(shows, mal_client_id=None):
    al = [s for s in shows if (s.get("id") or 0) > 0]
    try:
        from_mal = mal_prequels(shows, mal_client_id) if mal_client_id else {}
    except Exception as e:
        print(f"  MyAnimeList links skipped: {e}")
        from_mal = {}
    # MAL-only shows are keyed by minus their MAL id, so they can't clash with AniList ids.
    key = lambda s: s["id"] if (s.get("id") or 0) > 0 else -s["malId"]
    targets = al + [s for s in shows if (s.get("id") or 0) <= 0 and s.get("malId") in from_mal]
    if not targets:
        return
    try:
        fetch_rel([s["id"] for s in al] + [i for v in from_mal.values() for i in v[0]])
        walk = {}
        for s in targets:
            if key(s) < 0:
                cands, kind = from_mal[s["malId"]]
                p = _best([(i, REL[i]["format"], REL[i]["start"]) for i in cands if REL.get(i)])
                if p:
                    walk[key(s)] = {"cur": p, "seen": {p}, "path": [p], "kind": kind, "done": False}
        for s in al:
            r = REL.get(s["id"])
            if not r:
                continue
            p, kind = _best(r["links"]["PREQUEL"]), "sequel"
            if not p:
                # A spin-off points at its parent, or at an older show through a spin-off link.
                older = [c for c in r["links"]["SPIN_OFF"] if c[2] < r["start"]]
                p, kind = _best(r["links"]["PARENT"] or older), "spinoff"
            if p:
                walk[s["id"]] = {"cur": p, "seen": {s["id"], p}, "path": [p], "kind": kind, "done": False}
        for _ in range(40):  # long franchises can be a dozen seasons deep
            fetch_rel([w["cur"] for w in walk.values() if not w["done"]])
            moved = False
            for w in walk.values():
                if w["done"]:
                    continue
                r = REL.get(w["cur"])
                p = _best(r["links"]["PREQUEL"]) if r else None
                if p and p not in w["seen"]:
                    w["seen"].add(p); w["path"].append(p); w["cur"] = p; moved = True
                else:
                    w["done"] = True
            if not moved:
                break
        # A spin-off points at one season of the show it comes from (Clayman REVENGE at Slime's Season 1), but to
        # catch up you need that show as far as it had got when the spin-off starts: follow its sequels forward
        # from there, up to the last one that started before the spin-off.
        for _ in range(40):
            todo = [w for w in walk.values() if w["kind"] == "spinoff" and not w.get("fwd_done")]
            if not todo:
                break
            for w in todo:
                w.setdefault("fwd", [])
                w.setdefault("fwd_cur", w["path"][0])
            fetch_rel([w["fwd_cur"] for w in todo])
            for sid_, w in walk.items():
                if w["kind"] != "spinoff" or w.get("fwd_done"):
                    continue
                own = REL.get(sid_)
                before = own["start"] if own and own["start"][0] != 9999 else date.today().timetuple()[:3]
                r = REL.get(w["fwd_cur"])
                nxt = _best([c for c in (r["links"]["SEQUEL"] if r else []) if c[2] < tuple(before) and c[0] not in w["seen"] and c[0] != sid_])
                if nxt:
                    w["seen"].add(nxt); w["fwd"].append(nxt); w["fwd_cur"] = nxt
                else:
                    w["fwd_done"] = True
        # Extras: OVAs, movies and specials met on the way back, plus side stories and spin-offs of the
        # earlier seasons, as long as they came out before this show.
        extra_ids = {}
        for sid_, w in walk.items():
            own = REL.get(sid_)
            before = own["start"] if own else (9999, 12, 31)
            ids = set()
            for x in w["path"] + w.get("fwd", []):
                r = REL.get(x)
                if not r:
                    continue
                for t in ("SIDE_STORY", "SPIN_OFF", "PREQUEL"):
                    ids |= {c[0] for c in r["links"][t] if c[2] < before}
            extra_ids[sid_] = ids - set(w["path"]) - set(w.get("fwd", [])) - {sid_}
        fetch_rel([i for ids in extra_ids.values() for i in ids])
        keep = ("id", "malId", "title", "url", "format", "episodes")
        # With its release date (YYYY-MM-DD, or less when only the year or month is known), so the site can put
        # seasons and extras (OVAs, movies, specials, spin-offs) together in release order.
        def slim(r):
            out = {k: r[k] for k in keep}
            y, m, d = r.get("start") or (9999, 12, 31)
            if y != 9999:
                out["start"] = f"{y:04d}" + (f"-{m:02d}" if m != 12 or d != 31 else "") + (f"-{d:02d}" if d != 31 else "")
            return out
        n = 0
        for s in targets:
            w = walk.get(key(s))
            if not w:
                continue
            # Seasons, oldest first: the first season, then each one up to the season before this show
            # (for a spin-off, up to the show it comes from). The schedule offers the oldest one you haven't finished.
            path = [REL[x] for x in list(reversed(w["path"])) + w.get("fwd", []) if REL.get(x)]
            # Release order, whatever order the links were followed in (AniList can point a spin-off at a special
            # in the middle of a series, as with Monster Strike).
            path = sorted({r["id"]: r for r in path}.values(), key=lambda r: r["start"])
            chain = [r for r in path if r["format"] in MAIN] or path
            extras = [r for r in path if r not in chain] + [REL[i] for i in extra_ids.get(key(s), ()) if REL.get(i)]
            extras = sorted({r["id"]: r for r in extras}.values(), key=lambda r: r["start"])
            if chain:
                s["chain"] = [slim(r) for r in chain]
                s["first"] = s["chain"][0]
                s["related"] = w["kind"]
                if extras:
                    s["extras"] = [slim(r) for r in extras]
                n += 1
        print(f"  First seasons: found for {n} sequels and spin-offs")
    except Exception as e:
        print(f"  First seasons skipped: {e}")


MAL_URL = "https://api.myanimelist.net/v2/anime/season/{year}/{season}"
MAL_FIELDS = "alternative_titles,genres,media_type,start_season,start_date,end_date,average_episode_duration,num_episodes,nsfw,main_picture,mean"
MAL_SCORES = {}  # MyAnimeList id -> MAL score, for every show seen this run (written to data/mal-scores.json)


def fetch_mal(season, year, client_id):
    url = MAL_URL.format(year=year, season=season.lower()) + f"?limit=500&fields={MAL_FIELDS}&nsfw=false"
    out = []
    while url:
        data = get_json(url, {"X-MAL-CLIENT-ID": client_id})
        out.extend(n["node"] for n in data.get("data", []))
        for n in data.get("data", []):
            if n["node"].get("mean"):
                MAL_SCORES[n["node"]["id"]] = round(n["node"]["mean"], 2)
        url = (data.get("paging") or {}).get("next")
        time.sleep(1)
    return out


def full_date(s):
    """A MAL date only when it's a full YYYY-MM-DD (MAL also gives just a year or a month)."""
    try:
        return date.fromisoformat(s) if s and len(s) == 10 else None
    except ValueError:
        return None


# AniList's genre names; MyAnimeList's genres that match them are used for shows only MyAnimeList has
# (its others, like Shounen or Isekai, are demographics or themes, not genres on AniList).
ANILIST_GENRES = {"Action", "Adventure", "Comedy", "Drama", "Ecchi", "Fantasy", "Horror", "Mahou Shoujo", "Mecha", "Music",
                  "Mystery", "Psychological", "Romance", "Sci-Fi", "Slice of Life", "Sports", "Supernatural", "Thriller"}


def country_of(native):
    """Country from a show's native-language title, for shows only MyAnimeList has (it doesn't list a country):
    Hangul is Korean, kana is Japanese, Chinese characters alone are Chinese. None if it can't tell."""
    t = native or ""
    if re.search(r"[\uac00-\ud7af\u1100-\u11ff]", t):
        return "KR"
    if re.search(r"[\u3040-\u30ff]", t):
        return "JP"
    if re.search(r"[\u4e00-\u9fff]", t):
        return "CN"
    return None


def merge_mal(shows, season, year, client_id):
    """Cross-reference AniList with MyAnimeList."""
    try:
        nodes = fetch_mal(season, year, client_id)
    except Exception as e:  # MAL is optional; keep going without it
        print(f"  MyAnimeList failed: {e}")
        return
    by_mal = {s["malId"]: s for s in shows if s.get("malId")}
    added = titled = 0
    for n in nodes:
        st = n.get("start_season") or {}
        if st.get("season") != season.lower() or st.get("year") != year:
            continue  # continuing shows from earlier seasons
        if n.get("media_type") not in ("tv", "ona"):
            continue
        if (n.get("average_episode_duration") or 0) and n["average_episode_duration"] < 600:
            continue  # short-form
        alt = n.get("alternative_titles") or {}
        en = (alt.get("en") or "").strip()
        # Start and end dates: a fallback premiere when AniList and AnimeSchedule have none,
        # and the same start and end with more than one episode means every episode comes out that day.
        sd, ed = full_date(n.get("start_date")), full_date(n.get("end_date"))
        drop = bool(sd and ed and sd == ed and (n.get("num_episodes") or 0) > 1)
        names = {norm(n.get("title")), norm(en)} | {norm(x) for x in alt.get("synonyms") or []}
        names.discard("")
        genres = [g["name"] for g in n.get("genres") or [] if g.get("name") in ANILIST_GENRES]
        kids = any(g.get("name") == "Kids" for g in n.get("genres") or [])
        show = by_mal.get(n["id"])
        if show:
            show["_names"] |= names
            show["kids"] = show.get("kids") or kids
            if not show.get("genres") and genres:
                show["genres"] = genres
            if sd and not show.get("premiere"):
                show["premiere"] = sd.isoformat()
            if ed and not show.get("_end"):
                show["_end"] = ed
            show["_drop"] = (show.get("_drop") or drop) and not show.get("_notdrop")
            if not show.get("episodes") and n.get("num_episodes"):
                show["episodes"] = n["num_episodes"]
            if not show.get("length") and n.get("average_episode_duration"):
                show["length"] = round(n["average_episode_duration"] / 60)
            if en and show["title"] == show["romaji"]:
                show["title"] = en
                titled += 1
            continue
        # The same show when AniList just lacks the MAL id: a matching title, the same original-language title,
        # or one English title containing the other ("Monster Strike: Mera×Death - ..." and "Mera×Death: ...").
        nat = re.sub(r"\s+", "", alt.get("ja") or "")
        same = next((s for s in shows if s.get("_names") and (any(nm in s["_names"] for nm in names)
                     or (nat and nat == s.get("_native"))
                     or any(len(a) >= 12 and len(b) >= 12 and (a in b or b in a) for a in names for b in s["_names"]))), None)
        if same:
            if not same.get("malId"):
                same["malId"] = n["id"]  # so MyAnimeList lookups work for it
                by_mal[n["id"]] = same
            same["_names"] |= names
            continue
        shows.append({
            "id": None, "malId": n["id"], "title": en or n.get("title"), "romaji": n.get("title"),
            "url": f"https://myanimelist.net/anime/{n['id']}", "episodes": n.get("num_episodes") or None,
            "cover": (n.get("main_picture") or {}).get("medium"),
            "length": round(n["average_episode_duration"] / 60) if n.get("average_episode_duration") else None,
            "country": country_of(alt.get("ja")), "genres": genres, "kids": kids,
            "services": [], "premiere": sd.isoformat() if sd else None, "jpTime": None, "weekday": None,
            "usTime": None, "usWeekday": None, "dub": None, "note": None, "_names": names,
            "_end": ed, "_drop": drop,
        })
        added += 1
    print(f"  MyAnimeList: {len(nodes)} listed, {added} shows added, {titled} English titles filled in")


def pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k):
            return d[k]
    return None


AS_ANIME_URL = "https://animeschedule.net/api/v3/anime"



def as_get(url, token):
    """GET from AnimeSchedule; stop the run if the token is rejected."""
    try:
        return get_json(url, {"Authorization": f"Bearer {token}"})
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            print(f"AnimeSchedule rejected the token (HTTP {e.code}). Check the ANIMESCHEDULE_TOKEN secret: "
                  "it must be the application token from your app's page on animeschedule.net. "
                  "Leaving the data unchanged.")
            sys.exit(1)
        raise


def as_dt(v):
    """Parse an AnimeSchedule datetime; None for blanks and placeholder years."""
    if not v or not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.year < 2000:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def as_time(v):
    """Parse an AnimeSchedule time-of-day field. Only hour and minute matter; the
    date part is often a placeholder (year 1). 00:00 on year 1 means unset."""
    if not v or not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.year < 2000 and d.hour == 0 and d.minute == 0:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def at_time(d, t):
    """Date d (UTC) with the hour and minute of t (UTC); d unchanged if t is None."""
    d = d.astimezone(timezone.utc)
    if t is None:
        return d
    t = t.astimezone(timezone.utc)
    return d.replace(hour=t.hour, minute=t.minute)


def id_from(v):
    m = re.search(r"(\d+)", str(v or ""))
    return int(m.group(1)) if m else None


def add_services(show, platforms):
    """platforms: service names, or (name, link) pairs."""
    for p in platforms:
        name, url = p if isinstance(p, tuple) else (p, None)
        k = service_key(name)
        if k and k not in show["services"]:
            show["services"].append(k)
        if k and url and re.match(r"https?://", url):
            show.setdefault("links", {}).setdefault(k, url)


def match_show(shows, by_name, al, mal, names):
    for s in shows:
        if (al and s.get("id") == al) or (mal and s.get("malId") == mal):
            return s
    return next((by_name[norm(n)] for n in names if n and norm(n) in by_name), None)


def add_us_times(shows, season, year, token):
    by_name = {}
    for s in shows:
        for n in s["_names"]:
            by_name.setdefault(n, s)

    # 1) Season list: each show's US sub premiere and weekly sub time.
    entries, page = [], 1
    while page <= 10:
        url = f"{AS_ANIME_URL}?seasons={season.lower()}&years={year}&page={page}"
        try:
            data = as_get(url, token)
        except Exception as e:
            print(f"AnimeSchedule season list page {page} failed: {e}")
            break
        batch = (data.get("anime") if isinstance(data, dict) else data) or []
        entries.extend(batch)
        total = data.get("totalAmount") if isinstance(data, dict) else None
        if not batch or (total and len(entries) >= total):
            break
        page += 1
        time.sleep(1)
    if not entries:
        print("  AnimeSchedule: no shows listed for this season")
        return False

    found = with_date = dubbed = 0
    sources = {"sub": 0, "subtime": 0, "premiere": 0}

    matched = 0
    for e in entries:
        names_obj = e.get("names") or {}
        names = [names_obj.get("english"), names_obj.get("romaji"), e.get("title")] + list(names_obj.get("synonyms") or [])
        web = e.get("websites") or {}
        show = match_show(shows, by_name, id_from(web.get("aniList")), id_from(web.get("mal")), names)
        if not show:
            continue
        found += 1
        if as_dt(e.get("subPremier")):
            with_date += 1
        add_services(show, [(x.get("platform") or x.get("name"), x.get("url") or x.get("link")) for x in web.get("streams") or [] if isinstance(x, dict)])
        if not show.get("episodes") and e.get("episodes"):
            show["episodes"] = e["episodes"]
        if not show.get("length") and e.get("lengthMin"):
            show["length"] = e["lengthMin"]
        if names_obj.get("english") and show["title"] == show.get("romaji"):
            show["title"] = names_obj["english"]
        if e.get("route"):
            show["_route"] = e["route"]
        # Delays and breaks (US sub first, then the Japanese airing).
        dfrom = as_dt(e.get("subDelayedFrom")) or as_dt(e.get("delayedFrom"))
        duntil = as_dt(e.get("subDelayedUntil")) or as_dt(e.get("delayedUntil"))
        if duntil and duntil.astimezone(TZ).date() >= datetime.now(TZ).date():
            show["delay"] = {"from": dfrom.astimezone(TZ).strftime("%Y-%m-%d") if dfrom else None,
                             "until": duntil.astimezone(TZ).strftime("%Y-%m-%d")}
        dub = as_dt(e.get("dubPremier"))
        if dub:
            dt_ = as_time(e.get("dubTime"))
            if dt_:
                dub = dub.astimezone(timezone.utc).replace(hour=dt_.astimezone(timezone.utc).hour,
                                                           minute=dt_.astimezone(timezone.utc).minute)
            t = dub.astimezone(TZ)
            show["dub"] = {"premiere": t.strftime("%Y-%m-%d"), "time": t.strftime("%H:%M") if dt_ else None}
            dubbed += 1
        # US sub time. AnimeSchedule leaves the sub date empty for many simulcasts
        # ("Sub will use Raw if Sub is not available"), so fall back step by step.
        st = as_time(e.get("subTime"))
        sub = as_dt(e.get("subPremier"))
        raw = as_dt(e.get("premier"))
        est = False
        if sub:
            when = at_time(sub, st)
            how = "sub"
        elif raw and st:
            when = at_time(raw, st)
            if when < raw:  # the sub can't come out before the Japanese airing
                when += timedelta(days=1)
            how = "subtime"
        elif raw:
            when = at_time(raw, as_time(e.get("jpnTime")))
            est, how = True, "premiere"
        else:
            when = None
        if when:
            t = when.astimezone(TZ)
            show["usPremiere"] = t.strftime("%Y-%m-%d")
            show["usTime"] = t.strftime("%H:%M")
            show["usWeekday"] = t.weekday()
            show["est"] = est
            # No US sub date from AnimeSchedule, only the Japanese premiere date with a sub time: the US date isn't
            # confirmed (a US service can follow the TV airing days later, like Shin Oishinbo on Crunchyroll).
            show["_subGuess"] = how == "subtime"
            sources[how] += 1
            matched += 1
    print(f"  AnimeSchedule: {len(entries)} listed, {found} matched, {matched} with a US time "
          f"({sources['sub']} from the sub date, {sources['subtime']} from the sub time, "
          f"{sources['premiere']} estimated from the premiere), {dubbed} with an English dub announced")
    return True


def apply_this_week(shows, token):
    """US sub timetable for this week and next: exact upcoming episodes (number and time,
    delays included) and the current weekly slot for shows already airing."""
    by_name, by_route = {}, {}
    for s in shows:
        for n in s["_names"]:
            by_name.setdefault(n, s)
        if s.get("_route"):
            by_route.setdefault(s["_route"], s)
    today = date.today()
    n = 0
    for d in (today, today + timedelta(days=7)):
        y, w, _ = d.isocalendar()
        try:
            week = as_get(f"{AS_URL}?tz=UTC&year={y}&week={w}", token)
        except Exception as e:
            print(f"Timetable for {y}-W{w} skipped: {e}")
            continue
        if isinstance(week, dict):
            week = pick(week, "timetables", "anime", "data") or []
        for e in week:
            if (pick(e, "airType") or "sub").lower() != "sub":
                continue
            show = by_route.get(pick(e, "route")) or match_show(shows, by_name, None, None,
                                                               [pick(e, "english"), pick(e, "romaji"), pick(e, "title")])
            t = as_dt(pick(e, "episodeDate"))
            if not (show and t):
                continue
            t = t.astimezone(TZ)
            ep = pick(e, "episodeNumber")
            eps = show.setdefault("_eps", {})
            eps[t.isoformat()] = {"ep": ep, "at": t.strftime("%Y-%m-%dT%H:%M")}
            if d == today:
                show["usTime"] = t.strftime("%H:%M")
                show["usWeekday"] = t.weekday()
                show["est"] = False
            n += 1
        time.sleep(1)
    print(f"Timetable: {n} upcoming episodes matched")


JIKAN_STREAM_URL = "https://api.jikan.moe/v4/anime/{id}/streaming"
JIKAN_EXTERNAL_URL = "https://api.jikan.moe/v4/anime/{id}/external"
# Streaming sites by web address, for MyAnimeList links that aren't in its streaming list. YouTube is left out:
# a bare YouTube playlist there doesn't say whose channel it is.
SITE_BY_DOMAIN = {"iq.com": "iQIYI", "netflix.com": "Netflix", "crunchyroll.com": "Crunchyroll", "hidive.com": "HIDIVE",
                  "tubitv.com": "Tubi", "hulu.com": "Hulu", "disneyplus.com": "Disney+", "primevideo.com": "Prime Video",
                  "amazon.com": "Prime Video", "retrocrush.tv": "RetroCrush", "viki.com": "Viki", "therokuchannel.roku.com": "The Roku Channel",
                  "watch.plex.tv": "Plex", "oceanveil.com": "OceanVeil", "max.com": "HBO Max", "peacocktv.com": "Peacock"}
# Services whose web address is the same in every country, so a link alone doesn't say it streams in the US.
GLOBAL_SITES = {"Netflix", "Crunchyroll", "Disney+", "iQIYI", "Viki", "HIDIVE"}
# These are the US sites: Hulu Japan (hulu.jp), Amazon Japan (amazon.co.jp) and the like don't match, so a Japan-only
# listing on MyAnimeList isn't counted as streaming in the US.
DOMAIN = re.compile(r"^https?://(?:[\w-]+\.)*(" + "|".join(re.escape(d) for d in SITE_BY_DOMAIN) + r")(?:[/:?#]|$)", re.I)


def needs_lookup(s, season_begun, more=False):
    """Only look up shows that have started or start within a month; later ones are just Service TBA for now.
    With more=True, a show only MyAnimeList has (no AniList links) is looked up even with a service, to find others."""
    if s["services"] and not (more and not (s.get("id") or 0) > 0):
        return False
    d = s.get("usPremiere") or s.get("premiere")
    if not d:
        return season_begun
    try:
        return date.fromisoformat(d[:10]) <= datetime.now(TZ).date() + timedelta(days=30)
    except ValueError:
        return season_begun


MAL_PAGE_URL = "https://myanimelist.net/anime/{id}"


def mal_page_links(mal_id):
    """Streaming links from the show's MyAnimeList page itself: its "Streaming Platforms" and "Available At" boxes.
    MyAnimeList lists every country's services together, so a link counts only by its US web address
    (hulu.com, not hulu.jp); a store like Apple TV, where you buy episodes, isn't streaming and isn't counted."""
    html = get_text(MAL_PAGE_URL.format(id=mal_id), timeout=15)
    links = []
    for head in ("Streaming Platforms", "Available At"):
        i = html.find(">" + head + "<")
        if i < 0:
            continue
        # The box ends where the next sidebar heading starts.
        ends = [j for j in (html.find("<h2", i + 10), html.find(">Resources<", i + 10), html.find(">Available At<", i + 10)) if j > 0]
        box = html[i:min(ends) if ends else i + 4000]
        for href, body in re.findall(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', box, re.S):
            href = href.replace("&amp;", "&")
            label = re.sub(r"<[^>]+>|\s+", " ", body).replace("&amp;", "&").strip()  # "Ani-One Asia", "Official Site"...
            via_jw = "justwatch.com" in href
            if via_jw:
                # MyAnimeList's streaming box goes through JustWatch links for Japan's catalog; the real address is inside.
                inner = [urllib.parse.unquote(v) for k, v in re.findall(r"[?&](r|url|u)=([^&]+)", href)]
                href = next((u for u in inner if u.startswith("http") and "justwatch" not in u), "")
                if not href:
                    continue
            if re.search(r"/(jp|ja|kr|tw|hk|th|id|ph|sg|my|in|cn)(/|-[a-z]{2}/)", href, re.I):
                continue  # a link to another country's catalog
            m = DOMAIN.search(href)
            if m:
                site = SITE_BY_DOMAIN[m.group(1).lower()]
                if via_jw and site in GLOBAL_SITES:
                    continue  # same address in every country (Netflix, Crunchyroll...): a Japan listing says nothing about the US
                links.append({"site": site, "type": "STREAMING", "url": href, "notes": label, "_from": head})
            elif re.search(r"youtube\.com|youtu\.be", href):
                links.append({"site": "YouTube", "type": "STREAMING", "url": href, "notes": label, "_from": head})
    return links


def jikan_links(mal_id):
    """The same links through Jikan (api.jikan.moe), as a backup."""
    d = get_json(JIKAN_STREAM_URL.format(id=mal_id), timeout=10)
    links = [{"site": x.get("name"), "type": "STREAMING", "url": x.get("url"), "_from": "Streaming Platforms"} for x in d.get("data") or []]
    time.sleep(1.2)
    ext = get_json(JIKAN_EXTERNAL_URL.format(id=mal_id), timeout=10)
    for x in ext.get("data") or []:
        u = x.get("url") or ""
        m = DOMAIN.search(u)
        if m:
            links.append({"site": SITE_BY_DOMAIN[m.group(1).lower()], "type": "STREAMING", "url": u, "_from": "Available At"})
        elif re.search(r"youtube\.com|youtu\.be", u):
            links.append({"site": "YouTube", "type": "STREAMING", "url": u, "_from": "Available At"})
    return links


def add_mal_streams(shows, season_begun=True):
    """Shows no other source gave a service: use the streaming sites on their MyAnimeList page."""
    found = 0
    fails = {"page": 0, "jikan": 0}
    for s in shows:
        if not s.get("malId") or not needs_lookup(s, season_begun, more=True):
            continue
        links, how = None, ""
        for src, fn in (("page", mal_page_links), ("jikan", jikan_links)):
            if fails[src] >= 3:
                continue  # that source isn't answering this run
            try:
                links, how = fn(s["malId"]), src
                fails[src] = 0
                break
            except Exception as e:
                fails[src] += 1
                note(f"  MyAnimeList {'page' if src == 'page' else 'via Jikan'} for {s['title']} failed: {e}")
                time.sleep(2)
        if links is None:
            continue
        # A YouTube link from "Available At" counts only when the check finds the series playing in the US.
        links = [l for l in links if not (l["site"] == "YouTube" and l["_from"] == "Available At"
                                          and yt_check(l["url"], s.get("length")) != "full")]
        for k in services_from_links(links, s["title"], s.get("length"), urls=s.setdefault("links", {})):
            if k not in s["services"]:
                s["services"].append(k)
        listed = ", ".join(sorted({l["site"] or "?" for l in links})) or "nothing"
        note(f"  MyAnimeList ({how}): {s['title']} -> {', '.join(s['services']) or 'no service'} (links: {listed})")
        if s["services"]:
            found += 1
            s["_ytFull"] = s.get("_ytFull") or yt_full(links, s.get("length"))
        time.sleep(1.5)  # go easy on MyAnimeList
    if found:
        note(f"  MyAnimeList: services for {found} more shows")


JUSTWATCH_URL = "https://apis.justwatch.com/graphql"
# The full query also asks for each offer's web address (to link to the show) and announced US release dates
# (coming soon). JustWatch's API isn't documented, so if it rejects those fields the basic query is used instead.
JUSTWATCH_FULL = """
query($filter: TitleFilter!, $country: Country!, $language: Language!) {
  popularTitles(country: $country, filter: $filter, first: 5) {
    edges { node { objectType
      content(country: $country, language: $language) { title originalReleaseYear
        upcomingReleases { releaseDate package { clearName } } }
      offers(country: $country, platform: WEB) { monetizationType standardWebURL package { clearName } }
    } }
  }
}"""
JUSTWATCH_BASIC = """
query($filter: TitleFilter!, $country: Country!, $language: Language!) {
  popularTitles(country: $country, filter: $filter, first: 5) {
    edges { node { objectType
      content(country: $country, language: $language) { title originalReleaseYear }
      offers(country: $country, platform: WEB) { monetizationType package { clearName } }
    } }
  }
}"""
JW_FULL_OK = [True]
# Season words to drop when looking up the whole series ("Bread Barbershop 5" -> "Bread Barbershop").
SEASON_TAIL = re.compile(r"(\s*[:\-]\s*.*)?\s+(season\s*\d+|\d+(st|nd|rd|th)\s+season|part\s*\d+|cour\s*\d+|\d+|ii|iii|iv|v)\s*$", re.I)


def jw_query(name):
    payload = {"variables": {"filter": {"searchQuery": name, "objectTypes": ["SHOW"]}, "country": "US", "language": "en"}}
    if JW_FULL_OK[0]:
        data = post_json(JUSTWATCH_URL, timeout=10, payload={**payload, "query": JUSTWATCH_FULL}, tries=1)
        if not data.get("errors"):
            return data
        JW_FULL_OK[0] = False
        note("  JustWatch didn't accept the links/dates query; using the basic one: " + str(data["errors"])[:200])
    return post_json(JUSTWATCH_URL, timeout=10, payload={**payload, "query": JUSTWATCH_BASIC}, tries=1)


def justwatch_lookup(title):
    """What JustWatch lists in the US for a show with this title:
    {"keys": services, "links": {key: url}, "upcoming": [(date, key)], "title": JustWatch's title}, or None."""
    names = [title]
    base = SEASON_TAIL.sub("", title).strip()
    if base and base != title:
        names.append(base)
    # "Series: Episode of X" or "Series - Arc": the series name before the subtitle.
    head = re.split(r"\s*:\s+|\s+-\s+", title)[0].strip()
    if head and head not in names and len(head) >= 4:
        names.append(head)
    for name in names:
        data = jw_query(name)
        for e in (((data.get("data") or {}).get("popularTitles") or {}).get("edges") or []):
            node = e.get("node") or {}
            content = node.get("content") or {}
            jw = content.get("title") or ""
            if norm(jw) not in {norm(n) for n in names}:
                continue  # only an exact title match, so a different show never gets its services
            keys, links, upcoming = [], {}, []
            for o in node.get("offers") or []:
                if o.get("monetizationType") not in ("FLATRATE", "FREE", "ADS"):
                    continue  # buy or rent isn't streaming
                k = service_key((o.get("package") or {}).get("clearName"))
                if k and k not in keys:
                    keys.append(k)
                if k and o.get("standardWebURL") and k not in links:
                    links[k] = o["standardWebURL"]
            for r in content.get("upcomingReleases") or []:
                k = service_key((r.get("package") or {}).get("clearName"))
                if k and r.get("releaseDate"):
                    upcoming.append((r["releaseDate"][:10], k))
            if keys or upcoming:
                return {"keys": keys, "links": links, "upcoming": sorted(upcoming), "title": jw}
        time.sleep(0.5)
    return None


def season_window(season, year):
    start = season_start(season, year)
    return start - timedelta(days=31), season_start(*shift(season, year, 1)) + timedelta(days=31)


JW_WAITED = [0]  # seconds spent waiting on JustWatch's rate limit this run
JW_SKIP = set()  # seasons not looked up on JustWatch (the one before last, only used for continuing shows)


def add_justwatch(shows, season_begun=True, season=None, year=None):
    """Look up on JustWatch, which lists what streams in the US: services for shows that still have none, and an
    announced US release date (coming soon to Disney+ on Dec 23, say) for shows with no date yet."""
    found = dated = 0
    win = season_window(season, year) if season else None
    for s in shows:
        no_date = not (s.get("usPremiere") or s.get("premiere"))
        if not needs_lookup(s, season_begun) and not (no_date and win):
            continue
        hit = None
        for attempt in range(3):
            try:
                hit = justwatch_lookup(s["title"])
                break
            except urllib.error.HTTPError as e:
                # Too many requests: wait as long as JustWatch asks (or a minute), up to 5 minutes per run in all,
                # then try the same show again. Past that, skip the rest of this season (the next season still tries).
                if e.code == 429 and attempt < 2 and JW_WAITED[0] < 300:
                    wait = min(int(e.headers.get("Retry-After") or 60), 120)
                    JW_WAITED[0] += wait
                    print(f"  JustWatch rate limit, waiting {wait}s")
                    time.sleep(wait)
                    continue
                note(f"  JustWatch failed ({e}); skipping the rest of this season")
                return
            except Exception as e:
                note(f"  JustWatch failed ({e}); skipping the rest of this season")
                return
        if hit:
            msg = []
            if not s["services"] and hit["keys"]:
                s["services"] = list(hit["keys"])
                found += 1
                msg.append(", ".join(hit["keys"]))
            for k, u in hit["links"].items():
                if k in s["services"]:
                    s.setdefault("links", {}).setdefault(k, u)
            # A coming-soon date counts only if it falls in this show's season (so a later season's date isn't used).
            soon = [(d, k) for d, k in hit["upcoming"] if win and win[0].isoformat() <= d <= win[1].isoformat()]
            if no_date and soon:
                d, k = soon[0]
                s["usPremiere"] = d
                if k not in s["services"]:
                    s["services"].append(k)
                dated += 1
                msg.append(f"US date {d} on {k}")
            if msg:
                note(f"  JustWatch: {s['title']} -> {hit['title']} ({'; '.join(msg)})")
        time.sleep(1.5)  # each lookup is up to 3 searches; pace them so JustWatch doesn't cut us off
    if found or dated:
        note(f"  JustWatch: services for {found} more shows, US dates for {dated}")


# Services you set by hand, for shows no source lists right. Keys are "al<AniList id>" or "mal<MyAnimeList id>".
OVERRIDES = {}
for _name in ("service-overrides.json", "services-overrides.json"):
    if os.path.exists(os.path.join(ROOT, _name)):
        with open(os.path.join(ROOT, _name), encoding="utf-8") as _f:
            OVERRIDES.update({k: v for k, v in json.load(_f).items() if not k.startswith("_")})


def apply_overrides(shows):
    for s in shows:
        keys = [k for k in (f"al{s.get('id')}" if s.get("id") else None, f"mal{s.get('malId')}" if s.get("malId") else None) if k]
        for k in keys:
            if k in OVERRIDES:
                s["services"] = list(OVERRIDES[k])
                s["_ytFull"] = True  # trust what you set
                break


def build_season(season, year, mal_id, token):
    """Every show that starts in this season, with US times. None if AniList had nothing."""
    print(f"{season_label(season, year)}:")
    LOOKUP_LOG.append(f"{season_label(season, year)}:")
    try:
        media = fetch_anilist(season, year)
    except Exception as e:
        print(f"  AniList failed: {e}")
        return None, False
    shows = [build_show(m) for m in media]
    check_drops(shows)
    print(f"  AniList: {len(shows)} shows")
    if not shows:
        return None, False
    if mal_id:
        merge_mal(shows, season, year, mal_id)
    add_first_seasons(shows, mal_id)
    ok = add_us_times(shows, season, year, token)
    time.sleep(1)
    begun = season_start(season, year) <= datetime.now(TZ).date()
    add_mal_streams(shows, begun)
    if (season, year) not in JW_SKIP:
        add_justwatch(shows, begun, season, year)
    apply_overrides(shows)
    return shows, ok


def continues_into(show, start):
    """Whether a show from the season before is still airing when this season starts."""
    if show.get("_end"):
        return show["_end"] >= start
    if show.get("_status") in ("RELEASING", "HIATUS"):
        eps = show.get("episodes")
        return eps is None or eps > 13
    return False


def finish(s):
    """Keep only US streaming info: premiere = US sub premiere, time/weekday = US sub slot."""
    out = {k: v for k, v in s.items() if not k.startswith("_") and k not in
           ("jpTime", "usPremiere", "usTime", "usWeekday", "premiere", "weekday")}
    out["premiere"] = s.get("usPremiere")
    # No US date from AnimeSchedule: use the start date from AniList or MyAnimeList for shows that stream in the US,
    # marked so the site can say the US date isn't confirmed.
    if not out["premiere"] and s.get("premiere") and s.get("services"):
        out["premiere"] = s["premiere"]
        out["dateEst"] = True
    out["time"] = s.get("usTime")
    # Only Japan's date (see _subGuess), that date has passed, and the US timetable still has no episode for it:
    # the US release hasn't been seen, so the date isn't confirmed. (Before the date, AnimeSchedule's timetable
    # usually has nothing yet either, so upcoming shows aren't marked: that would be nearly all of them.)
    if s.get("_subGuess") and not s.get("_eps") \
            and (datetime.now(TZ) - timedelta(days=21)).strftime("%Y-%m-%d") <= (s.get("usPremiere") or "9999") <= datetime.now(TZ).strftime("%Y-%m-%d") \
            and s.get("services") and s.get("_status") != "FINISHED":
        out["dateEst"] = True
        LOOKUP_LOG.append(f"  AnimeSchedule: {s['title']} has only Japan's date ({s['usPremiere']}) and no US release on the timetable yet, marked not confirmed")
    if s.get("_drop"):
        out["drop"] = True  # every episode comes out on the premiere day
        # Streaming drops come out worldwide at once, so the release time AniList lists works as an estimate.
        if not out["time"] and s.get("jpTime") and out.get("premiere") == s.get("premiere"):
            out["time"] = s["jpTime"]
            s["est"] = True
    out["weekday"] = s.get("usWeekday")
    out["est"] = bool(s.get("est"))
    # Upcoming US releases from the timetable, in CST, keeping ones from the last 12 hours
    # so a just-released episode can still show as out now.
    cutoff = (datetime.now(TZ) - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M")
    out["upcoming"] = sorted((v for v in (s.get("_eps") or {}).values() if v["at"] >= cutoff), key=lambda v: v["at"])
    out["status"] = s.get("_status")  # AniList: FINISHED, RELEASING, NOT_YET_RELEASED, HIATUS, CANCELLED
    return out


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def write_season(sy, shows, prev_shows, now):
    """Write one season file: its own shows plus shows continuing from the season before."""
    out = [finish(s) for s in shows]
    full = {id(o): bool(s.get("_ytFull")) for o, s in zip(out, shows)}
    prev = shift(*sy, -1)
    carried = 0
    for s in prev_shows or []:
        if continues_into(s, season_start(*sy)):
            c = finish(s)
            c["continuing"] = season_label(*prev)
            full[id(c)] = bool(s.get("_ytFull"))
            out.append(c)
            carried += 1
    for sh in out:
        sh["services"] = main_services(sh["services"], full.get(id(sh)))
        links = {k: u for k, u in (sh.get("links") or {}).items() if k in sh["services"]}
        if links:
            sh["links"] = links
        else:
            sh.pop("links", None)
    used = {k for sh in out for k in sh["services"]}
    write_json(os.path.join(SEASONS_DIR, season_key(*sy) + ".json"), {
        "key": season_key(*sy),
        "season": sy[0].title(),
        "year": sy[1],
        "label": season_label(*sy),
        "updated": now,
        "services": {v["key"]: {"name": v["name"], "color": v["color"]} for v in SERVICE_LIST if v["key"] in used},
        "shows": out,
    })
    print(f"{season_label(*sy)}: wrote {len(out)} shows ({carried} continuing from {season_label(*prev)})")


def write_index(now):
    """data/index.json: previous, current, next and later season, and every older season as the archive."""
    cur = season_for(datetime.now(TZ).date())
    slots = {"previous": shift(*cur, -1), "current": cur, "next": shift(*cur, 1), "later": shift(*cur, 2)}
    prev = slots["previous"]
    archive = []
    if os.path.isdir(SEASONS_DIR):
        for fn in os.listdir(SEASONS_DIR):
            m = re.fullmatch(r"(\d{4})-(winter|spring|summer|fall)\.json", fn)
            if not m:
                continue
            y, sname = int(m.group(1)), m.group(2).upper()
            order = y * 4 + SEASONS.index(sname)
            if order < prev[1] * 4 + SEASONS.index(prev[0]):
                archive.append({"key": season_key(sname, y), "label": season_label(sname, y), "order": order})
    archive.sort(key=lambda a: -a["order"])
    for a in archive:
        del a["order"]

    def slot_info(sy):
        exists = os.path.exists(os.path.join(SEASONS_DIR, season_key(*sy) + ".json"))
        return {"key": season_key(*sy), "label": season_label(*sy)} if exists else None

    # The Future tab: every season from the one after next that has a file with at least one show, soonest first.
    future = []
    for i in range(2, 2 + FUTURE_SEASONS):
        sy = shift(*cur, i)
        path = os.path.join(SEASONS_DIR, season_key(*sy) + ".json")
        try:
            with open(path, encoding="utf-8") as f:
                n = len(json.load(f).get("shows") or [])
        except (OSError, ValueError):
            continue
        if n:
            future.append({"key": season_key(*sy), "label": season_label(*sy), "count": n})

    write_json(os.path.join(DATA_DIR, "index.json"), {
        "updated": now,
        "previous": slot_info(prev),
        "current": slot_info(cur),
        "next": slot_info(slots["next"]),
        "later": slot_info(slots["later"]),  # the season after next (the first future one); other sites use it
        "future": future,
        "archive": archive,
    })
    print(f"Index: previous {season_key(*prev)}, current {season_key(*cur)}, "
          f"next {season_key(*slots['next'])}, {len(future)} future, {len(archive)} archived")


def write_mal_scores():
    """Merge this run's MyAnimeList scores into data/mal-scores.json ({"malId": score}), used by the anime tracker."""
    if not MAL_SCORES:
        return
    path = os.path.join(DATA_DIR, "mal-scores.json")
    try:
        with open(path, encoding="utf-8") as f:
            scores = json.load(f)
    except (OSError, ValueError):
        scores = {}
    scores.update({str(k): v for k, v in MAL_SCORES.items()})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(scores.items(), key=lambda kv: int(kv[0]))), f, separators=(",", ":"))
    print(f"MAL scores: {len(MAL_SCORES)} updated, {len(scores)} total")


def report_unlisted():
    if UNLISTED:
        print("Streaming services not in services.json (not shown on the page): " +
              ", ".join(f"{n} ({c})" for n, c in sorted(UNLISTED.items(), key=lambda x: -x[1])))
        print("To show one, add a line for it to services.json.")
    if YT_LOG:
        print("YouTube links (check result - url, language, notes):")
        for line in sorted(set(YT_LOG)):
            print("  " + line)


def dedupe_across_seasons(built):
    """AniList and MyAnimeList can put the same show in different seasons: a show starting in late December is
    Winter on AniList but Fall on MyAnimeList (it goes by the start month). A show only MyAnimeList added is
    dropped when AniList has the same show (same MyAnimeList id) in another season, so it's listed once, in
    AniList's season."""
    on_anilist = {s["malId"] for shows in built.values() if shows for s in shows if (s.get("id") or 0) > 0 and s.get("malId")}
    for sy, shows in built.items():
        if not shows:
            continue
        keep = [s for s in shows if (s.get("id") or 0) > 0 or s.get("malId") not in on_anilist]
        if len(keep) < len(shows):
            gone = [s["title"] for s in shows if s not in keep]
            print(f"{season_label(*sy)}: {len(gone)} listed in another season on AniList, dropped here: {', '.join(gone)}")
            shows[:] = keep


FUTURE_SEASONS = 12  # how many seasons past the next one to look for announcements (three years)


def main():
    token = os.environ.get("ANIMESCHEDULE_TOKEN", "").strip()
    if not token:
        print("ANIMESCHEDULE_TOKEN is not set. Add it as a repository secret; "
              "US streaming times come from AnimeSchedule.net. Leaving the data unchanged.")
        sys.exit(1)
    mal_id = os.environ.get("MAL_CLIENT_ID", "").strip()
    if not mal_id:
        print("No MAL_CLIENT_ID set; skipping the MyAnimeList cross-reference")

    cur = season_for(datetime.now(TZ).date())
    # Previous, current, next, and the future: every season from the one after next, three years out, that has at
    # least one show announced (the Future tab).
    slots = [shift(*cur, -1), cur, shift(*cur, 1)] + [shift(*cur, i) for i in range(2, 2 + FUTURE_SEASONS)]
    before = shift(*cur, -2)  # only used for shows continuing into the previous season
    JW_SKIP.add(tuple(before))  # saves JustWatch's limited lookups for the seasons on the site

    built, any_ok = {}, False
    for sy in [before] + slots:
        shows, ok = build_season(*sy, mal_id, token)
        built[sy] = shows
        any_ok = any_ok or ok
    if not any_ok:
        print("AnimeSchedule didn't return any season. Leaving the data unchanged.")
        sys.exit(1)

    dedupe_across_seasons(built)
    apply_this_week([s for shows in built.values() if shows for s in shows], token)
    add_motn([s for shows in built.values() if shows for s in shows])

    now = datetime.now(TZ).strftime("%Y-%m-%dT%H:%M%z")
    for sy in slots:
        if not built.get(sy):
            if slots.index(sy) < 4:
                print(f"{season_label(*sy)}: nothing from AniList, keeping the existing file")
            continue
        write_season(sy, built[sy], built.get(shift(*sy, -1)), now)
    write_index(now)
    write_mal_scores()
    write_streaming_index()
    report_unlisted()
    write_lookup_log(now)


# ---------- Streaming Availability API (Movie of the Night) ----------
# How many episodes a US service actually has out, episode by episode, for shows where our other sources can be
# wrong: shows from outside Japan (a US service can be behind or catch up in a batch, like Huo Wang on Crunchyroll)
# and multi-episode premieres. The free plan allows 1,000 requests a month, so this looks up at most 25 shows a day
# and stops at 900 a month; data/motn.json keeps the count, the matches it found and the last results.
MOTN_URL = "https://api.movieofthenight.com/v4"
MOTN_SERVICES = {"crunchyroll": "cr", "netflix": "nf", "hulu": "hu", "prime": "pv", "disney": "dp", "hidive": "hd"}
MOTN_DAY_CAP, MOTN_MONTH_CAP = 25, 900


def motn_get(path, params, key):
    req = urllib.request.Request(f"{MOTN_URL}{path}?{urllib.parse.urlencode(params)}",
                                 headers={"X-API-Key": key, "Accept": "application/json", **UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def motn_count(show, keys):
    """(episodes out, {episode: CST time first seen}) on any of our services, from the season most recently added to."""
    best = None
    for se in show.get("seasons") or []:
        out = {}
        for i, ep in enumerate(se.get("episodes") or [], 1):
            for o in (ep.get("streamingOptions") or {}).get("us", []):
                if MOTN_SERVICES.get(o["service"]["id"]) in keys:
                    t = o.get("availableSince")
                    if t and (i not in out or t < out[i]): out[i] = t
                    elif i not in out: out[i] = None
        if out and (best is None or max((t or 0) for t in out.values()) >= max((t or 0) for t in best.values())):
            best = out
    if not best: return 0, {}
    return max(best), {n: ct(t).strftime("%Y-%m-%dT%H:%M") for n, t in best.items() if t}


def add_motn(shows):
    key = os.environ.get("MOTN_API_KEY", "").strip()
    if not key: return
    path = os.path.join(DATA_DIR, "motn.json")
    try:
        with open(path, encoding="utf-8") as f: st = json.load(f)
    except (OSError, ValueError):
        st = {}
    month, today = datetime.now(TZ).strftime("%Y-%m"), datetime.now(TZ).strftime("%Y-%m-%d")
    if st.get("month") != month: st.update(month=month, used=0)
    st.setdefault("ids", {}); st.setdefault("out", {}); st.setdefault("seen", {})
    by_sid = {}
    for s in shows:
        sid = f"al{s['id']}" if (s.get("id") or 0) > 0 else f"mal{s.get('malId')}"  # MAL-only shows have id None
        by_sid.setdefault(sid, []).append(s)

    def wanted(s):
        keys = set(s.get("services") or []) & set(MOTN_SERVICES.values())
        if not keys or s.get("_status") not in ("RELEASING", "NOT_YET_RELEASED"): return False
        started = (s.get("usPremiere") or s.get("premiere") or "9999") <= today
        recent = (s.get("usPremiere") or s.get("premiere") or "") >= (datetime.now(TZ) - timedelta(days=21)).strftime("%Y-%m-%d")
        # From outside Japan: every day while it airs. A multi-episode premiere: its first three weeks.
        return started and (s.get("country", "JP") != "JP" or ((s.get("premiereEps") or 1) > 1 and recent))
    todo = [sid for sid, group in by_sid.items() if wanted(group[0])]
    # Not-from-Japan first, then the ones checked longest ago.
    todo.sort(key=lambda sid: (by_sid[sid][0].get("country", "JP") == "JP", (st["out"].get(sid) or {}).get("day", "")))
    looked = 0
    for sid in todo:
        s = by_sid[sid][0]
        cached = st["out"].get(sid)
        if not (cached and cached.get("day") == today):
            if looked >= MOTN_DAY_CAP or st["used"] >= MOTN_MONTH_CAP:
                break
            keys = set(s.get("services") or [])
            try:
                params = {"country": "us", "series_granularity": "episode", "output_language": "en"}
                year = int((s.get("usPremiere") or s.get("premiere") or "0000")[:4] or 0)
                if st["ids"].get(sid):
                    show = motn_get(f"/shows/{st['ids'][sid]}", params, key); st["used"] += 1; looked += 1
                else:
                    show = None
                    for name in [s["title"]] + [n for n in (s.get("romaji"),) if n and n != s["title"]]:
                        res = motn_get("/shows/search/title", {**params, "title": name, "show_type": "series"}, key)
                        st["used"] += 1; looked += 1
                        res = res if isinstance(res, list) else res.get("shows", [])
                        # Only a new series (first aired this year or last) on one of this show's US services:
                        # a long-running franchise entry lumps seasons together and can't be counted reliably.
                        ok = [r for r in res if abs((r.get("firstAirYear") or 0) - year) <= 1 and
                              {MOTN_SERVICES.get(o["service"]["id"]) for o in (r.get("streamingOptions") or {}).get("us", [])} & keys]
                        if ok:
                            show = ok[0]
                            st["ids"][sid] = show.get("id")
                            break
                    if not show:
                        st["out"][sid] = {"day": today, "none": True}
                        note(f"  Streaming Availability: {s['title']} -> no match")
                        continue
                n, dates = motn_count(show, keys)
                cached = st["out"][sid] = {"day": today, "n": n, "at": dates, "title": show.get("title")}
                note(f"  Streaming Availability: {s['title']} -> {show.get('title')!r}: {n} episodes out in the US")
            except Exception as e:
                note(f"  Streaming Availability failed ({e}); stopping for today")
                break
            time.sleep(1)
        # US timetable times for episodes as they come out, kept so dates stay right after the timetable drops them.
        seen = st["seen"].setdefault(sid, {})
        now_s = datetime.now(TZ).strftime("%Y-%m-%dT%H:%M")
        for v in (s.get("_eps") or {}).values():
            if v.get("ep") and v.get("at") and v["at"] <= now_s and not v.get("est"):
                seen[str(v["ep"])] = min(seen.get(str(v["ep"]), v["at"]), v["at"])
        # The US premiere time (AnimeSchedule) is episode 1's real time, if it has passed.
        if s.get("usPremiere") and s.get("usTime") and f"{s['usPremiere']}T{s['usTime']}" <= now_s:
            t1 = f"{s['usPremiere']}T{s['usTime']}"
            seen["1"] = min(seen.get("1", t1), t1)
        if not cached or cached.get("none") or not cached.get("n"): continue
        # Episodes out: the API's count, or more if the US timetable has since passed a later one (the API is
        # checked once a day, so it can be a day behind: it had Star Gate at 1 after episode 2 was out).
        n = max([cached["n"]] + [int(e) for e in seen if e.isdigit()])
        at = {str(k): v for k, v in (cached.get("at") or {}).items()}
        # The API's date is when it first saw each episode, which can be much later than its release (it had Huo
        # Wang's episodes 2-6 all on Dec 26, though episode 2 was out by Dec 15). So no dates are guessed:
        #   - a US timetable time we saw for the episode is used first;
        #   - otherwise the API's date, but only if it's that episode's own (not shared with the episode before or
        #     after, except within a multi-episode premiere, where sharing a date is real);
        #   - otherwise the episode is out but its date isn't known: usOutBy has the latest it could have come out.
        k = s.get("premiereEps") or 1
        dates, by = {}, {}
        for i in range(1, n + 1):
            cur = at.get(str(i))
            shared = cur and (cur == at.get(str(i - 1)) or cur == at.get(str(i + 1)))
            if seen.get(str(i)): dates[i] = seen[str(i)]
            elif cur and (not shared or i <= k): dates[i] = cur
            elif cur: by[i] = cur
        for x in by_sid[sid]:
            x["usOut"] = n
            x["usOutBy"] = [by.get(i) for i in range(1, n + 1)] if by else None
            x["usOutAt"] = [dates.get(i) for i in range(1, n + 1)]
            # The US timetable can lag behind (it still had Huo Wang's episode 5 as coming when 6 were out):
            # drop timetable entries for episodes that are already out.
            for epn in [e for e, v in (x.get("_eps") or {}).items() if (v.get("ep") or 0) <= n]:
                x["_eps"].pop(epn, None)
    write_json(path, st)
    if looked: print(f"  Streaming Availability: {looked} lookups today, {st['used']} this month")


def write_streaming_index():
    """data/streaming.json: the US services (and links to the show on them) for every show in every season file,
    by AniList id ("123") or MyAnimeList id ("m456"), for the Watch Order site's "Watch on" lines.
    The newest season file wins for a show listed in several."""
    shows, links = {}, {}
    # Links only from the four seasons the schedule shows (the archive goes back to 1963; Watch Order has AniList's
    # links for older shows), to keep the file small.
    try:
        with open(os.path.join(ROOT, "data", "index.json"), encoding="utf-8") as f:
            idx = json.load(f)
        recent = {idx[k]["key"] for k in ("previous", "current", "next", "later") if idx.get(k)}
    except (OSError, ValueError, KeyError):
        recent = set()
    def order(path):
        y, _, se = os.path.basename(path)[:-5].partition("-")
        return (int(y) if y.isdigit() else 0, ["winter", "spring", "summer", "fall"].index(se) if se in ("winter", "spring", "summer", "fall") else 0)
    for path in sorted(glob.glob(os.path.join(SEASONS_DIR, "*.json")), key=order):  # oldest first, so the newest wins
        is_recent = os.path.basename(path)[:-5] in recent
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        for sh in d.get("shows") or []:
            key = str(sh["id"]) if (sh.get("id") or 0) > 0 else ("m" + str(sh["malId"]) if sh.get("malId") else None)
            if not key:
                continue
            shows[key] = sh.get("services") or []
            if sh.get("links") and is_recent:
                links[key] = sh["links"]
            else:
                links.pop(key, None)
    out = {"services": {v["key"]: {"name": v["name"], "color": v["color"]} for v in SERVICE_LIST},
           "shows": {k: v for k, v in shows.items()}, "links": links}
    with open(os.path.join(ROOT, "data", "streaming.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Streaming index: {len(shows)} shows, {len(links)} with links")


def write_lookup_log(now):
    """data/lookup-log.txt: what every service lookup and YouTube check decided on the last run."""
    lines = [f"Service lookups, run {now}", ""] + LOOKUP_LOG + ["", "YouTube links (check result - url, language, notes):"]
    lines += ["  " + l for l in sorted(set(YT_LOG))]
    if UNLISTED:
        lines += ["", "Streaming services not in services.json: " + ", ".join(f"{n} ({c})" for n, c in sorted(UNLISTED.items(), key=lambda x: -x[1]))]
    with open(os.path.join(ROOT, "data", "lookup-log.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def parse_season(text):
    m = re.fullmatch(r"\s*(\d{4})-(winter|spring|summer|fall)\s*", (text or "").lower())
    if not m:
        raise SystemExit(f"Season '{text}' should look like 1963-winter or 2015-fall.")
    return m.group(2).upper(), int(m.group(1))


def backfill(start_text, end_text, force):
    """Build archive files for every season from start to end (both included).
    Seasons that already have a file are skipped unless force is set."""
    token = os.environ.get("ANIMESCHEDULE_TOKEN", "").strip()
    mal_id = os.environ.get("MAL_CLIENT_ID", "").strip()
    if not token:
        print("No ANIMESCHEDULE_TOKEN set; archived seasons will have no US times.")
    cur = season_for(datetime.now(TZ).date())
    newest = shift(*cur, -2)  # the season right before Previous
    start = parse_season(start_text)
    end = parse_season(end_text) if end_text else newest
    order = lambda sy: sy[1] * 4 + SEASONS.index(sy[0])
    if order(end) > order(newest):
        print(f"Stopping at {season_label(*newest)}: newer seasons are kept up to date by the daily update.")
        end = newest
    if order(start) > order(end):
        raise SystemExit("The start season is after the end season.")

    total = order(end) - order(start) + 1
    print(f"Backfilling {total} seasons, {season_label(*start)} to {season_label(*end)}")
    now = datetime.now(TZ).strftime("%Y-%m-%dT%H:%M%z")
    prev_shows, sy, done, skipped = None, start, 0, 0
    while order(sy) <= order(end):
        path = os.path.join(SEASONS_DIR, season_key(*sy) + ".json")
        if os.path.exists(path) and not force:
            print(f"{season_label(*sy)}: already archived, skipping")
            prev_shows, skipped = None, skipped + 1
        else:
            shows, ok = build_season(*sy, mal_id, token) if token else build_season_no_times(*sy, mal_id)
            if shows and token and not ok and os.path.exists(path):
                # Don't replace a saved season's US times if AnimeSchedule didn't answer this time.
                print(f"{season_label(*sy)}: AnimeSchedule had nothing this run, keeping the saved file")
            elif shows:
                write_season(sy, shows, prev_shows, now)
                done += 1
            elif os.path.exists(path):
                print(f"{season_label(*sy)}: AniList had nothing this run, keeping the saved file")
            else:
                print(f"{season_label(*sy)}: no TV anime listed, skipping")
            prev_shows = shows
        sy = shift(*sy, 1)
        if (done + skipped) % 20 == 0:
            write_index(now)  # keep the archive list current as the run goes
            write_mal_scores()
    write_index(now)
    write_mal_scores()
    report_unlisted()
    print(f"Backfill finished: {done} seasons written, {skipped} skipped")


def build_season_no_times(season, year, mal_id):
    print(f"{season_label(season, year)}:")
    shows = [build_show(m) for m in fetch_anilist(season, year)]
    check_drops(shows)
    print(f"  AniList: {len(shows)} shows")
    if shows and mal_id:
        merge_mal(shows, season, year, mal_id)
    add_first_seasons(shows, mal_id)
    apply_overrides(shows)
    return shows, False


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "backfill":
        args = sys.argv[2:]
        force = "--force" in args
        args = [a for a in args if a != "--force"]
        backfill(args[0] if args else "1963-winter", args[1] if len(args) > 1 and args[1] else None, force)
    else:
        main()
