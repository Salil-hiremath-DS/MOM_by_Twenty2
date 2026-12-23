"""Only scenario 17 of run_tests.py: 50 meetings at once through the batch ASR queue (max 8 in flight), 5 invitees sending M.O.M to one
meeting (1 bot, all 5 can open it), and an uninvited person who must get nothing. Uses the same fakes and helpers as run_tests.py."""
import os, shutil, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import httpx
import run_tests as T

def main():
    shutil.rmtree(T.DATA, ignore_errors=True); os.makedirs(T.DATA)
    T.procs["fakes"] = subprocess.Popen([T.PY, os.path.join(T.ROOT, "tests", "fakes.py")], env=T.ENV, stdout=open(f"{T.DATA}/fakes.log", "w"), stderr=subprocess.STDOUT)
    time.sleep(4)
    try:
        from concurrent.futures import ThreadPoolExecutor
        httpx.post(f"{T.ASR}/ctl/reset")
        T.start_mom({"MOM_MAX_ACTIVE": "60", "MOM_LLM_URL": "http://127.0.0.1:18992/v1", "MOM_LIVE_EVERY_S": "6"})
        codes = [f"nor-{T.letters(i, 4)}-lod" for i in range(50)]
        t0 = time.time()
        with ThreadPoolExecutor(25) as ex: rs = list(ex.map(lambda c: T.join(c).json(), codes))
        users = [f"user{i}@example.com" for i in range(5)]
        inv5 = [{"email": u, "name": ""} for u in users]
        with ThreadPoolExecutor(5) as ex:
            rr = list(ex.map(lambda u: httpx.post(f"{T.MOM}/api/v1/join", json={"meeting_url": "https://meet.google.com/lng-same-one", "lang": "auto",
                                                  "attendees": inv5, "title": "Shared"}, headers={"x-dev-user": u}, timeout=60).json(), users))
        one_bot = len({r.get("id") for r in rr}) == 1 and sum(1 for r in rr if r.get("already")) == 4
        shared = rr[0].get("id")
        out = httpx.post(f"{T.MOM}/api/v1/join", json={"meeting_url": "https://meet.google.com/lng-same-one", "lang": "auto",
                         "attendees": [{"email": "outsider@example.com"}]}, headers={"x-dev-user": "outsider@example.com"}, timeout=60).json()
        out_st = httpx.get(f"{T.MOM}/api/v1/status", params={"meeting_url": "https://meet.google.com/lng-same-one"}, headers={"x-dev-user": "outsider@example.com"}, timeout=30).json()
        outsider_blocked = (T.admin_get(shared)["state"] in ("joining", "waiting", "recording") and out.get("already") and not out.get("link") and not out.get("id")
                            and not out_st.get("title") and not out_st.get("link")
                            and httpx.get(f"{T.MOM}/api/v1/meetings/{shared}", headers={"x-dev-user": "outsider@example.com"}, timeout=30).status_code == 404)
        ids = [r.get("id") for r in rs] + [shared]
        final = {}
        while time.time() - t0 < 1200 and len(final) < len(ids):
            for x in ids:
                if x in final or not x: continue
                try:
                    v = T.admin_get(x)
                    if v["state"] in ("done", "failed", "join_failed") and (v.get("recording") or v["state"] != "done"): final[x] = v
                except Exception: pass
            time.sleep(3)
        all_see = all(httpx.get(f"{T.MOM}/api/v1/meetings/{shared}", headers={"x-dev-user": u}, timeout=30).status_code == 200
                      and any(x["id"] == shared for x in httpx.get(f"{T.MOM}/api/v1/meetings", headers={"x-dev-user": u}, timeout=30).json()) for u in users)
        st = httpx.get(f"{T.ASR}/ctl/stats").json(); hl = httpx.get(f"{T.MOM}/health").json()
        good = [v for v in final.values() if v["state"] == "done" and v.get("recording") and "## Summary" in (v.get("summary") or "")]
        T.check("17 load: 50 meetings at once -> all minutes + recordings, ASR never above 8 in flight, 5 invitees -> 1 bot, all 5 see it, outsider gets nothing",
                len(good) == 51 and st["max_in_flight"] <= 8 and one_bot and all_see and outsider_blocked and hl["ok"],
                f"done={len(good)}/51 asr_max_in_flight={st['max_in_flight']} asr_requests={st['requests']} one_bot={one_bot} all5_see={all_see} "
                f"outsider_blocked={outsider_blocked} took={time.time() - t0:.0f}s live_skipped={hl['asr'].get('live_skipped')} disk={hl['disk_free_gb']}GB")
    finally:
        T.stop_mom(); T.procs["fakes"].terminate()
    print(f"== {sum(ok for _, ok in T.results)}/{len(T.results)} scenarios pass")

if __name__ == "__main__":
    main()
