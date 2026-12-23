"""Run the grounded minutes writer on saved transcripts (local only; prints minutes for review)."""
import glob, json, sqlite3, sys, time
sys.path.insert(0, "/home/gpu2/mom/app2")
from mom import summarizer as S
docs = []
c = sqlite3.connect("/home/gpu2/mom/data/mom.sqlite3")
for mid, tr, st, en in c.execute("select id, transcript, started, ended from meetings where length(transcript)>0 order by created desc limit 2"):
    docs.append((f"v2 {mid[:6]}", tr, max(1, ((en or 0) - (st or 0)) / 60)))
for f in sorted(glob.glob("/home/gpu2/mom/meetings/*.json")):
    m = json.load(open(f))
    if m.get("transcript") and len(m["transcript"]) > 200: docs.append((f"v1 {m['id'][:6]}", m["transcript"], 3))
h = json.load(open("/home/gpu2/diar_bench/out/ami_sdm_test/0004.cpwer.json"))["split"]; lines, last = [], None
for s in sorted(h, key=lambda x: x[0]):
    sp = f"Speaker {s[2]}"
    if sp == last: lines[-1] += " " + s[3]
    else: lines.append(f"{sp}: {s[3]}"); last = sp
docs.append(("AMI 1h (public)", "\n".join(lines), 37))
m = S.Model()
for name, tr, mins in docs:
    t = time.time(); out = S.write_minutes(m, tr, mins)
    print(f"\n===== {name}  ({len(tr.split())} words, {time.time() - t:.1f}s) =====\n{out}", flush=True)
m.close()
