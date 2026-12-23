"""M.O.M's face, built from the free "hello face" Lottie animation by Klajdi (LottieFiles, Lottie Simple License: free for
commercial use, modification allowed, no attribution required), drawn in Twenty2 ink #0F0F10 on #FAFAFA with the Twenty2 wordmark.

bot_face.mp4 timeline (Attendee loops it as the bot's camera):
  hello (dot grows into a smiley) -> calm smiley ~5 min (blinks, pulsing "taking notes" dot) -> wink + smirk ->
  calm ~5 min -> smiley shrinks back to a dot -> loop restarts with the hello. So something happens every ~5 min.
Also writes bot_tile.png (still smiley); the side-panel pictures mom_face.png + hero_{ready,live,done,oops}.png come from face_vec.py (^_^).
Usage: make_face.py <static_dir> <ffmpeg> <hello_face.mp4> [idle_seconds=300]"""
import math, os, subprocess, sys, tempfile, glob
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

OUT, FFMPEG, SRC = sys.argv[1], sys.argv[2], sys.argv[3]
IDLE_S = float(sys.argv[4]) if len(sys.argv) > 4 else 300.0
FPS = 30
BG, INK, GREY, HALO, RED = (250, 250, 250), (15, 15, 16), (102, 112, 133), (238, 239, 243), (240, 68, 56)
HELLO_END, PLAY_END = 70, 126                       # source frames: 0-70 hello, 70-126 wink + smirk, 127-end shrink away

def font(px, bold=True):
    for n in (("NotoSans-SemiBold", "NotoSans-Bold", "DejaVuSans-Bold") if bold else ("NotoSans-Regular", "DejaVuSans")):
        p = subprocess.run(["fc-match", "-f", "%{file}", n], capture_output=True, text=True).stdout
        if p and os.path.exists(p) and n.split("-")[0].lower() in p.lower(): return ImageFont.truetype(p, px)
    return ImageFont.load_default()

def wordmark(width):
    src = Image.open(f"{OUT}/twenty2.png").convert("RGBA")
    src = src.resize((width, round(src.height * width / src.width)), Image.LANCZOS)
    alpha = ImageChops.multiply(src.convert("L").point(lambda v: min(255, (255 - v) * 2)), src.getchannel("A"))
    im = Image.new("RGBA", src.size, INK + (0,)); im.putalpha(alpha); return im

# ---- source frames -> ink masks ----
tmp = tempfile.mkdtemp()
subprocess.run([FFMPEG, "-loglevel", "error", "-i", SRC, f"{tmp}/%04d.png"], check=True)
MASKS = [Image.open(f).convert("L").point(lambda v: 255 - v).point(lambda v: 0 if v < 24 else min(255, int(v * 1.08)))
         for f in sorted(glob.glob(f"{tmp}/*.png"))]
N_SRC = len(MASKS)
STEADY = MASKS[HELLO_END]
sb = STEADY.getbbox()                                                 # steady face box (source px)
ub = None                                                             # union box over the whole animation
for m in MASKS:
    b = m.getbbox()
    if b: ub = b if ub is None else (min(ub[0], b[0]), min(ub[1], b[1]), max(ub[2], b[2]), max(ub[3], b[3]))

# eyes = ink above the mouth: split the steady face at 45 % of its height, left / right halves
eye_y1 = sb[1] + int(0.45 * (sb[3] - sb[1]))
top = STEADY.crop((sb[0], sb[1], sb[2], eye_y1)); tb = top.getbbox()
EYES = []
mid = (tb[0] + tb[2]) // 2
for x0, x1 in ((tb[0], mid), (mid, tb[2])):
    b = top.crop((x0, 0, x1, top.height)).getbbox()
    if b: EYES.append((sb[0] + x0 + b[0], sb[1] + b[1], sb[0] + x0 + b[2], sb[1] + b[3]))

def blink(mask, s):
    """squash both eyes vertically to s (1 open .. ~0.15 closed)"""
    if s >= 0.999: return mask
    m = mask.copy(); pad = 3
    for (x0, y0, x1, y1) in EYES:
        box = (x0 - pad, y0 - pad, x1 + pad, y1 + pad); patch = mask.crop(box)
        m.paste(0, box)
        h = max(2, int(patch.height * s)); sq = patch.resize((patch.width, h), Image.LANCZOS)
        m.paste(sq, (box[0], box[1] + (patch.height - h) // 2))
    return m

# ---- camera frame layout ----
W, H, S = 1280, 720, 2
FACE_W = 240                                                          # steady face width on screen (px)
k = FACE_W / (sb[2] - sb[0])
k = min(k, 370 / (ub[3] - ub[1]), 1100 / (ub[2] - ub[0]))             # whole animation must fit above the wordmark
scx, scy = (sb[0] + sb[2]) / 2, (sb[1] + sb[3]) / 2
ucx, ucy = (ub[0] + ub[2]) / 2, (ub[1] + ub[3]) / 2
FACE_C = (640 + (scx - ucx) * k, 236 + (scy - ucy) * k)              # centre the whole animation's area, not just the steady face
LOGO = wordmark(230 * S); CAP = font(30 * S); CAPTION = os.environ.get("MOM_FACE_CAPTION", "M.O.M is recording and taking notes")
BASE = Image.new("RGB", (W * S, H * S), BG)
hm = Image.new("L", BASE.size, 0); ImageDraw.Draw(hm).ellipse(((640 - 300) * S, (265 - 250) * S, (640 + 300) * S, (265 + 250) * S), fill=255)
BASE.paste(Image.new("RGB", BASE.size, HALO), (0, 0), hm.filter(ImageFilter.GaussianBlur(50 * S)))
BASE.paste(LOGO, ((W * S - LOGO.width) // 2, 520 * S), LOGO)
d0 = ImageDraw.Draw(BASE); tw = d0.textlength(CAPTION, font=CAP); DOT, GAP = 12 * S, 14 * S
CAP_X = (W * S - (DOT + GAP + tw)) / 2; CAP_Y = 610 * S
d0.text((CAP_X + DOT + GAP, CAP_Y), CAPTION, font=CAP, fill=GREY)
BASE = BASE.resize((W, H), Image.LANCZOS)

def place(mask, size, center, scale):
    """ink-colour the mask, scaled by `scale`, steady-face centre at `center`, on a transparent layer of `size`"""
    m = mask.resize((round(mask.width * scale), round(mask.height * scale)), Image.LANCZOS)
    layer = Image.new("L", size, 0); layer.paste(m, (round(center[0] - scx * scale), round(center[1] - scy * scale))); return layer

FACE_CACHE = {}
def face_layer(key, mask):
    if key not in FACE_CACHE:
        if len(FACE_CACHE) > 300: FACE_CACHE.clear()
        im = BASE.copy(); im.paste(Image.new("RGB", im.size, INK), (0, 0), place(mask, im.size, FACE_C, k)); FACE_CACHE[key] = im
    return FACE_CACHE[key]

# waveform: 23 rounded bars under the face, speech-like bursts and pauses (a listening cue; not driven by the real audio)
NB, BW, BGAP, WY, WMAX = 25, 8, 7, 474, 27
FREQ = [1.7 + 1.9 * ((i * 7919) % 23) / 23 for i in range(NB)]
PHASE = [((i * 104729) % 97) / 97 * 2 * math.pi for i in range(NB)]
BELL = [0.35 + 0.65 * math.exp(-((i - (NB - 1) / 2) / 6.5) ** 2) for i in range(NB)]
def envelope(t):                                              # talk / pause rhythm, 0..1
    g = 0.62 + 0.8 * math.sin(2 * math.pi * t / 6.1) + 0.5 * math.sin(2 * math.pi * t / 2.3 + 1.1) + 0.25 * math.sin(2 * math.pi * t / 0.9)
    return max(0.0, min(1.0, g))
def waveform(d, t):
    amp = envelope(t); x = 640 - (NB * BW + (NB - 1) * BGAP) / 2
    for i in range(NB):
        wob = 0.55 + 0.45 * math.sin(2 * math.pi * FREQ[i] * t + PHASE[i])
        h = 3.5 + WMAX * amp * BELL[i] * wob
        d.rounded_rectangle((x, WY - h, x + BW, WY + h), radius=BW / 2, fill=INK + (int(150 + 105 * min(1, h / WMAX)),))
        x += BW + BGAP

def compose(key, mask, t, pulse):
    im = face_layer(key, mask).copy()
    d = ImageDraw.Draw(im, "RGBA"); x0, y0, r = CAP_X / S, CAP_Y / S + 12, DOT / S
    d.ellipse((x0, y0, x0 + r, y0 + r), fill=RED + (int(110 + 145 * pulse),))
    waveform(d, t)
    return im

# ---- encode: pulse + blinks are drawn per output frame; static stretches compress to almost nothing ----
ff = subprocess.Popen([FFMPEG, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
                       "-c:v", "libx264", "-preset", "medium", "-tune", "animation", "-crf", "22", "-g", "600", "-pix_fmt", "yuv420p",
                       "-movflags", "+faststart", f"{OUT}/bot_face.tmp.mp4"], stdin=subprocess.PIPE)
def emit(mask_key, mask_fn, t):
    pulse = 0.5 + 0.5 * math.sin(2 * math.pi * t / 2)
    ff.stdin.write(compose(mask_key, mask_fn() if mask_key not in FACE_CACHE else None, t, pulse).tobytes())

def blink_level(t):                                  # blink every ~7 s (double blink every 4th), 0.3 s each
    c = t % 7.0
    s = 1.0
    for b in ((3.0,) if int(t // 7) % 4 else (3.0, 3.35)):
        dd = abs(c - b)
        if dd < 0.15: s = min(s, 0.15 + 0.85 * dd / 0.15)
    return round(s, 2)

t = 0.0; n = 0
def segment(a, b):
    global t, n
    for i in range(a, b):
        emit(("src", i), lambda i=i: MASKS[i], t); t += 1 / FPS; n += 1
def idle(seconds):
    global t, n
    for _ in range(int(seconds * FPS)):
        s = blink_level(t)
        emit(("idle", s), lambda s=s: blink(STEADY, s), t); t += 1 / FPS; n += 1

segment(0, HELLO_END + 1)              # hello on arrival
idle(IDLE_S)
segment(HELLO_END + 1, PLAY_END + 1)   # wink + smirk
idle(IDLE_S)
segment(PLAY_END + 1, N_SRC)           # shrink to a dot -> the loop restarts with the hello
ff.stdin.close(); assert ff.wait() == 0
print(f"video {n / FPS:.1f} s, {os.path.getsize(f'{OUT}/bot_face.tmp.mp4')} bytes, eyes={len(EYES)}")

# ---- stills ----
compose(("tile",), STEADY, 1.3, 1.0).save(f"{OUT}/bot_tile.tmp.png")
for nme in ("bot_face.mp4", "bot_tile.png"):
    b, e = nme.rsplit(".", 1); os.replace(f"{OUT}/{b}.tmp.{e}", f"{OUT}/{nme}")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import face_vec
face_vec.write_stills(OUT)                    # side-panel pictures (mom_face.png, hero_*.png): the ^_^ face, drawn as vectors
for f in glob.glob(f"{tmp}/*.png"): os.remove(f)
os.rmdir(tmp)
print("ok")
