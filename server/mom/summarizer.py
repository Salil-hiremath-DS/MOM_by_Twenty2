"""Minutes writer (v2 card minutes: grounded notes per ~10-minute part, then one card per meeting): one background thread, one meeting at a time, Qwen3-4B-Instruct-2507 (Apache-2.0, 262k context).
- GPU is shared: the model is loaded for a job and unloaded right after, so M.O.M holds no GPU memory while idle.
- Out of GPU memory: wait and retry (up to MOM_LLM_WAIT_S), the page says it is waiting.
- Grounded output, checked three times: (1) every note must point at transcript lines that carry its words and numbers (code, no model);
  (2) a second pass re-reads those lines and corrects or removes each note (wrong number, wrong person, a suggestion written as a
  decision, something changed later in the meeting); (3) the finished minutes are checked the same way against the transcript, and
  whatever is not backed is replaced by the checked note or left out. Numbers and units are compared by code every time (facts_mod)."""
import json, logging, os, queue, re, threading, time
from . import config as C, db, facts_mod as F

log = logging.getLogger("mom.llm")
LLM_WAIT_S = float(os.environ.get("MOM_LLM_WAIT_S", "600"))      # wait this long for GPU memory, then write the minutes on CPU
SYSTEM = (
    "You write minutes of meeting (MOM) for Shiprocket, an Indian logistics company. The transcript comes from automatic speech "
    "recognition of English, Hindi and Hinglish speech, so it contains recognition errors and broken phrases.\n"
    "Rules:\n"
    "1. Use only what is clearly said. If a phrase does not make sense, skip it. Never guess what garbled words mean.\n"
    "2. A decision is only something the speakers clearly agreed or decided. An action item is only a task someone clearly said "
    "they or another person will do. If there are none, return empty lists.\n"
    "3. Every item needs 'evidence': a short exact quote (3-12 words) copied from the transcript, in its original script.\n"
    "4. Keep it short: the number of summary points must fit the meeting length given below.\n"
    "5. Write the points in clear English. Use speaker names exactly as they appear in the transcript.\n"
    "   Numbers keep their exact value, unit and meaning (rupees are not percent; a target is not a result). When a speaker corrects a "
    "number, date or plan later, write only the final version.\n"
    "6. If a name, product or technical term is garbled or you are not sure what it is, leave that point out instead of writing it.\n"
    "Shiprocket glossary (the recognizer often writes these differently): Twenty2 = Shiprocket's AI voice platform, often heard as "
    "'22', 'twenty two' or 'ट्वेंटी टू'; M.O.M = this meeting-minutes assistant; ASR / STT = speech recognition; TD = turn detection; "
    "endpoint = the deployed speech-recognition service; AWB, NDR, RTO, COD = logistics terms (airway bill, non-delivery report, "
    "return to origin, cash on delivery). Shiprocket products and teams: Fastrr (checkout, Engage, Ads, Studio, Assist), Rocket Express "
    "(pickup aggregation), Quick (hyperlocal delivery with riders), Cargo, International, Omuni (order management), Capital, Atlas, "
    "Twenty2. Prices in Indian meetings are in rupees.\n"
    "Answer with JSON only.")
NOTES_SCHEMA = ('{"topics": [{"topic": "team, product or subject in 1-4 words", "presenter": "speaker name, or null", '
                '"points": [{"text": "one clear English sentence", "line": 12, "evidence": "exact quote from that line"}]}], '
                '"numbers": [{"value": "the number as said, e.g. 2,000 / 52k / 3 crore / 25-50%", "label": "what it measures, max 8 words", '
                '"line": 12, "evidence": "exact quote that contains the number"}], '
                '"decisions": [{"text": "...", "line": 12, "evidence": "..."}], '
                '"action_items": [{"owner": "name or unassigned", "task": "...", "deadline": "as said, or null", "line": 12, "evidence": "..."}]}')
CARD_SCHEMA = ('{"headline": "one sentence", "overview": ["short point", "short point"], '
               '"key_numbers": [{"value": "copied number", "label": "what it measures"}]}')
SECTION_SCHEMA = '{"title": "team or product area in 1-3 words", "area": "what this team covers, max 6 words", "points": ["**Label:** one sentence"]}' 
CARD_SYSTEM = (
    "You turn meeting notes into a one-page minutes card for busy managers at Shiprocket, an Indian logistics company.\n"
    "Rules:\n1. Use only facts that are in the notes. Never add a fact, name, number or task that is not there.\n"
    "2. Copy every number exactly as it appears in the notes.\n"
    "3. One section per presenter or team, in the order they spoke: put everything one presenter covered (several products of the same "
    "team) into that one section, titled with the team or product area. Merge notes that belong together and drop repeats.\n"
    "4. Each point is one short sentence that starts with a bold label of 2-4 words that you choose for that point.\n"
    "5. Plain, specific English. No filler such as 'the team discussed'. Say what was said or decided, with the number when there is one.\n"
    "6. A section title names the team or product (Payments, Checkout, Data platform), never a person.\n"
    "7. If a note is unclear or looks like a recognition error, leave it out rather than guess.\n"
    "Example of a good section (made-up content, for style only):\n"
    '{"title": "Payments", "area": "Checkout and seller payouts", "points": ["**Payout delay:** Seller settlements slip by about 2 days at month end.", '
    '"**Fix:** A new reconciliation job goes live next week.", "**Ask:** Finance to share the list of affected sellers by Friday."]}\n'
    "Answer with JSON only.")
CHUNK_WORDS = int(os.environ.get("MOM_CHUNK_WORDS", "1600"))      # ~10-12 minutes of speech per extraction pass
_q: "queue.Queue[str]" = queue.Queue()
FAIL_ONCE = {"armed": os.environ.get("MOM_TEST_LLM_FAIL_ONCE", "0") == "1"}   # test hook

class Model:
    def __init__(self, device=None):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        self.torch = torch; self.device = device or C.LLM_DEVICE
        if self.device == "cpu": torch.set_num_threads(int(os.environ.get("MOM_LLM_CPU_THREADS", "32")))
        self.tok = AutoTokenizer.from_pretrained(C.LLM_PATH)
        try:
            self.mod = AutoModelForCausalLM.from_pretrained(C.LLM_PATH, dtype=torch.bfloat16).to(self.device).eval()
        except (ValueError, KeyError):                     # multimodal checkpoints (e.g. Gemma 4): text-only use of the image-text class
            from transformers import AutoModelForImageTextToText
            self.mod = AutoModelForImageTextToText.from_pretrained(C.LLM_PATH, dtype=torch.bfloat16).to(self.device).eval()
    def gen(self, prompt, max_new=1500, system=None):
        enc = self.tok.apply_chat_template([{"role": "system", "content": system or SYSTEM}, {"role": "user", "content": prompt}],
                                           add_generation_prompt=True, return_tensors="pt", return_dict=True)
        ids = enc["input_ids"].to(self.device)
        with self.torch.no_grad():
            out = self.mod.generate(input_ids=ids, attention_mask=enc["attention_mask"].to(self.device), max_new_tokens=max_new,
                                    do_sample=False, repetition_penalty=1.05, pad_token_id=self.tok.eos_token_id)
        return self.tok.decode(out[0, ids.shape[1]:], skip_special_tokens=True).strip()
    def tokens(self, text): return len(self.tok(text)["input_ids"])
    def close(self):
        del self.mod; import gc; gc.collect()
        if self.device != "cpu": self.torch.cuda.empty_cache()

def _norm(s): return re.sub(r"[^\w\s]", " ", (s or "").lower()).split()

def grounded(evidence, transcript_norm, cut=88):
    """evidence counts if (almost) all its words appear, in order, in some window of the transcript"""
    from rapidfuzz import fuzz
    ev = " ".join(_norm(evidence))
    if len(ev) < 6: return False
    return fuzz.partial_ratio(ev, transcript_norm) >= cut

def _parse(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m: raise ValueError("no JSON in model output")
    return json.loads(m.group(0))

def _gen_json(model, prompt, max_new, system=None, tries=2):
    last = None
    for _ in range(tries):
        try: return _parse(model.gen(prompt, max_new, system=system))
        except (ValueError, json.JSONDecodeError) as e: last = e
    raise last

def _digits(s):
    """number tokens as digit strings: '2,000' -> '2000', '52 k' -> '52', '25-50%' -> '25','50'"""
    return {x.replace(",", "") for x in re.findall(r"\d[\d,]*(?:\.\d+)?", s or "")}

_STOP = set("the and for with that this from have will are was were been into about over more than they their them what when which then also just only very some most much such".split())
def _latin(s): return {w[:5] for w in re.findall(r"[a-z]{3,}", (s or "").lower()) if w not in _STOP}

def speaker_name(s):
    """'Room (Praful Poddar), speaker 2' -> 'Praful Poddar'"""
    s = str(s or "").strip().rstrip(".")
    m = re.match(r"^room\s*\(([^)]+)\)", s, re.I)
    return (m.group(1) if m else re.sub(r",?\s*speaker\s*\d+$", "", s, flags=re.I)).strip()

def supported(item_text, evidence, line_no, lines, pn, cut=80):
    """grounded if the quote is in the part, or if the cited line (+-1) carries the item's numbers and English words;
    the second path covers Hindi speech, which the model quotes in translation"""
    if grounded(evidence, pn, cut): return True
    try: k = int(line_no)
    except (TypeError, ValueError): return False
    if not 0 <= k < len(lines): return False
    ctx = " ".join(lines[max(0, k - 1): k + 2])
    if F.bad_numbers(item_text, ctx): return False
    lat, cl = _latin(item_text), _latin(ctx)
    return len(lat & cl) >= (2 if len(cl) > 3 else 1)

def indian(n):
    v = float(n)
    if v >= 1e7: x, u = v / 1e7, "crore"
    elif v >= 1e5: x, u = v / 1e5, "lakh"
    else: return f"{v:,.0f}" if v == int(v) else str(n)
    return str(n) if abs(x - round(x, 2)) > 1e-9 else (f"{x:.2f}".rstrip("0").rstrip(".")) + " " + u      # only when nothing is rounded away

def tidy_numbers(s):
    """plain 6+ digit numbers read better as lakh / crore"""
    return re.sub(r"(?<![\d.,])(\d{6,}|\d{1,3}(?:,\d{2,3}){2,})(?![\d.,])", lambda m: m.group(1) if indian(m.group(1).replace(",", ""))[-1].isdigit() else indian(m.group(1).replace(",", "")), str(s or ""))

def _chunks(transcript):
    parts, cur, n = [], [], 0
    for line in transcript.split("\n"):
        w = len(line.split())
        if n + w > CHUNK_WORDS and cur: parts.append("\n".join(cur)); cur, n = [], 0
        cur.append(line); n += w
    if cur: parts.append("\n".join(cur))
    return parts

_PROMISE = re.compile(r"\b(i|we|you|he|she|they)('ll| will| shall)\b|\b(please|can you|could you|will you)\b|\b(send|share|check|follow up|close|finish|prepare|update)\b|"
                      r"\bby (today|tomorrow|tonight|next|this|end|mon|tue|wed|thu|fri|sat|sun|\d)|करूंग|करूँग|करेंगे|कर दूंग|कर दूँग|दे दूंग|भेज|\bkar (dunga|dungi|denge|lenge|lunga|lungi)\b|\bkarunga\b|\bkarungi\b|\bkarenge\b|"
                      r"\b(decided|agreed|final|finali[sz]e|approved|decide)\b|तय|फाइनल", re.I)

_TASK_LINE = re.compile(r"\b(i|we)('ll| will| shall| can)\b|\blet me\b|\bi('m| am) (going to|gonna)\b|\b(please|can you|could you|will you|you need to|you have to)\b|"
                        r"करूंग|करूँग|दूंग|दूँग|लूंग|लूँग|भेजूं|कर दो|कर देना|भेज दो|भेज देना|करना है|\b(kar ?(dunga|dungi|lunga|lungi|unga|ungi|do|dena)|bhej (do|dena|dunga|dungi)|karunga|karungi|dekhta hoon|dekhti hoon)\b", re.I)
TASK_SCHEMA = '{"tasks": [{"line": 12, "is_task": true, "task": "what will be done, one clear English sentence starting with a verb", "owner": "speaker name", "deadline": "as said, or null", "evidence": "exact quote"}]}'

def _promises(model, lines):
    """tasks, asked line by line: a small model overlooks promises when it writes the notes in one go"""
    cand = [i for i, l in enumerate(lines) if len(l.split()) >= 6 and _TASK_LINE.search(l.split(": ", 1)[-1])]; out = []
    for b in range(0, len(cand), 8):
        batch = cand[b:b + 8]; pick = sorted({j for i in batch for j in range(max(0, i - 3), min(len(lines), i + 4))})
        prompt = ("In the numbered lines, find out for each of these lines whether the speaker takes on work after the meeting, or asks a named person who "
                  f"then agrees: {', '.join(f'[{i}]' for i in batch)}.\nNot a task: what happens inside the meeting itself (sharing the screen, letting someone speak, starting, 'let us see'), "
                  "ideas, wishes, offers nobody took up, general statements about the product or customers, and work already done.\nThe owner is the person who does the work: the speaker for 'I will', "
                  "the person asked for 'can you'. Answer for every listed line, with is_task false when it is not one.\n\nLines:\n" + "\n".join(f"[{i}] {lines[i]}" for i in pick) +
                  f"\n\nReturn JSON in exactly this shape:\n{TASK_SCHEMA}")
        try: d = _gen_json(model, prompt, 1200)
        except (ValueError, json.JSONDecodeError): continue
        src = "\n".join(lines[i] for i in pick)
        for x in d.get("tasks") or []:
            if isinstance(x, dict) and x.get("is_task") is True and str(x.get("line")).isdigit() and int(x["line"]) in batch and str(x.get("task") or "").strip() \
               and not F.bad_numbers(f"{x['task']} {x.get('deadline') or ''}", src): out.append(x)
    return out

def _uncovered(notes, lines):
    """lines with a number or a promise that no note mentions, for a second look"""
    text = _notes_text(notes); have = F.said(text); cited = set()
    for x in [p for t in notes["topics"] for p in t["points"]] + notes["decisions"] + notes["action_items"]:
        try: cited.add(int(x.get("line")))
        except (TypeError, ValueError): pass
    out = []
    for i, l in enumerate(lines):
        body = l.split(": ", 1)[-1]
        if len(body.split()) >= 4 and (F.digits(body) - have or (F.words(body, strict=True) - have) or (i not in cited and _PROMISE.search(body))): out.append(i)
    return out

def _notes(model, part, i, n, minutes_long, title):
    """stage 1: grounded notes for one part of the transcript, then a second look at the lines the first pass skipped"""
    keep, dropped = _notes_once(model, part, i, n, minutes_long, title)
    for x in _promises(model, part.split("\n")):
        if not _same(x["task"], [y.get("task") for y in keep["action_items"]]): keep["action_items"].append(x)
    left = _uncovered(keep, part.split("\n"))[:25]
    if left:
        try: more, d2 = _notes_once(model, part, i, n, minutes_long, title, (keep, left))
        except (ValueError, json.JSONDecodeError): return keep, dropped
        dropped += d2
        for t in more["topics"]:
            t["points"] = [p for p in t["points"] if not _same(p["text"], [q["text"] for u in keep["topics"] for q in u["points"]])]
            if t["points"]: keep["topics"].append(t)
        for k, f in (("numbers", lambda x: f"{x['value']} {x.get('label', '')}"), ("decisions", lambda x: x.get("text")), ("action_items", lambda x: x.get("task"))):
            keep[k] += [x for x in more[k] if not _same(f(x), [f(y) for y in keep[k]])]
    return keep, dropped

def _same(a, pool):
    """already noted: the same words and no number of its own"""
    from rapidfuzz import fuzz
    na, wa = F.said(a), " ".join(_norm(a)); return any(na <= F.said(p) and fuzz.token_set_ratio(wa, " ".join(_norm(p))) >= 80 for p in pool)

def _notes_once(model, part, i, n, minutes_long, title, second=None):
    a, b = minutes_long * i / n, minutes_long * (i + 1) / n
    lines = part.split("\n"); numbered = "\n".join(f"[{k}] {l}" for k, l in enumerate(lines))
    prompt = ((f"Meeting title (from the calendar): {title}\n" if title else "") +
              f"Meeting length: about {minutes_long:.0f} minutes. This is part {i + 1} of {n} (about minute {a:.0f} to {b:.0f}).\n"
              "Write notes for this part: who presented which team, product or subject, the concrete updates, every number with what "
              "it measures, decisions and tasks. Up to 12 points. Skip small talk, setup chatter and anything garbled. Leave out a number "
              "whose unit makes no sense here (for example a foreign currency). For every item give the [line] number it comes from.\n\n"
              f"Transcript part (one numbered line per speaker turn):\n{numbered}\n\nReturn JSON in exactly this shape:\n{NOTES_SCHEMA}")
    if second:
        prompt = (f"Notes were already written from this part of a meeting:\n{_notes_text(second[0])}\n\nLook again at these lines, which the notes may have missed: "
                  + ", ".join(f"[{k}]" for k in second[1]) + ".\nAdd ONLY what is missing and matters: concrete updates and numbers, decisions, and tasks someone took on. "
                  "Do not repeat the notes above. Skip lines that are small talk, garbled, questions without an answer, or later corrected. Empty lists are fine.\n\n"
                  f"Transcript part (one numbered line per speaker turn):\n{numbered}\n\nReturn JSON in exactly this shape:\n{NOTES_SCHEMA}")
    d = _gen_json(model, prompt, 1800)
    pn = " ".join(_norm(part)); keep = {"topics": [], "numbers": [], "decisions": [], "action_items": []}; dropped = 0
    for t in d.get("topics") or []:
        if not isinstance(t, dict): continue
        pts = [p for p in (t.get("points") or []) if isinstance(p, dict) and not F.bad_numbers(p.get("text"), part)
               and supported(p.get("text"), p.get("evidence", ""), p.get("line"), lines, pn)]
        dropped += len(t.get("points") or []) - len(pts)
        if pts: keep["topics"].append({"topic": str(t.get("topic") or "General")[:60], "presenter": speaker_name(t.get("presenter")) or None, "points": pts})
    for x in d.get("numbers") or []:
        ok = isinstance(x, dict) and bool(F.said(x.get("value"))) and not F.bad_numbers(f"{x.get('value')} {x.get('label', '')}", part) and \
             supported(f"{x.get('value')} {x.get('label', '')}", x.get("evidence", ""), x.get("line"), lines, pn)
        keep["numbers"].append(x) if ok else None; dropped += not ok
    for key in ("decisions", "action_items"):
        for x in d.get(key) or []:
            ok = isinstance(x, dict) and not F.bad_numbers(f"{x.get('text') or x.get('task', '')} {x.get('deadline') or ''}", part) and \
                 supported(x.get("text") or x.get("task", ""), x.get("evidence", ""), x.get("line"), lines, pn, 85)
            keep[key].append(x) if ok else None; dropped += not ok
    return keep, dropped

# ---------- second and third check: re-read the transcript lines behind every statement ----------
CHECK_SYSTEM = (
    "You are a strict fact checker for minutes of meeting. You get transcript lines (automatic speech recognition of English, Hindi and "
    "Hinglish) and statements written from them. Judge each statement ONLY by the lines. Check, one by one:\n"
    "- every number, its unit and what it measures (result or target, this week or last week, which product)\n"
    "- who said it, who owns the task, and the deadline\n"
    "- certainty: a question, a guess, an idea or something put off is not a fact, not a decision and not a task\n"
    "- a price somebody quoted, or something we will ask for, has not happened yet: 'the vendor quoted 6' is not 'the cost fell to 6'\n"
    "- later lines that correct or reject it: only the final version counts\n"
    "- a 'decision' needs the speakers to have agreed on it or settled it. A status update, a target already in place or a rejected idea is not a decision "
    "(a clear 'we will not do X' is)\n"
    "- a 'task' needs a named person who accepted it or was asked to do it; otherwise its owner is 'unassigned'. A task already finished is not a task\n"
    "Verdict 'ok' when everything in the statement is right. Verdict 'fix' when a small change makes it right: give the whole corrected statement. "
    "Verdict 'drop' when the lines do not support it or it makes no sense. Do not drop a statement only because it is translated, shortened or rounded in wording. "
    "Answer with JSON only.")
CHECK_SCHEMA = '{"checks": [{"id": 1, "lines_say": "what the lines really say, max 20 words", "verdict": "ok | fix | drop", "text": "corrected statement, only for fix", "owner": "only for tasks", "deadline": "only for tasks, or null"}]}'
CHECK_BATCH = 8

def _check(model, items, lines, why):
    """fact check with a second vote: a statement is only removed when it also fails when asked about alone"""
    out = _check_once(model, items, lines, why)
    for i, y in enumerate(out):
        if y is None and not F.bad_numbers(items[i]["text"], "\n".join(lines[j] for j in F.find_lines(items[i]["text"], lines, items[i].get("cited") or ()))):
            out[i] = _check_once(model, [items[i]], lines, why)[0]
    return out

def _check_once(model, items, lines, why):
    """items: {"kind": fact|number|decision|task, "text", "owner"?, "deadline"?, "cited"?: [line numbers]}; returns the same list with None for what is dropped"""
    out = []
    for b in range(0, len(items), CHECK_BATCH):
        batch = items[b:b + CHECK_BATCH]; pick = set()
        for x in batch: pick |= set(F.find_lines(x["text"], lines, x.get("cited") or (), k=6, pad=3 if x["kind"] in ("decision", "task") else 2))
        shown = "\n".join(f"[{i}] {lines[i]}" for i in sorted(pick))
        stm = "\n".join(f"{n + 1}. ({x['kind']}) {x['text']}" + (f" | owner: {x.get('owner') or 'unassigned'} | deadline: {x.get('deadline') or 'none'}" if x["kind"] == "task" else "") for n, x in enumerate(batch))
        got = {}
        try:
            d = _gen_json(model, f"{why}\n\nTranscript lines (some lines in between are left out):\n{shown}\n\nStatements to check:\n{stm}\n\n"
                                 f"Return one entry per statement, JSON in exactly this shape:\n{CHECK_SCHEMA}", 1600, system=CHECK_SYSTEM)
            got = {int(c["id"]): c for c in d.get("checks") or [] if isinstance(c, dict) and str(c.get("id")).isdigit()}
        except (ValueError, json.JSONDecodeError):
            log.warning("fact check: no usable answer for %d statements", len(batch))
        src = "\n".join(lines[i] for i in sorted(pick)); people = {speaker_name(l.split(": ", 1)[0]) for l in lines if ": " in l}
        for n, x in enumerate(batch):
            c = got.get(n + 1) or {}; v = str(c.get("verdict") or "").strip().lower(); y = dict(x)
            if v == "drop" or (not c and x["kind"] in ("decision", "task")): out.append(None); continue       # an unchecked decision or task is not published
            if v == "fix" and str(c.get("text") or "").strip():
                t = re.sub(r"\s*\|\s*(owner|deadline):.*$", "", str(c["text"]).strip())
                if not F.bad_numbers(t, src): y["text"] = t
                else: out.append(None); continue
            if x["kind"] == "task":
                if c.get("owner"): y["owner"] = speaker_name(c["owner"])
                if v == "fix" and "deadline" in c: y["deadline"] = c["deadline"]
                own = [F.self_owner(lines[i]) for i in x.get("cited") or () if 0 <= i < len(lines)]
                named = next((p for p in sorted(people, key=len, reverse=True) if p and re.match(rf"{re.escape(p)}\s+(will|to)\b", y["text"])), None)
                if own and own[0]: y["owner"] = speaker_name(own[0])                  # "I will ...": the speaker of that line, not the model's guess
                elif named: y["owner"] = named
                if not F.owner_ok(y.get("owner"), "\n".join(lines), people): y["owner"] = "unassigned"
                if y.get("deadline") and F.bad_numbers(str(y["deadline"]), src): y["deadline"] = None
            out.append(None if F.bad_numbers(y["text"], src) else y)
    return out

def _check_notes(model, notes, part):
    """second check, on the notes of one part"""
    lines = part.split("\n"); items, put = [], []
    def add(kind, text, x, owner=None, deadline=None):
        try: cited = [int(x.get("line"))]
        except (TypeError, ValueError): cited = []
        items.append({"kind": kind, "text": str(text), "cited": cited, "owner": owner, "deadline": deadline}); put.append((kind, x))
    for t in notes["topics"]:
        for p in t["points"]: add("fact", p["text"], p)
    for x in notes["numbers"]: add("number", f"{x['value']}: {x.get('label', '')}", x)
    for x in notes["decisions"]: add("decision", x.get("text"), x)
    for x in notes["action_items"]: add("task", x.get("task"), x, speaker_name(x.get("owner")), x.get("deadline"))
    dropped = 0
    for (kind, x), y in zip(put, _check(model, items, lines, "These statements are notes from one part of a meeting.")):
        if y is None: x["_drop"] = True; dropped += 1; continue
        if kind == "fact" or kind == "decision": x["text"] = y["text"]
        elif kind == "number":
            v, _, lb = y["text"].partition(":")
            if F.said(v) and lb.strip(): x["value"], x["label"] = v.strip(), lb.strip()
        else: x["task"], x["owner"], x["deadline"] = y["text"], y.get("owner"), y.get("deadline")
    live = lambda a: [x for x in a if not x.get("_drop")]
    return {"topics": [{**t, "points": live(t["points"])} for t in notes["topics"] if live(t["points"])],
            "numbers": live(notes["numbers"]), "decisions": live(notes["decisions"]), "action_items": live(notes["action_items"])}, dropped

def _check_card(model, card, notes, lines):
    """third check, on the finished minutes against the whole transcript; the model reads them fresh, without the notes"""
    items, put = [], []
    def add(kind, text, back, **kw): items.append({"kind": kind, "text": str(text), **kw}); put.append(back)
    if card["headline"]: add("fact", card["headline"], ("headline", None, None))
    for i, x in enumerate(card["overview"]): add("fact", x, ("overview", i, None))
    for i, x in enumerate(card["key_numbers"]): add("number", f"{x['value']}: {x.get('label', '')}", ("key_numbers", i, None))
    for i, s in enumerate(card["sections"]):
        for j, p in enumerate(s["points"]): add("fact", p, ("sections", i, j))
    for i, x in enumerate(card["decisions"]): add("decision", x, ("decisions", i, None))
    for i, x in enumerate(card["action_items"]): add("task", x.get("task"), ("action_items", i, None), owner=x.get("owner"), deadline=x.get("deadline"))
    new = {"headline": "", "overview": [], "key_numbers": [], "sections": [{**s, "points": []} for s in card["sections"]], "decisions": [], "action_items": []}; dropped = 0
    for (where, i, j), y in zip(put, _check(model, items, lines, "These statements are the finished minutes of a whole meeting. This is the last check before people read them.")):
        if y is None: dropped += 1; continue
        t = y["text"]
        if where in ("headline", "overview", "sections", "decisions") and F.overstated(t, lines): dropped += 1; continue      # the checked notes below fill the gap
        if where == "headline": new["headline"] = t
        elif where == "key_numbers":
            v, _, lb = t.partition(":")
            if F.said(v) and lb.strip() and len(v) <= 24: new["key_numbers"].append({"value": v.strip(), "label": lb.strip() + (" (quoted or proposed, not final)" if F.not_final(v, lb, lines) else "")})
        elif where == "sections":
            old = re.match(r"\*\*[^*]+\*\*", card["sections"][i]["points"][j]); new["sections"][i]["points"].append(t if t.startswith("**") or not old else f"{old.group(0)} {t}")
        elif where == "action_items":
            o = str(y.get("owner") or ""); t = re.sub(rf"^{re.escape(o)}\s+(will|to)\s+", "", t) if o else t; t = t[:1].upper() + t[1:]
            if y.get("deadline") and str(y["deadline"]).lower() in t.lower(): y["deadline"] = None                # already in the sentence
            new[where].append({"owner": y.get("owner"), "task": t, "deadline": y.get("deadline")})
        else: new[where].append(t)
    text = "\n".join([new["headline"]] + new["overview"] + new["decisions"] + [f"{x['value']} {x['label']}" for x in new["key_numbers"]] + [p for s in new["sections"] for p in s["points"]] + [str(x["task"]) for x in new["action_items"]])
    for i, s in enumerate(card["sections"]):                       # checked notes whose numbers the short version lost
        for t in notes["topics"]:
            if (t.get("presenter") or "Other") != s.get("who"): continue
            for p in t["points"]:
                lost = F.digits(p["text"]) - F.said(text)
                if lost and len(new["sections"][i]["points"]) < 7 and not _odd(p["text"]): new["sections"][i]["points"].append(p["text"]); text += "\n" + p["text"]
    new["sections"] = [s for s in new["sections"] if s["points"]]
    for x in new["action_items"]:                                  # the owner was settled on the notes, from the line itself
        z = next((z for z in notes["action_items"] if F.same_task(z["task"], x["task"], z.get("owner") or "")), None)
        if z and z.get("owner") and z["owner"] != "unassigned": x["owner"] = z["owner"]
    for z in notes["action_items"]:                                # a checked task never gets lost in the short version
        if len(new["action_items"]) < 12 and not any(F.same_task(z["task"], x["task"], z.get("owner") or "") for x in new["action_items"]):
            o = z.get("owner") or "unassigned"; t = re.sub(rf"^{re.escape(o)}\s+(will|to)\s+", "", str(z["task"])); d = z.get("deadline")
            new["action_items"].append({"owner": o, "task": t[:1].upper() + t[1:], "deadline": None if d and str(d).lower() in t.lower() else d})
    acts = []                                                      # one task, one line: keep the most complete wording
    for x in new["action_items"]:
        k = next((i for i, z in enumerate(acts) if z["owner"] == x["owner"] and F.same_task(z["task"], x["task"], x["owner"])), None)
        if k is None: acts.append(x)
        else: acts[k] = {**max((acts[k], x), key=lambda z: len(F.stems(z["task"]) - F.stems(z["owner"]))), "deadline": acts[k]["deadline"] or x["deadline"]}
    new["action_items"] = acts
    if not new["overview"]: new["overview"] = [p["text"] for t in notes["topics"] for p in t["points"]][:3]
    return new, dropped

def _notes_text(notes):
    L = []; order = []
    for t in notes["topics"]:
        if t.get("presenter") not in order: order.append(t.get("presenter"))
    for t in sorted(notes["topics"], key=lambda t: order.index(t.get("presenter"))):
        L.append(f"Topic: {t['topic']}" + (f" (presented by {t['presenter']})" if t.get("presenter") else ""))
        L += [f"- {p['text']}" for p in t["points"]]
    if notes["numbers"]: L += ["Numbers:"] + [f"- {x['value']}: {x.get('label', '')}" for x in notes["numbers"]]
    if notes["decisions"]: L += ["Decisions:"] + [f"- {x['text']}" for x in notes["decisions"]]
    if notes["action_items"]:
        L += ["Action items:"] + [f"- {x.get('owner') or 'unassigned'}: {x.get('task', '')}" + (f" (by {x['deadline']})" if x.get("deadline") not in (None, "", "null") else "") for x in notes["action_items"]]
    return "\n".join(L)

def _similar(a, pool):
    from rapidfuzz import fuzz
    a = " ".join(_norm(a)); return any(fuzz.token_set_ratio(a, " ".join(_norm(p))) >= 70 for p in pool)

def _dedupe(items, key):
    from rapidfuzz import fuzz
    out = []
    for x in items:
        t = " ".join(_norm(key(x)))
        nums = F.said(key(x))
        if t and not any(fuzz.token_set_ratio(t, " ".join(_norm(key(y)))) >= 80 and nums <= F.said(key(y)) for y in out): out.append(x)
    return out

def _odd(s): return bool(re.search(r"\b(pesos?|yen|euros?)\b", str(s or ""), re.I))   # ASR noise in Indian meetings

def _sections(model, notes, n_sec):
    """one section per presenter (in speaking order); the model only words the section from that presenter's own notes"""
    groups, order = {}, []
    for t in notes["topics"]:
        p = t.get("presenter") or "Other"
        if p not in groups: groups[p] = []; order.append(p)
        groups[p] += [x for x in t["points"] if not _odd(x.get("text"))]
    keep = [p for p in order if len(groups[p]) >= 2 or any(F.digits(x["text"]) for x in groups[p])] or order
    keep = sorted(sorted(keep, key=lambda p: -len(groups[p]))[:n_sec], key=order.index)
    out = []
    for p in keep:
        pts = _dedupe(groups[p], lambda x: x["text"]); text = "\n".join(f"- {x['text']}" for x in pts)
        topics = sorted({t["topic"] for t in notes["topics"] if (t.get("presenter") or "Other") == p})
        prompt = (f"Presenter: {p}. Topics they covered: {', '.join(topics)}.\nNotes:\n{text}\n\n"
                  "Write this presenter's section of the minutes card: a title naming their team or product area, a short description "
                  "of the area, and 2-5 points (merge repeats, keep the most important). Use only these notes; copy numbers exactly.\n"
                  f"Return JSON in exactly this shape:\n{SECTION_SCHEMA}")
        try:
            d = _gen_json(model, prompt, 700, system=CARD_SYSTEM)
            ps = [x for x in (d.get("points") or []) if isinstance(x, str) and not F.bad_numbers(x, text) and not _odd(x)][:5]
            title, area = str(d.get("title") or topics[0])[:40], str(d.get("area") or "")[:60]
            if speaker_name(title).lower() == str(p).lower(): title = topics[0][:40]      # a section is a team, not a person
        except (ValueError, json.JSONDecodeError):
            ps, title, area = [], topics[0], ""
        if not ps: ps = [x["text"] for x in pts[:5]]
        out.append({"title": title, "subtitle": " · ".join(x for x in (area, p if p != "Other" else "") if x), "points": ps, "who": p})
    return out

def _card(model, notes, minutes_long, title):
    """stage 2: sections per presenter, then headline / overview / key numbers; decisions and tasks come straight from the
    grounded notes (deduplicated), so the second pass cannot invent any"""
    n_sec = 2 if minutes_long < 8 else min(6, max(3, round(minutes_long / 12)))
    notes = {**notes, "numbers": [x for x in notes["numbers"] if not (_odd(x.get("label")) or _odd(x.get("evidence")))]}
    text = _notes_text(notes)
    out = {"headline": "", "overview": [], "key_numbers": [], "sections": _sections(model, notes, n_sec),
           "decisions": [x["text"] for x in _dedupe(notes["decisions"], lambda x: x["text"])][:6],
           "action_items": _dedupe(notes["action_items"], lambda x: x.get("task", ""))[:8]}
    prompt = ((f"Meeting title: {title}\n" if title else "") + f"Meeting length: about {minutes_long:.0f} minutes.\n"
              "Write the top of the minutes card from these notes: a headline (one sentence, max 25 words: what the meeting covered and "
              "the main outcome, naming the teams), an overview of 2-3 short points, and up to 4 key numbers (the most important business "
              "numbers only: scale, growth, targets, money; value copied exactly, label max 8 words).\n\n"
              f"Notes:\n{text}\n\nReturn JSON in exactly this shape:\n{CARD_SCHEMA}")
    try:
        d = _gen_json(model, prompt, 700, system=CARD_SYSTEM)
        ok = lambda x: not F.bad_numbers(x, text) and not _odd(x)
        out["headline"] = str(d.get("headline") or "").strip() if ok(d.get("headline")) else ""
        out["overview"] = [str(x) for x in (d.get("overview") or []) if isinstance(x, str) and ok(x)][:3]
        out["key_numbers"] = [x for x in (d.get("key_numbers") or []) if isinstance(x, dict) and x.get("value") and F.said(x["value"])
                              and ok(f"{x['value']} {x.get('label', '')}")][:4]
    except (ValueError, json.JSONDecodeError):
        pass
    return out

def _fallback_card(notes):
    """stage 2 failed: show the grounded notes as they are"""
    return {"headline": "", "overview": [], "key_numbers": [{"value": x["value"], "label": x.get("label", "")} for x in notes["numbers"][:4]],
            "sections": [{"title": t["topic"], "subtitle": t.get("presenter") or "", "points": [p["text"] for p in t["points"]][:5]} for t in notes["topics"][:5]],
            "decisions": [x["text"] for x in notes["decisions"]],
            "action_items": [{"owner": x.get("owner"), "task": x.get("task", ""), "deadline": x.get("deadline")} for x in notes["action_items"]]}

def render(d, note=None):
    """markdown the minutes page and add-on read: ## Headline / ## Key numbers / ## Team: ... are new (card layout);
    ## Summary / ## Decisions / ## Action items keep the old format, so older readers still work"""
    one = lambda s: tidy_numbers(re.sub(r"\s+", " ", str(s or "")).strip())
    out = []
    if d.get("headline"): out += ["## Headline", one(d["headline"]), ""]
    if d.get("key_numbers"): out += ["## Key numbers"] + [f"- {one(x['value'])} | {one(x.get('label'))}" for x in d["key_numbers"]] + [""]
    for s in d.get("sections") or []:
        sub = re.sub(r"room\s*\(([^)]+)\)(,?\s*speaker\s*\d+)?\.?", r"\1", one(s.get("subtitle")), flags=re.I)
        out += [f"## Team: {one(s['title'])}" + (f" | {sub}" if sub else "")] + [f"- {one(p)}" for p in s["points"]] + [""]
    summ = d.get("overview") or ([] if d.get("sections") else d.get("summary_points") or [])
    out += ["## Summary"] + ([f"- {one(p)}" for p in summ] or (["- See the sections above."] if d.get("sections") else ["- Nothing substantive could be made out from the transcript."]))
    out += ["", "## Decisions"] + ([f"- {one(x)}" for x in d.get("decisions") or []] or ["None"])
    acts = []
    for a in d.get("action_items") or []:
        dl = re.sub(r"^(by\s+)+", "", str(a.get("deadline") or "").strip(), flags=re.I)
        own = speaker_name(one(a.get('owner'))) or 'unassigned'
        if own != 'unassigned' and re.search(r"\bwith\s+" + re.escape(own.split()[0]), one(a.get('task')), re.I): own = 'unassigned'   # "X: meet with X"
        acts.append(f"- {own}: {one(a.get('task'))}" + (f" (by {one(dl)})" if dl and str(dl).lower() not in ("null", "none", "") else ""))
    out += ["", "## Action items"] + (acts or ["None"])
    if note: out += ["", f"_{note}_"]
    return "\n".join(out)

def write_minutes(model, transcript: str, minutes_long: float, title: str = None) -> str:
    if FAIL_ONCE["armed"]:
        FAIL_ONCE["armed"] = False; raise RuntimeError("test: injected summarizer failure")
    parts = _chunks(transcript); notes = {"topics": [], "numbers": [], "decisions": [], "action_items": []}; dropped = 0
    for i, part in enumerate(parts):
        try:
            nt, dr = _notes(model, part, i, len(parts), minutes_long, title)
            nt, d2 = _check_notes(model, nt, part); dr += d2
        except (ValueError, json.JSONDecodeError):
            dropped += 1; continue
        dropped += dr
        for k in notes: notes[k] += nt[k]
    if not (notes["topics"] or notes["numbers"] or notes["decisions"] or notes["action_items"]):
        return render({}, "Some parts of the recording were unclear and were left out." if dropped else None)
    card = _card(model, notes, minutes_long, title)
    if not (card["sections"] or card["overview"]): card = _fallback_card(notes)
    card, _ = _check_card(model, card, notes, transcript.split("\n"))
    note = "Checked against the transcript. Statements it did not clearly back were left out." if dropped else None
    return render(card, note)

# ---------------- remote model: vLLM on a GPU (many meetings at once) ----------------
LLM_URL = os.environ.get("MOM_LLM_URL", "http://127.0.0.1:8981/v1").rstrip("/")   # OpenAI-compatible base URL (ends in /v1)
LLM_MODEL = os.environ.get("MOM_LLM_MODEL", "")                     # model id on the endpoint; empty = the first one it lists
LLM_KEY_FILE = os.environ.get("MOM_LLM_API_KEY_FILE", "")           # optional bearer key, read from a file, never logged
LLM_TIMEOUT_S = float(os.environ.get("MOM_LLM_TIMEOUT_S", "900"))
LLM_REP_PEN = os.environ.get("MOM_LLM_REPETITION_PENALTY", "1.0")   # vLLM extra; set empty for endpoints that reject it
LOCAL_FALLBACK = os.environ.get("MOM_LLM_LOCAL_FALLBACK", "1") == "1"   # 0 in the container: no model inside, endpoint only
NO_ENDPOINT = "Minutes could not be generated yet: the minutes model is not reachable. The transcript is complete; M.O.M retries automatically."

def _llm_headers():
    k = os.environ.get("MOM_LLM_API_KEY", "").strip() or (open(LLM_KEY_FILE).read().strip() if LLM_KEY_FILE and os.path.isfile(LLM_KEY_FILE) else "")
    return {"Authorization": "Bearer " + k} if k else {}
LLM_WORKERS = int(os.environ.get("MOM_LLM_WORKERS", "6"))           # meetings summarised at once when vLLM is up
LOCAL_LOCK = threading.Lock()                                         # at most one in-process model (GPU or CPU) at a time
_remote = {"ok": False, "checked": 0.0, "model": None}
_tok = {"t": None}

def remote_ok():
    if time.time() - _remote["checked"] < 20: return _remote["ok"]
    import httpx
    try:
        r = httpx.get(f"{LLM_URL}/models", timeout=5, headers=_llm_headers()); ids = [x["id"] for x in r.json()["data"]]
        _remote.update(ok=r.status_code == 200 and bool(ids) and (not LLM_MODEL or LLM_MODEL in ids), model=LLM_MODEL or (ids[0] if ids else None))
    except Exception:
        _remote.update(ok=False)
    _remote["checked"] = time.time(); return _remote["ok"]

class RemoteModel:
    def tokens(self, text):
        # local tokenizer if the model folder is there; else the endpoint's /tokenize (vLLM); else a careful guess (2 characters per token)
        if _tok["t"] is None and os.path.isdir(C.LLM_PATH):
            try:
                from transformers import AutoTokenizer
                _tok["t"] = AutoTokenizer.from_pretrained(C.LLM_PATH)
            except Exception as e: log.warning("tokenizer: %s", type(e).__name__)
        if _tok["t"] is not None: return len(_tok["t"](text)["input_ids"])
        if not _tok.get("no_api"):
            import httpx
            try:
                r = httpx.post(LLM_URL.removesuffix("/v1") + "/tokenize", json={"model": _remote["model"], "prompt": text}, headers=_llm_headers(), timeout=60)
                r.raise_for_status(); return int(r.json()["count"])
            except Exception: _tok["no_api"] = True
        return len(text) // 2 + 1
    def gen(self, prompt, max_new=1500, system=None):
        import httpx
        r = httpx.post(f"{LLM_URL}/chat/completions", timeout=LLM_TIMEOUT_S, headers=_llm_headers(), json={
            "model": _remote["model"], "messages": [{"role": "system", "content": system or SYSTEM}, {"role": "user", "content": prompt}],
            "temperature": 0, "max_tokens": max_new, "response_format": {"type": "json_object"},
            **({"repetition_penalty": float(LLM_REP_PEN)} if LLM_REP_PEN else {})})
        r.raise_for_status(); return r.json()["choices"][0]["message"]["content"].strip()
    def close(self): pass

def _finish(mid, summary, model_name, attempt):
    db.update(mid, summary=summary, summary_model=model_name, state="done", error=None, note=None)
    from . import export; export.write(mid)
    db.event(mid, "summary_ok", f"{model_name} attempt {attempt}")

def _job(mid):
    m = db.get(mid)
    if not m: return
    text = m.get("transcript") or ""
    if not text.strip():
        db.update(mid, summary="No speech was captured in this meeting.", summary_model="none", state="done"); return
    minutes_long = max(1.0, ((m.get("ended") or time.time()) - (m.get("started") or m.get("created") or time.time())) / 60)
    if remote_ok():
        for attempt in (1, 2, 3):
            try:
                _finish(mid, write_minutes(RemoteModel(), text, minutes_long, m.get("title")), os.path.basename(str(_remote["model"] or C.LLM_PATH)) + "/remote", attempt); return
            except Exception as e:
                log.warning("summary %s (vllm) attempt %d: %s", mid, attempt, type(e).__name__); db.event(mid, "summary_error", "vllm " + type(e).__name__)
                _remote["checked"] = 0
                if not remote_ok(): break
                time.sleep(3 * attempt)
    if not LOCAL_FALLBACK:
        db.update(mid, state="done", error=NO_ENDPOINT, note=None); db.event(mid, "summary_error", "endpoint not reachable"); return
    with LOCAL_LOCK:
        _local_job(mid, m, text, minutes_long)

def _worker():
    while True:
        mid = _q.get()
        try:
            _job(mid)
        except Exception:
            log.exception("summary %s", mid)
            db.update(mid, state="done", error="Minutes could not be generated; the transcript is complete. Use Re-summarize.")

# ---------------- local model: one meeting at a time (fallback) ----------------
def _local_job(mid, m, text, minutes_long):
    t_start = time.time(); attempt = 0; ok = False; model = None; device = None
    if True:
        try:                                                  # shared GPU already full: do not wait, write the minutes on CPU
            import torch
            if C.LLM_DEVICE != "cpu":
                free, _ = torch.cuda.mem_get_info(torch.device(C.LLM_DEVICE))
                if free < 10 * 1024 ** 3:
                    device = "cpu"; db.event(mid, "summary_cpu", f"gpu free {free / 1024 ** 3:.1f} GB")
                    db.update(mid, note="GPU is busy: writing the minutes on CPU, this can take a few minutes.")
        except Exception:
            pass
        while not ok:
            attempt += 1
            try:
                model = model or Model(device)
                s = write_minutes(model, text, minutes_long, m.get("title"))
                _finish(mid, s, os.path.basename(C.LLM_PATH) + ("/cpu" if device == "cpu" else ""), attempt); ok = True
            except Exception as e:
                oom = "OutOfMemory" in type(e).__name__ or "out of memory" in str(e).lower()
                log.warning("summary %s attempt %d: %s", mid, attempt, type(e).__name__); db.event(mid, "summary_error", type(e).__name__)
                if model: model.close(); model = None
                try:
                    import torch; torch.cuda.empty_cache()
                except Exception: pass
                waited = time.time() - t_start
                if oom and waited < LLM_WAIT_S and not remote_ok():
                    db.update(mid, note="Waiting for GPU memory to write the minutes; the transcript is ready.")
                    time.sleep(60); continue
                if oom and device != "cpu":                  # GPU stayed full: write the minutes on CPU (slower, always available)
                    device = "cpu"; db.event(mid, "summary_cpu_fallback", f"after {waited:.0f}s")
                    db.update(mid, note="GPU is busy: writing the minutes on CPU, this can take a few minutes.")
                    continue
                if not oom and attempt < 3:
                    time.sleep(3 * attempt); continue
                if device != "cpu":                          # GPU path keeps failing (e.g. no driver): write the minutes on CPU
                    device = "cpu"; attempt = 0; db.event(mid, "summary_cpu_fallback", type(e).__name__)
                    db.update(mid, note="Writing the minutes on CPU, this can take a few minutes.")
                    continue
                db.update(mid, state="done", error="Minutes could not be generated; the transcript is complete. Use Re-summarize."); break
        if model: model.close()                              # keep the shared GPU free while idle

def submit(mid):
    db.update(mid, state="summarizing"); _q.put(mid)

AUTO_RESUM_S = float(os.environ.get("MOM_AUTO_RESUMMARY_S", "600"))   # look for failed minutes this often
AUTO_RESUM_MAX = int(os.environ.get("MOM_AUTO_RESUMMARY_MAX", "5"))     # automatic retries per meeting, then only the button

def _auto_resummarize():
    """Minutes that failed are written again automatically (transcript present, no summary), at most AUTO_RESUM_MAX times."""
    time.sleep(60)
    while True:
        try:
            for mid in db.summary_failed(AUTO_RESUM_S, AUTO_RESUM_MAX):
                db.event(mid, "auto_resummary", "")
                db.update(mid, error=None, note="Writing the minutes again automatically.")
                submit(mid); log.info("auto re-summarize %s", mid)
        except Exception as e:
            log.warning("auto re-summarize: %s", type(e).__name__)
        time.sleep(AUTO_RESUM_S)

def start():
    for i in range(max(1, LLM_WORKERS)):                 # vLLM down: only one of them runs a local model at a time (LOCAL_LOCK)
        threading.Thread(target=_worker, daemon=True, name=f"minutes{i}").start()
    threading.Thread(target=_auto_resummarize, daemon=True, name="auto-resummary").start()

def health():
    return {"queue": _q.qsize(), "vllm": _remote["ok"], "workers": LLM_WORKERS}       # cached: /health never waits on vLLM
