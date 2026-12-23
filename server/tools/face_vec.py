"""M.O.M's still face, drawn as vectors in Twenty2 ink: ^_^ (happy closed eyes, small smile, soft blush).
Writes the side-panel pictures: mom_face.png (header icon) and hero_{ready,live,done,oops}.png.
moods: ready / live -> ^_^   done -> ^v^ (open smile)   oops -> >_< (could not join)
The animated Meet face (bot_face.mp4, bot_tile.png) comes from make_face.py and is not touched here.
Usage: face_vec.py <static_dir>   (reads <static_dir>/twenty2.png for the wordmark)"""
import math, os, subprocess, sys
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

BG, INK, GREY, HALO = (250, 250, 250), (15, 15, 16), (102, 112, 133), (238, 239, 243)
BLUSH = (255, 128, 158)
SS = 4                                                   # supersampling


def _stamp(d, pts, w):
    """round-capped, round-joined stroke through pts (supersampled px)"""
    r = w / 2
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        n = max(1, int(math.hypot(x1 - x0, y1 - y0) / max(1.0, w * 0.06)))
        for i in range(n + 1):
            x, y = x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n
            d.ellipse((x - r, y - r, x + r, y + r), fill=255)


def _curve(fn, n=64): return [fn(-1 + 2 * i / n) for i in range(n + 1)]


def face(size, center, k, mood="ready", blush=True):
    """RGBA layer of `size` with the face centred at `center`; k = face scale in px (eye span is about 1.05 k)"""
    W, H = size[0] * SS, size[1] * SS; K = k * SS; X, Y = center[0] * SS, center[1] * SS
    ink = Image.new("L", (W, H), 0); d = ImageDraw.Draw(ink)
    sw = 0.11 * K
    for sx in (-1, 1):
        ex, ey = X + sx * 0.30 * K, Y - 0.10 * K
        if mood == "oops":                               # > <
            hw, hh = 0.12 * K, 0.115 * K
            _stamp(d, [(ex + sx * hw, ey - hh), (ex - sx * hw, ey), (ex + sx * hw, ey + hh)], sw)
        else:                                            # ^ ^  (softly rounded apex)
            hw, hh = 0.17 * K, 0.15 * K
            _stamp(d, _curve(lambda u: (ex + u * hw, ey - hh / 2 + hh * abs(u) ** 1.35)), sw)
    mw = 0.095 * K
    if mood == "done":                                   # open smile
        top, half, deep = Y + 0.125 * K, 0.13 * K, 0.15 * K
        d.pieslice((X - half, top - deep, X + half, top + deep), 0, 180, fill=255)
        _stamp(d, [(X - half + mw * 0.3, top), (X + half - mw * 0.3, top)], mw * 0.6)
    elif mood == "oops":                                 # small frown
        _stamp(d, _curve(lambda u: (X + u * 0.10 * K, Y + 0.225 * K - 0.045 * K * (1 - u * u))), mw)
    else:                                                # small smile
        _stamp(d, _curve(lambda u: (X + u * 0.11 * K, Y + 0.16 * K + 0.05 * K * (1 - u * u))), mw)
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if blush:
        b = Image.new("L", (W, H), 0); bd = ImageDraw.Draw(b)
        for sx in (-1, 1):
            bx, by, rx, ry = X + sx * 0.46 * K, Y + 0.085 * K, 0.115 * K, 0.06 * K
            bd.ellipse((bx - rx, by - ry, bx + rx, by + ry), fill=150 if mood != "oops" else 95)
        layer = Image.new("RGBA", (W, H), BLUSH + (0,)); layer.putalpha(b.filter(ImageFilter.GaussianBlur(0.03 * K)))
        out.alpha_composite(layer)
    inkl = Image.new("RGBA", (W, H), INK + (0,)); inkl.putalpha(ink); out.alpha_composite(inkl)
    return out.resize(size, Image.LANCZOS)


def font(px, bold=True):
    for n in (("NotoSans-SemiBold", "NotoSans-Bold", "DejaVuSans-Bold") if bold else ("NotoSans-Regular", "DejaVuSans")):
        p = subprocess.run(["fc-match", "-f", "%{file}", n], capture_output=True, text=True).stdout
        if p and os.path.exists(p) and n.split("-")[0].lower() in p.lower(): return ImageFont.truetype(p, px)
    return ImageFont.load_default()


def wordmark(path, width):
    src = Image.open(path).convert("RGBA")
    src = src.resize((width, round(src.height * width / src.width)), Image.LANCZOS)
    alpha = ImageChops.multiply(src.convert("L").point(lambda v: min(255, (255 - v) * 2)), src.getchannel("A"))
    im = Image.new("RGBA", src.size, INK + (0,)); im.putalpha(alpha); return im


TITLE = {"ready": "Ready to join", "live": "Taking notes", "done": "Minutes ready", "oops": "Could not join"}
SUB = {"ready": "Send it, then admit it in Meet", "live": "Stop any time to get minutes", "done": "Open them below", "oops": "Check the details below"}


def write_stills(out):
    """mom_face.png + hero_*.png into `out` (written as .tmp, then swapped in, so a page never sees half a file)"""
    S = 2
    ic = Image.new("RGBA", (256 * S, 256 * S), BG + (255,))
    ic.alpha_composite(face(ic.size, (128 * S, 121 * S), 150 * S, "ready"))
    ic.convert("RGB").resize((256, 256), Image.LANCZOS).save(f"{out}/mom_face.tmp.png")
    HW, HH = 600, 260
    F1, F2, LOGO = font(34 * S), font(21 * S, bold=False), wordmark(f"{out}/twenty2.png", 150 * S)
    for mood in TITLE:
        im = Image.new("RGBA", (HW * S, HH * S), BG + (255,))
        hm = Image.new("L", im.size, 0); ImageDraw.Draw(hm).ellipse((10 * S, 10 * S, 250 * S, 250 * S), fill=255)
        halo = Image.new("RGBA", im.size, HALO + (0,)); halo.putalpha(hm.filter(ImageFilter.GaussianBlur(24 * S))); im.alpha_composite(halo)
        im.alpha_composite(face(im.size, (130 * S, 125 * S), 156 * S, mood))
        im.alpha_composite(LOGO, (262 * S, 58 * S))
        d = ImageDraw.Draw(im); x = 262 * S; y = 118 * S
        d.text((x, y), TITLE[mood], font=F1, fill=INK); y += 44 * S; cur = ""
        for w in SUB[mood].split():
            if d.textlength((cur + " " + w).strip(), font=F2) > (HW - 280) * S and cur: d.text((x, y), cur, font=F2, fill=GREY); y += 28 * S; cur = w
            else: cur = (cur + " " + w).strip()
        d.text((x, y), cur, font=F2, fill=GREY)
        im.convert("RGB").resize((HW, HH), Image.LANCZOS).save(f"{out}/hero_{mood}.tmp.png")
    for n in ["mom_face"] + [f"hero_{m}" for m in TITLE]:
        os.replace(f"{out}/{n}.tmp.png", f"{out}/{n}.png")


if __name__ == "__main__":
    write_stills(sys.argv[1]); print("ok")
