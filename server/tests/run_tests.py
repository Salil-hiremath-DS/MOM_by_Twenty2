"""M.O.M reliability suite: real MOM code + real Qwen summarizer against fake ASR / fake Attendee (tests/fakes.py).
Usage (gpu2): python run_tests.py   -> prints PASS/FAIL per scenario and a summary line."""
import json, os, shutil, signal, subprocess, sys, time, urllib.parse
import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
DATA = os.environ.get("MOM_TEST_DATA", "/tmp/mom_test_data")
MOM = "http://127.0.0.1:8975"; ASR = "http://127.0.0.1:18990"; ATT = "http://127.0.0.1:18991"
H = {"x-dev-user": "tester@shiprocket.com"}
ENV = dict(os.environ, PYTHONPATH=f"{ROOT}:" + os.environ.get("PYTHONPATH", ""), MOM_HOME=os.environ.get("MOM_HOME", "/tmp/mom_test_home"), MOM_DATA=DATA,
           MOM_ASR_WS="ws://127.0.0.1:18990", MOM_ASR_HTTP=ASR, MOM_VIDEO_RAW_DIR=f"{DATA}/raw", MOM_ATTENDEE=ATT, MOM_CALLBACK="ws://127.0.0.1:8975",
           MOM_AUTH_DEV="1", MOM_POLL_S="1", MOM_JOIN_TIMEOUT_S="20", MOM_IDLE_END_S="10", MOM_ASR_REST_MAX_S="20",
           MOM_FINAL_RETRY_S="120", MOM_MAX_ACTIVE="3", MOM_LLM_DEVICE="cuda:0", CUDA_VISIBLE_DEVICES="1", HF_HUB_OFFLINE="1",
           MOM_PUBLIC_BASE=MOM, MOM_INVITED_GRACE_S="4", MOM_AUTO_JOIN_WAIT_S="20", MOM_LIVE_EVERY_S="4", MOM_LIVE_DETECT_S="8",
           MOM_MIN_FREE_GB="2")
for _k in ("attendee_api_key", "asr_key"):                     # the fakes accept any key; the clients need a non-empty one
    _p = os.path.join(ENV["MOM_HOME"], "secrets", _k)
    if not os.path.exists(_p):
        os.makedirs(os.path.dirname(_p), mode=0o700, exist_ok=True); open(_p, "w").write("test-key")
procs = {}; results = []

def start_mom(extra=None):
    env = dict(ENV, **(extra or {}))
    procs["mom"] = subprocess.Popen([PY, "-m", "uvicorn", "mom.app:app", "--host", "127.0.0.1", "--port", "8975", "--log-level", "warning"],
                                    cwd=ROOT, env=env, stdout=open(f"{DATA}/mom.log", "a"), stderr=subprocess.STDOUT)
    for _ in range(60):
        try:
            if httpx.get(f"{MOM}/health", timeout=2).status_code == 200: return
        except Exception: pass
        time.sleep(1)
    raise RuntimeError("MOM did not start")

def stop_mom(hard=False):
    p = procs.pop("mom", None)
    if p: (p.kill() if hard else p.terminate()); p.wait(30)

def join(code, lang="hindi", **extra):
    return httpx.post(f"{MOM}/api/v1/join", json={"meeting_url": f"https://meet.google.com/{code}", "lang": lang, **extra}, headers=H, timeout=60)

def get(mid): return httpx.get(f"{MOM}/api/v1/meetings/{mid}", headers=H, timeout=30).json()

def events(mid):
    import sqlite3
    c = sqlite3.connect(f"{DATA}/mom.sqlite3"); r = [x[0] for x in c.execute("SELECT kind FROM events WHERE meeting_id=? ORDER BY ts", (mid,))]; c.close(); return r

def wait(mid, states, timeout):
    t = time.time()
    while time.time() - t < timeout:
        try:
            m = get(mid)
            if m["state"] in states: return m
        except Exception: pass
        time.sleep(1)
    return get(mid)

def admin_get(mid): return httpx.get(f"{MOM}/api/v1/meetings/{mid}", timeout=30).json()   # localhost without a user = admin

def letters(i, n):
    out = ""
    for _ in range(n): out = "abcdefghijklmnopqrstuvwxyz"[i % 26] + out; i //= 26
    return out

def check(name, ok, detail=""):
    results.append((name, ok)); print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)

def done_ok(m):
    return m["state"] == "done" and "## Summary" in (m.get("summary") or "") and "Asha:" in (m.get("transcript") or "") and "Ravi:" in (m.get("transcript") or "")

def main():
    shutil.rmtree(DATA, ignore_errors=True); os.makedirs(DATA)
    procs["fakes"] = subprocess.Popen([PY, os.path.join(ROOT, "tests", "fakes.py")], env=ENV, stdout=open(f"{DATA}/fakes.log", "w"), stderr=subprocess.STDOUT)
    time.sleep(4); start_mom()
    try:
        # 1 normal meeting: two people, live text, chunked final pass (meeting 30 s > 20 s piece), minutes
        r = join("nor-aaaa-aaa"); mid = r.json()["id"]
        m = wait(mid, ["recording"], 30); live_seen = False
        for _ in range(20):
            if get(mid).get("live"): live_seen = True; break
            time.sleep(1)
        m = wait(mid, ["done", "failed"], 240)
        check("1 normal meeting -> live text, transcript with names, minutes", done_ok(m) and live_seen,
              f"state={m['state']} live={live_seen} names={m.get('participants')}")
        # 2 same link twice -> one bot
        a = join("lng-bbbb-aaa").json(); b = join("lng-bbbb-aaa").json()
        check("2 duplicate Send -> same meeting, one bot", a["id"] == b["id"] and b.get("already"), f"{a['id']} / {b['id']}")
        # 12 stop button mid-meeting
        wait(a["id"], ["recording"], 30); time.sleep(4)
        httpx.post(f"{MOM}/api/v1/meetings/{a['id']}/stop", headers=H, timeout=30)
        m = wait(a["id"], ["done", "failed"], 240)
        check("3 Stop button -> bot leaves, minutes written", m["state"] == "done" and "## Summary" in (m.get("summary") or ""), f"state={m['state']}")
        # 3 bad link
        check("4 bad link -> 400", join("not-a-link").status_code == 400)
        # 4/5 capacity + Google never admits
        blk = [join(f"blk-cccc-aa{i}").json() for i in "abc"]
        r4 = join("nor-dddd-aaa")
        check("5 capacity limit (3 active) -> 4th Send refused with a clear message", r4.status_code == 429, r4.text[:120])
        ms = [wait(x["id"], ["join_failed", "failed", "done"], 60) for x in blk]
        check("6 bot never admitted -> join_failed with guidance, bot recalled", all(x["state"] == "join_failed" and "Meeting access" in (x.get("error") or "") for x in ms),
              str([x["state"] for x in ms]))
        # 6 ASR down mid-meeting, back up
        r = join("lng-eeee-aaa").json(); wait(r["id"], ["recording"], 30); time.sleep(4)
        httpx.post(f"{ASR}/ctl/down"); time.sleep(8); httpx.post(f"{ASR}/ctl/up")
        m = wait(r["id"], ["done", "failed"], 300); ev = events(r["id"])
        check("7 ASR down mid-meeting -> live reconnects, full final transcript", done_ok(m) and "asr_live_down" in ev and "asr_live_ok" in ev,
              f"state={m['state']} live_down={ev.count('asr_live_down')} live_ok={ev.count('asr_live_ok')}")
        # 7 ASR down when the meeting ends: final pass waits and retries
        r = join("nor-ffff-aaa").json(); wait(r["id"], ["recording"], 30)
        time.sleep(10); httpx.post(f"{ASR}/ctl/down")                 # meeting (15 s wall) ends while the endpoint is down
        wait(r["id"], ["finalizing"], 60); time.sleep(40); httpx.post(f"{ASR}/ctl/up")
        m = wait(r["id"], ["done", "failed"], 300); ev = events(r["id"])
        check("8 ASR down at meeting end -> final pass retries until it is back", done_ok(m) and "final_pass_retry" in ev,
              f"state={m['state']} retries={ev.count('final_pass_retry')} asr_status={m.get('asr_status')}")
        # 8 MOM crash mid-meeting -> restart resumes from disk
        r = join("lng-gggg-aaa").json(); wait(r["id"], ["recording"], 30); time.sleep(6)
        stop_mom(hard=True); time.sleep(5); start_mom()
        m = wait(r["id"], ["done", "failed"], 300); ev = events(r["id"])
        check("9 MOM crash mid-meeting -> resumes, audio kept, minutes written", done_ok(m) and "resumed" in ev, f"state={m['state']} events={ev[:3]}..")
        # 9 summarizer fails once -> retried
        stop_mom(); start_mom({"MOM_TEST_LLM_FAIL_ONCE": "1"})
        r = join("nor-hhhh-aaa").json(); m = wait(r["id"], ["done", "failed"], 300); ev = events(r["id"])
        check("10 summarizer error -> retried, minutes written", done_ok(m) and "summary_error" in ev and "summary_ok" in ev, f"state={m['state']}")
        stop_mom(); start_mom()
        # 10 people go silent but the bot stays -> safety stop
        r = join("idl-iiii-aaa").json(); m = wait(r["id"], ["done", "failed"], 300); ev = events(r["id"])
        check("11 silent meeting, bot never leaves -> idle safety stop, minutes", m["state"] == "done" and "safety_stop" in ev, f"state={m['state']}")
        # 13 invitees leave, an uninvited guest stays -> M.O.M leaves and writes the minutes; meeting name shown
        inv = [{"email": "asha.k@example.com", "name": ""}, {"email": "ravi.s@example.com", "name": "Ravi S"}]
        r = join("inv-jjjj-aaa", attendees=inv, title="Weekly sync").json()
        m = wait(r["id"], ["done", "failed"], 300); ev = events(r["id"])
        check("13 no invited person left (guest stays) -> leaves, minutes written, title kept",
              m["state"] == "done" and "no_invited_left" in ev and m.get("title") == "Weekly sync" and "## Summary" in (m.get("summary") or ""),
              f"state={m['state']} title={m.get('title')} no_invited_left={'no_invited_left' in ev}")
        # 14 auto-join: the scheduled meeting is joined at its start time, a skipped one is not
        httpx.post(f"{MOM}/api/v1/autojoin", json={"enabled": True}, headers=H, timeout=30)
        now = time.time()
        evs = [{"meeting_url": "https://meet.google.com/nor-kkkk-aaa", "title": "Auto test", "start": now + 30, "end": now + 900, "attendees": inv},
               {"meeting_url": "https://meet.google.com/nor-llll-aaa", "title": "Skip me", "start": now + 30, "end": now + 900, "attendees": inv}]
        up = httpx.post(f"{MOM}/api/v1/schedule", json={"events": evs}, headers=H, timeout=30).json()
        sk = httpx.post(f"{MOM}/api/v1/schedule/skip", json={"meeting_url": evs[1]["meeting_url"], "start": evs[1]["start"]}, headers=H, timeout=30).status_code
        auto_m = None
        for _ in range(60):
            rows = httpx.get(f"{MOM}/api/v1/meetings", headers=H, timeout=30).json()
            auto_m = next((x for x in rows if x["meeting_url"].endswith("nor-kkkk-aaa")), None)
            if auto_m: break
            time.sleep(1)
        skipped = any(x["meeting_url"].endswith("nor-llll-aaa") for x in httpx.get(f"{MOM}/api/v1/meetings", headers=H, timeout=30).json())
        m = wait(auto_m["id"], ["done", "failed"], 300) if auto_m else {"state": "never joined"}
        st = httpx.get(f"{MOM}/api/v1/status", params={"meeting_url": evs[1]["meeting_url"], "start": evs[1]["start"]}, headers=H, timeout=30).json()
        check("14 auto-join: scheduled meeting joined at start with its title, skipped one not joined",
              bool(auto_m) and auto_m.get("source") == "auto" and m["state"] == "done" and m.get("title") == "Auto test" and not skipped and sk == 200
              and st.get("auto_state") == "skipped" and len(up.get("upcoming", [])) == 2,
              f"joined={bool(auto_m)} state={m['state']} skipped_joined={skipped} skip_status={sk} auto_state={st.get('auto_state')}")
        # 15 manual Send still joins at once while auto-join is on
        t0 = time.time(); r = join("nor-mmmm-aaa", title="Ad hoc"); dt = time.time() - t0
        m = wait(r.json()["id"], ["recording", "done"], 30) if r.status_code == 200 else {"state": r.status_code}
        check("15 manual Send with auto-join on -> joins immediately", r.status_code == 200 and m["state"] in ("recording", "done") and dt < 10,
              f"status={r.status_code} state={m['state']} took={dt:.1f}s")
        wait(r.json()["id"], ["done", "failed"], 300)
        httpx.post(f"{MOM}/api/v1/autojoin", json={"enabled": False}, headers=H, timeout=30)
        # 16 recording: compressed, playable, raw audio removed, transcript can be rebuilt from it
        rec = {}
        for _ in range(60):
            rec = get(mid)
            if rec.get("recording"): break
            time.sleep(1)
        link = rec["link"]; au = httpx.get(link.replace(f"/m/{mid}?", f"/m/{mid}/audio?"), timeout=60)
        pk = httpx.get(link.replace(f"/m/{mid}?", f"/m/{mid}/peaks?"), timeout=60)
        files = os.listdir(f"{DATA}/audio/{mid}"); trk = os.listdir(f"{DATA}/audio/{mid}/tracks") if "tracks" in files else []
        rng = httpx.get(link.replace(f"/m/{mid}?", f"/m/{mid}/audio?"), headers={"range": "bytes=0-99"}, timeout=60).status_code
        httpx.post(f"{MOM}/api/v1/meetings/{mid}/rebuild", headers=H, timeout=30)
        rb = wait(mid, ["done", "failed"], 300) if wait(mid, ["finalizing"], 20)["state"] == "finalizing" else get(mid)
        check("16 recording: webm opus, seekable, small, raw audio removed, rebuild from compressed tracks works",
              au.status_code == 200 and au.headers.get("content-type", "").startswith("audio/webm") and 0 < len(au.content) < 400_000
              and pk.status_code == 200 and not any(f.endswith(".pcm") for f in files) and len(trk) == 2 and rng == 206 and done_ok(rb),
              f"status={au.status_code} bytes={len(au.content)} pcm_left={[f for f in files if f.endswith('.pcm')]} tracks={len(trk)} range={rng} rebuild={rb['state']}")
        # 18 recording off: transcript + minutes, then every bit of audio deleted; per-user default respected
        r = join("nor-recf-off", record=False).json(); m = wait(r["id"], ["done", "failed"], 300)
        time.sleep(5); m = get(r["id"]); gone = not os.path.exists(f"{DATA}/audio/{r['id']}")
        httpx.post(f"{MOM}/api/v1/autojoin", json={"record": False}, headers=H, timeout=30)
        r2 = join("nor-recg-def").json(); m2 = wait(r2["id"], ["done", "failed"], 300); time.sleep(5); m2 = get(r2["id"])
        pref = httpx.get(f"{MOM}/api/v1/autojoin", headers=H, timeout=30).json()
        httpx.post(f"{MOM}/api/v1/autojoin", json={"record": True}, headers=H, timeout=30)
        check("18 recording off -> minutes written, no recording, audio deleted; user default 'off' applies to Send",
              done_ok(m) and not m.get("recording") and m.get("record") is False and gone and done_ok(m2) and m2.get("record") is False
              and not m2.get("recording") and pref.get("record") is False and pref.get("enabled") is False,
              f"state={m['state']} recording={m.get('recording')} audio_gone={gone} default_off={m2.get('record') is False} pref={pref.get('record')}")
        # 17 load: 50 meetings at once (+ 5 people sending M.O.M to one meeting at the same moment) through the batch ASR queue (max 8)
        from concurrent.futures import ThreadPoolExecutor
        stop_mom(); httpx.post(f"{ASR}/ctl/reset")
        start_mom({"MOM_MAX_ACTIVE": "60", "MOM_LLM_URL": "http://127.0.0.1:18992/v1", "MOM_LIVE_EVERY_S": "6"})
        codes = [f"nor-{letters(i, 4)}-lod" for i in range(50)]
        t0 = time.time()
        with ThreadPoolExecutor(25) as ex: rs = list(ex.map(lambda c: join(c).json(), codes))
        users = [f"user{i}@example.com" for i in range(5)]
        with ThreadPoolExecutor(5) as ex:
            inv5 = [{"email": u, "name": ""} for u in users]
            rr = list(ex.map(lambda u: httpx.post(f"{MOM}/api/v1/join", json={"meeting_url": "https://meet.google.com/lng-same-one", "lang": "auto",
                                                  "attendees": inv5, "title": "Shared"}, headers={"x-dev-user": u}, timeout=60).json(), users))
        one_bot = len({r.get("id") for r in rr}) == 1 and sum(1 for r in rr if r.get("already")) == 4
        shared = rr[0].get("id")
        out = httpx.post(f"{MOM}/api/v1/join", json={"meeting_url": "https://meet.google.com/lng-same-one", "lang": "auto",
                         "attendees": [{"email": "outsider@example.com"}]}, headers={"x-dev-user": "outsider@example.com"}, timeout=60).json()
        out_st = httpx.get(f"{MOM}/api/v1/status", params={"meeting_url": "https://meet.google.com/lng-same-one"}, headers={"x-dev-user": "outsider@example.com"}, timeout=30).json()
        outsider_blocked = (admin_get(shared)["state"] in ("joining", "waiting", "recording") and out.get("already") and not out.get("link") and not out.get("id")
                            and not out_st.get("title") and not out_st.get("link")
                            and httpx.get(f"{MOM}/api/v1/meetings/{shared}", headers={"x-dev-user": "outsider@example.com"}, timeout=30).status_code == 404)
        ids = [r.get("id") for r in rs] + [rr[0].get("id")]
        final = {}
        while time.time() - t0 < 1200 and len(final) < len(ids):
            for x in ids:
                if x in final or not x: continue
                try:
                    v = admin_get(x)
                    if v["state"] in ("done", "failed", "join_failed") and (v.get("recording") or v["state"] != "done"): final[x] = v
                except Exception: pass
            time.sleep(3)
        all_see = all(httpx.get(f"{MOM}/api/v1/meetings/{shared}", headers={"x-dev-user": u}, timeout=30).status_code == 200
                      and any(x["id"] == shared for x in httpx.get(f"{MOM}/api/v1/meetings", headers={"x-dev-user": u}, timeout=30).json()) for u in users)
        one_bot = one_bot and all_see and outsider_blocked
        st = httpx.get(f"{ASR}/ctl/stats").json(); hl = httpx.get(f"{MOM}/health").json()
        good = [v for v in final.values() if v["state"] == "done" and v.get("recording") and "## Summary" in (v.get("summary") or "")]
        check("17 load: 50 meetings at once -> all minutes + recordings, ASR never above 8 in flight, 5 senders -> 1 bot",
              len(good) == 51 and st["max_in_flight"] <= 8 and one_bot and hl["ok"],
              f"done={len(good)}/51 asr_max_in_flight={st['max_in_flight']} asr_requests={st['requests']} one_bot={one_bot} all5_see={all_see} outsider_blocked={outsider_blocked} "
              f"took={time.time() - t0:.0f}s live_skipped={hl['asr'].get('live_skipped')} disk={hl['disk_free_gb']}GB")
        stop_mom(); start_mom()
        # 11 access control
        tunnel = {"cf-connecting-ip": "203.0.113.9"}
        c1 = httpx.get(f"{MOM}/api/v1/meetings", headers=tunnel).status_code
        r2 = httpx.get(f"{MOM}/", headers=tunnel); c2 = r2.status_code if "Send M.O.M to a meeting" not in r2.text else -1
        link = get(mid)["link"]; c3 = httpx.get(link).status_code
        bad = link.replace("&s=", "&s=x"); c4 = httpx.get(bad).status_code
        check("12 access control: no sign-in 401, outside visitors get the intro site (never the admin page), minutes link 200, tampered link 403",
              (c1, c2, c3, c4) == (401, 200, 200, 403), str((c1, c2, c3, c4)))
    finally:
        stop_mom(); procs["fakes"].terminate()
    n = sum(ok for _, ok in results); print(f"== {n}/{len(results)} scenarios pass")

if __name__ == "__main__":
    main()
