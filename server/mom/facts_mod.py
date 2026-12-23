"""Fact checks for the minutes, without a model: which numbers (and units) were really said, who can own a task, and which transcript
lines belong to a statement. Speech is English, Hindi and Hinglish, so numbers may be digits or words in either script."""
import re

_ONES = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: (i + 2) * 10 for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_HI = {"एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6, "छे": 6, "सात": 7, "आठ": 8, "नौ": 9, "दस": 10, "ग्यारह": 11, "बारह": 12, "तेरह": 13,
       "चौदह": 14, "पंद्रह": 15, "पन्द्रह": 15, "सोलह": 16, "सत्रह": 17, "अठारह": 18, "उन्नीस": 19, "बीस": 20, "पच्चीस": 25, "तीस": 30, "पैंतीस": 35, "चालीस": 40, "पैंतालीस": 45,
       "पचास": 50, "साठ": 60, "सत्तर": 70, "पचहत्तर": 75, "अस्सी": 80, "नब्बे": 90, "डेढ़": 1.5, "डेढ": 1.5, "ढाई": 2.5, "ek": 1, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5,
       "chhe": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10, "dus": 10, "barah": 12, "pandrah": 15, "bees": 20, "pachees": 25, "tees": 30, "chalis": 40, "pachas": 50, "saath": 60, "dedh": 1.5, "dhai": 2.5, "do": 2}
_AMBIG = {"do", "one", "ek", "एक", "saath", "teen", "das"}      # also ordinary words: they may back a number, but are no number on their own
_MULT = {"hundred": 100, "सौ": 100, "sau": 100}
_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")

def _fmt(v):
    v = round(float(v), 4); return str(int(v)) if v == int(v) else str(v)

def digits(s):
    """numbers written in digits, normalised: '2,000' -> '2000', '14.20' -> '14.2'"""
    out = set()
    for x in _NUM.findall(str(s or "")):
        try: out.add(_fmt(x.replace(",", "")))
        except ValueError: pass
    return out

def words(s, strict=False):
    """numbers said as words: 'two and a half' -> 2.5, 'thirty four' -> 34, 'ढाई' -> 2.5, 'three hundred' -> 300. strict: not the
    ones that are usually ordinary words ('one of us', Hindi 'do')"""
    t = re.sub(r"[-–]", " ", str(s or "").lower()); t = re.sub(r"[^\w\s\u0900-\u097f]", " ", t).split(); out, i = set(), 0
    while i < len(t):
        w = t[i]; v = None; j = i + 1
        if w in _TENS:
            v = _TENS[w]
            if j < len(t) and t[j] in _ONES and 0 < _ONES[t[j]] < 10: v += _ONES[t[j]]; j += 1
        elif w in _ONES: v = _ONES[w]
        elif w in _HI: v = _HI[w]
        if v is None:
            if w in ("half", "aadha", "आधा"): out.add("0.5"); out.add("50")
            if w == "both": out.add("2")
            i += 1; continue
        if j < len(t) and t[j] in _MULT:
            v *= _MULT[t[j]]; j += 1
        if t[j:j + 3] == ["and", "a", "half"]: v += .5; j += 3
        elif j + 1 < len(t) and t[j] == "point" and t[j + 1] in _ONES: v += _ONES[t[j + 1]] / 10; j += 2
        if not (strict and j == i + 1 and w in _AMBIG): out.add(_fmt(v))
        i = j
    return out

def said(s): return digits(s) | words(s)

_UNITS = [("percent", r"%|per ?cent|percentage|प्रतिशत|परसेंट|परसेन्ट"), ("crore", r"\bcr\b|crores?|करोड़|करोड"), ("lakh", r"lakhs?|lacs?|लाख"), ("million", r"millions?|\bmn\b"), ("billion", r"billions?|\bbn\b"),
          ("thousand", r"thousands?|हज़ार|हजार|hazaa?r|k\b"), ("minute", r"minutes?|\bmins?\b|मिनट"), ("hour", r"hours?|\bhrs?\b|घंटे|घंटा|ghante"), ("day", r"days?|दिन|\bdin\b"), ("week", r"weeks?|हफ्ते|हफ़्ते|hafte"),
          ("month", r"months?|महीने|mahine"), ("second", r"seconds?|\bsecs?\b|सेकंड"), ("ms", r"\bms\b|milliseconds?|मिलीसेकंड")]

def units(s):
    """{number: set of units standing right after it}"""
    s = re.sub(r"\band a half\b", ".5", str(s or "").lower()); out = {}
    for w, v in list(_ONES.items()) + list(_TENS.items()): s = re.sub(rf"\b{w}\b(?=[ .-])", str(v), s)
    s = re.sub(r"(\d)\s*\.5", r"\1.5", s); s = re.sub(r"\b([2-9])0[ -]([1-9])\b(?!\d)", r"\1\2", s)
    for w, v in _HI.items():
        if w not in _AMBIG: s = re.sub(rf"(?<!\w){w}(?!\w)", str(v), s)
    for m in _NUM.finditer(s):
        tail = s[m.end(): m.end() + 14].lstrip(" -")
        for name, pat in _UNITS:
            if re.match(pat, tail): out.setdefault(_fmt(m.group(0).replace(",", "")), set()).add(name)
        if re.search(r"(₹|rs\.?|inr)\s*$", s[max(0, m.start() - 4): m.start()]) or re.match(r"(rupees?|rs\b|रुपये|रुपए|रूपये)", tail): out.setdefault(_fmt(m.group(0).replace(",", "")), set()).add("rupee")
    return out

def bad_numbers(text, src):
    """numbers in text that were not said in src, or were said with a different unit (57 rupees written as 57%). [] = fine"""
    us = units(src); have, bad = said(src), []
    for n, u in us.items():                                    # '52k' may be written 52,000
        for name, k in (("thousand", 1e3), ("lakh", 1e5), ("crore", 1e7)):
            if name in u: have.add(_fmt(float(n) * k))
    for n in digits(text) | words(text, strict=True):
        if n not in have: bad.append(n)
    for n, u in units(text).items():
        s = us.get(n)
        if n in have and s and not (u & s) and not (u <= {"rupee"} and s & {"crore", "lakh", "thousand"}): bad.append(f"{n} {'/'.join(sorted(u))}")
    return bad

_STOP = set("the and for with that this from have will are was were been into about over more than they their them what when which then also just only very some most much such has had its not but can per all our you your his her who how after before during now new".split())
def stems(s): return {w[:5] for w in re.findall(r"[a-z]{3,}", str(s or "").lower()) if w not in _STOP}

def find_lines(text, lines, cited=(), k=8, pad=2):
    """the transcript lines a statement is about: the cited ones, those with its numbers and those sharing its words, with their
    neighbours, so that a later correction in the talk is seen too. returns sorted line numbers"""
    nums, st = digits(text) | words(text, strict=True), stems(text); sc = []
    for i, l in enumerate(lines):
        body = l.split(": ", 1)[-1]; a = len(nums & said(body)); b = len(st & stems(l))
        if a or b >= 2: sc.append((a * 3 + b, i))
    pick = {i for i in cited if 0 <= i < len(lines)} | {i for _, i in sorted(sc, key=lambda x: (-x[0], x[1]))[:k]}
    return sorted({j for i in pick for j in range(max(0, i - pad), min(len(lines), i + pad + 1))})

def owner_ok(owner, transcript, people):
    """the owner must be a speaker, or a name that was said"""
    o = str(owner or "").strip().lower()
    if not o or o in ("unassigned", "none", "null", "team", "someone", "speaker"): return False
    if any(o == p.lower() or o.split()[0] == p.lower().split()[0] for p in people if p): return True
    return bool(re.search(rf"(?<!\w){re.escape(o.split()[0])}(?!\w)", transcript.lower()))

_TENT = re.compile(r"\bquot|\bpropos|\bsuggest|\boffer|\bask(s|ed|ing)?\b|\bmight\b|\bmaybe\b|\bguess|\bthinking\b|\bwhat if\b|\bwould like\b|\bwants?\b|\bidea\b|\brequest|शायद|\bshayad\b|बात कर", re.I)
_DONE = re.compile(r"\b(reduc|drop|decreas|increas|adjust|agree|approv|chang|lower|cut|sav|improv|rais|fall|fell|rise|rose|settl|confirm|finali|down from|up from|will be|is now)", re.I)

def overstated(text, lines):
    """a quote, a proposal or a guess written as if it had happened: every line that has the number is tentative, the statement is not"""
    if not _DONE.search(text) or _TENT.search(text): return False
    for n in digits(text):
        src = [l for l in lines if n in said(l.split(": ", 1)[-1])]
        if src and all(_TENT.search(l) for l in src): return True
    return False

def same_task(a, b, owner=""):
    """two wordings of one task of the same person"""
    drop = stems(owner) | {"meeti", "team"}; x, y = stems(a) - drop, stems(b) - drop
    return bool(x and y) and len(x & y) >= max(2, .6 * min(len(x), len(y)))

def not_final(value, label, lines):
    """a key number that was only ever quoted or proposed, with a label that does not say so"""
    ns = digits(value)
    if not ns or _TENT.search(label) or re.search(r"\b(current|today|present|existing|target)", label, re.I): return False
    src = [l for l in lines if ns & said(l.split(": ", 1)[-1])]
    return bool(src) and all(_TENT.search(l) for l in src)

_SELF = re.compile(r"\b(i will|i'll|i shall|i can (do|send|share|check)|let me)\b|मैं .*(ूंग|ूँग|उंग|ऊंग|ऊँग)|\bmain\b.*\w+(unga|ungi)\b", re.I)
def self_owner(line):
    """the speaker of a line in which they take on the work themselves, else None"""
    who, _, body = str(line).partition(": ")
    return who if body and _SELF.search(body) else None
