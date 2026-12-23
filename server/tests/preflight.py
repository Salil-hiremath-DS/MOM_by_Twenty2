"""M.O.M preflight: run before an important meeting. Prints PASS/WARN/FAIL per check. Never prints secrets."""
import asyncio, io, json, os, shutil, subprocess, sys, time
import httpx, soundfile as sf
HOME = "/home/gpu2/mom"; MOM = "http://127.0.0.1:8970"; ATT = "http://localhost:8980"; ASR = "http.wdoc2rrk4s.ss-in.s9t.tech"
KEY = {"Authorization": "Bearer " + open("/home/gpu2/td_viewer_lab/secrets/ss_token").read().strip()}
res = []
def rep(name, status, detail=""): res.append(status); print(f"{status:4s}  {name:44s} {detail}", flush=True)
def run(cmd): return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout
# services
for s in ("mom2", "mom_qt"):
    rep(f"tmux service '{s}' running", "PASS" if s in run("tmux -L dk ls") else "FAIL")
up = run("docker ps --format '{{.Names}}' | grep -c mom_attendee").strip()
rep("Attendee containers up (5)", "PASS" if up == "5" else "FAIL", f"{up}/5")
try: h = httpx.get(f"{MOM}/health", timeout=5).json(); rep("M.O.M server health", "PASS" if h.get("ok") else "FAIL", f"active={h['active']} open={h['open']}")
except Exception as e: rep("M.O.M server health", "FAIL", type(e).__name__)
pub = open(f"{HOME}/public_base").read().strip() if os.path.exists(f"{HOME}/public_base") else ""
try: c = httpx.get(f"{pub}/health", timeout=15).status_code; rep("public URL reachable (add-on + minutes links)", "PASS" if c == 200 else "FAIL", f"{pub} -> {c}")
except Exception as e: rep("public URL reachable (add-on + minutes links)", "FAIL", type(e).__name__)
try:
    c = httpx.get(f"{ATT}/api/v1/bots", headers={"Authorization": f"Token {open(HOME + '/secrets/attendee_api_key').read().strip()}"}, timeout=10).status_code
    rep("Attendee API key works", "PASS" if c == 200 else "FAIL", str(c))
except Exception as e: rep("Attendee API key works", "FAIL", type(e).__name__)
# ASR endpoint
try: c = httpx.get(f"https://{ASR}/health", headers=KEY, timeout=15).status_code; rep("ASR endpoint /health", "PASS" if c == 200 else "FAIL", str(c))
except Exception as e: rep("ASR endpoint /health", "FAIL", type(e).__name__)
x, _ = sf.read("/home/gpu2/diar_bench/out/ami_sdm_test/0004.wav", dtype="int16", frames=16000 * 12, start=16000 * 300)
b = io.BytesIO(); sf.write(b, x, 16000, format="WAV", subtype="PCM_16")
try:
    t = time.time(); r = httpx.post(f"https://{ASR}/transcribe?lang=english&diarize=0&tel=0&denoise=1&vad=on", content=b.getvalue(), headers=KEY, timeout=120)
    n = len(r.json().get("segments", [])) if r.status_code == 200 else 0
    rep("ASR batch transcribe (REST, denoise)", "PASS" if n else "FAIL", f"{r.status_code}, {n} segments, {time.time() - t:.1f}s")
except Exception as e: rep("ASR batch transcribe (REST, denoise)", "FAIL", type(e).__name__)
# Opus recording encoder (ffmpeg with libopus)
enc = run("/home/gpu2/gemmaSTT/.venv_stt/bin/ffmpeg -hide_banner -encoders 2>/dev/null | grep -c libopus").strip()
rep("recording encoder (ffmpeg libopus)", "PASS" if enc and enc != "0" else "FAIL")
# resources
try:
    v = httpx.get("http://127.0.0.1:8981/v1/models", timeout=3).status_code == 200
except Exception: v = False
rep("minutes model on GPU (vLLM, 6 meetings at once)", "PASS" if v else "WARN", "up" if v else "down: minutes are written on CPU, one meeting at a time")
try:
    a = h.get("asr", {}); rep("ASR queue (batch, max 8 in flight)", "PASS" if a.get("limit", 0) >= 4 else "WARN", f"limit={a.get('limit')} in_flight={a.get('in_flight')} waiting={a.get('waiting_total')} errors={a.get('errors')}")
except Exception: pass
du = shutil.disk_usage("/home/gpu2"); rep("disk free (raw audio ~115 MB per person-hour until compressed)", "PASS" if du.free > 30e9 else "WARN" if du.free > 10e9 else "FAIL", f"{du.free / 1e9:.0f} GB free")
fails = res.count("FAIL"); warns = res.count("WARN")
print(f"== {'READY' if not fails else 'NOT READY'}: {res.count('PASS')} pass, {warns} warn, {fails} fail")
