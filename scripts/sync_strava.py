"""Pull walks from Strava into an encrypted file the app can read.

Garmin (or any other watch/phone app) auto-uploads to Strava; this script runs
in a scheduled GitHub Action, asks Strava for new Walk/Hike activities, keeps
the GPS points inside the R40 ring and writes them to data/strava.enc.json,
encrypted with a key only the app and the STRAVA_SYNC secret know (the repo
is public, and walk tracks reveal where someone lives).

Secret STRAVA_SYNC (JSON, made by the app's "Set up automatic sync"):
  {"client_id": "...", "client_secret": "...", "key": "<base64url 32 bytes>",
   "refresh_token": "..."}   or "code": "..." when the browser couldn't swap it.

Strava may hand out a new refresh token on every refresh, and a GitHub Action
can't update its own secrets, so the latest token is kept, encrypted, in
sync/strava-state.enc.json.
"""
import base64
import calendar
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "strava.enc.json")
STATE = os.path.join(ROOT, "sync", "strava-state.enc.json")
API = "https://www.strava.com/api/v3"
WALKS = {"Walk", "Hike"}
STREAM_BUDGET = int(os.environ.get("STREAM_BUDGET", "60"))   # Strava allows 100 reads / 15 min
MARGIN = 0.003                                               # ~300 m around the ring's box


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def b64e(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def seal(key, obj):
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, gzip.compress(json.dumps(obj, separators=(",", ":")).encode(), mtime=0), None)
    return {"v": 1, "z": "gzip", "iv": b64e(iv), "ct": b64e(ct)}


def unseal(key, env):
    raw = AESGCM(key).decrypt(b64d(env["iv"]), b64d(env["ct"]), None)
    return json.loads(gzip.decompress(raw) if env.get("z") == "gzip" else raw)


def load(path, key):
    try:
        with open(path) as f:
            return unseal(key, json.load(f))
    except FileNotFoundError:
        return None


def save(path, key, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(seal(key, obj), f)
        f.write("\n")


def http(method, url, data=None, token=None):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("User-Agent", "ghent-explorer-sync")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"Strava said {e.code} for {url.split('?')[0]}: {detail}") from None


def ring_box():
    with open(os.path.join(ROOT, "data", "ring.json")) as f:
        ring = json.load(f)["ring"]
    lats, lngs = [p[0] for p in ring], [p[1] for p in ring]
    return min(lats) - MARGIN, max(lats) + MARGIN, min(lngs) - MARGIN, max(lngs) + MARGIN


def main():
    raw = os.environ.get("STRAVA_SYNC", "").strip()
    if not raw:
        print("STRAVA_SYNC secret not set: nothing to sync. Set it up from the app (Explore › Automatic sync).")
        return 0
    cfg = json.loads(raw)
    key = b64d(cfg["key"])
    state = load(STATE, key) or {}
    data = load(DATA, key) or {"activities": []}
    before_state, before_data = json.dumps(state, sort_keys=True), json.dumps(data["activities"], sort_keys=True)

    # ---- access token ----
    tok_req = {"client_id": cfg["client_id"], "client_secret": cfg["client_secret"]}
    if cfg.get("code") and cfg["code"] != state.get("used_code"):            # just connected, browser couldn't swap the code
        tok = http("POST", "https://www.strava.com/oauth/token", {**tok_req, "grant_type": "authorization_code", "code": cfg["code"]})
        state["used_code"] = cfg["code"]
    elif cfg.get("refresh_token") and cfg["refresh_token"] != state.get("secret_rt"):   # just connected (or reconnected)
        tok = http("POST", "https://www.strava.com/oauth/token", {**tok_req, "grant_type": "refresh_token", "refresh_token": cfg["refresh_token"]})
        state["secret_rt"] = cfg["refresh_token"]
    elif state.get("refresh_token"):
        tok = http("POST", "https://www.strava.com/oauth/token", {**tok_req, "grant_type": "refresh_token", "refresh_token": state["refresh_token"]})
    else:
        raise RuntimeError("The Strava sign-in code has expired or was already used: reconnect Strava from the app.")
    state["refresh_token"] = tok["refresh_token"]
    access = tok["access_token"]
    athlete = tok.get("athlete") or {}
    if athlete.get("id"):
        if state.get("athlete") and state["athlete"] != athlete["id"]:   # different account: start fresh
            state = {"refresh_token": tok["refresh_token"], "secret_rt": state.get("secret_rt"), "used_code": state.get("used_code")}
            data = {"activities": []}
        state["athlete"] = athlete["id"]

    have = {a["id"] for a in data["activities"]}
    pending = [i for i in state.get("pending", []) if i not in have]
    seen_meta = {m["id"]: m for m in state.get("pending_meta", [])}

    def take(acts):
        for a in acts:
            kind = a.get("sport_type") or a.get("type")
            if kind not in WALKS and a.get("type") not in WALKS:
                continue
            if a["id"] in have or a["id"] in pending:
                continue
            pending.append(a["id"])
            seen_meta[a["id"]] = {"id": a["id"], "name": a.get("name", ""), "type": kind, "start": a.get("start_date"),
                                  "km": round((a.get("distance") or 0) / 1000, 2)}

    # ---- new activities since last time ----
    after = state.get("newest", 0)
    for page in range(1, 6):
        acts = http("GET", f"{API}/athlete/activities?after={after}&per_page=100&page={page}", token=access)
        for a in acts:
            t = calendar.timegm(time.strptime(a["start_date"], "%Y-%m-%dT%H:%M:%SZ"))
            state["newest"] = max(state.get("newest", 0), t)
            state["oldest"] = min(state.get("oldest", t), t)
        take(acts)
        if len(acts) < 100:
            break
    # ---- older history, one page per run ----
    if not state.get("backfilled"):
        before = state.get("oldest") or int(time.time())
        acts = http("GET", f"{API}/athlete/activities?before={before}&per_page=100", token=access)
        for a in acts:
            t = calendar.timegm(time.strptime(a["start_date"], "%Y-%m-%dT%H:%M:%SZ"))
            state["oldest"] = min(state.get("oldest", t), t)
            state["newest"] = max(state.get("newest", 0), t)
        take(acts)
        if not acts:
            state["backfilled"] = True

    # ---- GPS points of each new walk ----
    s, n, w, e = ring_box()
    fetched = 0
    for aid in list(pending):
        if fetched >= STREAM_BUDGET:
            break
        streams = http("GET", f"{API}/activities/{aid}/streams?keys=latlng,time&key_by_type=true", token=access)
        fetched += 1
        pending.remove(aid)
        ll = (streams.get("latlng") or {}).get("data") or []
        tt = (streams.get("time") or {}).get("data") or []
        pts = []
        for i, (lat, lng) in enumerate(ll):
            if s <= lat <= n and w <= lng <= e:
                pts += [round(lat * 1e5), round(lng * 1e5), tt[i] if i < len(tt) else 0]
        meta = seen_meta.pop(aid, {"id": aid})
        data["activities"].append({**meta, "p": pts})   # kept even when empty, so it isn't fetched again
        print(f"walk {aid} {meta.get('start')}: {len(pts) // 3} points inside the ring")

    state["pending"] = pending
    state["pending_meta"] = [seen_meta[i] for i in pending if i in seen_meta]
    data["activities"].sort(key=lambda a: a.get("start") or "")

    if json.dumps(data["activities"], sort_keys=True) != before_data:
        data["generated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        save(DATA, key, data)
    if json.dumps(state, sort_keys=True) != before_state:
        save(STATE, key, state)
    print(f"{len(data['activities'])} walks synced, {len(pending)} still to fetch, history {'complete' if state.get('backfilled') else 'loading'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
