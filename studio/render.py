"""Turns a time range into a vertical clip: 9:16 layout, bouncy word captions, hook title, cover."""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import bgm, config, roman, voiceover
from .media import NO_WINDOW, probe, run

W, H = config.OUT_W, config.OUT_H

# ASS colours are &HBBGGRR. `size` is the ASS font size (line height); _Font turns it into real pixels.
STYLES = {
    "bounce": {"label": "Bounce", "font": "Poppins ExtraBold", "size": 132, "base": "FFFFFF", "active": "00F0FF",
               "strong": "FFFFFF", "outline": 7, "pop": 112, "upper": True, "per": 3},
    "hype": {"label": "Hype", "font": "Anton", "size": 152, "base": "FFFFFF", "active": "3C3CFF",
             "strong": "00D7FF", "outline": 7, "pop": 114, "upper": True, "per": 2},
    "clean": {"label": "Clean", "font": "Poppins ExtraBold", "size": 100, "base": "FFFFFF", "active": "6BD7FF",
              "strong": "FFFFFF", "outline": 5, "pop": 106, "upper": False, "per": 4},
}
HOOK = {"font": "Poppins ExtraBold", "size": 96, "ink": "14100E", "box": "FFFFFF", "pad_x": 36, "pad_y": 22, "radius": 26,
        "max_w": 900}
VOTE_BADGE = {"font": "Poppins ExtraBold", "size": 42, "ink": "FFFFFF", "box": "111116", "pad_x": 34, "pad_y": 14, "radius": 22,
              "max_w": 860}
FONT_FILES = {"Poppins ExtraBold": "Poppins-ExtraBold.ttf", "Anton": "Anton-Regular.ttf", "Archivo Black": "ArchivoBlack-Regular.ttf"}
CAP_MAX_W = 960   # captions never run wider than this, whatever is said


class _Font:
    """Measures text exactly as the renderer will draw it, so every word can be placed by hand: the highlighted
    word can grow without pushing its neighbours, and the heading box fits its text."""
    _cache: dict = {}

    def __init__(self, name):
        import struct
        path = Path(__file__).resolve().parent / "fonts" / FONT_FILES.get(name, FONT_FILES["Poppins ExtraBold"])
        d = path.read_bytes()
        tables = {}
        for i in range(struct.unpack(">H", d[4:6])[0]):
            tag, _, off, _ = struct.unpack(">4sIII", d[12 + 16 * i: 28 + 16 * i])
            tables[tag] = off
        self.upm = struct.unpack(">H", d[tables[b"head"] + 18: tables[b"head"] + 20])[0]
        o = tables[b"OS/2"]
        self.asc, self.desc = struct.unpack(">HH", d[o + 74: o + 78])      # what the renderer sizes the font by
        self.cap = struct.unpack(">h", d[o + 88: o + 90])[0] or int(self.upm * 0.7)
        self.path = str(path)
        self._pil = {}

    @classmethod
    def get(cls, name):
        if name not in cls._cache:
            cls._cache[name] = cls(name)
        return cls._cache[name]

    def em(self, size):
        return size * self.upm / (self.asc + self.desc)

    def width(self, text, size):
        """Pixels wide at this ASS size."""
        try:
            from PIL import ImageFont
            if "f" not in self._pil:
                self._pil["f"] = ImageFont.truetype(self.path, 200)
            return self._pil["f"].getlength(text) * self.em(size) / 200
        except Exception:  # noqa: BLE001 - no measuring library: a fair estimate keeps clips rendering
            return len(text) * self.em(size) * 0.62

    def cap_shift(self, size):
        """How far below the anchor the middle of a capital letter sits when text is centred on a point."""
        return ((self.asc - self.desc) / 2 - self.cap / 2) * size / (self.asc + self.desc)


CAPTION_LEAD = 0.0  # measured: word stamps are within 0.15 s of the voice, so no shift is needed
def install_fonts():
    """Copy the bundled caption fonts next to the data, so captions look the same on every machine and server."""
    src = Path(__file__).resolve().parent / "fonts"
    for f in src.glob("*.ttf"):
        if not (config.FONTS_DIR / f.name).exists():
            shutil.copyfile(f, config.FONTS_DIR / f.name)


LAYOUTS = {"blur": "Full frame + blurred fill", "zoom": "Zoomed in + blurred fill", "crop": "Fill the screen (centre crop)",
           "gameplay": "Gameplay fills the screen, facecam in the corner"}


def _ts(t):
    t = max(0.0, t)
    h, m = int(t // 3600), int(t % 3600 // 60)
    return f"{h}:{m:02d}:{t % 60:05.2f}"


def _clean(text):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", re.sub(r"[{}\\]", "", str(text))).strip()


def _key(word):
    return re.sub(r"[^a-z0-9']", "", word.lower())


def _groups(words, per):
    out, cur = [], []
    for w in words:
        if cur and (len(cur) >= per or sum(len(x["w"]) for x in cur) + len(w["w"]) > 16
                    or w["s"] - cur[-1]["e"] > 0.45 or cur[-1]["w"][-1:] in ".?!"):
            out.append(cur)
            cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def geometry(src_w, src_h, layout):
    """Where the video sits in the 1080x1920 frame, and where hook and captions go."""
    if src_h >= src_w and layout != "crop":
        layout = "crop"  # already vertical or square: nothing to gain from a blurred fill
    if layout == "blur":
        fg_h = min(H, int(round(W * src_h / src_w / 2)) * 2)
    elif layout == "zoom":
        fg_h = 1280
    else:
        fg_h = H
    top = (H - fg_h) // 2
    if layout in ("crop", "gameplay"):
        return layout, fg_h, 300, 1300
    if layout == "zoom":
        return layout, fg_h, max(195, top - 125), 1480
    return layout, fg_h, max(230, top - 190), min(1640, top + fg_h + 180)


def _hook_events(hook, dur, y):
    """The heading: dark text in a white rounded box that fits it, on one line or two balanced ones."""
    f, size = _Font.get(HOOK["font"]), HOOK["size"]
    words = hook.split()
    if not words:
        return []
    lines = [" ".join(words)]
    if f.width(lines[0], size) > HOOK["max_w"] and len(words) > 1:      # two lines, split where they come out most even
        cut = min(range(1, len(words)), key=lambda i: max(f.width(" ".join(words[:i]), size), f.width(" ".join(words[i:]), size)))
        lines = [" ".join(words[:cut]), " ".join(words[cut:])]
    widest = max(f.width(l, size) for l in lines)
    if widest > HOOK["max_w"]:
        size = max(40, int(size * HOOK["max_w"] / widest))
        widest = max(f.width(l, size) for l in lines)
    line_h = f.em(size) * 1.16
    bw, bh = widest + 2 * HOOK["pad_x"], line_h * len(lines) + 2 * HOOK["pad_y"]
    x0, y0, r = (W - bw) / 2, y - bh / 2, min(HOOK["radius"], bh / 2)
    x1, y1 = x0 + bw, y0 + bh
    n = lambda v: f"{v:.0f}"                                                         # noqa: E731
    box = (f"m {n(x0 + r)} {n(y0)} l {n(x1 - r)} {n(y0)} b {n(x1)} {n(y0)} {n(x1)} {n(y0)} {n(x1)} {n(y0 + r)} "
           f"l {n(x1)} {n(y1 - r)} b {n(x1)} {n(y1)} {n(x1)} {n(y1)} {n(x1 - r)} {n(y1)} "
           f"l {n(x0 + r)} {n(y1)} b {n(x0)} {n(y1)} {n(x0)} {n(y1)} {n(x0)} {n(y1 - r)} "
           f"l {n(x0)} {n(y0 + r)} b {n(x0)} {n(y0)} {n(x0)} {n(y0)} {n(x0 + r)} {n(y0)}")
    span = f"{_ts(0)},{_ts(dur)}"
    ev = [f"Dialogue: 3,{span},Hook,,0,0,0,,{{\\an7\\pos(0,0)\\c&H{HOOK['box']}&\\p1}}{box}{{\\p0}}"]
    for i, line in enumerate(lines):
        cy = y - line_h * (len(lines) - 1) / 2 + i * line_h - f.cap_shift(size)
        ev.append(f"Dialogue: 4,{span},Hook,,0,0,0,,{{\\an5\\pos({W // 2},{cy:.0f})\\fs{size}}}{line}")
    return ev


def _pick_vote_badge_text(hook: str) -> str:
    h = hook.lower() if hook else ""
    if any(k in h for k in ["fail", "crash", "bloop", "stunt", "impossible", "hardest", "race", "jump", "car"]):
        return "RATE THIS MOMENT: 1 TO 10? [VOTE]"
    elif any(k in h for k in ["hacker", "clutch", "headshot", "1v4", "rage", "revenge", "kill"]):
        return "PRO OR HACKER? VOTE IN COMMENTS"
    elif any(k in h for k in ["smart", "iq", "trick", "secret"]):
        return "200 IQ OR PURE LUCK? [VOTE]"
    elif any(k in h for k in ["real", "fake", "script"]):
        return "REAL OR SCRIPTED? VOTE BELOW"
    elif any(k in h for k in ["vs", "better", "best", "who"]):
        return "WHO DID IT BETTER? VOTE 1 OR 2"
    else:
        return "W OR L? COMMENT YOUR VOTE"


def _vote_badge_events(hook, dur, y=1560):
    """The floating debate pill: prompts viewers to comment their vote or rating, boosting comments & algorithm score."""
    text = _pick_vote_badge_text(hook)
    f, size = _Font.get(VOTE_BADGE["font"]), VOTE_BADGE["size"]
    tw = f.width(text, size)
    if tw > VOTE_BADGE["max_w"]:
        size = max(32, int(size * VOTE_BADGE["max_w"] / tw))
        tw = f.width(text, size)
    line_h = f.em(size) * 1.15
    bw, bh = tw + 2 * VOTE_BADGE["pad_x"], line_h + 2 * VOTE_BADGE["pad_y"]
    x0, y0, r = (W - bw) / 2, y - bh / 2, min(VOTE_BADGE["radius"], bh / 2)
    x1, y1 = x0 + bw, y0 + bh
    n = lambda v: f"{v:.0f}"
    box = (f"m {n(x0 + r)} {n(y0)} l {n(x1 - r)} {n(y0)} b {n(x1)} {n(y0)} {n(x1)} {n(y0)} {n(x1)} {n(y0 + r)} "
           f"l {n(x1)} {n(y1 - r)} b {n(x1)} {n(y1)} {n(x1)} {n(y1)} {n(x1 - r)} {n(y1)} "
           f"l {n(x0 + r)} {n(y1)} b {n(x0)} {n(y1)} {n(x0)} {n(y1)} {n(x0)} {n(y1 - r)} "
           f"l {n(x0)} {n(y0 + r)} b {n(x0)} {n(y0)} {n(x0)} {n(y0)} {n(x0 + r)} {n(y0)}")
    badge_start = min(1.2, max(0.4, dur * 0.08))
    badge_end = max(badge_start + 1.0, dur)
    span = f"{_ts(badge_start)},{_ts(badge_end)}"
    ev = [f"Dialogue: 3,{span},Badge,,0,0,0,,{{\\an7\\pos(0,0)\\fad(350,250)\\c&H{VOTE_BADGE['box']}&\\1a&H18&\\p1}}{box}{{\\p0}}"]
    cy = y - f.cap_shift(size)
    ev.append(f"Dialogue: 4,{span},Badge,,0,0,0,,{{\\an5\\pos({W // 2},{cy:.0f})\\fad(350,250)\\fs{size}\\c&H{VOTE_BADGE['ink']}&}}{text}")
    return ev


def _progress_bar_events(dur: float, bar_y: int) -> list:
    """Thin neon retention progress bar along the top edge of the gameplay box."""
    if dur <= 0.2:
        return []
    dur_ms = max(200, int(round(dur * 1000)))
    span = f"{_ts(0)},{_ts(dur)}"
    rect = f"m 0 0 l {W} 0 l {W} 5 l 0 5"
    return [
        f"Dialogue: 3,{span},Hook,,0,0,0,,{{\\an7\\pos(0,{bar_y})\\c&H202020&\\1a&H60&\\p1}}{rect}{{\\p0}}",
        f"Dialogue: 4,{span},Hook,,0,0,0,,{{\\an7\\pos(0,{bar_y})\\c&HFFDC00&\\fscx0\\t(0,{dur_ms},\\fscx100)\\p1}}{rect}{{\\p0}}",
    ]


def _end_cta_events(dur: float, y: int = 1525) -> list:
    """Subtle subscribe reminder shown only in the final 2.5s to high-intent viewers."""
    if dur < 8.0:
        return []
    text = "PART 2? HIT SUBSCRIBE"
    f, size = _Font.get(VOTE_BADGE["font"]), VOTE_BADGE["size"]
    tw = f.width(text, size)
    line_h = f.em(size) * 1.15
    bw, bh = tw + 2 * VOTE_BADGE["pad_x"], line_h + 2 * VOTE_BADGE["pad_y"]
    x0, y0, r = (W - bw) / 2, y - bh / 2, min(VOTE_BADGE["radius"], bh / 2)
    x1, y1 = x0 + bw, y0 + bh
    n = lambda v: f"{v:.0f}"
    box = (f"m {n(x0 + r)} {n(y0)} l {n(x1 - r)} {n(y0)} b {n(x1)} {n(y0)} {n(x1)} {n(y0)} {n(x1)} {n(y0 + r)} "
           f"l {n(x1)} {n(y1 - r)} b {n(x1)} {n(y1)} {n(x1)} {n(y1)} {n(x1 - r)} {n(y1)} "
           f"l {n(x0 + r)} {n(y1)} b {n(x0)} {n(y1)} {n(x0)} {n(y1)} {n(x0)} {n(y1 - r)} "
           f"l {n(x0)} {n(y0 + r)} b {n(x0)} {n(y0)} {n(x0)} {n(y0)} {n(x0 + r)} {n(y0)}")
    span = f"{_ts(max(0.0, dur - 2.5))},{_ts(dur)}"
    cy = y - f.cap_shift(size)
    return [
        f"Dialogue: 3,{span},Badge,,0,0,0,,{{\\an7\\pos(0,0)\\fad(180,0)\\c&H{VOTE_BADGE['box']}&\\1a&H18&\\p1}}{box}{{\\p0}}",
        f"Dialogue: 4,{span},Badge,,0,0,0,,{{\\an5\\pos({W // 2},{cy:.0f})\\fad(180,0)\\fs{size}\\c&H{VOTE_BADGE['ink']}&}}{text}",
    ]


def build_ass(words, start, end, hook, style_name, highlight, hook_y, cap_y, bar_y=420, loop=False, show_vote=False) -> str:
    st = STYLES.get(style_name, STYLES["bounce"])
    words = [dict(w, s=w["s"] - CAPTION_LEAD, e=w["e"] - CAPTION_LEAD) for w in words]
    strong = {_key(h) for h in highlight if _key(h)}
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{st['font']},{st['size']},&H00{st['base']},&H00{st['base']},&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,{st['outline']},0,5,0,0,0,1
Style: Hook,{HOOK['font']},{HOOK['size']},&H00{HOOK['ink']},&H00{HOOK['ink']},&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1
Style: Badge,{VOTE_BADGE['font']},{VOTE_BADGE['size']},&H00{VOTE_BADGE['ink']},&H00{VOTE_BADGE['ink']},&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    dur = end - start
    ev = _hook_events(_clean(hook), dur, hook_y)
    if show_vote and dur >= 6.0:
        ev += _vote_badge_events(_clean(hook), dur, y=1755)
    if not loop:
        ev += _progress_bar_events(dur, bar_y)
        ev += _end_cta_events(dur, y=1525)
    f = _Font.get(st["font"])
    inside = [dict(w, w=_clean(w["w"])) for w in words if w["s"] >= start - 0.05 and w["s"] < end]
    inside = sorted((w for w in inside if w["w"]), key=lambda w: w["s"])
    for i, w in enumerate(inside[:-1]):
        w["e"] = max(w["s"], min(w["e"], inside[i + 1]["s"]))
    groups = _groups(inside, st["per"])
    for gi, g in enumerate(groups):
        g_start = max(0.0, g[0]["s"] - start)
        g_end = min(g[-1]["e"] + 0.25, groups[gi + 1][0]["s"] if gi + 1 < len(groups) else end) - start
        if g_end - g_start < 0.02:
            continue
        texts = []
        for x in g:
            t = re.sub(r"[.,;:]+$", "", x["w"])
            texts.append(t.upper() if st["upper"] else t)
        if not all(roman.drawable(t) for t in texts):
            # A script the caption font cannot draw (Japanese, Thai, Chinese...): its words cannot be measured, so
            # they are not placed one by one. The line is drawn whole and centred, in a font the system has for it.
            line = " ".join(texts)
            fs = max(44, min(int(st["size"] * 0.7), int(1500 / max(1, len(line)) * 1.6)))
            ev.append(f"Dialogue: 1,{_ts(g_start)},{_ts(g_end)},Cap,,60,60,0,,{{\\an5\\pos({W // 2},{cap_y:.0f})\\q0\\fs{fs}}}{line}")
            continue
        size = st["size"]
        gap = f.width("n n", size) - 2 * f.width("n", size) + (2 * st["outline"] + 6) * size / st["size"]   # a space, plus room for both outlines
        total = sum(f.width(t, size) for t in texts) + gap * (len(texts) - 1)
        if total > CAP_MAX_W:                                  # a long phrase: shrink it to fit, never run off the frame
            size = max(36, int(size * CAP_MAX_W / total))
            gap = f.width("n n", size) - 2 * f.width("n", size) + (2 * st["outline"] + 6) * size / st["size"]   # a space, plus room for both outlines
            total = sum(f.width(t, size) for t in texts) + gap * (len(texts) - 1)
        cy = cap_y - f.cap_shift(size)
        x = (W - total) / 2
        p = st["pop"]
        for i, (w, t) in enumerate(zip(g, texts)):
            wd = f.width(t, size)
            p = max(104, min(st["pop"], 100 + int(2200 / max(wd, 1))))   # long words grow less, so they never touch their neighbours
            pos = f"\\an5\\pos({x + wd / 2:.0f},{cy:.0f})\\fs{size}"
            x += wd + gap
            a = max(g_start, w["s"] - start)
            b = (g[i + 1]["s"] - start) if i + 1 < len(g) else g_end
            base = st["strong"] if _key(w["w"]) in strong else st["base"]
            if a - g_start >= 0.02:                                                   # waiting to be said
                ev.append(f"Dialogue: 1,{_ts(g_start)},{_ts(a)},Cap,,0,0,0,,{{{pos}\\c&H{base}&}}{t}")
            if b - a >= 0.02:                                                         # being said: colour and a quick pop, in front
                ev.append(f"Dialogue: 2,{_ts(a)},{_ts(b)},Cap,,0,0,0,,{{{pos}\\c&H{st['active']}&\\fscx94\\fscy94"
                          f"\\t(0,90,\\fscx{p}\\fscy{p})\\t(90,200,\\fscx{p - 5}\\fscy{p - 5})}}{t}")
            if g_end - b >= 0.02:                                                     # said
                ev.append(f"Dialogue: 1,{_ts(b)},{_ts(g_end)},Cap,,0,0,0,,{{{pos}\\c&H{base}&\\fscx{p - 5}\\fscy{p - 5}"
                          f"\\t(0,90,\\fscx100\\fscy100)}}{t}")
    return head + "\n".join(ev) + "\n"


PIP_W = 380            # how wide the facecam is in the 1080-wide frame
PIP_MARGIN = 26


def _filter(layout, fg_h, facecam=None, in_tag="[0:v]"):
    if layout == "gameplay" and facecam:
        # The game fills the screen, and the webcam sits in the top corner of it, so a viewer sees
        # the play and the face at the same time.
        fx, fy, fw, fh = (int(v) for v in facecam)
        if fw > 8 and fh > 8:
            pip_h = max(2, int(round(PIP_W * fh / fw)))
            return (f"{in_tag}fps={config.OUT_FPS},split=2[base][fc];"
                    f"[base]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[b];"
                    f"[fc]crop={fw}:{fh}:{fx}:{fy},scale={PIP_W}:{pip_h},setsar=1[p];"
                    f"[b][p]overlay={W - PIP_W - PIP_MARGIN}:{PIP_MARGIN}[v0];")
    if layout == "crop" or (layout == "gameplay" and not facecam):
        return f"{in_tag}fps={config.OUT_FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[v0];"
    return (f"{in_tag}fps={config.OUT_FPS},split=2[a][b];"
            f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=10:3,"
            f"scale={W}:{H},eq=brightness=-0.28:saturation=1.1[bg];"
            f"[b]scale={W}:{fg_h}:force_original_aspect_ratio=increase,crop={W}:{fg_h},eq=contrast=1.06:saturation=1.15,unsharp=3:3:0.45[fg];"
            f"[bg][fg]overlay=0:(H-h)/2,setsar=1[v0];")


def _hook_y(layout, hook_y, facecam=None):
    """Where the heading goes. In the gameplay layout the webcam sits in the top corner, so a heading
    across the top would run under it: it goes just below the picture instead."""
    if layout == "gameplay" and facecam and len(facecam) == 4 and facecam[2] > 8:
        return PIP_MARGIN + int(round(PIP_W * facecam[3] / facecam[2])) + 32
    return hook_y


_qsv_ok = None
RENDER_SECONDS = 600      # one clip's video encode; far beyond normal, so a frozen encoder is stopped, not waited on


def _pick_loop_split(words: list, start: float, end: float) -> float | None:
    """Pick a frame-aligned timestamp near end - 3s for seamless [climax][buildup] infinite looping."""
    dur = end - start
    if dur < 10.0:
        return None
    lo, hi = max(start + 6.5, end - 4.2), end - 2.0
    if lo >= hi:
        return None
    target = end - 3.0
    best_t, best_score = None, -1e9
    ordered = sorted((w for w in words if w.get("s") is not None), key=lambda x: x["s"])
    for idx, w in enumerate(ordered):
        ws = float(w["s"])
        if lo <= ws <= hi:
            gap = ws - float(ordered[idx - 1].get("e", ws)) if idx > 0 else 0.3
            score = gap * 4.0 - abs(ws - target)
            if score > best_score:
                best_score, best_t = score, ws
    raw_t = best_t if best_t is not None else max(lo, min(hi, target))
    rel = round((raw_t - start) * config.OUT_FPS) / config.OUT_FPS
    if rel < 6.0 or (dur - rel) < 1.8:
        return None
    return start + rel


def _reorder_loop_words(words: list, start: float, split_t: float, end: float) -> list:
    """Remap word timestamps cleanly from [A: start..split_t][B: split_t..end] into [B][A] order."""
    d_b = end - split_t
    out = []
    for w in words:
        ws, we = float(w["s"]), float(w["e"])
        if ws >= split_t - 0.05 and ws < end:
            ns = max(start, start + (ws - split_t))
            ne = max(ns + 0.02, min(start + d_b, start + (we - split_t)))
            out.append(dict(w, s=ns, e=ne))
        elif ws >= start - 0.05 and ws < split_t - 0.05:
            ns = max(start + d_b, start + d_b + (ws - start))
            ne = max(ns + 0.02, min(end, start + d_b + (we - start)))
            out.append(dict(w, s=ns, e=ne))
    out.sort(key=lambda x: x["s"])
    return out


def render_clip(src: Path, out_dir: Path, name: str, clip: dict, words: list, src_w: int, src_h: int) -> dict:
    """Writes <name>.mp4, <name>.jpg and <name>.ass into out_dir. Returns file names."""
    out_dir.mkdir(parents=True, exist_ok=True)
    start, end = clip["start"], clip["end"]
    dur = end - start
    layout, fg_h, hook_y, cap_y = geometry(src_w, src_h, clip.get("layout", "blur"))
    face = clip.get("facecam")
    if layout == "gameplay" and not (face and len(face) == 4):
        layout = "crop"     # no webcam found: the game fills the screen, which is still the right shape
    hook_y = _hook_y(layout, hook_y, face)
    bar_y = (H - fg_h) // 2 if layout == "zoom" else 0
    loop_split = None if clip.get("loop") is False else _pick_loop_split(words, start, end)
    active_words = _reorder_loop_words(words, start, loop_split, end) if loop_split is not None else words

    work = Path(tempfile.mkdtemp(prefix="pk"))
    try:
        vo_info = None
        if dur >= 10.0 and clip.get("vo") is not False:
            vo_line = voiceover.clean_hook_text(clip.get("vo_hook") or "", fallback=clip.get("title") or "")
            if vo_line:
                vo_voice = voiceover.VOICE_US if clip.get("voice") == "us" else voiceover.VOICE
                vo_info = voiceover.synthesize_intro_hook(vo_line, work / "vo.mp3", voice=vo_voice)
        if vo_info:
            _, vo_end, vo_words = vo_info
            shifted_vo = [dict(w, s=start + w["s"], e=start + w["e"]) for w in vo_words]
            kept_clip_words = [w for w in active_words if float(w["s"]) >= start + vo_end - 0.12]
            caption_words = shifted_vo + kept_clip_words
        else:
            caption_words = active_words

        ass = build_ass(caption_words if clip.get("captions", True) else [], start, end, clip.get("hook", ""),
                        clip.get("style", "bounce"), clip.get("highlight_words", []), hook_y, cap_y,
                        bar_y=bar_y, loop=(loop_split is not None), show_vote=(layout == "zoom"))
        return _render_in(
            work, src, out_dir, name, start, end, layout, fg_h, ass,
            face=face, loop_split=loop_split, use_bgm=bool(clip.get("bgm", True)), vo_info=vo_info,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _render_in(work: Path, src: Path, out_dir: Path, name: str, start, end, layout, fg_h, ass: str,
               face=None, loop_split: float | None = None, use_bgm: bool = True, vo_info=None) -> dict:
    global _qsv_ok
    (work / f"{name}.ass").write_text(ass, encoding="utf-8")
    (work / "f").mkdir()
    for f in config.FONTS_DIR.glob("*.ttf"):
        shutil.copyfile(f, work / "f" / f.name)
    dur = end - start
    bgm_wav = None
    cut_times = []
    if vo_info:
        cut_times.append(vo_info[1])
    if loop_split is not None:
        cut_times.append(end - loop_split)
    if use_bgm:
        try:
            bgm_wav = bgm.generate_hype_bed(work / "bgm.wav", dur, cut_times=tuple(cut_times))
        except Exception:
            bgm_wav = None

    if loop_split is not None:
        split_rel = loop_split - start
        v_pre = (
            f"[0:v]fps={config.OUT_FPS},split=2[vb_in][va_in];"
            f"[vb_in]trim=start={split_rel:.6f},setpts=PTS-STARTPTS[vb];"
            f"[va_in]trim=end={split_rel:.6f},setpts=PTS-STARTPTS[va];"
            f"[vb][va]concat=n=2:v=1:a=0[v_loop];"
        )
        a_pre = (
            f"[0:a:0]aformat=sample_rates=48000:channel_layouts=stereo,asplit=2[ab_in][aa_in];"
            f"[ab_in]atrim=start={split_rel:.6f},asetpts=PTS-STARTPTS[ab];"
            f"[aa_in]atrim=end={split_rel:.6f},asetpts=PTS-STARTPTS[aa];"
            f"[ab][aa]concat=n=2:v=0:a=1[a_src];"
        )
        v_in = "[v_loop]"
    else:
        v_pre = ""
        a_pre = "[0:a:0]aformat=sample_rates=48000:channel_layouts=stereo[a_src];"
        v_in = "[0:v]"

    extra_in = []
    next_idx = 1
    bgm_idx = vo_idx = None
    if bgm_wav:
        extra_in.extend(["-i", "bgm.wav"])
        bgm_idx = next_idx
        next_idx += 1
    if vo_info:
        extra_in.extend(["-i", "vo.mp3"])
        vo_idx = next_idx
        next_idx += 1

    if vo_idx is not None:
        vo_end = vo_info[1]
        a_voice = (
            f"[a_src]volume=0.20:enable='between(t\\,0\\,{vo_end:.2f})'[a_duck];"
            f"[{vo_idx}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,atrim=0:{vo_end:.2f},asetpts=PTS-STARTPTS,volume=1.35[a_vo];"
            f"[a_duck][a_vo]amix=inputs=2:duration=first:normalize=0[a_main];"
        )
        main_tag = "[a_main]"
    else:
        a_voice = ""
        main_tag = "[a_src]"

    if bgm_idx is not None:
        a_mix = a_voice + (
            f"[{bgm_idx}:a:0]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.18[bgm_v];"
            f"{main_tag}asplit=2[a_dry][a_sc];"
            f"[bgm_v][a_sc]sidechaincompress=threshold=0.04:ratio=6:attack=15:release=250[bgm_d];"
            f"[a_dry][bgm_d]amix=inputs=2:duration=first:normalize=0,"
            f"acompressor=threshold=-18dB:ratio=3:attack=5:release=60,loudnorm=I=-14:TP=-1.5:LRA=11[aout];"
        )
    else:
        a_mix = a_voice + f"{main_tag}acompressor=threshold=-18dB:ratio=3:attack=5:release=60,loudnorm=I=-14:TP=-1.5:LRA=11[aout];"

    fc = v_pre + a_pre + a_mix + _filter(layout, fg_h, face, in_tag=v_in) + f"[v0]ass={name}.ass:fontsdir=f[v]"
    base = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
            *extra_in, "-filter_complex", fc, "-map", "[v]", "-map", "[aout]",
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", "-pix_fmt"]
    encoders = []
    if _qsv_ok is not False:
        encoders.append(("qsv", ["nv12", "-c:v", "h264_qsv", "-global_quality", "23", "-preset", "veryfast"]))
    encoders.append(("x264", ["yuv420p", "-c:v", "libx264", "-crf", "22", "-preset", "superfast"]))
    _encode_mp4(base, f"{name}.mp4", work, encoders)
    dur = end - start
    _pick_best_cover(f"{name}.mp4", f"{name}.jpg", dur, work)
    for ext in ("mp4", "jpg", "ass"):
        shutil.move(str(work / f"{name}.{ext}"), str(out_dir / f"{name}.{ext}"))
    return {"file": f"{name}.mp4", "cover": f"{name}.jpg", "layout": layout}


def _encode_mp4(base: list[str], out_name: str, cwd: Path, encoders: list | None = None):
    """Run FFmpeg with QSV hardware acceleration and libx264 fallback."""
    global _qsv_ok
    if encoders is None:
        encoders = []
        if _qsv_ok is not False:
            encoders.append(("qsv", ["nv12", "-c:v", "h264_qsv", "-global_quality", "23", "-preset", "veryfast"]))
        encoders.append(("x264", ["yuv420p", "-c:v", "libx264", "-crf", "22", "-preset", "superfast"]))
    err = None
    for label, enc in encoders:
        p = subprocess.run(base + enc + [out_name], cwd=cwd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=RENDER_SECONDS)
        if p.returncode == 0:
            if label == "qsv":
                _qsv_ok = True
            return
        err = p.stderr[-1200:]
        if label == "qsv":
            _qsv_ok = False
    raise RuntimeError(f"Render failed: {err}")


def _pick_best_cover(mp4_name: str, cover_name: str, dur: float, cwd: Path):
    """Sample candidate frames from a rendered clip and save the sharpest bright frame as cover."""
    candidates = [t for t in [1.5, 2.5, 4.0, 6.0, 8.5] if t < max(1.2, dur - 1.0)]
    if not candidates:
        candidates = [max(0.5, dur / 3)]

    best_frame, best_score = None, -1
    for ct in candidates:
        cand_jpg = cwd / f"cand_{ct:.1f}.jpg"
        p = subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{ct:.2f}", "-i", mp4_name,
                            "-frames:v", "1", "-q:v", "2", str(cand_jpg)],
                           cwd=cwd, capture_output=True, creationflags=NO_WINDOW)
        if p.returncode == 0 and cand_jpg.is_file():
            try:
                from PIL import Image, ImageStat
                with Image.open(cand_jpg) as img:
                    stat = ImageStat.Stat(img)
                    mean_b = sum(stat.mean[:3]) / 3.0
                    std_b = sum(stat.stddev[:3]) / 3.0
                    score = (mean_b * 1.5 + std_b * 2.0) if mean_b > 30 else mean_b * 0.2
                    if score > best_score:
                        best_score = score
                        best_frame = cand_jpg
            except Exception:
                best_frame = cand_jpg
                break

    if best_frame and best_frame.is_file():
        shutil.copyfile(str(best_frame), str(cwd / cover_name))
    else:
        cover_t = min(2.5, max(1.0, dur / 3))
        run(["ffmpeg", "-y", "-v", "error", "-ss", f"{cover_t:.2f}", "-i", mp4_name, "-frames:v", "1",
             "-q:v", "2", cover_name], cwd=cwd)


def render_compilation(clip_paths: list[Path], out_dir: Path, name: str) -> dict | None:
    """Stitch the climax of 3 already-rendered vertical clips into one ~26s compilation Short."""
    valid = [Path(p) for p in clip_paths if Path(p).is_file()]
    if len(valid) < 3:
        return None
    valid = valid[:3]
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        inputs, filters = [], []
        concat_inputs = []
        total_dur = 0.0
        cut_times = []
        for idx, p in enumerate(valid):
            info = probe(p)
            dur = float(info.get("duration") or 0.0)
            if dur <= 1.0:
                return None
            # For compact 10-16s looped clips, grab from t=0 (where the climax hook lives); for longer clips, slice pre-CTA tail.
            if dur <= 16.0:
                slice_d = min(7.5, dur)
                start_t = 0.0
            elif idx < 2:
                end_t = max(4.0, dur - 2.6)
                slice_d = min(8.5, end_t)
                start_t = max(0.0, end_t - slice_d)
            else:
                slice_d = min(9.5, dur)
                start_t = max(0.0, dur - slice_d)
            total_dur += slice_d
            if idx < 2:
                cut_times.append(total_dur)
            inputs.extend(["-ss", f"{start_t:.2f}", "-t", f"{slice_d:.2f}", "-i", str(p)])
            filters.append(
                f"[{idx}:v]fps={config.OUT_FPS},scale={W}:{H}:force_original_aspect_ratio=decrease,"
                f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS[v{idx}];"
                f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{idx}]"
            )
            concat_inputs.append(f"[v{idx}][a{idx}]")

        bgm_wav = None
        try:
            bgm_wav = bgm.generate_hype_bed(work / "bgm.wav", total_dur, cut_times=tuple(cut_times))
        except Exception:
            bgm_wav = None

        if bgm_wav:
            inputs.extend(["-i", "bgm.wav"])
            a_tail = (
                "concat=n=3:v=1:a=1[vc][ac_raw];"
                "[3:a:0]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.14[bgm_v];"
                "[ac_raw]asplit=2[a_dry][a_sc];"
                "[bgm_v][a_sc]sidechaincompress=threshold=0.04:ratio=6:attack=15:release=250[bgm_d];"
                "[a_dry][bgm_d]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=11[ac]"
            )
        else:
            a_tail = "concat=n=3:v=1:a=1[vc][ac_raw];[ac_raw]loudnorm=I=-14:TP=-1.5:LRA=11[ac]"

        fc = ";".join(filters) + ";" + "".join(concat_inputs) + a_tail
        base = ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", fc,
                "-map", "[vc]", "-map", "[ac]",
                "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", "-pix_fmt"]
        _encode_mp4(base, f"{name}.mp4", work)
        _pick_best_cover(f"{name}.mp4", f"{name}.jpg", total_dur, work)
        shutil.move(str(work / f"{name}.mp4"), str(out_dir / f"{name}.mp4"))
        shutil.move(str(work / f"{name}.jpg"), str(out_dir / f"{name}.jpg"))
        return {"file": f"{name}.mp4", "cover": f"{name}.jpg", "layout": "zoom"}
