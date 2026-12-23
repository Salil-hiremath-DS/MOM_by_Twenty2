"""Quick checks of the v3 pieces outside a meeting: speech detector, recording build, encryption round trip, backup copy to Our_GPU
(into a throwaway folder that is removed afterwards). Usage: PYTHONPATH=app2:/home/gpu2/mom/pylib python tests/selftest_v3.py"""
import asyncio, io, os, shutil, subprocess, sys, tempfile, time
TMP = tempfile.mkdtemp(prefix="mom_selftest_"); os.environ.update(MOM_DATA=TMP, MOM_BACKUP_DIR="/media/rdp/nvme0n1/mom_backup_selftest",
                                                               MOM_BACKUP_KEYCOPY="/home/rdp/.config/mom/selftest_key")
import numpy as np
from mom import config as C, db, asr, recording, backup
ok_all = True
def check(name, ok, detail=""):
    global ok_all; ok_all &= bool(ok); print(("PASS" if ok else "FAIL"), name, detail, flush=True)
rng = np.random.default_rng(0); SR = 16000
quiet = np.concatenate([rng.normal(0, 8, SR * 3), rng.normal(0, 110, SR * 4)]).astype(np.int16)
loud = np.concatenate([rng.normal(0, 30, SR * 2), rng.normal(0, 2500, SR * 3)]).astype(np.int16)
v = (asr.voiced_seconds(quiet), asr.voiced_seconds(np.zeros(SR * 5, np.int16)), asr.voiced_seconds(loud), asr.voiced_seconds(rng.normal(0, 20, SR * 6).astype(np.int16)))
check("speech detector: quiet speech yes, padding no, loud yes, noise no", v[0] > 3 and v[1] == 0 and v[2] > 2 and v[3] < 0.5, str(v))
# a fake finished meeting with two people
C.ALLOWED_USERS_FILE = "/nonexistent"; db.init(); mid = "selftest0001"
db.insert(dict(id=mid, meeting_url="https://meet.google.com/abc-defg-hij", url_key="abc-defg-hij", lang="auto", state="done", created=time.time(), started=time.time() - 60, ended=time.time(), requested_by="a@example.com", title="Self test", transcript="A: hello", summary="## Summary\n- x"))
from mom.asr import track_path
x1 = (np.sin(np.arange(SR * 20) / SR * 2 * np.pi * 220) * 3000).astype(np.int16); x1[: SR * 5] = 0
x2 = (rng.normal(0, 800, SR * 18)).astype(np.int16)
x1.tofile(track_path(mid, "p1")); x2.tofile(track_path(mid, "p2"))
r = asyncio.run(recording.build(mid))
d = f"{C.AUDIO_DIR}/{mid}"
dur = recording.duration_s(recording.rec_path(mid))
check("recording: built, both tracks compressed, raw removed, duration right", r.get("ok") and not recording.pcm_names(mid) and len(recording.opus_names(mid)) == 2 and abs(dur - 20) < 0.5,
      f"{r} files={sorted(os.listdir(d))} dur={dur:.2f}")
back = asr.load_track(mid, "p1")
check("compressed track decodes back to the meeting clock", abs(len(back) / SR - 20) < 0.2, f"{len(back) / SR:.2f}s")
mb = os.path.getsize(recording.rec_path(mid)) / 20 * 3600 / 1e6
check("recording size ~ 11 MB per hour", 6 < mb < 16, f"{mb:.1f} MB/h")
# encryption round trip + tamper detection
db.update(mid, recording=1)
path = backup.make_bundle(mid); raw = open(path, "rb").read()
out = io.BytesIO(); backup.decrypt_stream(io.BytesIO(raw), out)
import tarfile; names = tarfile.open(fileobj=io.BytesIO(out.getvalue())).getnames()
bad = bytearray(raw); bad[len(bad) // 2] ^= 1
try: backup.decrypt_stream(io.BytesIO(bytes(bad)), io.BytesIO()); tamper = False
except Exception: tamper = True
try: backup.decrypt_stream(io.BytesIO(raw[:-4]), io.BytesIO()); trunc = False
except Exception: trunc = True
check("bundle: encrypted, decrypts to meeting.json + recording + tracks, tamper and truncation detected",
      "meeting.json" in names and "recording.webm" in names and len([n for n in names if n.startswith("tracks/")]) == 2 and tamper and trunc and b"Self test" not in raw,
      f"names={names} tamper={tamper} trunc={trunc} name={os.path.basename(path)}")
rs = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "tools", "restore.py"), path, f"{TMP}/restored", "--key", f"{C.HOME}/secrets/archive_key"], capture_output=True, text=True)
check("restore tool", rs.returncode == 0 and os.path.exists(f"{TMP}/restored/recording.webm"), (rs.stdout + rs.stderr)[-200:])
# copy to Our_GPU (throwaway folder), then clean up
n = backup.nightly()
ls = subprocess.run(backup.SSH + [backup.REMOTE, f"find {backup.REMOTE_DIR} -name '*.bin' | wc -l; test -f {backup.REMOTE_KEY_PATH} && echo keyok"], capture_output=True, text=True).stdout.split()
check("nightly backup to Our_GPU: copied, size verified, recorded, key copy present", n == 1 and ls[:2] == ["1", "keyok"] and not db.backup_pending(), f"copied={n} remote={ls} err={backup.STATE['last_error']}")
subprocess.run(backup.SSH + [backup.REMOTE, f"rm -rf {backup.REMOTE_DIR} {backup.REMOTE_KEY_PATH}"])
shutil.rmtree(TMP, ignore_errors=True)
print("== SELFTEST", "OK" if ok_all else "FAILED")
