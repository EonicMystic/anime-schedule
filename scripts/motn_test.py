"""One-time test: does the Streaming Availability API (Movie of the Night) know which episodes are out on a US service?

Read-only. Uses about 6 of the free plan's 1,000 requests a month. Needs the MOTN_API_KEY secret.
For each show, prints the matches it finds and, per season, which episodes are on each US service and since when.
Run it from Actions -> "MOTN test" -> Run workflow, then read the log.
"""
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KEY = os.environ.get("MOTN_API_KEY", "").strip()
SHOWS = ["Huo Wang", "Spirit Circle", "Frieren", "Black Clover", "Fox Spirit Matchmaker", "The Apothecary Diaries"]
CST = timezone(timedelta(hours=-6))


def search(title):
    q = urllib.parse.urlencode({"country": "us", "title": title, "show_type": "series",
                                "series_granularity": "episode", "output_language": "en"})
    req = urllib.request.Request(f"https://api.movieofthenight.com/v4/shows/search/title?{q}",
                                 headers={"X-API-Key": KEY, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        left = r.headers.get("X-RateLimit-Remaining") or r.headers.get("x-ratelimit-requests-remaining")
        return json.load(r), left


def when(ts):
    try: return datetime.fromtimestamp(int(ts), CST).strftime("%b %d %H:%M CST")
    except Exception: return "?"


def main():
    if not KEY:
        print("MOTN_API_KEY isn't set (anime-schedule -> Settings -> Secrets and variables -> Actions).")
        return
    for title in SHOWS:
        print(f"=== {title}")
        try:
            data, left = search(title)
        except urllib.error.HTTPError as e:
            print(f"  error {e.code}: {e.read()[:300]!r}")
            continue
        except Exception as e:
            print(f"  error: {e}")
            continue
        shows = data if isinstance(data, list) else data.get("shows", [])
        if left: print(f"  (requests left: {left})")
        if not shows: print("  no match"); continue
        for sh in shows[:3]:
            svc = sorted({o["service"]["id"] for o in (sh.get("streamingOptions") or {}).get("us", [])})
            print(f"  match: {sh.get('title')!r} ({sh.get('firstAirYear')}), tmdb {sh.get('tmdbId')}, US services: {', '.join(svc) or 'none'}")
            for se in sh.get("seasons") or []:
                eps = se.get("episodes") or []
                per = {}
                for i, ep in enumerate(eps, 1):
                    for o in (ep.get("streamingOptions") or {}).get("us", []):
                        per.setdefault(o["service"]["id"], []).append((i, o.get("availableSince")))
                line = f"    {se.get('title') or 'Season'}: {len(eps)} episodes listed"
                if not per: line += ", none with US streaming"
                print(line)
                for s, lst in per.items():
                    lst = sorted(set(lst))
                    nums = [n for n, _ in lst]
                    last = lst[-1]
                    print(f"      {s}: episodes {nums[0]}-{nums[-1]} ({len(nums)}), latest ep {last[0]} since {when(last[1])}")
        print()


main()
