"""Test doubles for the M.O.M reliability suite (run on gpu2):
  fake ASR      127.0.0.1:18990  — /v1/listen (finals per voiced stretch) + /transcribe (segments per voiced stretch); POST /ctl/down|up
  fake Attendee 127.0.0.1:18991  — POST /api/v1/bots starts a simulated meeting that streams two participants' public AMI audio to the
                                   callback websocket (Attendee's per-participant format), reconnecting like Attendee if the socket drops.
Scenario = first part of the Meet code: nor (normal), blk (never admitted), idl (people go silent, bot stays), lng (longer meeting),
inv (after 10 s both invitees leave, an uninvited guest stays; the meeting never ends by itself),
nob (nobody answers the request to join: Meet refuses it after FAKE_NOANSWER_S), den (someone declines at once),
lat (people come late: the first request on a link goes unanswered, later ones are admitted)."""
import asyncio, base64, io, json, os, sys, time, uuid, wave
import numpy as np, soundfile as sf, uvicorn, websockets
from fastapi import FastAPI, WebSocket, Request, HTTPException

SR = 16000
if os.environ.get("FAKE_AUDIO"):   # any 16 kHz mono speech WAV of 12 min or more
    AMI, _ = sf.read(os.environ["FAKE_AUDIO"], dtype="int16", start=SR * 300, frames=SR * 400)
else:                               # no file: bursts of noise with silences, enough for the fakes (they only look at loudness)
    _r = np.random.default_rng(1); _t = np.arange(SR * 400)
    AMI = (_r.normal(0, 900, SR * 400) * ((_t // (SR * 2)) % 3 < 2)).astype(np.int16)
DOWN = {"v": False}

def voiced(x, thr=30, min_s=0.6):   # AMI far-field audio: frame mean |x| ~60-120; silence padding is exactly 0
    f = SR // 10; n = len(x) // f
    if n == 0: return []
    loud = np.abs(x[: n * f].reshape(n, f).astype(np.int32)).mean(1) > thr
    out, s = [], None
    for i, l in enumerate(list(loud) + [False]):
        if l and s is None: s = i
        if not l and s is not None:
            if (i - s) / 10 >= min_s: out.append((s / 10, i / 10))
            s = None
    return out

asr = FastAPI()
@asr.post("/ctl/{what}")
async def ctl(what: str): DOWN["v"] = what == "down"; return DOWN
@asr.websocket("/v1/listen")
async def listen(ws: WebSocket):
    if DOWN["v"]: await ws.close(code=1011); return
    await ws.accept(); buf = np.zeros(0, np.int16); sent_upto = 0.0; k = 0
    try:
        while True:
            m = await ws.receive()
            if DOWN["v"]: await ws.close(code=1011); return
            if m.get("bytes"):
                buf = np.concatenate([buf, np.frombuffer(m["bytes"], "<i2")])
                for a, b in voiced(buf):
                    if a >= sent_upto and b < len(buf) / SR - 0.5:
                        k += 1; await ws.send_text(json.dumps({"type": "final", "t0": a, "t1": b, "text": f"live{k}"})); sent_upto = b
            elif m.get("text") and '"close"' in m["text"]:
                await ws.send_text(json.dumps({"type": "done"})); return
            elif m.get("type") == "websocket.disconnect": return
    except Exception:
        return
STATS = {"in_flight": 0, "max_in_flight": 0, "requests": 0}
DELAY = {"s": float(__import__("os").environ.get("FAKE_ASR_DELAY_S", "0.3"))}
@asr.get("/ctl/stats")
async def stats(): return STATS
@asr.post("/ctl/reset")
async def reset(): STATS.update(in_flight=0, max_in_flight=0, requests=0); return STATS
@asr.post("/transcribe")
async def transcribe(request: Request):
    if DOWN["v"]: raise HTTPException(503, "down")
    STATS["in_flight"] += 1; STATS["requests"] += 1; STATS["max_in_flight"] = max(STATS["max_in_flight"], STATS["in_flight"])
    try:
        body = await request.body()
        x, _sr = sf.read(io.BytesIO(body), dtype="int16")      # WAV or MP3, like the real endpoint
        await asyncio.sleep(DELAY["s"] + len(x) / SR * 0.005)    # ~200x real time, like a busy endpoint
        if DOWN["v"]: raise HTTPException(503, "down")
    finally:
        STATS["in_flight"] -= 1
    segs = [{"t0": a, "t1": b, "text": f"final words {i}", "speaker": None} for i, (a, b) in enumerate(voiced(x))]
    return {"segments": segs, "text": " ".join(s["text"] for s in segs), "lid": {"lang": "hindi", "prob": 0.9}}

llm = FastAPI()                                                 # fake vLLM (OpenAI API) for the load test
@llm.get("/v1/models")
async def models(): return {"object": "list", "data": [{"id": "fake-qwen"}]}
@llm.post("/v1/chat/completions")
async def chat(request: Request):
    await asyncio.sleep(0.5)
    content = json.dumps({"summary": [{"point": "The team went through the agenda.", "evidence": "final words 0"}], "decisions": [], "action_items": []})
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}
att = FastAPI(); BOTS: dict = {}
PEOPLE = [("11111111-aaaa-4aaa-8aaa-111111111111", "Asha"), ("22222222-bbbb-4bbb-8bbb-222222222222", "Ravi")]

TRIES: dict = {}
NOANSWER_S = float(os.environ.get("FAKE_NOANSWER_S", "8"))

async def simulate(bid):
    b = BOTS[bid]; scen = b["scenario"]
    await asyncio.sleep(2)
    if scen == "lat":                                         # first request on this link: nobody there yet; later ones get in
        TRIES[b["url"]] = TRIES.get(b["url"], 0) + 1; scen = "nob" if TRIES[b["url"]] == 1 else "nor"
    if scen in ("nob", "den"):                                # Meet answers an unanswered request with 'denied' after ~10 min
        if scen == "nob": await asyncio.sleep(NOANSWER_S)
        if b["state"] == "joining":
            b["bot_events"].append({"type": "could_not_join_meeting", "sub_type": "request_to_join_denied", "created_at": ""}); b["state"] = "fatal_error"
        return
    if scen == "blk": return                                  # Google never lets it in: stays "joining"
    b["state"] = "joined_recording"
    def ev(kind, uuid_, name):
        b["events"].append({"id": f"ev_{len(b['events'])}", "participant_uuid": uuid_, "participant_name": name, "participant_is_host": False,
                            "event_type": kind, "event_data": {}, "timestamp_ms": int(time.time() * 1000)})
    for u, n in PEOPLE: ev("join", u, n)
    if scen == "inv":
        async def people_leave():
            await asyncio.sleep(10 / float(b.get("speed", 2.0)))
            for u, n in PEOPLE: ev("leave", u, n)
            ev("join", "33333333-cccc-4ccc-8ccc-333333333333", "Guest Visitor")
        asyncio.create_task(people_leave())
    total = 60 if scen == "lng" else 30; speed = float(b.get("speed", 2.0)); t0_ms = time.time() * 1000
    talk = total if scen != "idl" else 12
    async def stream():
        sim = 0.0
        while sim < total and b["state"] == "joined_recording":
            try:
                async with websockets.connect(b["cb"], max_size=None, open_timeout=5) as ws:
                    while sim < total and b["state"] == "joined_recording":
                        if sim < talk:
                            who = int(sim // 6) % 2; puid = PEOPLE[who][0]
                            a = int(sim * SR) % (len(AMI) - SR); chunk = AMI[a:a + SR // 10]
                            await ws.send(json.dumps({"trigger": "realtime_audio.per_participant", "bot_id": bid,
                                "data": {"chunk": base64.b64encode(chunk.tobytes()).decode(), "sample_rate": SR, "timestamp_ms": t0_ms + sim * 1000, "participant_uuid": puid}}))
                        sim += 0.1; await asyncio.sleep(0.1 / speed)
            except Exception:
                b["reconnects"] = b.get("reconnects", 0) + 1; await asyncio.sleep(1.0)
        if scen not in ("idl", "inv") and b["state"] == "joined_recording": b["state"] = "ended"
    await stream()

@att.post("/api/v1/bots")
async def create(request: Request):
    d = await request.json(); bid = "bot_" + uuid.uuid4().hex[:12]
    code = d["meeting_url"].rsplit("/", 1)[-1]
    BOTS[bid] = dict(state="joining", scenario=code.split("-")[0], cb=d["websocket_settings"]["per_participant_audio"]["url"], name=d.get("bot_name"),
                     events=[], bot_events=[], url=d["meeting_url"], leave_settings=d.get("automatic_leave_settings"))
    asyncio.create_task(simulate(bid)); return {"id": bid, "state": "joining"}
@att.get("/api/v1/bots/{bid}")
async def get(bid: str): return {"id": bid, "state": BOTS[bid]["state"], "reconnects": BOTS[bid].get("reconnects", 0), "events": BOTS[bid].get("bot_events", [])}
@att.get("/api/v1/bots/{bid}/participants")
async def parts(bid: str): return {"results": [{"uuid": u, "name": n} for u, n in PEOPLE] if BOTS[bid]["state"] != "joining" else []}
@att.get("/api/v1/bots/{bid}/participant_events")
async def pevents(bid: str): return {"next": None, "previous": None, "results": BOTS[bid]["events"]}
@att.post("/api/v1/bots/{bid}/leave")
async def leave(bid: str): BOTS[bid]["state"] = "ended"; BOTS[bid]["left"] = True; return {"ok": True}
@att.get("/debug/{bid}")
async def dbg(bid: str): return BOTS[bid]

async def main():
    s1 = uvicorn.Server(uvicorn.Config(asr, host=os.environ.get("FAKE_HOST", "127.0.0.1"), port=18990, log_level="warning"))
    s2 = uvicorn.Server(uvicorn.Config(att, host=os.environ.get("FAKE_HOST", "127.0.0.1"), port=18991, log_level="warning"))
    s3 = uvicorn.Server(uvicorn.Config(llm, host=os.environ.get("FAKE_HOST", "127.0.0.1"), port=18992, log_level="warning"))
    await asyncio.gather(s1.serve(), s2.serve(), s3.serve())
if __name__ == "__main__":
    asyncio.run(main())
