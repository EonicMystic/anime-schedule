"""Build data.json for the anime schedule page.

Runs daily from GitHub Actions. Uses only the Python standard library.

Sources
- AniList (no key): every TV/ONA anime in the season and the streaming
  services listed for each show.
- MyAnimeList (optional, MAL_CLIENT_ID secret): cross-reference that adds
  shows AniList is missing, official English titles, and extra title
  spellings for matching. MAL has no US streaming times.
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

# US streaming services the page shows. Edit services.json to add one.
SERVICES_FILE = os.path.join(os.path.dirname(OUT), "services.json")
with open(SERVICES_FILE, encoding="utf-8") as _f:
    SERVICE_LIST = json.load(_f)
UNLISTED = {}  # service name -> number of shows, for ones not in services.json


def service_key(name):
    """services.json key for a streaming service name, or None if it isn't listed."""
    n = (name or "").strip().lower()
    if not n:
        return None
    for svc in SERVICE_LIST:
        if any(re.search(r"\b" + re.escape(m.lower()) + r"\b", n) for m in svc["match"]):
            return svc["key"]
    UNLISTED[name.strip()] = UNLISTED.get(name.strip(), 0) + 1
    return None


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
      idMal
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
        k = service_key(l.get("site"))
        if k and k not in keys:
            keys.append(k)
    return keys


def build_show(m):
    title = m["title"]["english"] or m["title"]["romaji"]
    nodes = sorted((m.get("airingSchedule") or {}).get("nodes") or [], key=lambda n: n["episode"])
    first = next((n for n in nodes if n["episode"] == 1), None)
    show = {
        "id": m["id"],
        "malId": m.get("idMal"),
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
        "dub": None,           # {"premiere": YYYY-MM-DD, "time": HH:MM or None} when an English dub is announced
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


MAL_URL = "https://api.myanimelist.net/v2/anime/season/{year}/{season}"
MAL_FIELDS = "alternative_titles,media_type,start_season,average_episode_duration,num_episodes,nsfw"


def fetch_mal(season, year, client_id):
    url = MAL_URL.format(year=year, season=season.lower()) + f"?limit=500&fields={MAL_FIELDS}&nsfw=false"
    out = []
    while url:
        data = get_json(url, {"X-MAL-CLIENT-ID": client_id})
        out.extend(n["node"] for n in data.get("data", []))
        url = (data.get("paging") or {}).get("next")
        time.sleep(1)
    return out


def merge_mal(shows, season, year, client_id):
    """Cross-reference AniList with MyAnimeList."""
    try:
        nodes = fetch_mal(season, year, client_id)
    except Exception as e:  # MAL is optional; keep going without it
        print(f"MyAnimeList failed: {e}")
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
        names = {norm(n.get("title")), norm(en)} | {norm(x) for x in alt.get("synonyms") or []}
        names.discard("")
        show = by_mal.get(n["id"])
        if show:
            show["_names"] |= names
            if not show.get("episodes") and n.get("num_episodes"):
                show["episodes"] = n["num_episodes"]
            if en and show["title"] == show["romaji"]:
                show["title"] = en
                titled += 1
            continue
        if any(nm in s["_names"] for s in shows for nm in names):
            continue  # same show, AniList just lacks the MAL id
        shows.append({
            "id": None, "malId": n["id"], "title": en or n.get("title"), "romaji": n.get("title"),
            "url": f"https://myanimelist.net/anime/{n['id']}", "episodes": n.get("num_episodes") or None,
            "services": [], "premiere": None, "jpTime": None, "weekday": None,
            "usTime": None, "usWeekday": None, "dub": None, "note": None, "_names": names,
        })
        added += 1
    print(f"MyAnimeList: {len(nodes)} listed, {added} shows added, {titled} English titles filled in")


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


AS_ANIME_URL = "https://animeschedule.net/api/v3/anime"



def as_get(url, token):
    """GET from AnimeSchedule; stop the run if the token is rejected."""
    try:
        return get_json(url, {"Authorization": f"Bearer {token}"})
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            print(f"AnimeSchedule rejected the token (HTTP {e.code}). Check the ANIMESCHEDULE_TOKEN secret: "
                  "it must be the application token from your app's page on animeschedule.net. "
                  "Leaving data.json unchanged.")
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


def id_from(v):
    m = re.search(r"(\d+)", str(v or ""))
    return int(m.group(1)) if m else None


def add_services(show, platforms):
    for p in platforms:
        k = service_key(p)
        if k and k not in show["services"]:
            show["services"].append(k)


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
        print("AnimeSchedule returned no shows for the season. Leaving data.json unchanged.")
        sys.exit(1)

    # Diagnostics: what AnimeSchedule actually sends (public show data only).
    if entries:
        first = entries[0]
        print("AnimeSchedule fields:", ", ".join(sorted(first.keys())))
        print("AnimeSchedule sample:", json.dumps({k: first.get(k) for k in
              ("title", "names", "premier", "subPremier", "subTime", "jpnTime", "episodes")}, ensure_ascii=False)[:600])
        print("AnimeSchedule sample websites:", json.dumps(first.get("websites"), ensure_ascii=False)[:400])
    found = with_date = dubbed = 0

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
        add_services(show, [x.get("platform") or x.get("name") for x in web.get("streams") or [] if isinstance(x, dict)])
        if not show.get("episodes") and e.get("episodes"):
            show["episodes"] = e["episodes"]
        if names_obj.get("english") and show["title"] == show.get("romaji"):
            show["title"] = names_obj["english"]
        dub = as_dt(e.get("dubPremier"))
        if dub:
            dt_ = as_time(e.get("dubTime"))
            if dt_:
                dub = dub.astimezone(timezone.utc).replace(hour=dt_.astimezone(timezone.utc).hour,
                                                           minute=dt_.astimezone(timezone.utc).minute)
            t = dub.astimezone(TZ)
            show["dub"] = {"premiere": t.strftime("%Y-%m-%d"), "time": t.strftime("%H:%M") if dt_ else None}
            dubbed += 1
        prem = as_dt(e.get("subPremier"))
        st = as_time(e.get("subTime"))
        if prem and st:
            # subTime holds the weekly hour and minute; put it on the premiere's date.
            prem = prem.astimezone(timezone.utc).replace(hour=st.astimezone(timezone.utc).hour,
                                                       minute=st.astimezone(timezone.utc).minute)
        if prem:
            t = prem.astimezone(TZ)
            show["usPremiere"] = t.strftime("%Y-%m-%d")
            show["usTime"] = t.strftime("%H:%M")
            show["usWeekday"] = t.weekday()
            matched += 1
    print(f"AnimeSchedule: {len(entries)} shows listed, {found} matched to our list, "
          f"{with_date} have a US sub date, {matched} US sub premieres saved, {dubbed} English dubs announced")

    # 2) This week's timetable: exact slots for shows already airing (moves, breaks).
    y, w, _ = date.today().isocalendar()
    try:
        week = as_get(f"{AS_URL}?tz=America/Chicago&year={y}&week={w}", token)
    except Exception as e:
        print(f"AnimeSchedule this week's timetable skipped: {e}")
        return
    if isinstance(week, dict):
        week = pick(week, "timetables", "anime", "data") or []
    n = 0
    for e in week:
        if (pick(e, "airType") or "sub").lower() != "sub":
            continue
        show = match_show(shows, by_name, None, None, [pick(e, "english"), pick(e, "romaji"), pick(e, "title")])
        t = as_dt(pick(e, "episodeDate"))
        if show and t:
            t = t.astimezone(TZ)
            show["usTime"] = t.strftime("%H:%M")
            show["usWeekday"] = t.weekday()
            n += 1
    print(f"AnimeSchedule: this week's timetable updated {n} shows")


def main():
    today = datetime.now(TZ).date()
    season, year = pick_season(today)
    print(f"Building {season.title()} {year}")
    media = fetch_anilist(season, year)
    shows = [build_show(m) for m in media]
    print(f"AniList: {len(shows)} shows")

    mal_id = os.environ.get("MAL_CLIENT_ID", "").strip()
    if mal_id:
        merge_mal(shows, season, year, mal_id)
    else:
        print("No MAL_CLIENT_ID set; skipping MyAnimeList cross-reference")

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

    if UNLISTED:
        print("Streaming services not in services.json (not shown on the page): " +
              ", ".join(f"{n} ({c})" for n, c in sorted(UNLISTED.items(), key=lambda x: -x[1])))
        print("To show one, add a line for it to services.json.")

    used = {k for sh in shows for k in sh["services"]}
    data = {
        "season": season.title(),
        "year": year,
        "updated": datetime.now(TZ).strftime("%Y-%m-%dT%H:%M%z"),
        "services": {v["key"]: {"name": v["name"], "color": v["color"]} for v in SERVICE_LIST if v["key"] in used},
        "shows": shows,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    main()
