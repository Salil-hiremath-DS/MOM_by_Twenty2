"""Meeting video (cameras + shared screen), low quality, built after the meeting.
Attendee records the Meet window (spotlight view, 1080p) to MP4 and drops the finished file in MOM_VIDEO_RAW_DIR as
<bot_id>-<recording_id>.mp4. After the meeting we compress it into the meeting folder:
- video.mp4 : H.264 at MOM_VIDEO_HEIGHT (1080p) and MOM_VIDEO_FPS (60 fps), CRF 18 (high quality), CRF MOM_VIDEO_CRF, voice as Opus 48 kb/s mono
The raw file is deleted only after the compressed one was written and its length checked. Nothing here can fail a meeting:
on any error the raw file stays and the audio recording, transcript and minutes are unaffected.
Sound: the video never keeps Attendee's own capture. All bots in the worker container share one PulseAudio server, so with
two meetings at once each capture hears both meetings. The video gets this meeting's own clean recording (recording.webm,
built from its per-person tracks), lined up with the picture minute by minute (align()); if it cannot be lined up
reliably the video is kept silent rather than risk another meeting's sound."""
import asyncio, glob, json, logging, os, re, subprocess, sys, time
import numpy as np
from . import config as C, db, recording

log = logging.getLogger("mom.video")
FFMPEG = os.environ.get("MOM_FFMPEG", "ffmpeg")
HEIGHT = int(os.environ.get("MOM_VIDEO_HEIGHT", "1080"))
FPS = int(os.environ.get("MOM_VIDEO_FPS", "60"))
CRF = int(os.environ.get("MOM_VIDEO_CRF", "18"))
AUDIO_KBPS = int(os.environ.get("MOM_VIDEO_AUDIO_KBPS", "48"))
VIEW = os.environ.get("MOM_VIDEO_VIEW", "speaker_view_no_sidebar")   # Meet spotlight: the shared screen (or the speaker) fills the frame
PRESET = os.environ.get("MOM_VIDEO_PRESET", "medium")
AUTOCROP = os.environ.get("MOM_VIDEO_AUTOCROP", "1") == "1"   # cut the empty strips Meet leaves around the stage
CROP_LIMIT = int(os.environ.get("MOM_VIDEO_CROP_LIMIT", "40"))
RES = os.environ.get("MOM_VIDEO_RES", "1080p")             # what Attendee records: 1080p or 720p
THREADS = os.environ.get("MOM_VIDEO_THREADS", "16")
WAIT_S = float(os.environ.get("MOM_VIDEO_WAIT_S", "1800"))      # Attendee writes the raw file after it leaves; wait this long for it
BUSY: set = set()
_SEM = None

def _sem():
    global _SEM
    if _SEM is None: _SEM = asyncio.Semaphore(int(os.environ.get("MOM_VIDEO_PARALLEL", "2")))
    return _SEM

def enabled() -> bool: return C.VIDEO_ENABLED and os.path.isdir(C.VIDEO_RAW_DIR)
def path(mid): return f"{C.AUDIO_DIR}/{mid}/video.mp4"
def has(mid): return os.path.exists(path(mid))
def sync_path(mid): return f"{C.AUDIO_DIR}/{mid}/video_sync.json"

def sync(mid):
    """[[from recording second | null, video time - recording time], ...] or None when unknown"""
    try: return json.load(open(sync_path(mid)))["pieces"]
    except Exception: return None

def save_sync(mid, al, vs=0.0):
    """keep where the meeting recording sits in the finished video (cut at vs), so the page can jump both to the same moment"""
    p = sync_path(mid)
    if not (al and al.get("ok")):
        if os.path.exists(p): os.remove(p)
        return None
    pcs = [[None if s is None else round(float(s), 2), round(float(o) - vs, 3)] for s, o in al["pieces"]]
    with open(p + ".tmp", "w") as f: json.dump({"pieces": pcs}, f)
    os.replace(p + ".tmp", p); return pcs

def recording_settings(record: bool) -> dict:
    """what M.O.M asks Attendee to record: the Meet window as MP4 when recording is on, nothing otherwise"""
    if record and enabled(): return {"format": "mp4", "view": VIEW, "resolution": RES}
    return {"format": "none"}

def raw_files(bot_id):
    if not bot_id or not os.path.isdir(C.VIDEO_RAW_DIR): return []
    return sorted(glob.glob(f"{C.VIDEO_RAW_DIR}/{glob.escape(bot_id)}-*.mp4"))

def probe_s(p) -> float:
    """container duration in seconds from ffmpeg's header line (no ffprobe in this env); 0 when unreadable"""
    try:
        err = subprocess.run([FFMPEG, "-hide_banner", "-i", p], capture_output=True, timeout=120).stderr.decode(errors="ignore")
        h, m_, s_ = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err).groups()
        return int(h) * 3600 + int(m_) * 60 + float(s_)
    except Exception:
        return 0.0

async def _ffmpeg(args, timeout):
    p = await asyncio.create_subprocess_exec("nice", "-n", "10", FFMPEG, *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill(); await p.wait(); raise RuntimeError("ffmpeg timeout")
    if p.returncode != 0: raise RuntimeError("ffmpeg failed: " + err.decode(errors="ignore")[-300:])

def content_box(raw):
    """the part of the frame Meet actually draws on (union over the meeting, sampled every 5 s); None = keep the full frame"""
    try:
        err = subprocess.run([FFMPEG, "-hide_banner", "-i", raw, "-vf", f"fps=1/5,cropdetect=limit={CROP_LIMIT}:round=2:reset=1", "-an", "-f", "null", "-"],
                             capture_output=True, timeout=1800).stderr.decode(errors="ignore")
        boxes = [tuple(map(int, b)) for b in re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", err)]
        fw, fh = map(int, re.search(r"Video: .*?, (\d{3,5})x(\d{3,5})", err).groups())
        boxes = [b for b in boxes if b[0] >= fw * 0.2 and b[1] >= fh * 0.2]          # ignore near-black frames (joining, empty stage)
        if not boxes: return None
        x0 = min(b[2] for b in boxes); y0 = min(b[3] for b in boxes)
        x1 = max(b[2] + b[0] for b in boxes); y1 = max(b[3] + b[1] for b in boxes)
        w, h = (x1 - x0) // 2 * 2, (y1 - y0) // 2 * 2
        if w * h >= 0.95 * fw * fh: return None
        return w, h, x0, y0
    except Exception:
        return None

# ---------- lining up the clean meeting audio with the picture ----------
ENV_HZ = 100                       # loudness envelope, 10 ms steps
WIN_S, HOP_S, SEARCH_S = 60, 30, 3.0
STEP_TOL_S = 0.04                  # start a new piece when the offset moved more than this

def _env(p) -> np.ndarray:
    """log loudness every 10 ms of a file's first audio stream (8 kHz mono decode)"""
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", p, "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                         capture_output=True, timeout=1800).stdout
    x = np.frombuffer(raw, "<i2").astype(np.float32) / 32768
    n = len(x) // 80
    return np.log(np.sqrt((x[:n * 80].reshape(n, 80) ** 2).mean(1)) + 1e-4)

def _z(a): return (a - a.mean()) / (a.std() + 1e-9)

def align(vsrc, rec, ev=None, anchor=None) -> dict | None:
    """where an audio file (the meeting recording or one person's track) sits in the video: offset (video time - its time),
    piecewise, re-measured every 30 s. Uses the video's captured sound only as a timing reference (it may also hold other
    meetings' sound; that does not correlate with this meeting's audio). ok=False when there is no reliable match."""
    ev = _env(vsrc) if ev is None else ev
    er = _env(rec)
    if len(ev) < 10 * ENV_HZ or len(er) < 10 * ENV_HZ: return {"ok": False, "why": "too short"}
    if anchor is None:                                          # whole-file match first
        a, b = _z(ev), _z(er)
        n = 1 << int(np.ceil(np.log2(len(a) + len(b))))
        c = np.fft.irfft(np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n)), n) / min(len(a), len(b))
        lo, hi = -300 * ENV_HZ, 1800 * ENV_HZ                  # video starts up to 5 min after / 30 min before this audio
        lags = np.r_[np.arange(0, min(hi, n // 2)), np.arange(max(n // 2, n + lo), n)]
        cl = c[lags]; k = int(np.argmax(cl)); g = int(lags[k] if lags[k] < n // 2 else lags[k] - n)
        med = np.median(cl); mad = np.median(np.abs(cl - med)) * 1.4826 + 1e-9
        zg = float((cl[k] - med) / mad)
        if zg < 12: return {"ok": False, "global_s": g / ENV_HZ, "z": round(zg, 1)}
    else:                                                       # a person's track: start from the recording's offset
        g, zg = int(round(anchor * ENV_HZ)), 0.0
    W, H, S = WIN_S * ENV_HZ, HOP_S * ENV_HZ, int(SEARCH_S * ENV_HZ)
    pts = []
    for s0 in range(0, max(1, len(er) - W + 1), H):
        w = er[s0:s0 + W]
        if w.std() < 0.3: continue                             # silence: nothing to match on
        v0 = s0 + g - S
        if v0 < 0 or v0 + W + 2 * S > len(ev): continue
        win = np.lib.stride_tricks.sliding_window_view(ev[v0:v0 + W + 2 * S], W)
        cc = ((win - win.mean(1, keepdims=True)) / (win.std(1, keepdims=True) + 1e-9)) @ _z(w) / W
        j = int(np.argmax(cc))
        if cc[j] > 0.25: pts.append((s0 + W / 2, g - S + j, float(cc[j])))
    base = {"ok": True, "global_s": g / ENV_HZ, "z": round(zg, 1), "points": len(pts)}
    if len(pts) < 3:
        if anchor is not None: return {"ok": False, "global_s": g / ENV_HZ, "points": len(pts)}
        return base | {"pieces": [(None, g / ENV_HZ)]}
    if anchor is not None: base["global_s"] = float(np.median([p[1] for p in pts])) / ENV_HZ
    offs = np.array([p[1] for p in pts], float)
    sm = np.array([np.median(offs[max(0, i - 3):i + 4]) for i in range(len(offs))])   # median of 7 windows (3.5 min)
    P = [(pts[i][0], sm[i]) for i in range(len(pts))]
    pieces, cur = [], [P[0]]
    for q in P[1:]:
        if abs(q[1] - np.median([x[1] for x in cur])) <= STEP_TOL_S * ENV_HZ: cur.append(q)
        else: pieces.append(cur); cur = [q]
    pieces.append(cur)
    out = []
    for i, grp in enumerate(pieces):
        off = float(np.median([x[1] for x in grp]))
        if i == 0: start = None
        else:                                                   # switch at the quietest 10 ms near the midpoint
            mid = int((pieces[i - 1][-1][0] + grp[0][0]) / 2)
            l0, l1 = max(0, mid - 2 * ENV_HZ), min(len(er), mid + 2 * ENV_HZ)
            start = (l0 + int(np.argmin(er[l0:l1]))) / ENV_HZ   # this audio's time where the piece starts
        out.append((start, off / ENV_HZ))
    return base | {"pieces": out}

def _piece_graph(al, inp, tag, vs, ve):
    """filter chain turning input <inp> into [a<tag>] covering output time 0..ve-vs (output t = video t - vs)"""
    pieces = al["pieces"]
    bounds = [vs] + [pieces[i][0] + pieces[i - 1][1] for i in range(1, len(pieces))] + [ve]   # switch keeps the earlier clock
    chunks = [(max(vs, bounds[i]), min(ve, bounds[i + 1]), off) for i, (_, off) in enumerate(pieces)]
    chunks = [ch for ch in chunks if ch[1] - ch[0] > 0.001] or [(vs, ve, pieces[0][1])]
    n = len(chunks)
    g = [f"[{inp}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono,asplit={n}" + "".join(f"[s{tag}_{i}]" for i in range(n))]
    for i, (A, B, off) in enumerate(chunks):
        L = B - A; s0 = A - off; e0 = B - off
        lead = max(0.0, -s0); s0 = max(0.0, s0)
        f = f"[s{tag}_{i}]atrim=start={s0:.3f}:end={max(s0, e0):.3f},asetpts=PTS-STARTPTS"
        if lead > 0: f += f",adelay={int(lead * 1000)}:all=1"
        f += f",apad=whole_dur={L:.3f},atrim=end={L:.3f},asetpts=PTS-STARTPTS[c{tag}_{i}]"
        g.append(f)
    g.append("".join(f"[c{tag}_{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[a{tag}]")
    return ";".join(g)

def plan_audio(vsrc, mid) -> dict:
    """line up the meeting's own sound with the video: each person's track on its own clock (tracks are not exactly in step
    with each other), else the mixed recording. Returns sources (path, alignment) and the meeting span in video time."""
    ev = _env(vsrc)
    rec = recording.rec_path(mid)
    ra = align(vsrc, rec, ev) if os.path.exists(rec) else None
    tracks = sorted(glob.glob(f"{recording.mdir(mid)}/tracks/*.opus"))
    ta = [(t, align(vsrc, t, ev, anchor=ra["global_s"]) if ra and ra.get("ok") else None) for t in tracks]
    good = [(t, a) for t, a in ta if a and a.get("ok")]
    if good and ra and ra.get("ok"):                             # a track with too little speech to match follows the recording's clock
        srcs = good + [(t, ra) for t, a in ta if not (a and a.get("ok"))]
    elif ra and ra.get("ok"): srcs = [(rec, ra)]
    else: srcs = []
    span = None
    if ra and ra.get("ok"):
        span = (ra["pieces"][0][1], probe_s(rec) + ra["pieces"][-1][1])
    elif srcs:
        span = (min(a["pieces"][0][1] for _, a in srcs), max(probe_s(t) + a["pieces"][-1][1] for t, a in srcs))
    info = {"sources": len(srcs), "tracks": len(tracks), "tracks_matched": len(good), "rec_matched": bool(ra and ra.get("ok")),
            "pieces": [len(a["pieces"]) for _, a in srcs], "offsets_s": [round(a["global_s"], 2) for _, a in srcs]}
    return {"srcs": srcs, "span": span, "info": info, "rec": ra}

def _audio_args(plan, first_input, vs, ve):
    """-i args and filter graph producing [aout] from the planned sources"""
    ins, parts = [], []
    for k, (src, al) in enumerate(plan["srcs"]):
        ins += ["-i", src]; parts.append(_piece_graph(al, first_input + k, str(k), vs, ve))
    n = len(plan["srcs"])
    mix = ("".join(f"[a{k}]" for k in range(n)) + f"amix=inputs={n}:normalize=0:duration=longest," if n > 1 else "[a0]") + "alimiter=limit=0.95[aout]"
    return ins, ";".join(parts + [mix])

AUDIO_ARGS = ["-c:a", "libopus", "-b:a", f"{AUDIO_KBPS}k", "-ac", "1", "-ar", "48000", "-application", "voip"]

async def compress(raw, out, mid=None) -> dict:
    want = probe_s(raw)
    tmp = out + ".tmp.mp4"
    box = await asyncio.to_thread(content_box, raw) if AUTOCROP else None
    plan = await asyncio.to_thread(plan_audio, raw, mid) if mid else {"srcs": [], "span": None, "info": {}}
    vf = (f"crop={box[0]}:{box[1]}:{box[2]}:{box[3]}," if box else "") + f"fps={FPS}"
    if not box: vf += f",scale=-2:{HEIGHT}:flags=bicubic"
    vs, ve = 0.0, want
    if plan["span"]:                                            # keep only the meeting: 1 s before its sound starts .. 1 s after it ends
        vs = max(0.0, plan["span"][0] - 1.0); ve = min(want, plan["span"][1] + 1.0) if want else plan["span"][1] + 1.0
        if ve - vs < 5: vs, ve = 0.0, want
    if plan["srcs"]:
        ins, ag = _audio_args(plan, 1, vs, ve)
        args = ["-v", "error", "-y", "-ss", f"{vs:.3f}", "-to", f"{ve:.3f}", "-i", raw] + ins + \
               ["-filter_complex", f"[0:v:0]{vf}[vout];{ag}", "-map", "[vout]", "-map", "[aout]"] + AUDIO_ARGS
    else:                                                       # nothing to line up: silent video, never the shared capture
        args = ["-v", "error", "-y", "-ss", f"{vs:.3f}", "-to", f"{ve:.3f}", "-i", raw, "-map", "0:v:0", "-vf", vf, "-an"]
    try:
        await _ffmpeg(args + ["-c:v", "libx264", "-preset", PRESET, "-crf", str(CRF), "-pix_fmt", "yuv420p", "-g", str(FPS * 10),
                              "-threads", THREADS, "-movflags", "+faststart", tmp], timeout=max(1800, want * 3))
        got = probe_s(tmp); exp = ve - vs
        if exp and abs(got - exp) > max(3.0, 0.02 * exp): raise RuntimeError(f"length check failed: {got:.1f}s vs {exp:.1f}s")
        os.replace(tmp, out)
        if mid: save_sync(mid, plan.get("rec"), vs)
        return {"raw_bytes": os.path.getsize(raw), "bytes": os.path.getsize(out), "duration": round(got, 1), "crop": box,
                "cut": [round(vs, 1), round(ve, 1)], "audio": plan["info"] if plan["srcs"] else "none"}
    finally:
        if os.path.exists(tmp): os.remove(tmp)

async def reaudio(mid) -> dict:
    """fix an existing video.mp4: replace its sound with the meeting's own lined-up sound and cut it to the meeting
    (picture re-encoded only when cutting; otherwise copied)"""
    out = path(mid)
    if not os.path.exists(out): raise RuntimeError("no video")
    tmp = out + ".tmp.mp4"
    plan = await asyncio.to_thread(plan_audio, out, mid)
    want = probe_s(out); vs, ve = 0.0, want
    if plan["span"]:
        vs = max(0.0, plan["span"][0] - 1.0); ve = min(want, plan["span"][1] + 1.0)
        if ve - vs < 5: vs, ve = 0.0, want
    cut = vs > 0.5 or ve < want - 0.5
    vargs = ["-c:v", "libx264", "-preset", PRESET, "-crf", str(CRF), "-pix_fmt", "yuv420p", "-g", str(FPS * 10), "-threads", THREADS] if cut else ["-c:v", "copy"]
    if plan["srcs"]:
        ins, ag = _audio_args(plan, 1, vs, ve)
        args = ["-v", "error", "-y", "-ss", f"{vs:.3f}", "-to", f"{ve:.3f}", "-i", out] + ins + ["-filter_complex", ag, "-map", "0:v:0", "-map", "[aout]"] + AUDIO_ARGS
    else:
        args = ["-v", "error", "-y", "-ss", f"{vs:.3f}", "-to", f"{ve:.3f}", "-i", out, "-map", "0:v:0", "-an"]
    try:
        await _ffmpeg(args + vargs + ["-movflags", "+faststart", tmp], timeout=max(3600, want * 3))
        got = probe_s(tmp)
        if abs(got - (ve - vs)) > 3: raise RuntimeError(f"length check failed: {got:.1f}s vs {ve - vs:.1f}s")
        os.replace(tmp, out); save_sync(mid, plan.get("rec"), vs)
        r = {"bytes": os.path.getsize(out), "duration": round(got, 1), "cut": [round(vs, 1), round(ve, 1)], "audio": plan["info"] if plan["srcs"] else "none"}
        db.event(mid, "video_reaudio", json.dumps(r)); return r
    finally:
        if os.path.exists(tmp): os.remove(tmp)

def _rec_settled(mid) -> bool:
    """the meeting's recording step has finished (with or without a recording.webm)"""
    if os.path.exists(recording.rec_path(mid)): return True
    with db.conn() as c:
        return c.execute("SELECT 1 FROM events WHERE meeting_id=? AND kind IN ('recording_ok','recording_kept_raw','recording_error','audio_deleted')",
                         (mid,)).fetchone() is not None

async def build(mid):
    """wait for Attendee's raw file, compress it next to the audio, delete the raw file. Never raises."""
    if mid in BUSY: return
    BUSY.add(mid)
    try:
        m = db.get(mid)
        if not m or not m.get("bot_id"): return
        if int(m.get("video") or 0) != 2 and not raw_files(m["bot_id"]): return     # 2 = video was asked from Attendee
        if not m.get("record", 1):                                  # recording off: never keep video
            for f in raw_files(m["bot_id"]): os.remove(f)
            return
        if has(mid) and not raw_files(m["bot_id"]): return
        t0 = time.time()
        while not raw_files(m["bot_id"]):
            if time.time() - t0 > WAIT_S:
                db.event(mid, "video_missing", f"no raw video after {WAIT_S:.0f} s"); return
            await asyncio.sleep(20)
        await asyncio.sleep(5)                                      # the file is moved in whole; small pause for safety
        t1 = time.time()
        while not _rec_settled(mid) and time.time() - t1 < WAIT_S:  # the clean meeting audio is built right after the transcript
            await asyncio.sleep(20)
        raws = raw_files(m["bot_id"])
        os.makedirs(os.path.dirname(path(mid)), mode=0o700, exist_ok=True)
        async with _sem():
            r = await compress(raws[-1], path(mid), mid)
        for f in raws: os.remove(f)
        db.update(mid, video=1); db.event(mid, "video_ok", json.dumps(r))
    except Exception as e:
        log.warning("video %s: %s", mid, e)
        try: db.event(mid, "video_error", str(e)[:300])                # sweep_loop tries again, RETRIES times in all
        except Exception: pass
    finally:
        BUSY.discard(mid)

RETRIES = int(os.environ.get("MOM_VIDEO_RETRIES", "4"))
RAW_KEEP_S = float(os.environ.get("MOM_VIDEO_RAW_KEEP_S", str(7 * 86400)))   # a raw video that could not be compressed is kept this long

def failed_builds() -> list:
    """meetings whose compression failed, still have their raw file and have tries left"""
    with db.conn() as c:
        rows = c.execute("""SELECT m.id, m.bot_id FROM meetings m JOIN events e ON e.meeting_id=m.id AND e.kind='video_error'
                            WHERE m.bot_id IS NOT NULL GROUP BY m.id HAVING COUNT(*) < ? AND MAX(e.ts) < ?""", (RETRIES, time.time() - 600)).fetchall()
    return [r[0] for r in rows if r[0] not in BUSY and raw_files(r[1])]

async def sweep_loop():
    """every 10 min: delete empty raw files (bots that never got in leave a 0-byte MP4) and raw files nobody picked up in RAW_KEEP_S; try failed videos again"""
    while True:
        try:
            now = time.time()
            for f in glob.glob(f"{C.VIDEO_RAW_DIR}/*.mp4") if os.path.isdir(C.VIDEO_RAW_DIR) else []:
                st = os.stat(f)
                if (st.st_size == 0 and now - st.st_mtime > 600) or now - st.st_mtime > RAW_KEEP_S:
                    os.remove(f); log.info("video sweep: removed %s (%d bytes)", os.path.basename(f), st.st_size)
            for mid in await asyncio.to_thread(failed_builds): log.info("video %s: trying again", mid); await build(mid)
        except Exception as e:
            log.warning("video sweep: %s", type(e).__name__)
        await asyncio.sleep(600)

if __name__ == "__main__":                                      # python -m mom.video reaudio <mid> [...]
    if len(sys.argv) >= 3 and sys.argv[1] == "reaudio":
        for m_ in sys.argv[2:]: print(m_, asyncio.run(reaudio(m_)))
    elif len(sys.argv) >= 3 and sys.argv[1] == "sync":                # python -m mom.video sync <mid> [...]: only store the page's jump table
        for m_ in sys.argv[2:]: print(m_, save_sync(m_, align(path(m_), recording.rec_path(m_))))
    elif len(sys.argv) >= 3 and sys.argv[1] == "plan":                # python -m mom.video plan <video> <mid>
        p_ = plan_audio(sys.argv[2], sys.argv[3]); print(p_["span"], p_["info"])
        for t_, a_ in p_["srcs"]: print(" ", os.path.basename(t_), [(None if x is None else round(x, 1), round(y, 2)) for x, y in a_["pieces"]])
