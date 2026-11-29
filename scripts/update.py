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

import json
import os
import re
import sys
import time
import urllib.error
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
      endDate { year month day }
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
    ed = m.get("endDate") or {}
    show["_end"] = date(ed["year"], ed["month"], ed["day"]) if ed.get("year") and ed.get("month") and ed.get("day") else None
    show["_status"] = m.get("status")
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
            sources[how] += 1
            matched += 1
    print(f"  AnimeSchedule: {len(entries)} listed, {found} matched, {matched} with a US time "
          f"({sources['sub']} from the sub date, {sources['subtime']} from the sub time, "
          f"{sources['premiere']} estimated from the premiere), {dubbed} with an English dub announced")
    return True


def apply_this_week(shows, token):
    """This week's US sub timetable: exact slots for shows already airing (moves, breaks)."""
    by_name = {}
    for s in shows:
        for n in s["_names"]:
            by_name.setdefault(n, s)

    y, w, _ = date.today().isocalendar()
    try:
        week = as_get(f"{AS_URL}?tz=UTC&year={y}&week={w}", token)
    except Exception as e:
        print(f"This week's timetable skipped: {e}")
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
            show["est"] = False
            n += 1
    print(f"This week's timetable: updated {n} shows")



def build_season(season, year, mal_id, token):
    """Every show that starts in this season, with US times. None if AniList had nothing."""
    print(f"{season_label(season, year)}:")
    try:
        media = fetch_anilist(season, year)
    except Exception as e:
        print(f"  AniList failed: {e}")
        return None, False
    shows = [build_show(m) for m in media]
    print(f"  AniList: {len(shows)} shows")
    if not shows:
        return None, False
    if mal_id:
        merge_mal(shows, season, year, mal_id)
    ok = add_us_times(shows, season, year, token)
    time.sleep(1)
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
    out["time"] = s.get("usTime")
    out["weekday"] = s.get("usWeekday")
    out["est"] = bool(s.get("est"))
    out["status"] = s.get("_status")  # AniList: FINISHED, RELEASING, NOT_YET_RELEASED, HIATUS, CANCELLED
    return out


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def main():
    token = os.environ.get("ANIMESCHEDULE_TOKEN", "").strip()
    if not token:
        print("ANIMESCHEDULE_TOKEN is not set. Add it as a repository secret; "
              "US streaming times come from AnimeSchedule.net. Leaving the data unchanged.")
        sys.exit(1)
    mal_id = os.environ.get("MAL_CLIENT_ID", "").strip()
    if not mal_id:
        print("No MAL_CLIENT_ID set; skipping the MyAnimeList cross-reference")

    today = datetime.now(TZ).date()
    cur = season_for(today)
    slots = {"previous": shift(*cur, -1), "current": cur, "next": shift(*cur, 1)}
    before = shift(*cur, -2)  # only used for shows continuing into the previous season

    built, any_ok = {}, False
    for sy in [before, slots["previous"], cur, slots["next"]]:
        shows, ok = build_season(*sy, mal_id, token)
        built[sy] = shows
        any_ok = any_ok or ok
    if not any_ok:
        print("AnimeSchedule didn't return any season. Leaving the data unchanged.")
        sys.exit(1)

    everything = [s for shows in built.values() if shows for s in shows]
    apply_this_week(everything, token)

    now = datetime.now(TZ).strftime("%Y-%m-%dT%H:%M%z")
    written = []
    for slot in ("previous", "current", "next"):
        sy = slots[slot]
        shows = built.get(sy)
        if not shows:
            print(f"{season_label(*sy)}: nothing from AniList, keeping the existing file")
            continue
        out = [finish(s) for s in shows]
        prev = shift(*sy, -1)
        carried = 0
        for s in built.get(prev) or []:
            if continues_into(s, season_start(*sy)):
                c = finish(s)
                c["continuing"] = season_label(*prev)
                out.append(c)
                carried += 1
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
        written.append(sy)
        print(f"{season_label(*sy)}: wrote {len(out)} shows ({carried} continuing from {season_label(*prev)})")

    # Archive: every saved season older than the previous one. Those files are never rewritten.
    prev_key = season_key(*slots["previous"])
    archive = []
    if os.path.isdir(SEASONS_DIR):
        for fn in os.listdir(SEASONS_DIR):
            m = re.fullmatch(r"(\d{4})-(winter|spring|summer|fall)\.json", fn)
            if not m:
                continue
            y, sname = int(m.group(1)), m.group(2).upper()
            if (y, SEASONS.index(sname)) < (slots["previous"][1], SEASONS.index(slots["previous"][0])):
                archive.append({"key": season_key(sname, y), "label": season_label(sname, y),
                                "order": y * 4 + SEASONS.index(sname)})
    archive.sort(key=lambda a: -a["order"])
    for a in archive:
        del a["order"]

    def slot_info(sy):
        exists = os.path.exists(os.path.join(SEASONS_DIR, season_key(*sy) + ".json"))
        return {"key": season_key(*sy), "label": season_label(*sy)} if exists else None

    write_json(os.path.join(DATA_DIR, "index.json"), {
        "updated": now,
        "previous": slot_info(slots["previous"]),
        "current": slot_info(cur),
        "next": slot_info(slots["next"]),
        "archive": archive,
    })
    print(f"Index: previous {prev_key}, current {season_key(*cur)}, next {season_key(*slots['next'])}, "
          f"{len(archive)} archived")

    if UNLISTED:
        print("Streaming services not in services.json (not shown on the page): " +
              ", ".join(f"{n} ({c})" for n, c in sorted(UNLISTED.items(), key=lambda x: -x[1])))
        print("To show one, add a line for it to services.json.")


if __name__ == "__main__":
    main()
