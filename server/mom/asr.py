"""Per-participant audio and every call to the ASR endpoint.

- Audio is written to disk on the meeting clock (source of truth); nothing is streamed.
- ALL ASR traffic is batch POST /transcribe through one priority queue (POOL) with at most MOM_ASR_CONCURRENCY (8) requests in flight:
    priority 0  final pass after the meeting (whole track, diarized)
    priority 1  language detection
    priority 2  live text: every ~LIVE_EVERY_S (120 s) the new speech of each participant, best effort (skipped when the queue is busy;
                the final pass always covers everything)
  The limit adapts (AIMD): errors / 429 / 5xx halve it (down to 2), a run of successes raises it back to the maximum, so a busy
  endpoint, which also serves live calls, is not hammered.
- Language "auto": each participant's language is detected from their own speech (English -> lang=english, otherwise lang=auto)."""
import asyncio, heapq, io, logging, os, random, time, wave
import httpx, numpy as np
from . import config as C, db

log = logging.getLogger("mom.asr")
SR = 16000
LIVE_DETECT_S = float(os.environ.get("MOM_LIVE_DETECT_S", "20"))     # speech needed before a participant's language is detected
DETECT_S = 60.0                                                       # speech used for the language decision
LIVE_EVERY_S = float(os.environ.get("MOM_LIVE_EVERY_S", "120"))      # live text cadence per participant
LIVE_MAX_S = float(os.environ.get("MOM_LIVE_MAX_S", "300"))          # a live chunk never covers more than this (older audio is left to the final pass)
FINAL_PRIO, DETECT_PRIO, LIVE_PRIO = 0, 1, 2

# ---------------- the shared ASR queue ----------------
class AsrPool:
    def __init__(self, max_c):
        self.max = max(1, max_c); self.min = min(2, self.max); self.limit = self.max
        self.active = 0; self.waiters = []; self.seq = 0
        self.ok_streak = 0; self.last_cut = 0.0
        self.stats = {"requests": 0, "errors": 0, "max_in_flight": 0, "live_skipped": 0}

    def waiting(self, max_prio=99):
        return sum(1 for p, _, f in self.waiters if p <= max_prio and not f.done())

    def _take(self):
        self.active += 1; self.stats["max_in_flight"] = max(self.stats["max_in_flight"], self.active)

    def _wake(self):
        while self.waiters and self.active < self.limit:
            _, _, fut = heapq.heappop(self.waiters)
            if fut.done(): continue
            self._take(); fut.set_result(True)

    async def acquire(self, prio):
        if self.active < self.limit and not self.waiting():
            self._take(); return
        fut = asyncio.get_running_loop().create_future(); self.seq += 1
        heapq.heappush(self.waiters, (prio, self.seq, fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled(): self.release()        # got a slot while being cancelled: give it back
            raise

    def release(self):
        self.active -= 1; self._wake()

    def report(self, ok):
        self.stats["requests"] += 1
        if ok:
            self.ok_streak += 1
            if self.ok_streak >= 10 and self.limit < self.max: self.limit += 1; self.ok_streak = 0; self._wake()
        else:
            self.stats["errors"] += 1; self.ok_streak = 0
            if time.time() - self.last_cut > 30 and self.limit > self.min:
                self.limit = max(self.min, self.limit // 2); self.last_cut = time.time()
                log.warning("ASR busy or failing: concurrency limit -> %d", self.limit)

    def health(self):
        return {"in_flight": self.active, "limit": self.limit, "max": self.max, "waiting_final": self.waiting(FINAL_PRIO),
                "waiting_total": self.waiting(), **self.stats}

POOL = AsrPool(int(os.environ.get("MOM_ASR_CONCURRENCY", "8")))
_CLIENT = None

def client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(900, connect=20), limits=httpx.Limits(max_connections=32, max_keepalive_connections=16))
    return _CLIENT

_INFLIGHT: set = set()

async def transcribe(query: str, body: bytes, prio: int):
    """one POST /transcribe through the queue; returns the httpx response (raises on network errors).
    Once a request is sent it always runs to the end, even if the caller is cancelled (a meeting closing): the queue slot is freed only
    when the server has really finished, so the endpoint never sees more than MOM_ASR_CONCURRENCY requests from us."""
    await POOL.acquire(prio)
    async def send():
        try:
            r = await client().post(f"{C.ASR_HTTP}/transcribe?{query}", content=body, headers=C.asr_headers())
            POOL.report(r.status_code < 500 and r.status_code != 429)
            return r
        except Exception:
            POOL.report(False); raise
        finally:
            POOL.release()
    t = asyncio.create_task(send()); _INFLIGHT.add(t); t.add_done_callback(_INFLIGHT.discard)
    return await asyncio.shield(t)

# ---------------- audio helpers ----------------
def safe_id(puid):
    """participant id -> file-safe name (Meet ids look like spaces/<id>/devices/<n>)"""
    return "".join(ch for ch in puid if ch.isalnum() or ch in "-_")[:64] or "unknown"

def track_dir(mid):
    d = f"{C.AUDIO_DIR}/{mid}"; os.makedirs(d, mode=0o700, exist_ok=True); return d

def track_path(mid, puid):
    return f"{track_dir(mid)}/{safe_id(puid)}.pcm"

def _mp3(x: np.ndarray) -> bytes:
    """16 kHz mono MP3, constant bitrate (~36 MB per hour): a whole meeting track fits in one request, so speaker labels stay consistent"""
    import soundfile as sf
    buf = io.BytesIO(); sf.write(buf, x.astype(np.int16), SR, format="MP3", subtype="MPEG_LAYER_III", compression_level=0.5, bitrate_mode="CONSTANT")
    return buf.getvalue()

def _wav(x: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w: w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR); w.writeframes(x.astype("<i2").tobytes())
    return buf.getvalue()

def voiced_seconds(x: np.ndarray) -> float:
    """seconds of 100 ms frames clearly above this person's own noise floor (silence padding is exactly 0 and is ignored),
    so quiet microphones and far-field rooms count as speech too"""
    f = SR // 10; n = len(x) // f
    if n == 0: return 0.0
    e = np.abs(x[: n * f].reshape(n, f).astype(np.int32)).mean(1)
    nz = e[e > 0]
    if len(nz) < 5: return 0.0
    thr = max(25.0, float(np.percentile(nz, 20)) * 1.8)
    return float((e > thr).sum()) / 10

def speech_sample(x: np.ndarray, seconds: float) -> np.ndarray:
    """the first `seconds` of voiced audio (100 ms frames clearly above the track's noise floor), skipping silence padding"""
    f = SR // 10; n = len(x) // f
    if n == 0: return x[:0]
    fr = x[: n * f].reshape(n, f).astype(np.int32); e = np.abs(fr).mean(1)
    nz = e[e > 0]
    if not len(nz): return x[:0]
    thr = max(80.0, float(np.percentile(nz, 30)) * 2)
    keep = fr[e > thr][: int(seconds * 10)]
    return keep.reshape(-1).astype(np.int16)

async def detect_lang(x: np.ndarray, _client=None):
    """English -> 'english'; anything else (Hindi, Hinglish, other Indian languages) -> 'auto'. None if there is too little speech
    or the service is unreachable. Uses the endpoint's own language identification (lang=auto response field `lid`)."""
    s = await asyncio.to_thread(speech_sample, x, DETECT_S)
    if len(s) < SR * 8: return None
    try:
        r = await transcribe("lang=auto&diarize=0&tel=0&denoise=1", await asyncio.to_thread(_wav, s), DETECT_PRIO)
        r.raise_for_status(); lid = r.json().get("lid") or {}
    except Exception:
        return None
    if lid.get("lang") == "english" and float(lid.get("prob") or 0) >= 0.7: return "english"
    return "auto"

def _quiet_cut(x: np.ndarray, target: int, window: int = SR * 20) -> int:
    lo, hi = max(1, target - window), min(len(x) - 1, target + window)
    if hi <= lo: return target
    seg = x[lo:hi].astype(np.float32); f = SR // 10
    n = len(seg) // f
    if n == 0: return target
    e = (seg[: n * f].reshape(n, f) ** 2).mean(1)
    return lo + int(np.argmin(e)) * f + f // 2

# ---------------- one participant ----------------
class Track:
    """push() appends to the .pcm file (aligned to the meeting clock). A light loop sends new speech every LIVE_EVERY_S as one batch request."""
    def __init__(self, mid, puid, lang):
        self.mid, self.puid, self.meeting_lang = mid, puid, lang
        known = db.track_lang(mid, puid)
        self.lang = known or ("auto" if lang == "auto" else lang)
        self.detected = bool(known) or lang != "auto"
        self.path = track_path(mid, puid)
        if os.path.exists(self.path) and os.path.getsize(self.path) % 2:                   # crash mid-write: drop the half sample
            os.truncate(self.path, os.path.getsize(self.path) - 1)
        self.samples = os.path.getsize(self.path) // 2 if os.path.exists(self.path) else 0   # resume after a restart
        self.live_pos = self.samples                                   # live text resumes from "now" after a restart
        self.f = open(self.path, "ab")
        self.closing = False; self.last_audio = time.time(); self.voiced = 0.0
        self.task = asyncio.create_task(self.live_loop())

    def push(self, pcm: np.ndarray, t_ms: float):
        want = int(max(0.0, t_ms) * SR / 1000)
        if want > self.samples + SR // 5:                              # gap (participant silent / muted): pad silence on the meeting clock
            self._write(np.zeros(want - self.samples, np.int16))
        self._write(pcm); self.last_audio = time.time()
        if len(pcm) and np.abs(pcm).mean() > 40: self.voiced += len(pcm) / SR
        if not self.detected and self.voiced >= LIVE_DETECT_S:
            self.detected = True; asyncio.create_task(self._detect_live())

    def _write(self, x: np.ndarray):
        self.f.write(x.astype("<i2").tobytes()); self.samples += len(x)

    async def _detect_live(self):
        self.f.flush()
        lang = await detect_lang(await asyncio.to_thread(np.fromfile, self.path, "<i2"))
        if lang is None: self.detected = False; self.voiced = LIVE_DETECT_S * 0.5; return   # try again after more speech
        db.set_track_lang(self.mid, self.puid, lang); db.event(self.mid, "lang_detected", f"{self.puid[-6:]} {lang}")
        self.lang = lang

    async def live_loop(self):
        """every ~LIVE_EVERY_S: new speech since the last chunk -> one transcribe request (best effort)"""
        try:
            await asyncio.sleep(LIVE_EVERY_S * (0.5 + random.random() * 0.5))   # spread participants over time
            while not self.closing:
                try:
                    await self.live_once()
                except Exception as e:
                    log.warning("live %s/%s: %s", self.mid, self.puid[:6], type(e).__name__)
                for _ in range(int(LIVE_EVERY_S * 2)):
                    if self.closing: return
                    await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            return

    def _live_chunk(self, end):
        """(start, cut, segment, voiced seconds) of the new audio; runs in a worker thread"""
        x = np.memmap(self.path, dtype="<i2", mode="r")
        end = min(end, len(x))
        start = max(self.live_pos, end - int(LIVE_MAX_S * SR))        # too far behind: skip ahead, the final pass has it
        seg = np.array(x[start:end]); del x
        cut = end if len(seg) < SR * 6 else start + _quiet_cut(seg, len(seg) - SR * 2, SR * 2)
        seg = seg[: cut - start]
        return start, cut, seg, voiced_seconds(seg)

    async def live_once(self):
        self.f.flush()
        end = self.samples - SR // 2
        if end - self.live_pos < SR: return
        start, cut, seg, voiced = await asyncio.to_thread(self._live_chunk, end)
        if voiced < 1.0: self.live_pos = cut; return                   # silence / muted: nothing to send
        if POOL.waiting() >= 3 * POOL.limit:                           # queue busy: try next round (live text is best effort)
            POOL.stats["live_skipped"] += 1; return
        try:
            r = await transcribe(f"lang={self.lang}&diarize=0&tel=0&denoise=1&vad=on", await asyncio.to_thread(_mp3, seg), LIVE_PRIO)
            r.raise_for_status()
        except Exception as e:
            db.update(self.mid, asr_status="degraded"); db.event(self.mid, "asr_live_down", f"{self.puid[-6:]} {type(e).__name__}")
            return
        m = db.get(self.mid)
        if m and m.get("asr_status") != "ok": db.update(self.mid, asr_status="ok"); db.event(self.mid, "asr_live_ok", self.puid[-6:])
        for u in r.json().get("segments", []):
            t = (u.get("text") or "").strip()
            if t: db.add_live(self.mid, self.puid, start / SR + float(u["t0"]), start / SR + float(u["t1"]), t)
        self.live_pos = cut

    async def close(self):
        self.closing = True
        if not self.task.done():
            try: await asyncio.wait_for(asyncio.shield(self.task), 2)
            except Exception: self.task.cancel()
        self.f.flush(); self.f.close()

# ---------------- final pass ----------------
OVERLAP_S = 60.0     # diarized pieces overlap by this much so speaker labels can be linked across pieces

def _link(prev, cur, a, b):
    """map this piece's local speaker labels to global ones by talk-time overlap inside [a, b] with the previous piece"""
    score = {}
    for s in cur:
        for p in prev:
            o = min(s["t1"], p["t1"], b) - max(s["t0"], p["t0"], a)
            if o > 0: score[(s["speaker"], p["speaker"])] = score.get((s["speaker"], p["speaker"]), 0) + o
    m, used = {}, set()
    for (l, g), v in sorted(score.items(), key=lambda kv: -kv[1]):
        if l not in m and g not in used and v > 1.0: m[l] = g; used.add(g)
    return m

def load_track(mid, name):
    """a track as int16 samples: the .pcm while it exists, else decoded from its compressed .opus copy (rebuilds of old meetings)"""
    from . import recording
    d = f"{C.AUDIO_DIR}/{mid}"
    if os.path.exists(f"{d}/{name}.pcm"): return np.fromfile(f"{d}/{name}.pcm", dtype="<i2")
    if os.path.exists(f"{d}/tracks/{name}.opus"): return recording.decode(f"{d}/tracks/{name}.opus")
    return np.zeros(0, np.int16)

async def transcribe_track(mid, name, lang, diarize=False, force_wav=False):
    """Whole track (file name without extension) -> segments [dict(t0, t1, text, speaker)] on the meeting clock, or None if the
    endpoint stayed down for FINAL_RETRY_S. With diarize=True, `speaker` holds a voice id (v1, v2, ...) consistent over the track."""
    x = await asyncio.to_thread(load_track, mid, name)
    if len(x) < SR * 2 or not np.abs(x).any(): return []
    use_wav = force_wav
    if not use_wav:
        try: _mp3(x[: SR])
        except Exception: use_wav = True
    step = int((C.ASR_WAV_MAX_S if use_wav else C.ASR_REST_MAX_S) * SR)
    cuts = [0]
    while len(x) - cuts[-1] > step: cuts.append(_quiet_cut(x, cuts[-1] + step))
    encode = _wav if use_wav else _mp3
    cuts.append(len(x)); out = []; nxt = 0
    deadline = time.time() + C.FINAL_RETRY_S
    ov = int(OVERLAP_S * SR) if diarize else 0
    for i, (a, b) in enumerate(zip(cuts[:-1], cuts[1:])):
        a0 = max(0, a - ov) if i else a
        piece = x[a0:b]
        if not np.abs(piece).any(): continue
        q = f"lang={lang}&" + ("diarize=1&diar_split=1&speakers=auto" if diarize else "diarize=0") + "&tel=0&denoise=1&vad=on"
        backoff = 5.0
        while True:
            try:
                r = await transcribe(q, await asyncio.to_thread(encode, piece), FINAL_PRIO)
                if r.status_code == 400 and not use_wav:             # MP3 refused: redo this whole track as WAV pieces
                    db.event(mid, "mp3_refused", name)
                    return await transcribe_track(mid, name, lang, diarize, force_wav=True)
                if 400 <= r.status_code < 500 and r.status_code != 429:  # the request itself is wrong: retrying cannot help
                    db.event(mid, "final_pass_rejected", f"{name} {r.status_code}"); return None
                r.raise_for_status()
                segs = [dict(t0=a0 / SR + float(u["t0"]), t1=a0 / SR + float(u["t1"]), text=u["text"].strip(), speaker=str(u.get("speaker") or "1"))
                        for u in r.json().get("segments", []) if (u.get("text") or "").strip()]
                break
            except Exception as e:
                if time.time() > deadline:
                    db.event(mid, "final_pass_gave_up", f"{name} {type(e).__name__}"); return None
                db.update(mid, asr_status="waiting_for_asr", note="ASR endpoint unavailable: final transcript will be retried automatically")
                db.event(mid, "final_pass_retry", f"{name} {type(e).__name__}")
                await asyncio.sleep(backoff + random.random()); backoff = min(backoff * 2, 120.0)
        if diarize:
            m = _link([s for s in out if s["t1"] > a0 / SR], segs, a0 / SR, a / SR) if i else {}
            for l in sorted({s["speaker"] for s in segs}):
                if l not in m: nxt += 1; m[l] = f"v{nxt}"
            for s in segs: s["speaker"] = m[s["speaker"]]
            segs = [s for s in segs if s["t0"] >= a / SR] if i else segs      # the overlap only links labels; the previous piece owns it
        out += segs
    return out
