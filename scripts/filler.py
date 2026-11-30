"""Build data/filler.json: which episodes of long-running anime are filler or recaps.

MyAnimeList marks filler and recap episodes, and Jikan (api.jikan.moe, a free public MAL API) serves
them a page of 100 episodes at a time. The anime tracker reads the finished file, so its filler guide
loads instantly instead of asking Jikan from your phone.

Which shows: every show in data/seasons/ with a MyAnimeList ID and 40+ episodes (that's where filler
lives). Shows still airing are checked every run, picking up from their last page; finished shows are
fetched once and rechecked every 120 days.

Usage: python scripts/filler.py [minutes]   (stops starting new shows after this many minutes; default 20)
Uses only the Python standard library.
"""

import glob
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
OUT = os.path.join(DATA_DIR, "filler.json")
JIKAN = "https://api.jikan.moe/v4/anime/{mal}/episodes?page={page}"
UA = {"User-Agent": "anime-schedule-site (github.com/EonicMystic)", "Accept": "application/json"}
MIN_EPISODES = 40
RECHECK_DAYS = 120
GAP = 1.2  # seconds between requests; Jikan allows about 60 a minute


def get(url):
    """GET JSON with retries for rate limits, server errors and timeouts. None on 404."""
    for attempt in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=45) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            wait = int(e.headers.get("Retry-After", "0") or 0) if e.code == 429 else 0
            print(f"    Jikan {e.code}, retrying")
            time.sleep(max(wait, 5 * (attempt + 1)))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            print(f"    Jikan unreachable ({e}), retrying")
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("Jikan kept failing")


def ranges(nums):
    """[1,2,3,7] -> "1-3,7" (keeps the file small)."""
    out, a, b = [], None, None
    for n in sorted(set(nums)):
        if b is not None and n == b + 1:
            b = n
            continue
        if a is not None:
            out.append(f"{a}-{b}" if a != b else f"{a}")
        a = b = n
    if a is not None:
        out.append(f"{a}-{b}" if a != b else f"{a}")
    return ",".join(out)


def unranges(text):
    out = []
    for part in (text or "").split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        out.extend(range(int(a), int(b or a) + 1))
    return out


def candidates():
    """MAL id -> {"title", "done"} for every long show in the season files."""
    found = {}
    for path in glob.glob(os.path.join(DATA_DIR, "seasons", "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                shows = json.load(f).get("shows", [])
        except (OSError, ValueError):
            continue
        for s in shows:
            mal = s.get("malId")
            if not mal or max(s.get("episodes") or 0, s.get("aired") or 0) < MIN_EPISODES:
                continue
            done = s.get("status") in ("FINISHED", "CANCELLED")
            prev = found.get(mal)
            # A show listed in several seasons counts as airing if any listing says so.
            found[mal] = {"title": s.get("title") or str(mal), "done": done and (prev["done"] if prev else True)}
    return found


def fetch(mal, old=None):
    """Filler and recap episode numbers. For a show already in the file, starts from its last page."""
    filler = set(unranges(old["f"])) if old else set()
    recap = set(unranges(old["r"])) if old else set()
    total = old["n"] if old else 0
    page = max(1, (total - 1) // 100 + 1) if old and total else 1
    first_new = (page - 1) * 100 + 1
    filler = {n for n in filler if n < first_new}
    recap = {n for n in recap if n < first_new}
    while True:
        d = get(JIKAN.format(mal=mal, page=page))
        time.sleep(GAP)
        if d is None:
            break
        for ep in d.get("data") or []:
            n = ep.get("mal_id") or 0
            total = max(total, n)
            if ep.get("filler"):
                filler.add(n)
            if ep.get("recap"):
                recap.add(n)
        if not (d.get("pagination") or {}).get("has_next_page"):
            break
        page += 1
    return {"f": ranges(filler), "r": ranges(recap), "n": total}


def save(db):
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(db.items(), key=lambda kv: int(kv[0]))), f, separators=(",", ":"))


def main(minutes):
    deadline = time.time() + minutes * 60
    try:
        with open(OUT, encoding="utf-8") as f:
            db = json.load(f)
    except (OSError, ValueError):
        db = {}
    cands = candidates()
    today = date.today()
    stale = (today - timedelta(days=RECHECK_DAYS)).isoformat()
    # Airing shows first (new episodes), then ones never fetched, then finished ones due a recheck.
    airing = [m for m, c in cands.items() if not c["done"]]
    missing = [m for m, c in cands.items() if c["done"] and str(m) not in db]
    due = sorted((m for m, c in cands.items() if c["done"] and str(m) in db and db[str(m)].get("at", "") < stale),
                 key=lambda m: db[str(m)].get("at", ""))
    print(f"{len(cands)} long shows: {len(airing)} airing, {len(missing)} not fetched yet, {len(due)} due a recheck")
    done = failed = 0
    for mal in airing + missing + due:
        if time.time() > deadline:
            print("Time's up; the rest will be picked up next run")
            break
        key, old = str(mal), db.get(str(mal))
        try:
            # Airing shows continue from their last page; finished shows are fetched in full.
            entry = fetch(mal, old if (old and not cands[mal]["done"]) else None)
        except Exception as e:  # keep going; this show is retried next run
            print(f"  {cands[mal]['title']}: failed ({e})")
            failed += 1
            continue
        entry["at"] = today.isoformat()
        if cands[mal]["done"]:
            entry["done"] = 1
        db[key] = entry
        done += 1
        print(f"  {cands[mal]['title']}: {entry['n']} episodes, filler {entry['f'] or 'none'}")
        if done % 10 == 0:
            save(db)  # keep progress if the job is stopped
    save(db)
    print(f"Filler guide: {done} shows updated, {failed} failed, {len(db)} in the file")


if __name__ == "__main__":
    main(float(sys.argv[1]) if len(sys.argv) > 1 else 20)
