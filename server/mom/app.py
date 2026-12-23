"""M.O.M by Twenty2 — HTTP API, Attendee audio socket, minutes page, local admin page."""
import asyncio, base64, datetime, html, io, json, logging, os, re, secrets, time, wave
import numpy as np
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from . import config as C, db, auth, meetings as M, summarizer, recording, asr, backup, video

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)      # httpx logs full URLs at INFO; the sign-in check URL carries the user ID token
log = logging.getLogger("mom")
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
from . import mcp as MCP                 # M.O.M for Claude: /mcp + OAuth sign-in + /claude page
app.include_router(MCP.router)
CB_KEY = C.secret("callback_key", make=True)
PUBLIC_PATHS = ("/api/v1/", "/m/", "/static/", "/health", "/privacy", "/terms", "/support")
SITE_PATHS = ("/", "/about")                    # the intro website (exact paths)

@app.middleware("http")
async def guard(request: Request, call_next):
    # from outside this machine only the API, minutes links, static files and health are reachable
    if not auth.is_local(request) and not (request.url.path in SITE_PATHS or request.url.path.startswith(PUBLIC_PATHS)):
        return JSONResponse({"error": "not found"}, status_code=404)
    resp = await call_next(request)
    resp.headers["x-frame-options"] = "DENY"; resp.headers.setdefault("cache-control", "no-store")   # endpoints that set their own caching keep it
    return resp

@app.on_event("startup")
async def startup():
    db.init(); summarizer.start(); M.resume(); asyncio.create_task(retention_loop()); asyncio.create_task(M.scheduler()); asyncio.create_task(video.sweep_loop())
    if C.BACKUP_ENABLED: asyncio.create_task(backup_loop())
    log.info("M.O.M ready")

async def backup_loop():
    """nightly encrypted copy to Our_GPU (02:30 IST), weekly push to the private gated HF dataset (Sunday 03:30 IST)"""
    await asyncio.sleep(60)
    while True:
        try:
            if backup.due(backup.STATE["last_backup"], 2, 30):
                n = await asyncio.to_thread(backup.nightly); log.info("backup: %d meetings copied to Our_GPU", n)
            if backup.hf_token() and backup.due(backup.STATE["last_hf"], 3, 30, weekday=6):
                r = await asyncio.to_thread(backup.hf_weekly); log.info("hf archive: %s", r)
        except Exception as e:
            backup.STATE["last_error"] = f"{type(e).__name__}: {str(e)[:200]}"; log.warning("backup loop: %s", e)
        await asyncio.sleep(300)

async def retention_loop():
    """delete audio, transcripts and minutes older than RETENTION_DAYS, once at start and then every 6 hours"""
    import shutil
    while True:
        try:
            ids = db.purge_older_than(time.time() - C.RETENTION_DAYS * 86400)
            for mid in ids: shutil.rmtree(f"{C.AUDIO_DIR}/{mid}", ignore_errors=True)
            if ids: log.info("retention: deleted %d meetings", len(ids))
        except Exception as e:
            log.warning("retention: %s", type(e).__name__)
        await asyncio.sleep(6 * 3600)

LEGAL = {n: open(os.path.join(os.path.dirname(__file__), "legal", f"{n}.html")).read() for n in ("privacy", "terms", "support")}

ABOUT = open(os.path.join(os.path.dirname(__file__), "site", "about.html")).read()

@app.get("/about", response_class=HTMLResponse)
async def about(): return ABOUT

@app.get("/privacy", response_class=HTMLResponse)
async def privacy(): return LEGAL["privacy"].replace("up to 90 days", f"up to {C.RETENTION_DAYS:.0f} days")

@app.get("/terms", response_class=HTMLResponse)
async def terms(): return LEGAL["terms"]

@app.get("/support", response_class=HTMLResponse)
async def support():
    e = C.SUPPORT_EMAIL or "the Shiprocket AI team"
    return LEGAL["support"].replace('<a href="mailto:__SUPPORT_EMAIL__">__SUPPORT_EMAIL__</a>', f'<a href="mailto:{e}">{e}</a>' if "@" in e else e)

def view(m: dict, viewer: str, full=True) -> dict:
    names = db.participants(m["id"])
    out = {k: m.get(k) for k in ("id", "meeting_url", "title", "source", "lang", "state", "created", "started", "ended", "error", "note", "asr_status", "bot_state", "requested_by")}
    out["record"] = bool(m.get("record", 1))
    out["participants"] = sorted(set(names.values()))
    out["link"] = auth.sign_link(m["id"], viewer)
    out["recording"] = bool(m.get("recording")) and os.path.exists(recording.rec_path(m["id"]))
    out["video"] = video.has(m["id"])
    out["video_soon"] = not out["video"] and int(m.get("video") or 0) == 2 and bool(m.get("ended")) and time.time() - m["ended"] < 3 * 3600   # still being built
    if full:
        out["ticks"] = db.ticks(m["id"]); out["video_sync"] = video.sync(m["id"]) if out["video"] else None
        out["summary"] = m.get("summary"); out["transcript"] = m.get("transcript")
        out["live"] = [dict(t0=round(s["t0"], 1), speaker=names.get(s["puid"], f"Participant {s['puid'][:4]}"), text=s["text"]) for s in db.live(m["id"], 300)]
        out["segments"] = [dict(t0=round(x["t0"], 1), t1=round(x["t1"], 1), speaker=x["speaker"], text=x["text"]) for x in db.segments(m["id"])[:4000]]
    return out

def brief(m: dict) -> dict:
    """one-line headline and number of action items, for the meetings list"""
    sec = {h.lower(): b for h, b in re.findall(r"^##[ \t]*(headline|summary|action)[^\n]*\n(.*?)(?=^##|\Z)", m.get("summary") or "", re.S | re.M | re.I)}
    pts = lambda k: [x for x in (re.sub(r"^[-*]\s+", "", l.strip()) for l in sec.get(k, "").split("\n")) if x and not re.fullmatch(r"none\.?|_.*_", x, re.I)]
    return {"headline": (pts("headline") or pts("summary") or [""])[0][:300], "n_actions": len(pts("action"))}

def file_title(m: dict) -> str:
    """'<meeting title> <date>' for downloads"""
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", m.get("title") or "Meeting").strip()[:120] or "Meeting"
    return f"{t} {datetime.datetime.fromtimestamp(m.get('started') or m['created'], MCP.IST):%Y-%m-%d}"

def can_see(m, user):
    return user == "admin@localhost" or m.get("requested_by") == user or user in {e.lower() for e in (m.get("viewers") or "").split(",") if e}

# ---------------- API (add-on + pages) ----------------
@app.post("/api/v1/join")
async def api_join(request: Request):
    user = await auth.user(request); d = await request.json()
    lang = d.get("lang") if d.get("lang") in ("auto", "hindi", "english", "hinglish") else "auto"
    try:
        record = db.get_prefs(user)["record"] if d.get("record") is None else bool(d.get("record"))
        m = await M.join(d.get("meeting_url", ""), lang, user, title=str(d.get("title") or "")[:200] or None, invited=d.get("attendees"), record=record)
    except M.BadLink as e: raise HTTPException(400, str(e))
    except M.Busy as e: raise HTTPException(429, str(e))
    if m.get("viewer") is False:                              # M.O.M is already there for someone else, and this user is not invited
        return {"state": m["state"], "id": None, "already": True, "detail": "M.O.M is already in this meeting; ask the organiser for the minutes."}
    return view(m, user, full=False) | {"already": bool(m.get("already"))}

@app.get("/api/v1/status")
async def api_status(request: Request, meeting_url: str, start: float = 0):
    """For the add-on card: the latest M.O.M session for this Meet link (any requester), without content."""
    user = await auth.user(request); key = M.url_key(meeting_url)
    if not key: raise HTTPException(400, "not a Meet link")
    m = db.latest_by_url(key)
    sched = db.schedule_get(user, key, start or None) if db.get_pref(user) else None
    auto = {"auto": bool(sched), "auto_state": sched["state"] if sched else None, "auto_start": sched["start"] if sched else None,
            "record_default": db.get_prefs(user)["record"]}
    # a finished meeting from an earlier occurrence (recurring Meet link) is shown only if it is from the last 12 hours
    if not m or (start and m["state"] in ("done", "failed", "join_failed") and m["created"] < start - 12 * 3600): return {"state": "none", **auto}
    if not can_see(m, user):                                  # someone else's meeting: only whether M.O.M is there, no details
        return {"state": m["state"], "id": None, **auto}
    return view(m, user, full=False) | brief(m) | auto

# ---------------- auto-join (Calendar add-on) ----------------
@app.get("/api/v1/autojoin")
async def api_autojoin_get(request: Request):
    user = await auth.user(request)
    p = db.get_prefs(user)
    return {"enabled": p["auto"], "record": p["record"], "upcoming": db.schedule_for(user, time.time())}

@app.post("/api/v1/autojoin")
async def api_autojoin_set(request: Request):
    user = await auth.user(request); d = await request.json()
    db.set_pref(user, auto=d.get("enabled"), record=d.get("record"))
    p = db.get_prefs(user); return {"enabled": p["auto"], "record": p["record"]}

@app.post("/api/v1/schedule")
async def api_schedule(request: Request):
    """the add-on sends the user's upcoming Calendar meetings that have a Meet link (next ~36 h); M.O.M joins each at its start time"""
    user = await auth.user(request); d = await request.json()
    if not db.get_pref(user): return {"enabled": False, "record": db.get_prefs(user)["record"], "upcoming": []}
    now, rows = time.time(), []
    for e in (d.get("events") or [])[:300]:
        key = M.url_key(e.get("meeting_url", ""))
        try: start, end = float(e["start"]), float(e["end"])
        except Exception: continue
        if not key or end <= now or start > now + 7 * 86400: continue
        rows.append(dict(url_key=key, meeting_url=f"https://meet.google.com/{key}", title=str(e.get("title") or "")[:200] or None,
                         start=start, end=end, invited=json.dumps(M.clean_invited(e.get("attendees")))))
    db.replace_schedule(user, rows, now)
    return {"enabled": True, "record": db.get_prefs(user)["record"], "upcoming": db.schedule_for(user, now)}

@app.post("/api/v1/schedule/skip")
async def api_skip(request: Request):
    """skip (or un-skip) auto-join for one occurrence"""
    user = await auth.user(request); d = await request.json(); key = M.url_key(d.get("meeting_url", ""))
    r = db.schedule_get(user, key, float(d["start"]) if d.get("start") else None) if key else None
    if not r: raise HTTPException(404, "this meeting is not in your auto-join list")
    if r["state"] not in ("pending", "skipped"): raise HTTPException(409, "M.O.M has already been sent to this meeting")
    db.schedule_set(user, key, r["start"], state="skipped" if d.get("skip", True) else "pending")
    return {"ok": True, "state": "skipped" if d.get("skip", True) else "pending"}

@app.get("/api/v1/meetings")
async def api_list(request: Request, show: str = "", q: str = "", limit: int = 50):
    user = await auth.user(request)
    if show:                                                  # the meetings page; without show: the plain list the Calendar add-on reads
        rows = db.browse(None if user == "admin@localhost" else user, show, q.strip()[:100], max(1, min(limit, 501)))
        return [view(m, user, full=False) | brief(m) for m in rows]
    rows = db.list_for(None if user == "admin@localhost" else user, tidy=True)
    return [view(m, user, full=False) for m in rows]

@app.get("/api/v1/meetings/{mid}")
async def api_get(request: Request, mid: str):
    user = await auth.user(request); m = db.get(mid)
    if not m or not can_see(m, user): raise HTTPException(404)
    return view(m, user)

@app.post("/api/v1/meetings/{mid}/stop")
async def api_stop(request: Request, mid: str):
    user = await auth.user(request); m = db.get(mid)
    if not m or not can_see(m, user): raise HTTPException(404)
    await M.stop(mid); return {"ok": True}

@app.post("/api/v1/meetings/{mid}/summarize")
async def api_resummarize(request: Request, mid: str):
    user = await auth.user(request); m = db.get(mid)
    if not m or not can_see(m, user): raise HTTPException(404)
    if not m.get("transcript"): raise HTTPException(409, "no transcript yet")
    if m["state"] not in ("done", "failed"): raise HTTPException(409, "the minutes are being written right now")
    summarizer.submit(mid); return {"ok": True, "state": "summarizing"}

@app.post("/api/v1/meetings/{mid}/rebuild")
async def api_rebuild(request: Request, mid: str):
    user = await auth.user(request); m = db.get(mid)
    if not m or not can_see(m, user): raise HTTPException(404)
    if not await M.reprocess(mid): raise HTTPException(409, "this meeting cannot be rebuilt (still running, or its recording was deleted)")
    return {"ok": True, "state": "finalizing"}

@app.exception_handler(json.JSONDecodeError)
async def bad_json(request: Request, exc): return JSONResponse({"error": "the request body is not valid JSON"}, status_code=400)

@app.get("/health")
async def health(request: Request):
    free = recording.disk_free_gb()
    if not auth.is_local(request): return {"ok": free >= C.MIN_FREE_GB}      # outside: no hosts, paths or counts
    return {"ok": free >= C.MIN_FREE_GB, "active": db.count_active(), "open": len(db.by_state(db.OPEN)), "max_active": C.MAX_ACTIVE,
            "disk_free_gb": round(free, 1), "asr": asr.POOL.health(), "minutes": summarizer.health(), "backup": backup.health() if C.BACKUP_ENABLED else None}

# ---------------- Attendee -> per-participant audio ----------------
def decode_chunk(b64: str, sr: int) -> np.ndarray:
    raw = base64.b64decode(b64)
    if raw[:4] == b"RIFF":
        with wave.open(io.BytesIO(raw)) as w: sr = w.getframerate(); raw = w.readframes(w.getnframes())
    x = np.frombuffer(raw, dtype="<i2")
    if sr != 16000 and len(x):
        n = int(len(x) * 16000 / sr); x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.int16)
    return x

@app.websocket("/attendee/audio/{key}/{mid}")
async def attendee_audio(ws: WebSocket, key: str, mid: str):
    m = db.get(mid)
    if not secrets.compare_digest(key, CB_KEY) or not m or m["state"] not in db.ACTIVE: await ws.close(code=4403); return
    await ws.accept()
    try:
        while True:
            d = json.loads(await ws.receive_text())
            if d.get("trigger") != "realtime_audio.per_participant": continue
            x = d.get("data", {})
            M.ingest(mid, x.get("participant_uuid") or "unknown", decode_chunk(x["chunk"], int(x.get("sample_rate") or 16000)),
                     float(x.get("timestamp_ms") or time.time() * 1000))
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.warning("audio socket %s: %s", mid, type(e).__name__); db.event(mid, "audio_socket_error", type(e).__name__)

# ---------------- pages ----------------
@app.get("/static/{name}")
async def static(name: str):
    if name not in ("twenty2.svg", "twenty2.png", "favicon.png", "icon128.png", "icon32.png", "bot_tile.png", "banner220x140.png", "bot_face.mp4", "bot_face_notes.mp4", "mom_face.png",
                    "hero_ready.png", "hero_live.png", "hero_done.png", "hero_oops.png", "mom-demo.mp4", "mom-poster.jpg"): raise HTTPException(404)
    return FileResponse(f"{C.HOME}/static/{name}", headers={"cache-control": "max-age=3600", "access-control-allow-origin": "*"})   # bot camera loads the face video with crossOrigin=anonymous

ERROR = open(os.path.join(os.path.dirname(__file__), "error.html")).read()
def error_page(status: int, title: str, text: str):
    return HTMLResponse(ERROR.replace("__TITLE__", html.escape(title)).replace("__TEXT__", html.escape(text)), status_code=status)

PAGE = open(os.path.join(os.path.dirname(__file__), "page.html")).read()

@app.get("/m/{mid}", response_class=HTMLResponse)
async def minutes_page(mid: str, u: str = "", e: str = "", s: str = ""):
    try: auth.check_link(mid, u, e, s)
    except HTTPException: return error_page(403, "This link has expired", "Links to minutes stop working after a while. Open the meeting in Google Calendar and click Open minutes in the M.O.M panel to get a new one.")
    if not db.get(mid): return error_page(404, "These minutes are gone", f"Minutes and recordings are deleted after {C.RETENTION_DAYS:.0f} days.")
    return PAGE.replace("__MODE__", "minutes").replace("__DATA__", json.dumps({"id": mid}))      # the page then loads /m/<id>/data

@app.post("/m/{mid}/tick")
async def minutes_tick(request: Request, mid: str, u: str = "", e: str = "", s: str = ""):
    """tick an action item off, for everyone who can open these minutes"""
    viewer = auth.check_link(mid, u, e, s); m = db.get(mid)
    if not m: raise HTTPException(404)
    try: d = await request.json(); task = d["task"]; done = bool(d["done"])
    except Exception: raise HTTPException(400, "bad request")
    if not isinstance(task, str) or not task.strip() or task not in (m.get("summary") or ""): raise HTTPException(409, "this action item is no longer in the minutes")
    db.set_tick(mid, task, viewer, done); return {"ticks": db.ticks(mid)}

@app.get("/m/{mid}/audio")
async def minutes_audio(mid: str, u: str = "", e: str = "", s: str = "", dl: int = 0):
    """the meeting recording (Opus/WebM, supports seeking via Range), same signed link as the minutes page"""
    auth.check_link(mid, u, e, s)
    p = recording.rec_path(mid)
    if not os.path.exists(p): raise HTTPException(404, "no recording for this meeting")
    return FileResponse(p, media_type="audio/webm", filename=file_title(db.get(mid) or {"created": 0}) + ".webm", content_disposition_type="attachment" if dl else "inline",
                        headers={"cache-control": "private, max-age=3600"})

@app.get("/m/{mid}/video")
async def minutes_video(mid: str, u: str = "", e: str = "", s: str = "", dl: int = 0):
    """the meeting video (cameras + shared screen, H.264 + Opus in MP4, seekable via Range), same signed link"""
    auth.check_link(mid, u, e, s)
    p = video.path(mid)
    if not os.path.exists(p): raise HTTPException(404, "no video for this meeting")
    return FileResponse(p, media_type="video/mp4", filename=file_title(db.get(mid) or {"created": 0}) + ".mp4", content_disposition_type="attachment" if dl else "inline",
                        headers={"cache-control": "private, max-age=3600"})

@app.get("/m/{mid}/peaks")
async def minutes_peaks(mid: str, u: str = "", e: str = "", s: str = ""):
    auth.check_link(mid, u, e, s)
    p = recording.peaks_path(mid)
    if not os.path.exists(p): raise HTTPException(404)
    return FileResponse(p, media_type="application/json")

@app.get("/m/{mid}/data")
async def minutes_data(mid: str, u: str = "", e: str = "", s: str = ""):
    viewer = auth.check_link(mid, u, e, s); m = db.get(mid)
    if not m: raise HTTPException(404)
    return view(m, viewer)

@app.get("/", response_class=HTMLResponse)
async def admin(request: Request):
    if not auth.is_local(request): return HTMLResponse(ABOUT)          # visitors from outside get the intro website; the admin page is local only
    return PAGE.replace("__MODE__", "admin").replace("__DATA__", "null")
