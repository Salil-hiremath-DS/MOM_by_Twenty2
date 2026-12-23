"""Meeting recording, audio only, built after the meeting from the per-participant tracks (no extra model, no extra bot load).
- recording.webm : all participants mixed, Opus 24 kb/s mono (~11 MB per hour), what the minutes page plays
- tracks/<name>.opus : each participant alone, Opus 16 kb/s (~7 MB per hour), kept so the transcript can be rebuilt later
- peaks.json : loudness per time bin for the player's waveform
The raw .pcm files (~115 MB per participant-hour) are deleted only after every compressed file was written and checked."""
import asyncio, json, logging, os, subprocess
import numpy as np
from . import config as C

log = logging.getLogger("mom.rec")
SR = 16000
FFMPEG = os.environ.get("MOM_FFMPEG", "/home/gpu2/gemmaSTT/.venv_stt/bin/ffmpeg")
MIX_KBPS, TRACK_KBPS, PEAK_BINS = 24, 16, 1200
_BUILDS = None                                    # at most MOM_REC_PARALLEL recordings are built at once (CPU), others wait

def _sem():
    global _BUILDS
    if _BUILDS is None: _BUILDS = asyncio.Semaphore(int(os.environ.get("MOM_REC_PARALLEL", "4")))
    return _BUILDS

def mdir(mid): return f"{C.AUDIO_DIR}/{mid}"
def rec_path(mid): return f"{mdir(mid)}/recording.webm"
def peaks_path(mid): return f"{mdir(mid)}/peaks.json"

def pcm_names(mid):
    d = mdir(mid)
    return sorted(f[:-4] for f in os.listdir(d) if f.endswith(".pcm")) if os.path.isdir(d) else []

def opus_names(mid):
    d = f"{mdir(mid)}/tracks"
    return sorted(f[:-5] for f in os.listdir(d) if f.endswith(".opus")) if os.path.isdir(d) else []

async def _run(args, timeout=3600):
    p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill(); raise RuntimeError("ffmpeg timeout")
    if p.returncode != 0: raise RuntimeError("ffmpeg failed: " + err.decode(errors="ignore")[-300:])

def decode(path) -> np.ndarray:
    """compressed file -> 16 kHz mono int16 samples"""
    out = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"], capture_output=True, check=True, timeout=1800).stdout
    return np.frombuffer(out, dtype="<i2").copy()

def duration_s(path) -> float:
    try:
        return len(decode(path)) / SR
    except Exception:
        return 0.0

def _peaks(mid, names):
    """max |amplitude| per bin across all tracks, 0..1, for the waveform"""
    d = mdir(mid); n = max((os.path.getsize(f"{d}/{x}.pcm") // 2 for x in names), default=0)
    if n == 0: return {"duration": 0, "peaks": []}
    bins = min(PEAK_BINS, max(1, n // (SR // 10))); per = n // bins; acc = np.zeros(bins, np.float32)
    for x in names:
        a = np.memmap(f"{d}/{x}.pcm", dtype="<i2", mode="r"); m = min(len(a), per * bins) // per
        if m: acc[:m] = np.maximum(acc[:m], np.abs(a[: m * per].reshape(m, per).astype(np.int32)).mean(1).astype(np.float32))
        del a
    top = float(np.percentile(acc[acc > 0], 99)) if (acc > 0).any() else 1.0
    return {"duration": round(n / SR, 2), "peaks": [round(float(v), 3) for v in np.clip(acc / max(top, 1.0), 0, 1)]}

async def build(mid) -> dict:
    """compress the tracks and mix the recording; delete the .pcm files only when everything checked out.
    Returns {"ok", "recording", "bytes", "duration"}; on failure the .pcm files stay (nothing is lost) and ok=False."""
    async with _sem():
        return await _build(mid)

async def _build(mid) -> dict:
    names = pcm_names(mid)
    if not names:
        return {"ok": os.path.exists(rec_path(mid)), "recording": os.path.exists(rec_path(mid)), "kept": "no pcm (already built)"}
    d = mdir(mid); os.makedirs(f"{d}/tracks", mode=0o700, exist_ok=True)
    loud = [x for x in names if os.path.getsize(f"{d}/{x}.pcm") >= SR * 2]
    # 1) each participant alone, Opus 16 kb/s
    for x in names:
        tmp = f"{d}/tracks/{x}.tmp.opus"
        await _run([FFMPEG, "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", f"{d}/{x}.pcm",
                    "-c:a", "libopus", "-b:a", f"{TRACK_KBPS}k", "-application", "voip", tmp])
        os.replace(tmp, f"{d}/tracks/{x}.opus")
    # 2) everyone mixed, Opus 24 kb/s in WebM (plays in every browser)
    if loud:
        ins = []
        for x in loud: ins += ["-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", f"{d}/{x}.pcm"]
        flt = (f"amix=inputs={len(loud)}:normalize=0:dropout_transition=0," if len(loud) > 1 else "") + "highpass=f=70,alimiter=limit=0.89:level=false"
        tmp = f"{d}/recording.tmp.webm"
        await _run([FFMPEG, "-v", "error", "-y", *ins, "-filter_complex", flt, "-c:a", "libopus", "-b:a", f"{MIX_KBPS}k",
                    "-application", "voip", "-f", "webm", tmp])
        os.replace(tmp, rec_path(mid))
        pk = await asyncio.to_thread(_peaks, mid, loud)
        with open(peaks_path(mid), "w") as f: json.dump(pk, f)
    # 3) check, then free the space
    want = max((os.path.getsize(f"{d}/{x}.pcm") // 2 for x in loud), default=0) / SR
    got = await asyncio.to_thread(duration_s, rec_path(mid)) if loud else 0.0
    tracks_ok = all(os.path.getsize(f"{d}/tracks/{x}.opus") > 0 for x in names)
    if loud and abs(got - want) > max(2.0, 0.01 * want) or not tracks_ok:
        return {"ok": False, "recording": os.path.exists(rec_path(mid)), "kept": f"check failed: {got:.1f}s vs {want:.1f}s"}
    for x in names: os.remove(f"{d}/{x}.pcm")
    return {"ok": True, "recording": bool(loud), "bytes": os.path.getsize(rec_path(mid)) if loud else 0, "duration": round(got, 1)}

def disk_free_gb(path=None) -> float:
    st = os.statvfs(path or C.DATA)
    return st.f_bavail * st.f_frsize / 1e9
