"""Transcript clean-up applied after the final pass (the ASR output itself is not changed):
- fillers removed (uh, um, hmm, ...) and immediate word repeats collapsed ("the the" -> "the");
- names: words that closely match a meeting participant's name are written as that name ("Mayang" -> "Mayank", "salil" -> "Salil");
- glossary: "twenty two" / "22 agent" -> "Twenty2"."""
import re
from rapidfuzz import fuzz

FILLERS = {"uh", "uhh", "uhhh", "um", "umm", "ummm", "uhm", "hmm", "hmmm", "hm", "mm", "mmm", "er", "erm", "ah", "ahh", "eh",
           "अह", "उह", "उम", "उम्म", "हम्म", "हम्म्"}
PUNCT = ".,!?;:।…\"'()-"
GLOSSARY = [(re.compile(r"\btwenty[\s-]?two\b", re.I), "Twenty2"),
            (re.compile(r"\b22(?=\s+(?:agent|agents|team|platform|voice|ka|ki|ke|wala|wale)\b)", re.I), "Twenty2")]

def _core(tok): return tok.strip(PUNCT).lower()

def name_parts(names):
    parts = {}
    for n in names:
        for w in re.split(r"[\s.()]+", n or ""):
            if len(w) >= 4 and w.isalpha() and w.isascii(): parts[w.lower()] = w
    return parts

def clean(text: str, parts: dict) -> str:
    out = []
    for tok in text.split():
        core = _core(tok)
        if core in FILLERS:
            if out and tok[-1:] in ".?!।" and out[-1][-1:] not in ".?!।": out[-1] = out[-1].rstrip(",;:") + tok[-1]
            continue
        if out and core and _core(out[-1]) == core and len(core) > 1:      # "the the", "I I"
            out[-1] = out[-1].rstrip(PUNCT) + tok[len(tok.rstrip(PUNCT)) :] if tok[-1:] in PUNCT else out[-1]
            continue
        if core.isascii() and core.isalpha() and len(core) >= 4 and parts:
            best = max(parts, key=lambda p: fuzz.ratio(core, p))
            if core != best and best[:2] == core[:2] and fuzz.ratio(core, best) >= 83 or core == best and tok.strip(PUNCT) != parts[best]:
                i = tok.lower().find(core); tok = tok[:i] + parts[best] + tok[i + len(core):]
        out.append(tok)
    s = " ".join(out)
    for rx, rep in GLOSSARY: s = rx.sub(rep, s)
    s = re.sub(r"\s+([,.!?।])", r"\1", s); s = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", s).strip(" ,;:")
    if s and s[0].isascii() and s[0].isalpha(): s = s[0].upper() + s[1:]
    return s
