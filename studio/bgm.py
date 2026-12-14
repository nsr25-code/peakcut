"""Procedural copyright-free Phonk / Gaming Hype BGM + transition SFX generator."""
from pathlib import Path

import numpy as np
import soundfile as sf

SR = 48000


def _filtered_noise(n: int, lo_hz: float, hi_hz: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    x = rng.standard_normal(n).astype(np.float64)
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    mask = (freqs >= lo_hz) & (freqs <= hi_hz)
    spec *= mask
    y = np.fft.irfft(spec, n=n)
    mx = np.max(np.abs(y)) or 1.0
    return (y / mx).astype(np.float32)


def generate_hype_bed(out_wav: Path, duration: float, cut_times: tuple[float, ...] = ()) -> Path:
    """Synthesize a clean 132 BPM dark-gaming beat + transition whooshes as 48kHz stereo WAV."""
    dur = max(1.0, float(duration))
    total = int(round(dur * SR))
    t = np.arange(total, dtype=np.float64) / SR
    beat_sec = 60.0 / 132.0

    # 1. Punchy sub-bass groove (carved away from vocal mids 500-2500Hz so speech stays clear)
    notes = (55.0, 55.0, 65.41, 61.74)  # A1, A1, C2, B1
    bar_idx = np.floor(t / (beat_sec * 2.0)).astype(int) % len(notes)
    f0 = np.array(notes)[bar_idx]
    phase = 2.0 * np.pi * np.cumsum(f0) / SR
    bass_env = 0.55 + 0.45 * np.exp(-((t % beat_sec) * 6.5))
    bass = np.tanh(1.6 * np.sin(phase) + 0.45 * np.sin(2.0 * phase)) * bass_env * 0.42

    # 2. Tight punchy kick on beats 0, 2 and syncopated 2.5
    kick = np.zeros(total, dtype=np.float64)
    k_len = int(0.17 * SR)
    kt = np.arange(k_len) / SR
    k_wave = np.sin(2.0 * np.pi * (46.0 * kt + (115.0 / 28.0) * (1.0 - np.exp(-28.0 * kt)))) * np.exp(-18.0 * kt)
    k_wave = np.tanh(k_wave * 1.8) * 0.72
    step = beat_sec
    pos = 0.0
    b_i = 0
    while pos < dur - 0.05:
        if b_i % 4 in (0, 2):
            idx = int(pos * SR)
            end = min(total, idx + k_len)
            kick[idx:end] += k_wave[: end - idx]
        if b_i % 4 == 2:
            sub_idx = int((pos + step * 0.5) * SR)
            if sub_idx < total:
                end = min(total, sub_idx + k_len)
                kick[sub_idx:end] += 0.65 * k_wave[: end - sub_idx]
        pos += step
        b_i += 1

    # 3. Crisp snare on beats 1, 3 and soft 8th-note closed hi-hat
    snare = np.zeros(total, dtype=np.float64)
    s_len = int(0.11 * SR)
    st = np.arange(s_len) / SR
    s_wave = _filtered_noise(s_len, 1100.0, 3800.0, seed=11) * np.exp(-28.0 * st) * 0.28
    pos = step
    while pos < dur - 0.05:
        idx = int(pos * SR)
        end = min(total, idx + s_len)
        snare[idx:end] += s_wave[: end - idx]
        pos += step * 2.0

    hat = np.zeros(total, dtype=np.float64)
    h_len = int(0.032 * SR)
    ht = np.arange(h_len) / SR
    h_wave = _filtered_noise(h_len, 6500.0, 14000.0, seed=23) * np.exp(-95.0 * ht) * 0.14
    pos = 0.0
    while pos < dur - 0.02:
        idx = int(pos * SR)
        end = min(total, idx + h_len)
        hat[idx:end] += h_wave[: end - idx]
        pos += step * 0.5

    # 4. Opening impact at t=0.0s + smooth whoosh over cut transitions
    sfx = np.zeros(total, dtype=np.float64)
    sfx[: min(total, k_len)] += 0.5 * k_wave[: min(total, k_len)]
    w_len = int(0.32 * SR)
    if cut_times and total > w_len:
        wt = np.linspace(-1.0, 1.0, w_len)
        w_env = np.exp(-4.5 * (wt ** 2)) * 0.34
        w_wave = _filtered_noise(w_len, 400.0, 3200.0, seed=37) * w_env
        for ct in cut_times:
            center = int(float(ct) * SR)
            start_i = max(0, center - w_len // 2)
            end_i = min(total, start_i + w_len)
            src_off = max(0, w_len // 2 - center)
            take = end_i - start_i
            if take > 0 and src_off + take <= w_len:
                sfx[start_i:end_i] += w_wave[src_off: src_off + take]

    mono = bass + kick + snare + hat + sfx
    peak = np.max(np.abs(mono)) or 1.0
    if peak > 0.72:
        mono = mono * (0.72 / peak)
    left = np.clip(mono + hat * 0.08, -0.95, 0.95)
    right = np.clip(mono - hat * 0.08, -0.95, 0.95)
    stereo = np.stack([left, right], axis=1).astype(np.float32)

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_wav), stereo, SR, subtype="PCM_16")
    return out_wav
