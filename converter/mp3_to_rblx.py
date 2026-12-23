#!/usr/bin/env python3
"""MR-SMS v2: Multi-Resolution STFT + Iterative Main-Lobe Subtraction (CLEAN)
+ Optimal Hungarian Partial Tracking + Quadratic Companding + Pure-Percussive 16-Band Noise.

Binary format (little-endian, headerless stream of frames):
  - Frame rate: 60 fps (hop_length = 368 @ 22050 Hz)
  - Per-frame payload (FRAME_STRIDE = voices * 3 + 16):
      * `voices` harmonic slots x 3 bytes: struct.pack("<HB", freq_quarter_hz, amp_comp_u8)
        - freq_hz = freq_quarter_hz * 0.25 (0.25 Hz precision, 35..8800 Hz)
        - amp_linear = (amp_comp_u8 / 255.0) ** 2  (quadratic companding: ~4x finer quiet resolution!)
      * 16 pure-percussive log-spaced noise bands x 1 byte: struct.pack("<16B", ...)
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

import librosa
import numpy as np
from scipy.optimize import linear_sum_assignment

SAMPLE_RATE = 44100  # 44100 / 735 = 60.000000 fps EXACT (zero drift across entire song!)
FPS = 60
BYTES_PER_VOICE = 3
FREQ_SCALE = 4.0

NOISE_BANDS: tuple[tuple[float, float], ...] = (
    (120.0, 175.0), (175.0, 245.0), (245.0, 345.0), (345.0, 480.0),
    (480.0, 670.0), (670.0, 930.0), (930.0, 1280.0), (1280.0, 1750.0),
    (1750.0, 2350.0), (2350.0, 3100.0), (3100.0, 4050.0), (4050.0, 5200.0),
    (5200.0, 6450.0), (6450.0, 7750.0), (7750.0, 8900.0), (8900.0, 10000.0),
)
NOISE_BAND_COUNT = len(NOISE_BANDS)

# Multi-resolution bands @ 44.1kHz: (lo_hz, hi_hz, n_fft, win_len, min_spacing_hz)
MR_BANDS: tuple[tuple[float, float, int, int, float], ...] = (
    (35.0, 300.0, 16384, 7168, 8.0),
    (300.0, 2400.0, 8192, 3072, 11.0),
    (2400.0, 8800.0, 4096, 1536, 22.0),
)
CONTINUE_FREQ_RATIO = 0.045
NOISE_BAND_GATE_U8 = 18


def _extract_clean_peaks_band(
    mag_frame: np.ndarray,
    *,
    sr: int,
    n_fft: int,
    win_len: int,
    lo_hz: float,
    hi_hz: float,
    min_spacing_hz: float,
    max_peaks: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Iterative peak picking with Hann main-lobe suppression so quiet harmonies aren't masked."""
    work = mag_frame.copy()
    n_bins = work.shape[0]
    min_bin = max(2, int(np.ceil(lo_hz * n_fft / sr)))
    max_bin = min(n_bins - 3, int(np.floor(hi_hz * n_fft / sr)))
    if max_bin <= min_bin:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32)

    # Approximate Hann main-lobe half-width in bins for subtraction mask
    lobe_hw = max(2, int(np.ceil(1.6 * n_fft / win_len)))
    min_sp_bins = max(2, int(np.round(min_spacing_hz * n_fft / sr)))
    suppress_hw = max(min_sp_bins, lobe_hw)

    # Dynamic floor relative to band max avoids extracting pure numerical noise
    band_max = float(np.max(work[min_bin : max_bin + 1]))
    if band_max <= 1e-8:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32)
    stop_thresh = band_max * 0.004

    freqs_out: list[float] = []
    mags_out: list[float] = []

    for _ in range(max_peaks):
        sub = work[min_bin : max_bin + 1]
        rel_idx = int(np.argmax(sub))
        pk_val = float(sub[rel_idx])
        if pk_val <= stop_thresh:
            break

        b = min_bin + rel_idx
        alpha = float(np.log(max(mag_frame[b - 1], 1e-12)))
        beta = float(np.log(max(mag_frame[b], 1e-12)))
        gamma = float(np.log(max(mag_frame[b + 1], 1e-12)))

        denom = alpha - 2.0 * beta + gamma
        if abs(denom) > 1e-12:
            delta = float(np.clip(0.5 * (alpha - gamma) / denom, -0.5, 0.5))
        else:
            delta = 0.0

        true_freq = (b + delta) * (sr / n_fft)
        true_mag = float(np.exp(beta - 0.25 * (alpha - gamma) * delta))

        freqs_out.append(true_freq)
        mags_out.append(true_mag)

        # Suppress main lobe + side-lobe neighborhood so next iteration uncovers masked harmonics!
        s_lo = max(min_bin, b - suppress_hw)
        s_hi = min(max_bin + 1, b + suppress_hw + 1)
        work[s_lo:s_hi] = 0.0

    return np.asarray(freqs_out, dtype=np.float32), np.asarray(mags_out, dtype=np.float32)


def _track_partials_hungarian(
    frame_peaks: list[tuple[np.ndarray, np.ndarray]],
    voices: int,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Global minimum-cost Hungarian assignment of peaks into persistent voice slots."""
    n_frames = len(frame_peaks)
    slot_freqs = np.zeros((n_frames, voices), dtype=np.float32)
    slot_mags = np.zeros((n_frames, voices), dtype=np.float32)

    prev_freq = np.zeros(voices, dtype=np.float32)
    prev_mag = np.zeros(voices, dtype=np.float32)
    idle_age = np.full(voices, 1000, dtype=np.int32)

    continued = 0
    total_active_prev = 0
    BIG = 1e6

    for fi in range(n_frames):
        freqs, mags = frame_peaks[fi]
        n_p = freqs.size
        used_peak = np.zeros(n_p, dtype=bool)
        used_slot = np.zeros(voices, dtype=bool)

        active_slots = np.nonzero(prev_mag > 0.0)[0]
        total_active_prev += active_slots.size

        if active_slots.size > 0 and n_p > 0:
            sf = prev_freq[active_slots][:, None]
            pf = freqs[None, :]
            rel_diff = np.abs(pf - sf) / np.maximum(sf, 1.0)
            cost = np.where(rel_diff <= CONTINUE_FREQ_RATIO, rel_diff, BIG)

            # Fast row-wise check: skip rows/cols with zero valid matches
            valid_rows = np.any(cost < BIG, axis=1)
            valid_cols = np.any(cost < BIG, axis=0)
            vr_idx = np.nonzero(valid_rows)[0]
            vc_idx = np.nonzero(valid_cols)[0]

            if vr_idx.size > 0 and vc_idx.size > 0:
                sub_cost = cost[np.ix_(vr_idx, vc_idx)]
                r_ind, c_ind = linear_sum_assignment(sub_cost)
                for ri, ci in zip(r_ind, c_ind):
                    if sub_cost[ri, ci] < BIG:
                        s = int(active_slots[vr_idx[ri]])
                        p = int(vc_idx[ci])
                        used_slot[s] = True
                        used_peak[p] = True
                        slot_freqs[fi, s] = freqs[p]
                        slot_mags[fi, s] = mags[p]
                        idle_age[s] = 0
                        continued += 1

        # Birth remaining peaks into longest-idle free slots
        free_slots = np.nonzero(~used_slot)[0]
        if free_slots.size > 0 and n_p > 0:
            free_order = free_slots[np.argsort(-idle_age[free_slots])]
            free_idx = 0
            for p in range(n_p):
                if used_peak[p]:
                    continue
                if free_idx >= free_order.size:
                    break
                s = int(free_order[free_idx])
                free_idx += 1
                used_slot[s] = True
                slot_freqs[fi, s] = freqs[p]
                slot_mags[fi, s] = mags[p]
                idle_age[s] = 0

        idle_age[~used_slot] += 1
        prev_freq = slot_freqs[fi]
        prev_mag = slot_mags[fi]

    cont_rate = (continued / total_active_prev * 100.0) if total_active_prev > 0 else 0.0
    return slot_freqs, slot_mags, cont_rate


def convert_v2(
    input_path: Path,
    output_path: Path,
    *,
    voices: int = 128,
    fps: int = FPS,
    sample_rate: int = SAMPLE_RATE,
    compand: bool = True,
) -> dict[str, float | int]:
    hop_length = max(1, round(sample_rate / fps))
    print(f"Loading {input_path} (mono, {sample_rate} Hz)...")
    y, sr = librosa.load(str(input_path), sr=sample_rate, mono=True)

    print("Running lossless HPSS (margin=1.0)...")
    y_harm, y_perc = librosa.effects.hpss(y, margin=(1.0, 1.0))

    print("Running 3-window multi-resolution STFTs (8192/4096/2048)...")
    mr_data = []
    n_frames = 0
    for lo_hz, hi_hz, n_fft, win_len, min_sp_hz in MR_BANDS:
        win = np.hanning(win_len)
        amp_scale = 2.0 / float(np.sum(win))
        mag = np.abs(
            librosa.stft(y_harm, n_fft=n_fft, win_length=win_len, hop_length=hop_length, window="hann")
        ) * amp_scale
        if n_frames == 0:
            n_frames = mag.shape[1]
        else:
            n_frames = min(n_frames, mag.shape[1])
        mr_data.append((mag, lo_hz, hi_hz, n_fft, win_len, min_sp_hz))

    # Crisp pure-percussive STFT for 16-band noise envelope (zero continuous hiss)
    perc_n_fft = 2048
    perc_win = 768
    perc_mag = np.abs(
        librosa.stft(y_perc, n_fft=perc_n_fft, win_length=perc_win, hop_length=hop_length, window="hann")
    )
    perc_freqs = librosa.fft_frequencies(sr=sr, n_fft=perc_n_fft)
    n_perc_frames = perc_mag.shape[1]
    perc_band_masks = [(perc_freqs >= lo) & (perc_freqs < hi) for (lo, hi) in NOISE_BANDS]

    print(f"Extracting CLEAN peaks (top {voices}/frame) + pure-percussive 16-band noise...")
    frame_peaks: list[tuple[np.ndarray, np.ndarray]] = []
    all_noise = np.zeros((n_frames, NOISE_BAND_COUNT), dtype=np.float32)

    for fi in range(n_frames):
        f_parts, m_parts = [], []
        for mag, lo_hz, hi_hz, n_fft, win_len, min_sp_hz in mr_data:
            pf, pm = _extract_clean_peaks_band(
                mag[:, fi],
                sr=sr,
                n_fft=n_fft,
                win_len=win_len,
                lo_hz=lo_hz,
                hi_hz=hi_hz,
                min_spacing_hz=min_sp_hz,
                max_peaks=voices,
            )
            if pf.size > 0:
                f_parts.append(pf)
                m_parts.append(pm)

        if f_parts:
            all_f = np.concatenate(f_parts)
            all_m = np.concatenate(m_parts)
            if all_m.size > voices:
                top_idx = np.argsort(-all_m)[:voices]
                all_f = all_f[top_idx]
                all_m = all_m[top_idx]
            frame_peaks.append((all_f, all_m))
        else:
            frame_peaks.append((np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32)))

        pfi = min(fi, n_perc_frames - 1)
        for bi, mask in enumerate(perc_band_masks):
            vals = perc_mag[mask, pfi]
            all_noise[fi, bi] = float(np.sqrt(np.mean(vals * vals))) if vals.size > 0 else 0.0

    print(f"Running Hungarian optimal partial tracker ({voices} persistent slots)...")
    slot_freqs, slot_mags, cont_rate = _track_partials_hungarian(frame_peaks, voices)
    print(f"Hungarian continuity: {cont_rate:.1f}%")

    active_mags = slot_mags[slot_mags > 0.0]
    norm_ref = float(np.percentile(active_mags, 99.6)) if active_mags.size > 0 else 1.0
    lin = np.clip(slot_mags / max(norm_ref, 1e-12), 0.0, 1.0)
    if compand:
        top_amps = np.clip(np.rint(np.sqrt(lin) * 255.0), 0, 255).astype(np.uint8)
        top_amps[top_amps < 6] = 0
    else:
        top_amps = np.clip(np.rint(lin * 255.0), 0, 255).astype(np.uint8)
        top_amps[top_amps < 2] = 0

    noise_u8 = np.zeros_like(all_noise, dtype=np.uint8)
    for bi in range(NOISE_BAND_COUNT):
        col = all_noise[:, bi]
        nz = col[col > 0.0]
        if nz.size > 0:
            n_ref = float(np.percentile(nz, 99.0))
            if n_ref > 0.0:
                q = np.clip(np.rint((col / n_ref) * 255.0), 0, 255).astype(np.uint8)
                q[q < NOISE_BAND_GATE_U8] = 0
                noise_u8[:, bi] = q

    freq_q = np.clip(np.rint(slot_freqs * FREQ_SCALE), 0, 65535).astype(np.uint16)
    freq_q[top_amps == 0] = 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    voice_packer = struct.Struct("<HB")
    noise_packer = struct.Struct(f"<{NOISE_BAND_COUNT}B")
    stride = voices * BYTES_PER_VOICE + NOISE_BAND_COUNT
    packed = bytearray(n_frames * stride)

    offset = 0
    for fi in range(n_frames):
        fr = freq_q[fi]
        ar = top_amps[fi]
        for v in range(voices):
            voice_packer.pack_into(packed, offset, int(fr[v]), int(ar[v]))
            offset += BYTES_PER_VOICE
        noise_packer.pack_into(packed, offset, *(int(x) for x in noise_u8[fi]))
        offset += NOISE_BAND_COUNT

    output_path.write_bytes(packed)
    return {
        "frames": n_frames,
        "voices": voices,
        "bytes": len(packed),
        "stride": stride,
        "continuity_pct": cont_rate,
        "compand": int(compand),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("input", type=Path)
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument("--voices", type=int, default=128)
    ap.add_argument("--no-compand", action="store_true")
    args = ap.parse_args()
    stats = convert_v2(args.input, args.output, voices=args.voices, compand=not args.no_compand)
    print(f"Wrote {args.output}: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
