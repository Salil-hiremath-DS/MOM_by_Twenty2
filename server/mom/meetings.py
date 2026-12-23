"""Meeting lifecycle. States: joining -> (waiting) -> recording -> finalizing -> summarizing -> done; join_failed / failed on errors.
Everything needed to continue lives in SQLite + the per-track .pcm files, so a restart resumes every open meeting."""
import asyncio, base64, io, json, logging, os, re, time, uuid, wave
import httpx, numpy as np
from . import config as C, db, summarizer
from .asr import Track, transcribe_track, track_path, safe_id, detect_lang, load_track
from . import recording
from . import textfix
from . import video, export

log = logging.getLogger("mom.meet")
TRACKS: dict = {}            # mid -> {puid: Track}
POLLERS: dict = {}           # mid -> asyncio.Task
FINALIZING: set = set()
BUILDING: set = set()        # meetings whose recording is being built right now
BG: set = set()              # strong references to fire-and-forget tasks
FINAL_SEM = asyncio.Semaphore(int(os.environ.get("MOM_FINAL_PARALLEL", "8")))   # tracks loaded for the final pass at once (RAM bound)

def spawn(coro):
    t = asyncio.create_task(coro); BG.add(t); t.add_done_callback(BG.discard); return t
ATT_IN = {"joined_recording", "joined_not_recording", "joined_recording_paused"}
ATT_END = {"ended", "fatal_error", "post_processing", "data_deleted"}
MEET_RE = re.compile(r"^https://meet\.google\.com/([a-z]{3,4}-[a-z]{4}-[a-z]{3,4})(?:[/?#].*)?$", re.I)

def url_key(url):
    m = MEET_RE.match((url or "").strip())
    return m.group(1).lower() if m else None

def att_headers(): return {"Authorization": f"Token {C.secret('attendee_api_key')}"}

def bot_image():
    p = f"{C.HOME}/static/bot_tile.png"
    return {"bot_image": {"type": "image/png", "data": base64.b64encode(open(p, "rb").read()).decode()}} if os.path.exists(p) else {}

FACE_ON: set = set()        # meetings where the animated face is already playing

async def play_face(c, m):
    """Loop the animated Twenty2 face as the bot's camera (Attendee output_video needs an https .mp4). Best effort: on any
    failure the still bot_tile.png stays on screen and we try again on the next poll (at most 5 tries)."""
    mid = m["id"]
    video = "bot_face.mp4" if m.get("record", 1) else "bot_face_notes.mp4"        # the face says "recording" only when it records
    if mid in FACE_ON or not C.PUBLIC_BASE.startswith("https://") or not os.path.exists(f"{C.HOME}/static/{video}"): return
    tries = FACE_TRIES.get(mid, 0)
    if tries >= 5: return
    FACE_TRIES[mid] = tries + 1
    try:
        r = await c.post(f"{C.ATTENDEE}/api/v1/bots/{m['bot_id']}/output_video", headers=att_headers(),
                         json={"url": f"{C.PUBLIC_BASE}/static/{video}", "loop": True, "mute_video": True})
        if r.status_code < 300: FACE_ON.add(mid); db.event(mid, "face_on", "")
        else: db.event(mid, "face_error", f"{r.status_code} {r.text[:120]}")
    except Exception as e:
        db.event(mid, "face_error", type(e).__name__)
FACE_TRIES: dict = {}

class Busy(Exception): pass
class BadLink(Exception): pass

def clean_invited(items):
    """[{email, name}] from the Calendar event -> trimmed list (max 200), lower-case emails"""
    out = []
    for x in (items or [])[:200]:
        if isinstance(x, dict) and (x.get("email") or x.get("name")):
            out.append({"email": str(x.get("email") or "").strip().lower()[:200], "name": str(x.get("name") or "").strip()[:120]})
    return out

def join_wait_s(m): return C.AUTO_JOIN_WAIT_S if m.get("source") == "auto" else C.JOIN_TIMEOUT_S
def plural(n, word): return f"{n} {word}{'' if n == 1 else 's'}"

async def join(meeting_url: str, lang: str, user: str, title: str = None, invited=None, source: str = "manual", record: bool = True) -> dict:
    key = url_key(meeting_url)
    if not key: raise BadLink("send a Google Meet link like https://meet.google.com/abc-defg-hij")
    open_m = db.find_open_by_url(key)
    if open_m:                                                  # already there (sent by someone else)
        invited_emails = {x.get("email") for x in json.loads(open_m.get("invited") or "[]") if x.get("email")}
        allowed = user == open_m.get("requested_by") or user in invited_emails
        if allowed: db.add_viewer(open_m["id"], user)             # invitees who also sent M.O.M get the minutes and recording too
        else: db.event(open_m["id"], "viewer_refused", "not on the invite list")
        if title and not open_m.get("title"): db.update(open_m["id"], title=title[:200])
        return dict(db.get(open_m["id"]), already=True, viewer=allowed)
    if db.count_active() >= C.MAX_ACTIVE: raise Busy(f"M.O.M is already in {C.MAX_ACTIVE} meetings; try again in a few minutes")
    if recording.disk_free_gb() < C.MIN_FREE_GB:
        log.error("disk low: %.1f GB free, refusing new meetings", recording.disk_free_gb())
        raise Busy("M.O.M's server is low on disk space right now; the team has been alerted. Try again later.")
    mid = uuid.uuid4().hex[:12]; url = f"https://meet.google.com/{key}"
    inv = clean_invited(invited)
    db.insert(dict(id=mid, meeting_url=url, url_key=key, lang=lang, state="joining", created=time.time(), requested_by=user,
                   title=(title or "")[:200] or None, source=source, invited=json.dumps(inv) if inv else None, record=int(bool(record))))
    db.event(mid, "join_requested", f"{user} ({source})")
    carry_viewers(mid, key, inv, user)
    wait = int(C.AUTO_JOIN_WAIT_S if source == "auto" else C.JOIN_TIMEOUT_S)
    body = {"meeting_url": url, "bot_name": C.BOT_NAME, "recording_settings": video.recording_settings(record), **bot_image(),
            "automatic_leave_settings": {"only_participant_in_meeting_timeout_seconds": C.ALONE_LEAVE_S, "waiting_room_timeout_seconds": wait},
            "websocket_settings": {"per_participant_audio": {"url": f"{C.CALLBACK_BASE}/attendee/audio/{C.secret('callback_key', make=True)}/{mid}", "sample_rate": 16000}},
            "deduplication_key": f"mom-{mid}"}                    # a retried request never creates a second bot
    last = None
    if not C.secret("attendee_api_key"): last = "bot API key is missing (secrets/attendee_api_key)"
    for attempt in range(3 if last is None else 0):
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(f"{C.ATTENDEE}/api/v1/bots", json=body, headers=att_headers())
            if r.status_code < 300:
                db.update(mid, bot_id=r.json().get("id"), bot_state="joining"); db.event(mid, "bot_created", r.json().get("id"))
                if video.recording_settings(record)["format"] != "none": db.update(mid, video=2)
                POLLERS[mid] = spawn(poll(mid)); return db.get(mid)
            last = f"bot service answered {r.status_code}"
            if r.status_code < 500: break
        except Exception as e:
            last = f"bot service unreachable ({type(e).__name__})"
            try:                                                # the request may have created the bot before timing out: adopt it
                async with httpx.AsyncClient(timeout=15) as c:
                    j = (await c.get(f"{C.ATTENDEE}/api/v1/bots", params={"deduplication_key": f"mom-{mid}"}, headers=att_headers())).json()
                found = [b for b in (j.get("results", []) if isinstance(j, dict) else j) if isinstance(b, dict) and b.get("id")]
                if found:
                    db.update(mid, bot_id=found[0]["id"], bot_state="joining"); db.event(mid, "bot_adopted", found[0]["id"])
                    POLLERS[mid] = spawn(poll(mid)); return db.get(mid)
            except Exception:
                pass
        await asyncio.sleep(2 * (attempt + 1))
    db.update(mid, state="failed", error=f"Could not start the bot: {last}"); db.event(mid, "join_failed", last)
    return db.get(mid)

async def leave_bot(m):
    if not m.get("bot_id"): return
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            await c.post(f"{C.ATTENDEE}/api/v1/bots/{m['bot_id']}/leave", headers=att_headers())
    except Exception as e:
        db.event(m["id"], "leave_error", type(e).__name__)

async def poll(mid):
    """State + names every POLL_S; join timeout; idle / max-length safety stops; ends -> finalize. Never dies on an error."""
    hdr = att_headers()
    async with httpx.AsyncClient(timeout=15) as c:
        while True:
            await asyncio.sleep(C.POLL_S)
            try:
                if await poll_once(c, hdr, mid): return
            except Exception as e:
                log.warning("poll %s: %s", mid, type(e).__name__)
                try: db.event(mid, "poll_error", type(e).__name__)
                except Exception: pass

async def poll_once(c, hdr, mid) -> bool:
    """one round; True when polling should stop"""
    m = db.get(mid)
    if not m or m["state"] not in db.ACTIVE or mid in FINALIZING: return True
    try:
        b = (await c.get(f"{C.ATTENDEE}/api/v1/bots/{m['bot_id']}", headers=hdr)).json()
        st = str(b.get("state", "")).lower()
        if st != m.get("bot_state"): db.update(mid, bot_state=st); db.event(mid, "bot_state", st)
        if st == "waiting_room" and m["state"] == "joining": db.update(mid, state="waiting")
        if st in ATT_IN and m["state"] in ("joining", "waiting"): db.promote_recording(mid); m = db.get(mid)
        if st in ATT_IN: await play_face(c, dict(m, id=mid))
        p = (await c.get(f"{C.ATTENDEE}/api/v1/bots/{m['bot_id']}/participants", headers=hdr)).json()
        for x in (p.get("results", []) if isinstance(p, dict) else p) or []:
            if isinstance(x, dict) and x.get("uuid") and x.get("name"): db.set_participant(mid, x["uuid"], x["name"])
        if st in ATT_IN and m["state"] == "recording" and await invited_gone(c, hdr, m):
            db.event(mid, "no_invited_left", ""); await leave_bot(m)
            spawn(finalize(mid, "no invited participant left")); return True
        if st in ATT_END:
            if m["state"] in ("joining", "waiting") and mid not in TRACKS:      # left / refused before it ever got in
                why, msg = not_admitted(b, m)
                db.update(mid, state="join_failed", error=msg)
                db.event(mid, "ended_before_admit", f"{st} {why}")
                await maybe_retry(m, why); return True
            spawn(finalize(mid, f"bot {st}")); return True
    except Exception as e:
        db.event(mid, "poll_error", type(e).__name__)
    m = db.get(mid)
    if not m: return True
    age = time.time() - m["created"]
    if m["state"] in ("joining", "waiting") and age > join_wait_s(m) and mid not in TRACKS:
        await leave_bot(m)
        db.update(mid, state="join_failed", error=(f"Nobody let M.O.M in within {plural(max(1, round(join_wait_s(m) / 60)), 'minute')}. Admit 'M.O.M by Twenty2' "
                                                   "when it asks (or set Host controls > Meeting access to 'Open'), then press Rejoin."))
        db.event(mid, "join_timeout", m.get("bot_state"))
        await maybe_retry(m, "no_answer"); return True
    if m["state"] == "recording":
        tr = TRACKS.get(mid, {})
        last = max([t.last_audio for t in tr.values()] or [m.get("started") or time.time()])
        if time.time() - last > C.IDLE_END_S or (m.get("started") and time.time() - m["started"] > C.MAX_MEETING_S):
            db.event(mid, "safety_stop", "idle" if time.time() - last > C.IDLE_END_S else "max_length")
            await leave_bot(m); spawn(finalize(mid, "safety_stop")); return True
    return False

# ---------------- could not get in: why, Rejoin, auto-retry ----------------
NO_ANSWER = ("Nobody answered M.O.M's request to join (was anyone in the call yet?). Press Rejoin once people are in, "
             "and admit 'M.O.M by Twenty2' when it asks.")
DECLINED = "Someone in the call declined M.O.M's request to join. Press Rejoin to ask again."
NOT_LET_IN = ("M.O.M was not let into the meeting. Admit 'M.O.M by Twenty2' when it asks (or set Host controls > Meeting access to 'Open'), "
              "then press Rejoin.")

def not_admitted(b, m):
    """why the bot never got in, from Attendee's events -> ("no_answer" | "declined" | "other", message for the user).
    Google Meet turns an unanswered request to join into 'denied' after ~10 min, so a late 'denied' means nobody was there to answer."""
    sub = ""
    for e in (b.get("events") or []) if isinstance(b, dict) else []:
        if isinstance(e, dict) and str(e.get("type", "")).startswith("could_not_join"): sub = str(e.get("sub_type") or "")
    waited = time.time() - (m.get("created") or time.time())
    if sub in ("waiting_room_timeout_exceeded", "meeting_not_started_waiting_for_host") or (sub == "request_to_join_denied" and waited >= C.NO_ANSWER_S):
        return "no_answer", NO_ANSWER
    if sub == "request_to_join_denied": return "declined", DECLINED
    return "other", NOT_LET_IN

async def maybe_retry(m, why):
    """Auto-join knocked and nobody answered (people come late): while the calendar meeting is still on, knock again,
    at most C.AUTO_RETRIES times. A quick 'decline' is respected (no retry); manual sends are not retried (the add-on has Rejoin)."""
    try:
        if why != "no_answer" or m.get("source") != "auto" or C.AUTO_RETRIES <= 0: return
        user = m.get("requested_by"); s = db.schedule_by_mid(m["id"], user)
        if not s or s.get("state") != "joined" or not db.get_pref(user): return
        if s["end"] - time.time() < C.RETRY_MIN_LEFT_S: db.event(m["id"], "auto_retry_stop", "meeting is ending"); return
        tries = db.count_attempts(s["url_key"], user, s["start"] - C.AUTO_EARLY_S - 300)
        if tries > C.AUTO_RETRIES: db.event(m["id"], "auto_retry_stop", f"{tries} tries"); return
        n = await join(s["meeting_url"], m.get("lang") or "auto", user, s.get("title"), json.loads(s.get("invited") or "[]"),
                       source="auto", record=bool(m.get("record", 1)))
        db.schedule_set(user, s["url_key"], s["start"], mid=n["id"])
        db.event(m["id"], "auto_retry", n["id"]); db.event(n["id"], "auto_retry_of", f"{m['id']} (try {tries + 1})")
    except (Busy, BadLink) as e:
        db.event(m["id"], "auto_retry_error", str(e)[:200])
    except Exception as e:
        log.warning("auto retry %s: %s", m.get("id"), type(e).__name__); db.event(m["id"], "auto_retry_error", type(e).__name__)

def carry_viewers(mid, key, inv, user):
    """People whose M.O.M never got into this call in the last hours (e.g. their auto-join knock went unanswered, then someone
    pressed Rejoin): if they are on this meeting's invite list, they get these minutes too."""
    emails = {x.get("email") for x in inv if x.get("email")}
    if not emails: return
    try:
        for old in db.recent_unjoined_by_url(key, time.time() - 6 * 3600):
            for v in [old.get("requested_by") or ""] + (old.get("viewers") or "").split(","):
                v = v.strip().lower()
                if v and v != user and v in emails: db.add_viewer(mid, v)
    except Exception as e:
        log.warning("carry viewers %s: %s", mid, type(e).__name__)

# ---------------- who is still in the meeting ----------------
SEEN_INVITED: dict = {}      # mid -> True once an invited person was seen in the call
GONE_SINCE: dict = {}        # mid -> time when the last invited person left
EVENTS: dict = {}            # mid -> {"after": iso, "present": {uuid: name}}

def _tokens(s): return [t for t in re.split(r"[^a-z]+", unicodedata_fold(s)) if len(t) > 1]

def unicodedata_fold(s):
    import unicodedata
    return unicodedata.normalize("NFKD", (s or "").lower()).encode("ascii", "ignore").decode()

def is_invited(name, invited):
    """Meet shows display names, the invite has emails (and sometimes names). 'Salil Hiremath' / 'Salil' matches salil.hiremath@...;
    two-word names need both words, so 'Rahul Sharma' does not match rahul.verma@..."""
    from rapidfuzz import fuzz
    pt = _tokens(name)
    if not pt: return False
    for x in invited:
        for cand in (x.get("name") or "", (x.get("email") or "").split("@")[0]):
            ct = _tokens(cand)
            if not ct: continue
            if len(set(pt) & set(ct)) >= min(2, len(pt), len(ct)): return True
            if fuzz.token_sort_ratio(" ".join(pt), " ".join(ct)) >= 88: return True
    return False

async def present_people(c, hdr, m):
    """who is in the call now, from Attendee's join / leave events (the bot itself is not listed)"""
    st = EVENTS.setdefault(m["id"], {"present": {}, "seen_ids": set(), "last_ms": 0})
    url = f"{C.ATTENDEE}/api/v1/bots/{m['bot_id']}/participant_events"
    if st["last_ms"]:                                            # only new events (a few seconds of overlap, de-duplicated by id)
        import datetime as _dt
        url += "?after=" + _dt.datetime.fromtimestamp(st["last_ms"] / 1000 - 30, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for _ in range(50):                                          # follow the cursor pages
        r = await c.get(url, headers=hdr)
        if r.status_code >= 300: return None
        d = r.json(); rows = d.get("results", []) if isinstance(d, dict) else d
        for e in sorted(rows or [], key=lambda e: e.get("timestamp_ms") or 0):
            if e.get("id") in st["seen_ids"]: continue
            st["seen_ids"].add(e.get("id")); st["last_ms"] = max(st["last_ms"], e.get("timestamp_ms") or 0)
            kind = str(e.get("event_type", "")).lower()
            if kind == "join": st["present"][e.get("participant_uuid")] = e.get("participant_name") or ""
            elif kind == "leave": st["present"].pop(e.get("participant_uuid"), None)
        nxt = d.get("next") if isinstance(d, dict) else None
        if not nxt: break
        url = nxt
    return st["present"]

async def invited_gone(c, hdr, m):
    """True when the meeting has invitees, at least one of them was in the call, and none of them has been there for INVITED_GRACE_S.
    (Uninvited guests alone do not keep M.O.M in.) Meetings without an invite list fall back to Attendee's 'bot is alone' rule."""
    invited = json.loads(m.get("invited") or "[]")
    if invited and m.get("requested_by") and "@" in m["requested_by"]: invited = invited + [{"email": m["requested_by"], "name": ""}]
    if not invited: return False
    try:
        people = await present_people(c, hdr, m)
    except Exception:
        return False
    if people is None: return False
    mid = m["id"]
    if any(is_invited(n, invited) for n in people.values()):
        SEEN_INVITED[mid] = True; GONE_SINCE.pop(mid, None); return False
    if not SEEN_INVITED.get(mid): return False
    since = GONE_SINCE.setdefault(mid, time.time())
    if since == GONE_SINCE[mid] and time.time() - since < 1: db.event(mid, "invited_left", ", ".join(sorted(people.values()))[:200] or "nobody")
    return time.time() - since >= C.INVITED_GRACE_S

# ---------------- auto-join ----------------
async def scheduler():
    """every 20 s: send M.O.M to calendar meetings of users who turned on auto-join, at the start time"""
    while True:
        try:
            now = time.time(); db.schedule_expire(now, C.AUTO_LATE_S)
            for r in db.schedule_due(now, C.AUTO_EARLY_S, C.AUTO_LATE_S):
                prev = db.recent_by_url(r["url_key"], r["start"] - C.AUTO_EARLY_S - 300)   # already sent for THIS occurrence (by hand or another user)
                if prev and prev["state"] not in ("failed", "join_failed"):
                    inv = {x.get("email") for x in json.loads(prev.get("invited") or "[]")} | {x.get("email") for x in json.loads(r.get("invited") or "[]")}
                    if r["user"] in inv or r["user"] == prev.get("requested_by"): db.add_viewer(prev["id"], r["user"])
                    db.schedule_set(r["user"], r["url_key"], r["start"], state="joined", mid=prev["id"]); continue
                try:
                    m = await join(r["meeting_url"], "auto", r["user"], r.get("title"), json.loads(r.get("invited") or "[]"), source="auto",
                                   record=db.get_prefs(r["user"])["record"])
                    db.schedule_set(r["user"], r["url_key"], r["start"], state="joined", mid=m["id"]); db.event(m["id"], "auto_join", r["user"])
                except Busy as e:
                    db.schedule_set(r["user"], r["url_key"], r["start"], detail=str(e))          # stays pending: retried next round
                except BadLink as e:
                    db.schedule_set(r["user"], r["url_key"], r["start"], state="bad", detail=str(e))
        except Exception as e:
            log.warning("scheduler: %s", type(e).__name__)
        await asyncio.sleep(20)

_META: dict = {}            # mid -> (fetched_at, row): audio arrives ~10x per second per person, the row is re-read at most every 2 s

def _meta(mid):
    c = _META.get(mid)
    if c and time.time() - c[0] < 2: return c[1]
    m = db.get(mid); _META[mid] = (time.time(), m); return m

def ingest(mid, puid, pcm: np.ndarray, ts_ms: float):
    if mid in FINALIZING: return                          # late audio after the bot left: the final pass owns the files now
    m = _meta(mid)
    if not m or m["state"] not in db.ACTIVE: return
    if m.get("t0_ms") is None: db.update(mid, t0_ms=ts_ms); m["t0_ms"] = ts_ms
    if m["state"] in ("joining", "waiting"):
        db.promote_recording(mid); m["state"] = "recording"
    tracks = TRACKS.setdefault(mid, {})
    if puid not in tracks: tracks[puid] = Track(mid, puid, m["lang"]); db.event(mid, "track_open", puid)
    tracks[puid].push(pcm, ts_ms - m["t0_ms"])

async def stop(mid, why="stop_button"):
    m = db.get(mid)
    if not m: return
    if m["state"] in ("joining", "waiting") and mid not in TRACKS:
        await leave_bot(m); db.update(mid, state="failed", error="Stopped before M.O.M joined."); return
    if m["state"] in ("joining", "waiting"): db.promote_recording(mid); m = db.get(mid)
    if m["state"] == "recording":
        await leave_bot(m); spawn(finalize(mid, why))

async def finalize(mid, why):
    if mid in FINALIZING: return
    FINALIZING.add(mid)
    for d_ in (SEEN_INVITED, GONE_SINCE, EVENTS, FACE_TRIES): d_.pop(mid, None)
    FACE_ON.discard(mid)
    try:
        m = db.get(mid)
        if m["state"] in ("summarizing", "done"): return
        db.update(mid, state="finalizing", ended=m.get("ended") or time.time()); db.event(mid, "finalize", why)
        await asyncio.gather(*[t.close() for t in TRACKS.pop(mid, {}).values()], return_exceptions=True)
        _META.pop(mid, None)
        files = sorted(set(recording.pcm_names(mid)) | set(recording.opus_names(mid)))      # track names (safe ids)
        raw_names = db.participants(mid)
        names = {safe_id(k): v for k, v in raw_names.items()}                       # files are named by safe_id(puid)
        langs = {safe_id(k): db.track_lang(mid, k) for k in raw_names}
        for f in files: langs.setdefault(f, db.track_lang(mid, f))
        live = [dict(s, puid=safe_id(s["puid"])) for s in db.live(mid, 100000)]
        parts = textfix.name_parts(list(raw_names.values()))
        segs, degraded = [], False
        async def one(puid):
            async with FINAL_SEM:                                   # bounded: never load hundreds of hour-long tracks at once
                return await one_track(puid)
        async def one_track(puid):
            lang = m["lang"] if m["lang"] in ("english", "hindi", "hinglish") else langs.get(puid)
            if not lang:                                        # auto: decide from this person's own speech
                lang = await detect_lang(load_track(mid, puid)) or "auto"
                db.event(mid, "lang_detected", f"{puid[-6:]} {lang} (final)")
            return await transcribe_track(mid, puid, lang, diarize=True)
        results = await asyncio.gather(*[one(f) for f in files], return_exceptions=True)
        for puid, res in zip(files, results):
            if isinstance(res, BaseException):                 # one broken track: use its live text, never fail the whole meeting
                log.warning("final pass %s/%s: %r", mid, puid, res); db.event(mid, "final_pass_error", f"{puid[-6:]} {type(res).__name__}"); res = None
            if res is None:                                     # endpoint stayed down: keep the live text for this person
                degraded = True; res = [dict(t0=s["t0"], t1=s["t1"], text=s["text"], speaker="v1") for s in live if s["puid"] == puid]
            who = names.get(puid) or f"Participant {puid[-4:]}"
            # several voices on one device (a meeting room): keep a voice only if it talks >= 15 s and >= 5% of the track
            talk = {}
            for s in res: talk[s.get("speaker") or "v1"] = talk.get(s.get("speaker") or "v1", 0) + max(0.0, s["t1"] - s["t0"])
            total = sum(talk.values()) or 1.0
            main = max(talk, key=talk.get) if talk else "v1"
            keep = [v for v in sorted(talk, key=lambda v: min(s["t0"] for s in res if (s.get("speaker") or "v1") == v)) if talk[v] >= 15 and talk[v] / total >= 0.05]
            label = {v: (f"Room ({who}), speaker {keep.index(v) + 1}" if len(keep) > 1 else who) for v in keep}
            if len(keep) > 1: db.event(mid, "shared_device", f"{puid[-6:]} {len(keep)} voices")
            for s in res:
                t = textfix.clean(s["text"], parts)
                if t: segs.append(dict(t0=round(s["t0"], 2), t1=round(s["t1"], 2), speaker=label.get(s.get("speaker") or "v1", label.get(main, who)), text=t))
        segs.sort(key=lambda s: s["t0"]); db.set_segments(mid, segs)
        lines, last = [], None
        for s in segs:
            if s["speaker"] == last: lines[-1] += " " + s["text"]
            else: lines.append(f"{s['speaker']}: {s['text']}"); last = s["speaker"]
        db.update(mid, transcript="\n".join(lines), asr_status="degraded_final" if degraded else "ok",
                  note=("Final transcript fell back to live text for some speakers (ASR endpoint was down)." if degraded else None))
        db.event(mid, "transcript_ready", f"{len(segs)} segments")
        export.write(mid)
        summarizer.submit(mid)
        spawn(video.build(mid))
        await build_recording(mid)
    except Exception as e:
        log.exception("finalize %s", mid); db.update(mid, state="failed", error=f"Finalize failed: {type(e).__name__}")
    finally:
        FINALIZING.discard(mid)

async def build_recording(mid):
    """compressed recording + per-person tracks; frees the raw audio. Never fails the meeting: on error the raw audio stays."""
    if mid in BUILDING: return
    m = db.get(mid)
    if m and not m.get("record", 1):                     # recording turned off: delete the audio, but only after a complete final transcript
        if m.get("transcript") is not None and m.get("asr_status") == "ok":
            import shutil
            shutil.rmtree(f"{C.AUDIO_DIR}/{mid}", ignore_errors=True); db.event(mid, "audio_deleted", "recording off")
        else:
            db.event(mid, "audio_kept", "recording off, but the final transcript is incomplete: audio kept for a rebuild")
        return
    BUILDING.add(mid)
    try:
        r = await recording.build(mid)
        db.event(mid, "recording_ok" if r.get("ok") else "recording_kept_raw", json.dumps(r)[:300])
        if r.get("ok") and r.get("recording"): db.update(mid, recording=1)
    except Exception as e:
        log.warning("recording %s: %s", mid, e); db.event(mid, "recording_error", str(e)[:300])
    finally:
        BUILDING.discard(mid)

async def reprocess(mid):
    """rebuild the final transcript and the minutes from the audio on disk (after a fix, or for an old meeting)"""
    m = db.get(mid)
    if mid in FINALIZING or mid in BUILDING: return False
    if not m or m["state"] not in ("done", "failed") or not (recording.pcm_names(mid) or recording.opus_names(mid)): return False
    db.update(mid, state="finalizing", error=None, note="Rebuilding the transcript from the recording."); db.event(mid, "reprocess", "")
    spawn(finalize(mid, "reprocess")); return True

def resume():
    """Called at startup: continue every open meeting from the database and the audio files on disk."""
    for m in db.by_state(db.OPEN):
        mid = m["id"]
        if m["state"] in db.ACTIVE and not m.get("bot_id"):               # crashed between creating the row and the bot
            db.update(mid, state="failed", error="M.O.M restarted before the bot was created. Send it again."); continue
        if m["state"] in db.ACTIVE and m.get("bot_id"):
            POLLERS[mid] = spawn(poll(mid)); db.event(mid, "resumed", m["state"])
        elif m["state"] == "finalizing":
            spawn(finalize(mid, "resume"))
        elif m["state"] == "summarizing":
            summarizer.submit(mid)
    for m in db.by_state(("summarizing", "done")):                       # restart while a recording was being built: finish it
        if m.get("transcript") is not None and recording.pcm_names(m["id"]) and m["id"] not in FINALIZING: spawn(build_recording(m["id"]))
        if int(m.get("video") or 0) == 2 or (m.get("bot_id") and video.raw_files(m["bot_id"])): spawn(video.build(m["id"]))
