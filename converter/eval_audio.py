#!/usr/bin/env python3
"""Multi-section objective audio quality evaluator comparing mthw.mp3 vs synthesized .bin."""

from __future__ import annotations

import argparse
import pathlib
import numpy as np
import librosa
import scipy.signal as sig

SR = 22050
HOP = 368
EVAL_SECTIONS = [
    ("intro", 1200, 300),   # ~20s-25s
    ("verse", 3600, 300),   # ~60s-65s
    ("chorus", 6000, 300),  # ~100s-105s
    ("outro", 10200, 300),  # ~170s-175s
]
NOISE_BANDS = [
    (120.0, 175.0), (175.0, 245.0), (245.0, 345.0), (345.0, 480.0),
    (480.0, 670.0), (670.0, 930.0), (930.0, 1280.0), (1280.0, 1750.0),
    (1750.0, 2350.0), (2350.0, 3100.0), (3100.0, 4050.0), (4050.0, 5200.0),
    (5200.0, 6450.0), (6450.0, 7750.0), (7750.0, 8900.0), (8900.0, 10000.0),
]


def synthesize_section(
    voices_sec: np.ndarray,
    noise_sec: np.ndarray,
    *,
    num_voices: int,
    num_noise: int,
    compand_mode: str = "linear",
    target_gain: float = 0.80,
    max_sum: float = 1.95,
    max_rms: float = 0.58,
    noise_gains: list[float] | None = None,
    noise_gate: int = 28,
) -> tuple[np.ndarray, np.ndarray]:
    """Synthesize sines-only and sines+noise waveforms for a section."""
    num_f = voices_sec.shape[0]
    n_samples = num_f * HOP
    y_sine = np.zeros(n_samples, dtype=np.float64)
    phases = np.zeros(num_voices, dtype=np.float64)
    t_idx = np.arange(HOP, dtype=np.float64)

    for fi in range(num_f):
        freqs = voices_sec[fi]["freq_q"] * 0.25
        amps = voices_sec[fi]["amp"] / 255.0
        if compand_mode == "sqrt":
            amps = amps * amps
        elif compand_mode == "mu":
            amps = (np.power(64.0, amps) - 1.0) / 63.0
        sum_a = float(np.sum(amps))
        rms_a = float(np.sqrt(np.sum(amps * amps)))
        scale = min(
            target_gain,
            (max_sum / sum_a) if sum_a > 0 else 0.0,
            (max_rms / rms_a) if rms_a > 0 else 0.0,
        )
        gains = amps * scale
        block = np.zeros(HOP, dtype=np.float64)
        for v in range(num_voices):
            g = gains[v]
            f = freqs[v]
            if g > 0.001 and f > 0.0:
                inc = 2.0 * np.pi * f / SR
                block += g * np.sin(phases[v] + inc * t_idx)
                phases[v] = (phases[v] + inc * HOP) % (2.0 * np.pi)
        y_sine[fi * HOP : (fi + 1) * HOP] = block

    y_mix = y_sine.copy()
    if num_noise > 0 and noise_gains is not None:
        rng = np.random.default_rng(123)
        base_n = rng.standard_normal(n_samples)
        base_n = base_n / (np.max(np.abs(base_n)) + 1e-12) * 0.707
        for bi in range(min(num_noise, len(NOISE_BANDS))):
            lo, hi = NOISE_BANDS[bi]
            sos = sig.butter(2, [lo / (SR / 2), hi / (SR / 2)], btype="bandpass", output="sos")
            nf = sig.sosfilt(sos, base_n)
            raw_env = noise_sec[:, bi].astype(np.float64)
            gated = np.where(raw_env < noise_gate, 0.0, ((raw_env - noise_gate) / (255.0 - noise_gate)) ** 2)
            env = np.repeat(gated, HOP)[:n_samples]
            y_mix += nf * env * noise_gains[bi]

    return y_sine, y_mix


def evaluate(bin_path: pathlib.Path, mp3_path: pathlib.Path, num_voices: int, num_noise: int, compand_mode: str = "linear") -> None:
    stride = num_voices * 3 + num_noise
    data = bin_path.read_bytes()
    assert len(data) % stride == 0, f"Size {len(data)} not divisible by stride {stride}"
    n_frames = len(data) // stride
    raw = np.frombuffer(data, dtype=np.uint8).reshape(n_frames, stride)
    voices_all = raw[:, : num_voices * 3].view(np.dtype([("freq_q", "<u2"), ("amp", "u1")])).reshape(n_frames, num_voices)
    noise_all = raw[:, num_voices * 3 :] if num_noise > 0 else np.zeros((n_frames, 0), dtype=np.uint8)

    y_orig, _ = librosa.load(str(mp3_path), sr=SR, mono=True)

    # Global structural metrics
    freqs_all = voices_all["freq_q"] * 0.25
    amps_all = voices_all["amp"]
    both = (freqs_all[:-1] > 0) & (freqs_all[1:] > 0)
    rel_jump = np.abs(freqs_all[1:][both] - freqs_all[:-1][both]) / np.maximum(freqs_all[:-1][both], 1.0)
    cont_pct = float(np.mean(rel_jump <= 0.05)) * 100.0 if rel_jump.size else 0.0

    # Beating pairs (<=15 Hz apart in same frame)
    sample_f = np.sort(freqs_all[::10], axis=1)
    diffs = np.diff(sample_f, axis=1)
    vp = (sample_f[:, :-1] > 0) & (sample_f[:, 1:] > 0)
    beat_pct = float(np.mean(diffs[vp] <= 15.0)) * 100.0 if np.any(vp) else 0.0

    mean_active = float(np.mean((amps_all > 0).sum(axis=1)))
    noise_zero_pct = float(np.mean(noise_all == 0)) * 100.0 if num_noise > 0 else 100.0

    print(f"=== {bin_path.name} ({len(data):,} bytes, {n_frames} frames, {num_voices} voices, {num_noise} noise bands) ===")
    print(f"Active voices/frame: {mean_active:.1f}/{num_voices} | Slot continuity (<=5%): {cont_pct:.1f}% | Beating <=15Hz: {beat_pct:.2f}% | Noise silent: {noise_zero_pct:.1f}%")

    default_ng = [0.045, 0.045, 0.040, 0.035, 0.035, 0.035, 0.035, 0.040, 0.045, 0.050, 0.055, 0.060, 0.065, 0.070, 0.070, 0.065]
    corrs_sin, lsds_sin, corrs_mix, lsds_mix = [], [], [], []
    print(f"{'Section':8s} {'SinCorr':>8s} {'SinLSD':>8s} {'MixCorr':>8s} {'MixLSD':>8s} {'Peak':>6s} {'RMS dB':>7s}")
    for name, sf, nf in EVAL_SECTIONS:
        if sf + nf > n_frames or (sf + nf) * HOP > len(y_orig):
            continue
        y_ref = y_orig[sf * HOP : (sf + nf) * HOP]
        y_sin, y_mix = synthesize_section(
            voices_all[sf : sf + nf],
            noise_all[sf : sf + nf],
            num_voices=num_voices,
            num_noise=num_noise,
            compand_mode=compand_mode,
            noise_gains=default_ng[:num_noise],
        )
        mr = np.log(librosa.feature.melspectrogram(y=y_ref, sr=SR, n_mels=64) + 1e-7).ravel()
        ms = np.log(librosa.feature.melspectrogram(y=y_sin, sr=SR, n_mels=64) + 1e-7).ravel()
        mm = np.log(librosa.feature.melspectrogram(y=y_mix, sr=SR, n_mels=64) + 1e-7).ravel()
        cs = float(np.corrcoef(mr, ms)[0, 1])
        ls = float(np.sqrt(np.mean((mr - ms) ** 2)))
        cm = float(np.corrcoef(mr, mm)[0, 1])
        lm = float(np.sqrt(np.mean((mr - mm) ** 2)))
        pk = float(np.max(np.abs(y_mix)))
        rms_db = 20.0 * np.log10(float(np.sqrt(np.mean(y_mix * y_mix))) + 1e-9)
        corrs_sin.append(cs); lsds_sin.append(ls); corrs_mix.append(cm); lsds_mix.append(lm)
        print(f"{name:8s} {cs:8.4f} {ls:8.4f} {cm:8.4f} {lm:8.4f} {pk:6.3f} {rms_db:7.1f}")

    print(f"{'AVERAGE':8s} {np.mean(corrs_sin):8.4f} {np.mean(lsds_sin):8.4f} {np.mean(corrs_mix):8.4f} {np.mean(lsds_mix):8.4f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("bin_path", type=pathlib.Path)
    ap.add_argument("--mp3", type=pathlib.Path, default=pathlib.Path("/home/sam/Projects/roblox-additive-audio/audio/mthw.mp3"))
    ap.add_argument("--voices", type=int, default=128)
    ap.add_argument("--noise", type=int, default=16)
    ap.add_argument("--compand", action="store_true")
    ap.add_argument("--compand-mode", choices=["linear", "sqrt", "mu"], default=None)
    args = ap.parse_args()
    cm = args.compand_mode or ("sqrt" if args.compand else "linear")
    evaluate(args.bin_path, args.mp3, args.voices, args.noise, compand_mode=cm)
