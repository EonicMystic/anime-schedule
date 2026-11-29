"""Build data.json for the anime schedule page.

Runs daily from GitHub Actions. Uses only the Python standard library.

Sources
- AniList (no key): every TV/ONA anime in the season and the streaming
  services listed for each show.
- AnimeSchedule.net (needs the ANIMESCHEDULE_TOKEN secret): the date and time
  each episode's English sub goes up on US streaming.

Only US streaming release times are written, in Central Time
(America/Chicago). Japanese TV air times are not used.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Chicago")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data.json")

ANILIST_URL = "https://graphql.anilist.co"
AS_URL = "https://animeschedule.net/api/v3/timetables/sub"

SEASONS = ["WINTER", "SPRING", "SUMMER", "FALL"]
SEASON_START_MONTH = {"WINTER": 1, "SPRING": 4, "SUMMER": 7, "FALL": 10}

# How early the next season's page takes over (days before the season starts).
LOOKAHEAD_DAYS = 35

# Streaming service names as AniList writes them -> short key used by the page.
SERVICES = {
    "crunchyroll": "cr",
    "netflix": "nf",
    "hidive": "hd",
    "amazon prime video": "pv",
    "amazon": "pv",
    "prime video": "pv",
    "hulu": "hu",
    "disney plus": "dp",
    "disney+": "dp",
}

UA = {"User-Agent": "anime-schedule-site (github.com/EonicMystic)"}


def season_for(d: date):
    """Season name and year that contain date d."""
    idx = (d.month - 1) // 3
    return SEASONS[idx], d.year


def pick_season(today: date):
    """Show the upcoming season once it is within LOOKAHEAD_DAYS."""
    return season_for(today + timedelta(days=LOOKAHEAD_DAYS))


def post_json(url, payload, headers=None, tries=4):
    body = json.dumps(payload).encode()
    h = {"Content-Type": "application/json", "Accept": "application/json", **UA, **(headers or {})}
    for attempt in range(tries):
        req = urllib.request.Request(url, data=body, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < tries - 1:
                wait = int(e.headers.get("Retry-After", "30"))
                print(f"AniList rate limit, waiting {wait}s")
                time.sleep(wait + 1)
                continue
            raise


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


QUERY = """
query ($season: MediaSeason, $year: Int, $page: Int) {
  Page(page: $page, perPage: 50) {
    pageInfo { hasNextPage }
    media(season: $season, seasonYear: $year, type: ANIME, format_in: [TV, ONA],
          countryOfOrigin: "JP", isAdult: false, sort: POPULARITY_DESC) {
      id
      siteUrl
      format
      episodes
      status
      title { english romaji }
      synonyms
      startDate { year month day }
      nextAiringEpisode { airingAt episode }
      airingSchedule(perPage: 3) { nodes { airingAt episode } }
      externalLinks { site type url }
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


def services_from_links(links):
    keys = []
    for l in links or []:
        if (l.get("type") or "").upper() != "STREAMING":
            continue
        k = SERVICES.get((l.get("site") or "").strip().lower())
        if k and k not in keys:
            keys.append(k)
    return keys


def build_show(m):
    title = m["title"]["english"] or m["title"]["romaji"]
    nodes = sorted((m.get("airingSchedule") or {}).get("nodes") or [], key=lambda n: n["episode"])
    first = next((n for n in nodes if n["episode"] == 1), None)
    show = {
        "id": m["id"],
        "title": title,
        "romaji": m["title"]["romaji"],
        "url": m["siteUrl"],
        "episodes": m.get("episodes"),
        "services": services_from_links(m.get("externalLinks")),
        "premiere": None,      # YYYY-MM-DD in Central
        "jpTime": None,        # HH:MM Central, Japanese broadcast
        "weekday": None,       # 0=Monday ... 6=Sunday, in Central
        "usTime": None,        # HH:MM Central, US sub release (AnimeSchedule)
        "usWeekday": None,
        "note": None,
    }
    slot = first or (m.get("nextAiringEpisode")) or (nodes[0] if nodes else None)
    if first:
        t = ct(first["airingAt"])
        show["premiere"] = t.strftime("%Y-%m-%d")
    elif nodes and nodes[0]["episode"] > 1:
        show["note"] = f"Starts at episode {nodes[0]['episode']}"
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
    names = {norm(m["title"]["english"]), norm(m["title"]["romaji"])} | {norm(s) for s in m.get("synonyms") or []}
    show["_names"] = {n for n in names if n}
    return show


def as_weeks(season, year):
    """ISO weeks to check on AnimeSchedule: the whole season, plus the week before."""
    start = date(year, SEASON_START_MONTH[season], 1) - timedelta(days=7)
    weeks = []
    for i in range(15):
        y, w, _ = (start + timedelta(weeks=i)).isocalendar()
        if (y, w) not in weeks:
            weeks.append((y, w))
    # Also the current week, so shows already airing keep their slot.
    y, w, _ = date.today().isocalendar()
    if (y, w) not in weeks:
        weeks.append((y, w))
    return weeks


def pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k):
            return d[k]
    return None


def add_us_times(shows, season, year, token):
    by_name = {}
    for s in shows:
        for n in s["_names"]:
            by_name.setdefault(n, s)
    matched = 0
    for y, w in as_weeks(season, year):
        url = f"{AS_URL}?tz=America/Chicago&year={y}&week={w}"
        try:
            entries = get_json(url, {"Authorization": f"Bearer {token}"})
        except Exception as e:  # keep the AniList data if AnimeSchedule fails
            print(f"AnimeSchedule week {y}-W{w} failed: {e}")
            continue
        if isinstance(entries, dict):
            entries = pick(entries, "timetables", "anime", "data") or []
        for e in entries:
            if (pick(e, "airType", "air_type") or "sub").lower() != "sub":
                continue
            names = [pick(e, "english"), pick(e, "romaji"), pick(e, "title")]
            show = next((by_name[norm(n)] for n in names if n and norm(n) in by_name), None)
            when = pick(e, "episodeDate", "episode_date")
            if not show or not when:
                continue
            t = datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(TZ)
            ep = pick(e, "episodeNumber", "episode_number") or 0
            # Keep the latest weekly slot we see, and the date of episode 1.
            if show.get("_usEp", -1) < ep:
                show["_usEp"] = ep
                show["usTime"] = t.strftime("%H:%M")
                show["usWeekday"] = t.weekday()
            if ep == 1:
                show["usPremiere"] = t.strftime("%Y-%m-%d")
            for svc, k in (("crunchyroll", "cr"), ("netflix", "nf"), ("hidive", "hd"),
                           ("amazon", "pv"), ("hulu", "hu")):
                if (pick(e, "streams") or {}).get(svc) and k not in show["services"]:
                    show["services"].append(k)
            matched += 1
        time.sleep(1)
    print(f"AnimeSchedule: matched {matched} sub releases")


def main():
    today = datetime.now(TZ).date()
    season, year = pick_season(today)
    print(f"Building {season.title()} {year}")
    media = fetch_anilist(season, year)
    shows = [build_show(m) for m in media]
    print(f"AniList: {len(shows)} shows")

    token = os.environ.get("ANIMESCHEDULE_TOKEN", "").strip()
    if not token:
        print("ANIMESCHEDULE_TOKEN is not set. Add it as a repository secret; "
              "US streaming times come from AnimeSchedule.net. Leaving data.json unchanged.")
        sys.exit(1)
    add_us_times(shows, season, year, token)

    # Keep only US streaming info: premiere = US sub premiere, time/weekday = US sub slot.
    for s in shows:
        s["premiere"] = s.pop("usPremiere", None)
        s["time"] = s.pop("usTime", None)
        s["weekday"] = s.pop("usWeekday", None)
        s.pop("jpTime", None)
        for k in [k for k in s if k.startswith("_")]:
            del s[k]

    if not shows:
        # Don't wipe a good file with an empty one.
        print("No shows returned; leaving data.json unchanged")
        sys.exit(1)

    data = {
        "season": season.title(),
        "year": year,
        "updated": datetime.now(TZ).strftime("%Y-%m-%dT%H:%M%z"),
        "shows": shows,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    main()
