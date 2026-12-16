"""Episode notifications for Blake's Sites.

Runs every 15 minutes from .github/workflows/notify.yml. Finds episodes that came out on a US streaming service since
the last run, and sends a notification to every device that turned notifications on (from the account box on any
page) for each episode of a show that account follows on the schedule.

Everything about who gets what comes from Firebase (the Blake's Sites account database):
  users/{uid}                 {push: true} once a device on that account turns notifications on
  users/{uid}/push/{id}       {token, at, device}: one per device (Firebase Cloud Messaging token)
  users/{uid}/kv/watchlist:<season>   the follows for that season, as the sites save them
  meta/notify                 {last: ms}: when the last run looked up to (so nothing is sent twice or skipped)

Needs the FIREBASE_SERVICE_ACCOUNT secret: the service account key (JSON) from Firebase → Project settings →
Service accounts. Release times in the season files are US streaming times in CST (UTC-6).
"""
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests
from google.auth.transport.requests import Request
from google.oauth2 import service_account

ROOT = os.path.join(os.path.dirname(__file__), "..")
CST = timezone(timedelta(hours=-6))
LOOKBACK_MAX = 3 * 3600      # if runs were missed, don't send anything older than this
FIRST_LOOKBACK = 20 * 60     # very first run: just the last 20 minutes
SKIP_SERVICES = {"tba", "none"}

S = requests.Session()
PROJECT = DOCS = FCM = ""


def connect():
    global PROJECT, DOCS, FCM
    sa_raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not sa_raw:
        print("FIREBASE_SERVICE_ACCOUNT isn't set; nothing to do.")
        sys.exit(0)
    sa = json.loads(sa_raw)
    PROJECT = sa["project_id"]
    creds = service_account.Credentials.from_service_account_info(
        sa, scopes=["https://www.googleapis.com/auth/datastore", "https://www.googleapis.com/auth/firebase.messaging"])
    creds.refresh(Request())
    S.headers["Authorization"] = f"Bearer {creds.token}"
    DOCS = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents"
    FCM = f"https://fcm.googleapis.com/v1/projects/{PROJECT}/messages:send"


# ---------- Firestore (REST) ----------
def fval(v):
    """Firestore REST value -> Python."""
    if "stringValue" in v: return v["stringValue"]
    if "booleanValue" in v: return v["booleanValue"]
    if "integerValue" in v: return int(v["integerValue"])
    if "doubleValue" in v: return v["doubleValue"]
    if "nullValue" in v: return None
    if "mapValue" in v: return {k: fval(x) for k, x in v["mapValue"].get("fields", {}).items()}
    if "arrayValue" in v: return [fval(x) for x in v["arrayValue"].get("values", [])]
    return None


def fields(doc):
    return {k: fval(v) for k, v in doc.get("fields", {}).items()}


def get_doc(path):
    r = S.get(f"{DOCS}/{path}")
    if r.status_code == 404: return None
    r.raise_for_status()
    return fields(r.json())


def list_docs(path):
    out, token = [], None
    while True:
        r = S.get(f"{DOCS}/{path}", params={"pageSize": 300, **({"pageToken": token} if token else {})})
        if r.status_code == 404: return out
        r.raise_for_status()
        j = r.json()
        out += j.get("documents", [])
        token = j.get("nextPageToken")
        if not token: return out


def set_doc(path, data):
    def enc(x):
        if isinstance(x, bool): return {"booleanValue": x}
        if isinstance(x, int): return {"integerValue": str(x)}
        if isinstance(x, float): return {"doubleValue": x}
        return {"stringValue": str(x)}
    r = S.patch(f"{DOCS}/{path}", json={"fields": {k: enc(v) for k, v in data.items()}})
    r.raise_for_status()


def delete_doc(path):
    S.delete(f"{DOCS}/{path}")


def kv_path(uid, key):
    # The sites store each saved item under its key, URL-encoded (and "." encoded too); the REST path encodes it again.
    doc_id = urllib.parse.quote(key, safe="-_!~*'()").replace(".", "%2E")
    return f"users/{uid}/kv/{urllib.parse.quote(doc_id, safe='')}"


def read_kv(uid, key):
    d = get_doc(kv_path(uid, key))
    if not d or d.get("del"): return None
    try: return json.loads(d.get("v") or "null")
    except ValueError: return None


# ---------- what came out ----------
def at_cst(date_time):
    return datetime.strptime(date_time, "%Y-%m-%dT%H:%M").replace(tzinfo=CST).timestamp()


def sid(s):
    return f"al{s['id']}" if s.get("id", 0) > 0 else f"mal{s.get('malId')}"


def releases(lo, hi):
    """Episodes out on a US service in (lo, hi], from the current and next season files: [(season_key, show, ep, t)]."""
    index = json.load(open(os.path.join(ROOT, "data", "index.json")))
    keys = [index[k]["key"] for k in ("current", "next") if index.get(k)]
    seen, out = set(), []
    for key in keys:
        path = os.path.join(ROOT, "data", "seasons", f"{key}.json")
        if not os.path.exists(path): continue
        season = json.load(open(path))
        names = {k: v.get("name", k) for k, v in (season.get("services") or {}).items()}
        for s in season["shows"]:
            svc = [k for k in (s.get("services") or []) if k not in SKIP_SERVICES]
            if not svc: continue
            s["_where"] = ", ".join(names.get(k, k) for k in svc)
            eps = []
            if s.get("drop") and s.get("premiere") and s.get("time"):
                eps.append((0, at_cst(f"{s['premiere']}T{s['time']}")))
            else:
                for u in s.get("upcoming") or []:
                    if u.get("at") and u.get("ep"): eps.append((u["ep"], at_cst(u["at"])))
                if not eps and s.get("premiere") and s.get("time") and s.get("status") == "NOT_YET_RELEASED":
                    eps.append(((s.get("aired") or 0) + 1, at_cst(f"{s['premiere']}T{s['time']}")))
                if not eps and s.get("status") == "RELEASING" and s.get("time") and s.get("weekday") is not None:
                    # Weekly shows the schedule only knows the day and time for.
                    d = datetime.fromtimestamp(hi, CST)
                    for back in range(0, 2):
                        day = d - timedelta(days=back)
                        if day.weekday() == s["weekday"]:
                            eps.append(((s.get("aired") or 0) + 1, at_cst(f"{day:%Y-%m-%d}T{s['time']}")))
            for ep, t in eps:
                if not (lo < t <= hi): continue
                k = (sid(s), ep)
                if k in seen: continue
                seen.add(k)
                out.append((key, s, ep, t))
    return out, keys


def message(s, ep):
    where = s["_where"]
    if ep == 0:
        n = s.get("episodes")
        return s["title"], f"All {n} episodes are out on {where}" if n else f"All episodes are out on {where}"
    fin = " (finale)" if s.get("episodes") and ep == s["episodes"] else ""
    k = s.get("premiereEps") or 1
    if ep == 1 and k > 1:  # a multi-episode premiere: episodes 1-k come out together
        return s["title"], f"Eps 1–{k} {'should be' if s.get('est') else 'are'} out on {where}"
    verb = "should be out" if s.get("est") else "is out"
    return s["title"], f"Ep {ep}{fin} {verb} on {where}"


# ---------- sending ----------
def send(token, title, body, tag):
    msg = {"message": {"token": token,
                       "data": {"title": title, "body": body, "url": "/anime-schedule/", "tag": tag},
                       "webpush": {"headers": {"Urgency": "high", "TTL": "86400"}}}}
    r = S.post(FCM, json=msg)
    if r.ok: return "ok"
    err = r.text
    if r.status_code == 404 or "UNREGISTERED" in err or "registration-token-not-registered" in err: return "gone"
    print(f"  send failed ({r.status_code}): {err[:200]}")
    return "error"


def main():
    connect()
    now = time.time()
    state = get_doc("meta/notify") or {}
    last = (state.get("last") or 0) / 1000
    lo = max(last, now - LOOKBACK_MAX) if last else now - FIRST_LOOKBACK
    out, keys = releases(lo, now)
    print(f"Window {datetime.fromtimestamp(lo, CST):%b %d %H:%M} to {datetime.fromtimestamp(now, CST):%H:%M} CST: "
          f"{len(out)} episode(s) out.")
    sent = 0
    if out:
        users = [d["name"].rsplit("/", 1)[1] for d in list_docs("users") if fields(d).get("push")]
        print(f"{len(users)} account(s) with notifications on.")
        for uid in users:
            tokens = [(d["name"].rsplit("/", 1)[1], fields(d).get("token")) for d in list_docs(f"users/{uid}/push")]
            tokens = [(i, t) for i, t in tokens if t]
            if not tokens: continue
            follows = {}
            for key in keys:
                v = read_kv(uid, f"watchlist:{key}")
                follows[key] = set(v) if isinstance(v, list) else set()
            # A show followed on either season's page counts (continuing shows are in both).
            mine = [(s, ep, t) for key, s, ep, t in out if any(sid(s) in f for f in follows.values())]
            # Several episodes of one show at the same time (a multi-episode premiere or drop): one notification.
            groups = {}
            for s, ep, t in mine:
                groups.setdefault((sid(s), t), (s, []))[1].append(ep)
            for s, eps in groups.values():
                eps.sort()
                ep = eps[0]
                if len(eps) > 1 and ep != 0:
                    s = dict(s, premiereEps=None)
                    title, body = s["title"], f"Eps {eps[0]}–{eps[-1]} {'should be' if s.get('est') else 'are'} out on {s['_where']}"
                else:
                    title, body = message(s, ep)
                for doc_id, tok in list(tokens):
                    r = send(tok, title, body, f"{sid(s)}-ep{ep}")
                    if r == "ok": sent += 1
                    elif r == "gone":
                        delete_doc(f"users/{uid}/push/{doc_id}")
                        tokens = [x for x in tokens if x[0] != doc_id]
    set_doc("meta/notify", {"last": int(now * 1000)})
    # Only counts go in the log (Actions logs on a public repo are public): no titles, no accounts.
    print(f"Sent {sent} notification(s).")


if __name__ == "__main__":
    main()
