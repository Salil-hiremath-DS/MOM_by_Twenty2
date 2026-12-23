"""Could-not-join suite: Rejoin + auto-retry when nobody answers M.O.M's request to join, plus quick regressions of the join path.
Real MOM code against tests/fakes.py (fake Attendee scenarios nob / den / lat / blk / nor), fake LLM for the minutes.
Usage (gpu2): python tests/run_rejoin.py"""
import os, shutil, subprocess, sys, time
import httpx
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_tests as T
from run_tests import MOM, H, check, events, get, join, wait

B = {"x-dev-user": "bee@shiprocket.com"}
EXTRA = {"MOM_NO_ANSWER_S": "5", "MOM_LLM_URL": "http://127.0.0.1:18992/v1", "MOM_MAX_ACTIVE": "10"}

def rows_for(code, hdr=H):
    return sorted([x for x in httpx.get(f"{MOM}/api/v1/meetings", headers=hdr, timeout=30).json() if x["meeting_url"].endswith(code)], key=lambda x: x["created"])

def settle(code, n_final, timeout, hdr=H):
    """wait until the link has n_final rows that are all finished"""
    t = time.time(); rs = []
    while time.time() - t < timeout:
        rs = rows_for(code, hdr)
        if len(rs) >= n_final and all(x["state"] in ("done", "failed", "join_failed") for x in rs): return rs
        time.sleep(2)
    return rs

def schedule(hdr, events_):
    httpx.post(f"{MOM}/api/v1/autojoin", json={"enabled": True}, headers=hdr, timeout=30)
    return httpx.post(f"{MOM}/api/v1/schedule", json={"events": events_}, headers=hdr, timeout=30).json()

def main():
    shutil.rmtree(T.DATA, ignore_errors=True); os.makedirs(T.DATA)
    T.procs["fakes"] = subprocess.Popen([T.PY, os.path.join(T.ROOT, "tests", "fakes.py")], env=dict(T.ENV, FAKE_NOANSWER_S="8"),
                                        stdout=open(f"{T.DATA}/fakes.log", "w"), stderr=subprocess.STDOUT)
    time.sleep(4); T.start_mom(EXTRA)
    try:
        now = time.time()
        inv = [{"email": "tester@shiprocket.com", "name": "Tester"}, {"email": "bee@shiprocket.com", "name": "Bee"}]
        ev = lambda code, title: {"meeting_url": f"https://meet.google.com/{code}", "title": title, "start": now + 30, "end": now + 1800, "attendees": inv}
        # R1 auto-join, people come late: first knock unanswered -> retried -> admitted -> minutes; both invitees with auto-join see them
        schedule(H, [ev("lat-aaaa-rej", "Late team"), ev("nob-bbbb-rej", "Nobody comes"), ev("den-cccc-rej", "Declined")])
        schedule(B, [ev("lat-aaaa-rej", "Late team")])
        rs = settle("lat-aaaa-rej", 2, 240)
        first, last = (rs[0], rs[-1]) if rs else ({}, {})
        fe = events(first.get("id", "")) if first else []
        b_sees = bool(last) and httpx.get(f"{MOM}/api/v1/meetings/{last['id']}", headers=B, timeout=30).status_code == 200 \
                 and httpx.get(f"{MOM}/api/v1/meetings/{last['id']}", headers=H, timeout=30).status_code == 200
        st = httpx.get(f"{MOM}/api/v1/status", params={"meeting_url": "https://meet.google.com/lat-aaaa-rej", "start": now + 30}, headers=H, timeout=30).json()
        check("R1 auto-join, nobody there at first -> knocks again by itself, gets in, minutes; both invitees can open them",
              len(rs) == 2 and first["state"] == "join_failed" and "Nobody answered" in (first.get("error") or "") and "auto_retry" in fe
              and last["state"] == "done" and last.get("source") == "auto" and b_sees and st.get("id") == last["id"] and st.get("state") == "done",
              f"rows={[x['state'] for x in rs]} err={(first.get('error') or '')[:40]!r} retry_event={'auto_retry' in fe} b_sees={b_sees} status={st.get('state')}")
        # R2 nobody ever comes: 1 + 2 retries, then it stops
        rs = settle("nob-bbbb-rej", 3, 240); time.sleep(6); rs = rows_for("nob-bbbb-rej")
        ev3 = events(rs[-1]["id"]) if rs else []
        check("R2 nobody ever answers -> 3 knocks in total, then stops (Could not join)",
              len(rs) == 3 and all(x["state"] == "join_failed" for x in rs) and "auto_retry_stop" in ev3,
              f"rows={[x['state'] for x in rs]} last_events={ev3[-3:]}")
        # R3 someone declines at once: respected, no retry
        rs = settle("den-cccc-rej", 1, 120); time.sleep(8); rs = rows_for("den-cccc-rej")
        check("R3 declined in the call -> no automatic retry, says it was declined",
              len(rs) == 1 and rs[0]["state"] == "join_failed" and "declined" in (rs[0].get("error") or "") and "auto_retry" not in events(rs[0]["id"]),
              f"rows={[x['state'] for x in rs]} err={(rs[0].get('error') or '')[:50] if rs else ''!r}")
        # R4 manual Send, nobody answers: no automatic retry; Rejoin (the same Send again) -> new attempt gets in -> minutes
        a = join("lat-dddd-rej", lang="auto", attendees=inv, title="Manual late").json()
        m = wait(a["id"], ["join_failed", "failed", "done"], 120); time.sleep(6)
        n_before = len(rows_for("lat-dddd-rej"))
        b2 = join("lat-dddd-rej", lang="auto", attendees=inv, title="Manual late").json()
        m2 = wait(b2["id"], ["done", "failed", "join_failed"], 240)
        check("R4 manual Send unanswered -> no auto retry; Rejoin -> new attempt joins and writes minutes",
              m["state"] == "join_failed" and "Nobody answered" in (m.get("error") or "") and n_before == 1 and b2["id"] != a["id"] and m2["state"] == "done",
              f"first={m['state']} rows_before_rejoin={n_before} rejoin={m2['state']} new_id={b2['id'] != a['id']}")
        # regressions: normal meeting, duplicate Send -> one bot, never admitted -> join_failed with guidance
        r = join("nor-eeee-rej").json(); r2 = join("nor-eeee-rej").json(); m = wait(r["id"], ["done", "failed"], 240)
        bl = join("blk-ffff-rej").json(); mb = wait(bl["id"], ["join_failed", "failed", "done"], 60)
        check("R5 regressions: normal meeting -> minutes; duplicate Send -> same meeting; never admitted -> join_failed + Rejoin guidance",
              T.done_ok(m) and r2.get("already") and r2["id"] == r["id"] and mb["state"] == "join_failed"
              and "Meeting access" in (mb.get("error") or "") and "Rejoin" in (mb.get("error") or ""),
              f"normal={m['state']} dup={r2.get('already')} blk={mb['state']} err={(mb.get('error') or '')[:60]!r}")
    finally:
        T.stop_mom(); T.procs["fakes"].terminate()
    n = sum(ok for _, ok in T.results); print(f"== {n}/{len(T.results)} scenarios pass")

if __name__ == "__main__":
    main()
