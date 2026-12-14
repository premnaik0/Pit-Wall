#!/usr/bin/env python3
"""
FastF1 companion server for the Pit Wall dashboard.

Setup (Python 3.9+):
    pip install fastf1 flask flask-cors requests numpy
    # Optional for local team radio transcription (faster-whisper 1.2.1 needs PyAV <19):
    python -m pip install "av>=11,<19" faster-whisper

Run:
    python fastf1_server.py
    Open http://127.0.0.1:5000/ in your browser.

F1TV sign-in:
    Current FastF1 versions sign in to a Formula 1 account (an active F1TV subscription is
    needed) before they download session data. Without a stored login FastF1 waits for a
    username and password typed into this window, which looks like a freeze. To sign in
    without typing, set these before starting the server (they are read from the environment
    and never written to disk by this file):
        Windows (cmd):   set F1_USERNAME=you@example.com   and   set F1_PASSWORD=...
        Mac or Linux:    export F1_USERNAME=you@example.com   and   export F1_PASSWORD=...
    On Render or EC2, add them as secret environment variables, never in the repository.
    Set PITWALL_SKIP_AUTH_CHECK=1 to turn the sign-in check off.
"""
import glob
import hashlib
import json
import math
import os
import shutil
import threading
import time
from collections import deque
from urllib.parse import urlparse
import fastf1
import numpy as np
import pandas as pd
import requests
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "f1cache")
OF1_DIR = os.path.join(CACHE_DIR, "openf1")
RADIO_DIR = os.path.join(CACHE_DIR, "radio")
os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(OF1_DIR, exist_ok=True)
os.makedirs(RADIO_DIR, exist_ok=True)

fastf1.Cache.enable_cache(CACHE_DIR)

app = Flask(__name__)
CORS(app)

@app.get("/")
def dashboard():
    root = os.path.dirname(os.path.abspath(__file__))
    return send_from_directory(root, "f1-dashboard.html")


JOBS = {}
JOBS_LOCK = threading.Lock()
_whisper_model = None
_whisper_lock = threading.Lock()
def _f1account():
    try:
        from fastf1.internals import f1account
        return f1account
    except Exception:
        return None


def auth_status():
    """Whether FastF1 has a valid F1 account token. known is False when it can't be told."""
    acct = _f1account()
    if acct is None:
        return {"required": False, "signed_in": True, "known": True,
                "detail": "This FastF1 version does not ask for an F1TV sign-in."}
    try:
        token = acct.token_manager.get_stored()
        valid = bool(token is not None and token.is_valid())
    except Exception as e:
        return {"required": True, "signed_in": False, "known": False,
                "detail": f"Could not check the F1TV sign-in ({e})."}
    if valid:
        return {"required": True, "signed_in": True, "known": True, "detail": "Signed in to F1TV."}
    return {"required": True, "signed_in": False, "known": True,
            "detail": "Not signed in to F1TV. Set F1_USERNAME and F1_PASSWORD, then restart the server."}


_signin_error = None


def try_sign_in():
    """Sign in with F1_USERNAME and F1_PASSWORD from the environment. Nothing is stored here;
    FastF1 keeps its own token. Never prompts, so it can't freeze the server."""
    global _signin_error
    acct = _f1account()
    if acct is None or auth_status()["signed_in"]:
        return
    if not (os.environ.get("F1_USERNAME") and os.environ.get("F1_PASSWORD")):
        return
    try:
        acct.get_token(force_renew=True, method="password")
        _signin_error = None
    except Exception as e:
        _signin_error = str(e) or e.__class__.__name__
        print("F1TV sign-in failed:", _signin_error)


def auth_block():
    """An error response when FastF1 would stop to ask for a login, otherwise None."""
    if os.environ.get("PITWALL_SKIP_AUTH_CHECK") == "1":
        return None
    st = auth_status()
    if st["signed_in"] or not st["known"]:
        return None
    try_sign_in()
    st = auth_status()
    if st["signed_in"]:
        return None
    msg = st["detail"] + (f" Last sign-in attempt failed: {_signin_error}" if _signin_error else "")
    return jsonify(error=msg, auth=st), 401


def _run_job(key, job):
    year, gp, name, telemetry = key
    try:
        ses = fastf1.get_session(year, gp, name)
        ses.load(laps=True, telemetry=telemetry, weather=False, messages=False)
        job["session"] = ses
        job["status"] = "ready"
    except Exception as e:
        job["error"] = str(e) or e.__class__.__name__
        job["status"] = "error"


def ensure(year, gp, name, telemetry):
    base = (int(year), gp, name)
    blocked = auth_block()
    if blocked is not None and not (JOBS.get(base + (True,)) or JOBS.get(base + (False,))):
        return None, blocked
    if not telemetry:
        full = JOBS.get(base + (True,))
        if full and full["status"] == "ready":
            return full["session"], None
    key = base + (telemetry,)
    with JOBS_LOCK:
        job = JOBS.get(key)
        if job is None:
            job = {"status": "loading", "started": time.time(), "error": None, "session": None}
            JOBS[key] = job
            threading.Thread(target=_run_job, args=(key, job), daemon=True).start()
    if job["status"] == "ready":
        return job["session"], None
    if job["status"] == "error":
        with JOBS_LOCK:
            JOBS.pop(key, None)
        return None, (jsonify(error=job["error"]), 500)
    return None, (jsonify(status="loading", elapsed=round(time.time() - job["started"])), 202)


def num(v, nd=3):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else round(f, nd)


def secs(td):
    return None if pd.isna(td) else round(td.total_seconds(), 3)


def series(s, nd=2):
    return [num(v, nd) for v in s]


def pick_lap(ses, code, sel):
    driver_laps = ses.laps[ses.laps["Driver"] == code]
    if sel in (None, "", "fastest"):
        return driver_laps.pick_fastest()
    sub = driver_laps[driver_laps["LapNumber"] == int(sel)]
    return sub.iloc[0] if len(sub) else None


def analyze_corners(car_df, corners_df):
    """Extract entry speed, min apex speed, exit speed, and braking distance per corner."""
    if corners_df is None or len(corners_df) == 0 or len(car_df) == 0:
        return []
    dist = car_df["Distance"].to_numpy(dtype=float)
    speed = car_df["Speed"].to_numpy(dtype=float)
    brake = car_df["Brake"].to_numpy(dtype=bool)
    results = []
    for _, c in corners_df.iterrows():
        cd = float(c["Distance"])
        entry_mask = (dist >= cd - 160) & (dist <= cd - 90)
        apex_mask = (dist >= cd - 35) & (dist <= cd + 35)
        exit_mask = (dist >= cd + 50) & (dist <= cd + 130)
        brk_mask = (dist >= cd - 220) & (dist <= cd + 10) & brake

        entry_v = int(np.max(speed[entry_mask])) if np.any(entry_mask) else None
        apex_v = int(np.min(speed[apex_mask])) if np.any(apex_mask) else None
        exit_v = int(np.max(speed[exit_mask])) if np.any(exit_mask) else None
        brk_dist = round(cd - float(dist[brk_mask][0]), 0) if np.any(brk_mask) else None

        results.append({
            "n": int(c["Number"]),
            "l": str(c["Letter"] or ""),
            "d": round(cd, 1),
            "entry": entry_v,
            "apex": apex_v,
            "exit": exit_v,
            "brake_m": int(brk_dist) if brk_dist is not None and brk_dist > 0 else None,
        })
    return results


def compute_dominance(lap_a, lap_b, n_segments=28):
    """Divide the circuit into N segments and determine which driver was faster in each."""
    try:
        tel_a = lap_a.get_telemetry().add_distance()
        tel_b = lap_b.get_telemetry().add_distance()
        max_d = min(float(tel_a["Distance"].max()), float(tel_b["Distance"].max()))
        if max_d <= 0:
            return []
        edges = np.linspace(0, max_d, n_segments + 1)
        ta_d = tel_a["Distance"].to_numpy(dtype=float)
        ta_t = tel_a["Time"].dt.total_seconds().to_numpy(dtype=float)
        tb_d = tel_b["Distance"].to_numpy(dtype=float)
        tb_t = tel_b["Time"].dt.total_seconds().to_numpy(dtype=float)

        ta_interp = np.interp(edges, ta_d, ta_t)
        tb_interp = np.interp(edges, tb_d, tb_t)

        segments = []
        for i in range(n_segments):
            dt_a = ta_interp[i + 1] - ta_interp[i]
            dt_b = tb_interp[i + 1] - tb_interp[i]
            mask = (ta_d >= edges[i]) & (ta_d <= edges[i + 1])
            pts = tel_a.loc[mask, ["X", "Y"]].dropna()
            if len(pts) < 2:
                continue
            coords = [[round(float(r.X), 1), round(float(r.Y), 1)] for _, r in pts.iloc[::max(1, len(pts) // 8)].iterrows()]
            if len(coords) < 2:
                coords.append([round(float(pts.iloc[-1].X), 1), round(float(pts.iloc[-1].Y), 1)])
            segments.append({
                "seg": i + 1,
                "winner": "A" if dt_a <= dt_b else "B",
                "diff": round(abs(dt_a - dt_b), 3),
                "coords": coords,
            })
        return segments
    except Exception:
        return []


@app.get("/api/health")
def health():
    return jsonify(ok=True, fastf1=fastf1.__version__, auth=auth_status())


@app.get("/api/telemetry")
def telemetry():
    try:
        year = request.args["year"]
        gp = request.args["gp"]
        name = request.args["session"]
        codes = [c for c in request.args.get("drivers", "").split(",") if c][:2]
        sel = request.args.get("lap", "fastest")
        ses, wait = ensure(year, gp, name, True)
        if wait:
            return wait

        corners_df = None
        try:
            corners_df = ses.get_circuit_info().corners
        except Exception:
            pass

        out, laps, corner_stats = [], [], []
        for code in codes:
            lap = pick_lap(ses, code, sel)
            if lap is None:
                return jsonify(error=f"No lap found for {code}."), 404
            car = lap.get_car_data().add_distance()
            try:
                color = str(ses.get_driver(code)["TeamColor"])
            except Exception:
                color = None
            out.append({
                "driver": code,
                "lap": int(lap["LapNumber"]),
                "time": secs(lap["LapTime"]),
                "color": color,
                "distance": series(car["Distance"], 1),
                "speed": series(car["Speed"], 0),
                "throttle": series(car["Throttle"], 0),
                "brake": [100 if b else 0 for b in car["Brake"]],
                "gear": [int(g) for g in car["nGear"]],
                "rpm": series(car["RPM"], 0),
                "drs": [None if pd.isna(d) else int(d) for d in car["DRS"]],
            })
            laps.append(lap)
            corner_stats.append(analyze_corners(car, corners_df))

        delta = None
        dominance = []
        if len(laps) == 2:
            from fastf1.utils import delta_time
            d, ref, _comp = delta_time(laps[0], laps[1])
            delta = {"distance": series(ref["Distance"], 1), "value": series(d, 3)}
            dominance = compute_dominance(laps[0], laps[1], n_segments=28)

        corners = []
        if corners_df is not None:
            for _, c in corners_df.iterrows():
                dist = num(c["Distance"], 1)
                if dist is not None:
                    corners.append({"n": int(c["Number"]), "l": str(c["Letter"] or ""), "d": dist})

        return jsonify(
            drivers=out,
            delta=delta,
            corners=corners,
            corner_stats=corner_stats,
            dominance=dominance,
            event=str(ses.event["EventName"]),
            session=ses.name,
        )
    except KeyError as e:
        return jsonify(error=f"Missing parameter {e}."), 400
    except Exception as e:
        return jsonify(error=str(e)), 500


@app.get("/api/laps")
def laps_endpoint():
    try:
        ses, wait = ensure(request.args["year"], request.args["gp"], request.args["session"], False)
        if wait:
            return wait
        max_lap = int(ses.laps["LapNumber"].max()) if len(ses.laps) else 1
        is_race = "race" in ses.name.lower() or "sprint" in ses.name.lower()
        fuel_gain_per_lap = 0.035 if is_race else 0.0

        rows = []
        for _, r in ses.laps.iterrows():
            comp = r["Compound"]
            lap_num = None if pd.isna(r["LapNumber"]) else int(r["LapNumber"])
            raw_t = secs(r["LapTime"])
            fuel_adj_t = None
            if raw_t is not None and lap_num is not None:
                remaining_laps = max(0, max_lap - lap_num)
                fuel_adj_t = round(raw_t - (remaining_laps * fuel_gain_per_lap), 3)

            rows.append({
                "d": r["Driver"],
                "lap": lap_num,
                "t": raw_t,
                "t_fuel": fuel_adj_t,
                "s1": secs(r["Sector1Time"]),
                "s2": secs(r["Sector2Time"]),
                "s3": secs(r["Sector3Time"]),
                "c": comp if isinstance(comp, str) else None,
                "age": num(r["TyreLife"], 0),
                "stint": num(r["Stint"], 0),
                "pos": num(r["Position"], 0),
                "acc": bool(r["IsAccurate"]),
            })
        return jsonify(laps=rows, event=str(ses.event["EventName"]), session=ses.name)
    except KeyError as e:
        return jsonify(error=f"Missing parameter {e}."), 400
    except Exception as e:
        return jsonify(error=str(e)), 500


@app.get("/api/transcribe")
def transcribe():
    """Transcribe a team radio audio URL using faster-whisper, caching the text locally."""
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify(error="Missing url parameter."), 400
    try:
        parsed_url = urlparse(url)
        valid_url = (
            parsed_url.scheme == "https"
            and parsed_url.hostname == "livetiming.formula1.com"
            and parsed_url.port in (None, 443)
            and parsed_url.username is None
            and parsed_url.password is None
            and parsed_url.path.startswith("/static/")
            and parsed_url.path.lower().endswith(".mp3")
        )
    except ValueError:
        valid_url = False
    if not valid_url:
        return jsonify(error="Only official Formula 1 team-radio URLs are supported."), 400
    h = hashlib.sha1(url.encode()).hexdigest()
    txt_path = os.path.join(RADIO_DIR, h + ".txt")
    if os.path.exists(txt_path):
        meta_path = os.path.join(RADIO_DIR, h + ".json")
        if not os.path.exists(meta_path):
            with open(meta_path, "w", encoding="utf-8") as fh:
                json.dump({"url": url}, fh)
        with open(txt_path, "r", encoding="utf-8") as fh:
            return jsonify(text=fh.read(), cached=True)

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return jsonify(error="faster-whisper is not installed. Run: pip install faster-whisper"), 501

    mp3_path = os.path.join(RADIO_DIR, h + ".mp3")
    try:
        if not os.path.exists(mp3_path):
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            with open(mp3_path, "wb") as fh:
                fh.write(r.content)

        global _whisper_model
        with _whisper_lock:
            if _whisper_model is None:
                _whisper_model = WhisperModel("base.en", device="cpu", compute_type="int8")
            segments, _ = _whisper_model.transcribe(mp3_path, beam_size=3)
            transcript = " ".join(s.text.strip() for s in segments).strip() or "(inaudible / engine noise)"

        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write(transcript)
        with open(os.path.join(RADIO_DIR, h + ".json"), "w", encoding="utf-8") as fh:
            json.dump({"url": url}, fh)
        return jsonify(text=transcript, cached=False)
    except Exception as e:
        return jsonify(error=str(e)), 500


@app.get("/api/transcribe/cached")
def cached_transcripts():
    """Return cached transcripts, optionally for one recording URL."""
    url = request.args.get("url", "").strip()
    if url:
        key = hashlib.sha1(url.encode()).hexdigest()
        path = os.path.join(RADIO_DIR, key + ".txt")
        if not os.path.isfile(path):
            return jsonify(cached=False, text=None)
        with open(path, "r", encoding="utf-8") as fh:
            return jsonify(cached=True, text=fh.read(12000))

    transcripts = []
    for txt_path in glob.glob(os.path.join(RADIO_DIR, "*.txt")):
        key = os.path.splitext(os.path.basename(txt_path))[0]
        meta_path = os.path.join(RADIO_DIR, key + ".json")
        source = None
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                source = json.load(fh).get("url")
        except (OSError, ValueError, AttributeError):
            pass
        with open(txt_path, "r", encoding="utf-8") as fh:
            transcripts.append({"url": source, "text": fh.read()[:12000]})
    return jsonify(transcripts=transcripts[:300], count=len(transcripts))


@app.get("/api/cache")
def cache_info():
    """Return disk usage and cached file counts inside f1cache."""
    total_bytes = 0
    ff1_files = 0
    for root, _, files in os.walk(CACHE_DIR):
        for f in files:
            fp = os.path.join(root, f)
            try:
                total_bytes += os.path.getsize(fp)
                if root == CACHE_DIR or ("openf1" not in root and "radio" not in root):
                    ff1_files += 1
            except OSError:
                pass
    of1_count = len(glob.glob(os.path.join(OF1_DIR, "*.json")))
    radio_count = len(glob.glob(os.path.join(RADIO_DIR, "*.txt")))
    active_jobs = [f"{k[0]} {k[1]} ({k[2]})" for k, v in JOBS.items() if v["status"] == "loading"]
    return jsonify(
        size_mb=round(total_bytes / (1024 * 1024), 2),
        fastf1_files=ff1_files,
        openf1_cached=of1_count,
        radio_transcribed=radio_count,
        active_jobs=active_jobs,
    )


@app.post("/api/cache/clear")
def cache_clear():
    """Clear OpenF1 proxy cache (or all cache if ?all=1)."""
    clear_all = request.args.get("all") == "1"
    for d in ([CACHE_DIR] if clear_all else [OF1_DIR]):
        for entry in os.listdir(d):
            p = os.path.join(d, entry)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
            except OSError:
                pass
    os.makedirs(OF1_DIR, exist_ok=True)
    os.makedirs(RADIO_DIR, exist_ok=True)
    return jsonify(ok=True)


@app.post("/api/cache/prewarm")
def cache_prewarm():
    """Trigger background FastF1 load for a session."""
    data = request.get_json(silent=True) or {}
    year = data.get("year")
    gp = data.get("gp")
    session = data.get("session", "Race")
    telemetry = bool(data.get("telemetry", False))
    if not year or not gp:
        return jsonify(error="Missing year or gp."), 400
    ensure(year, gp, session, telemetry)
    return jsonify(status="queued")


_of1_lock = threading.Lock()
_of1_log = deque()


def _of1_wait():
    with _of1_lock:
        while True:
            now = time.time()
            while _of1_log and now - _of1_log[0] > 60:
                _of1_log.popleft()
            if len(_of1_log) >= 26:
                time.sleep(max(0.2, 60 - (now - _of1_log[0]) + 0.2))
                continue
            gap = 0.4 - (now - (_of1_log[-1] if _of1_log else 0))
            if gap > 0:
                time.sleep(gap)
            _of1_log.append(time.time())
            return


@app.get("/api/openf1/<path:p>")
def openf1(p):
    qs = request.query_string.decode()
    url = "https://api.openf1.org/v1/" + p + ("?" + qs if qs else "")
    path = os.path.join(OF1_DIR, hashlib.sha1(url.encode()).hexdigest() + ".json")
    ttl = 3600 if p.split("/")[0] in ("meetings", "sessions") else 12 * 3600
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        with open(path, "rb") as fh:
            return fh.read(), 200, {"Content-Type": "application/json", "X-Cache": "hit"}
    for attempt in range(5):
        _of1_wait()
        try:
            r = requests.get(url, timeout=60)
        except Exception as e:
            return jsonify(error=str(e)), 502
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("Retry-After") or 0)
            except ValueError:
                wait = 0
            time.sleep(wait or 5 * (attempt + 1))
            continue
        if r.status_code == 200 and len(r.content) > 2:
            with open(path, "wb") as fh:
                fh.write(r.content)
        return r.content, r.status_code, {"Content-Type": "application/json", "X-Cache": "miss"}
    return jsonify(error="OpenF1 is still rate limiting. Try again in a minute."), 429


@app.get("/api/jolpica/<path:p>")
def jolpica(p):
    try:
        r = requests.get("https://api.jolpi.ca/ergast/f1/" + p, params=request.args, timeout=20)
        return r.content, r.status_code, {"Content-Type": "application/json"}
    except Exception as e:
        return jsonify(error=str(e)), 502


def run_server():
    try_sign_in()
    port = int(os.environ.get("PORT", 5000))
    print(f"FastF1 server running at http://localhost:{port}")
    app.run(host="127.0.0.1", port=port, threaded=True)


if __name__ == "__main__":
    run_server()


try:
    try_sign_in()
except Exception as _e:
    print("F1TV sign-in check failed:", _e)
