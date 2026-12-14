"""Neural Indian Hinglish 2s voiceover intro generator with exact word timings."""
import asyncio
import re
import subprocess
from pathlib import Path

from . import media

VOICE = "en-IN-PrabhatNeural"
VOICE_US = "en-US-GuyNeural"
RATE = "+18%"
PITCH = "+2Hz"


def clean_hook_text(text: str, fallback: str = "") -> str:
    """Turn a clip vo_hook or title into a clean, natural 5-9 word spoken line without emojis/hashtags."""
    raw = str(text or "").strip() or str(fallback or "").strip()
    if not raw:
        return ""
    s = re.sub(r"#\S+", "", raw)
    s = re.sub(r"[^\w\s,'?!.\-]", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" .,-")
    words = s.split()
    if len(words) < 3:
        return ""
    if len(words) > 9:
        s = " ".join(words[:9])
    return s


def _probe_audio_dur(path: Path) -> float:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            text=True, creationflags=media.NO_WINDOW, timeout=10,
        ).strip()
        return float(out)
    except Exception:
        return 0.0


async def _synth_async(text: str, out_mp3: Path, voice: str = VOICE) -> tuple[float, list]:
    import edge_tts
    comm = edge_tts.Communicate(text, voice, rate=RATE, pitch=PITCH, boundary="WordBoundary")
    words = []
    with out_mp3.open("wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                s = chunk["offset"] / 1e7
                d = chunk["duration"] / 1e7
                words.append({"w": chunk["text"], "s": round(s, 2), "e": round(s + max(0.06, d), 2)})
    dur = _probe_audio_dur(out_mp3)
    return dur, words


def synthesize_intro_hook(text: str, out_mp3: Path, max_sec: float = 3.1, voice: str | None = None) -> tuple[Path, float, list] | None:
    """Synthesize a crisp 2-3s voiceover MP3 + word timings; returns None on failure/offline."""
    clean = clean_hook_text(text)
    if not clean:
        return None
    selected_voice = voice or VOICE
    try:
        out_mp3.parent.mkdir(parents=True, exist_ok=True)
        loop = asyncio.new_event_loop()
        try:
            dur, words = loop.run_until_complete(asyncio.wait_for(_synth_async(clean, out_mp3, selected_voice), timeout=10.0))
        finally:
            loop.close()
        if not out_mp3.is_file() or out_mp3.stat().st_size < 1000:
            return None
        last_e = (words[-1]["e"] + 0.15) if words else dur
        active_dur = round(max(1.2, min(max_sec, last_e or dur or 2.5)), 2)
        trimmed_words = [w for w in words if w["s"] < active_dur]
        return out_mp3, active_dur, trimmed_words
    except Exception:
        return None
