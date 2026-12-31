"""One-time test: does the Streaming Availability API's change history have Huo Wang's real Crunchyroll dates?

Its /changes list records each episode Crunchyroll adds, with a timestamp, for the last 31 days, and episodes
coming up. This pages through Crunchyroll's new US episodes from Dec 5 to Dec 20 (where Huo Wang's episodes 2-4
should be) and the upcoming ones, and prints every Huo Wang and Spirit Circle change it finds.
Uses at most 40 requests of the free 1,000 a month. Needs the MOTN_API_KEY secret.
"""
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KEY = os.environ.get("MOTN_API_KEY", "").strip()
CST = timezone(timedelta(hours=-6))
WANT = {"28684725": "Huo Wang", "28678154": "Spirit Circle"}
WANT_EPS, FOUND_EPS = {2, 3, 4}, set()
MAX_PAGES = 450  # December's requests reset on Jan 1, so this can use most of what's left


def get(params):
    q = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"https://api.movieofthenight.com/v4/changes?{q}", headers={"X-API-Key": KEY, "Accept": "application/json"})
    # The change list can be slow to answer: wait up to 2 minutes, and try a page twice more if it times out.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except (TimeoutError, urllib.error.URLError) as e:
            if isinstance(e, urllib.error.HTTPError) or attempt == 2: raise
            print(f"  (slow answer, trying again: {e})")


def ts(t): return datetime.fromtimestamp(int(t), CST).strftime("%b %d %H:%M CST") if t else "date not known"


def run(label, params, pages):
    print(f"=== {label}")
    cursor, used, found, total = None, 0, 0, 0
    while used < pages:
        p = dict(params, **({"cursor": cursor} if cursor else {}))
        try:
            d = get(p)
        except urllib.error.HTTPError as e:
            print(f"  error {e.code}: {e.read()[:300]!r}"); break
        except Exception as e:
            print(f"  gave up on this list: {e}"); break
        used += 1
        for c in d.get("changes", []):
            total += 1
            name = WANT.get(str(c.get("showId")))
            if name:
                found += 1
                if name == "Huo Wang" and c.get("episode"): FOUND_EPS.add(c["episode"])
                print(f"  {name}: {c.get('changeType')} season {c.get('season')} ep {c.get('episode')} on "
                      f"{(c.get('service') or {}).get('id')} ({(c.get('service') or {}).get('streamingOptionType', '')}) at {ts(c.get('timestamp'))}")
        ch = d.get("changes", [])
        if ch and (used % 10 == 1 or not d.get("hasMore")):
            print(f"  page {used}: changes from {ts(ch[0].get('timestamp'))} to {ts(ch[-1].get('timestamp'))}")
        # Stop once Huo Wang's episodes 2-4 have all turned up.
        if WANT_EPS and WANT_EPS <= FOUND_EPS:
            print("  found Huo Wang's episodes 2-4, stopping"); break
        if not d.get("hasMore"): break
        cursor = d.get("nextCursor")
    print(f"  ({total} changes read in {used} requests; {found} for our shows{'; stopped at the page limit' if used >= pages else ''})\n")
    return used


def main():
    if not KEY:
        print("MOTN_API_KEY isn't set."); return
    # Episode 1 was first seen Dec 9 and episode 2 was out by Dec 15, so episodes 2-4 were added in between.
    start = int(datetime(2026, 12, 9, 4, 0, tzinfo=CST).timestamp())
    end = int(datetime(2026, 12, 23, tzinfo=CST).timestamp())
    base = {"country": "us", "item_type": "episode", "catalogs": "crunchyroll", "show_type": "series", "order_direction": "asc"}
    run("Upcoming Crunchyroll episodes (next 31 days)", dict(base, change_type="upcoming", include_unknown_dates="true"), 5)
    run("New Crunchyroll episodes, Dec 9-22", dict(base, change_type="new", **{"from": start, "to": end}), MAX_PAGES)


main()
