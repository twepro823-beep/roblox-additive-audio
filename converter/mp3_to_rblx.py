#!/usr/bin/env python3
"""Multi-Resolution Sines + 16-Band Formant Noise (MR-SMS) converter for Roblox.

Key DSP breakthroughs over standard single-window STFT additive synthesis:
  1. Multi-Resolution (3-window) Harmonic Analysis (mirrors human cochlea):
       - Low  (40..320 Hz):   n_fft=8192, win_length=3584 (162 ms) -> razor-sharp bass separation
       - Mid  (320..2400 Hz): n_fft=4096, win_length=1536 (69.7 ms) -> crisp vocals & phrasing
       - High (2400..7200 Hz): n_fft=2048, win_length=768 (34.8 ms) -> tight transients, zero smear
  2. Adaptive peak spacing (closer in bass, cleaner in mids/highs) + log-parabolic interpolation
     encoded as quarter-Hz uint16 (0.25 Hz precision, 40..7200 Hz).
  3. Offline continuous sinusoidal partial tracker (persistent slots 0..127 -> O(128) in Luau).
  4. 16 log-spaced bandpass noise bands (120..10,000 Hz, ~half-octave spacing) driven by
     percussive stem + subtle harmonic residual for realistic snares, claps, hi-hats & vocal breath.

Binary format (little-endian, headerless stream of frames):
  - Frame rate: 60 fps (hop_length = round(22050 / 60) = 368)
  - Per-frame payload (FRAME_STRIDE = 400 bytes):
      * 128 pre-tracked harmonic slots x 3 bytes: struct.pack("<HB", freq_quarter_hz, amp_u8)
      * 16 log-spaced noise bands x 1 byte: struct.pack("<16B", ...)
  - Bytes per second: 400 * 60 = 24,000 bytes (10s chunk = 240,000 bytes)
"""

from __future__ import annotations

import argparse
import functools
import http.server
import os
import socketserver
import struct
import sys
from pathlib import Path

import librosa
import numpy as np

SAMPLE_RATE = 22050
FPS = 60
VOICES_PER_FRAME = 128
BYTES_PER_VOICE = 3

# 16 log-spaced noise bands (~half-octave spacing across 120..10,000 Hz)
NOISE_BANDS: tuple[tuple[float, float], ...] = (
    (120.0, 175.0),
    (175.0, 245.0),
    (245.0, 345.0),
    (345.0, 480.0),
    (480.0, 670.0),
    (670.0, 930.0),
    (930.0, 1280.0),
    (1280.0, 1750.0),
    (1750.0, 2350.0),
    (2350.0, 3100.0),
    (3100.0, 4050.0),
    (4050.0, 5200.0),
    (5200.0, 6450.0),
    (6450.0, 7750.0),
    (7750.0, 8900.0),
    (8900.0, 10000.0),
)
NOISE_BAND_COUNT = len(NOISE_BANDS)  # 16
BYTES_PER_FRAME = VOICES_PER_FRAME * BYTES_PER_VOICE + NOISE_BAND_COUNT  # 400
FREQ_SCALE = 4.0
MIN_FREQ_HZ = 40.0
MAX_FREQ_HZ = 7200.0  # PlaybackSpeed <= 16.36
CONTINUE_FREQ_RATIO = 0.048
NOISE_GATE_U8 = 2
NOISE_BAND_GATE_U8 = 3

# Multi-resolution STFT definitions: (lo_hz, hi_hz, n_fft, win_length, min_spacing_hz)
MR_BANDS: tuple[tuple[float, float, int, int, float], ...] = (
    (40.0, 320.0, 8192, 3584, 11.0),
    (320.0, 2400.0, 4096, 1536, 16.0),
    (2400.0, 7200.0, 2048, 768, 28.0),
)


def _extract_band_peaks(
    mag_frame: np.ndarray,
    log_mag_frame: np.ndarray,
    *,
    sr: int,
    n_fft: int,
    lo_hz: float,
    hi_hz: float,
    min_spacing_hz: float,
    max_peaks: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Extract true spectral peaks in [lo_hz, hi_hz] with log-parabolic interpolation."""
    n_bins = mag_frame.shape[0]
    min_bin = max(1, int(np.ceil(lo_hz * n_fft / sr)))
    max_bin = min(n_bins - 2, int(np.floor(hi_hz * n_fft / sr)))
    if max_bin <= min_bin:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32)

    center = mag_frame[min_bin : max_bin + 1]
    left = mag_frame[min_bin - 1 : max_bin]
    right = mag_frame[min_bin + 1 : max_bin + 2]
    is_peak = (center > left) & (center >= right) & (center > 0.0)
    peak_bins = np.nonzero(is_peak)[0] + min_bin

    if peak_bins.size == 0:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32)

    order = np.argsort(-mag_frame[peak_bins])
    peak_bins = peak_bins[order]
    min_spacing_bins = max(2, int(np.round(min_spacing_hz * n_fft / sr)))

    selected_bins: list[int] = []
    for b in peak_bins:
        bi = int(b)
        if all(abs(bi - sb) >= min_spacing_bins for sb in selected_bins):
            selected_bins.append(bi)
            if len(selected_bins) >= max_peaks:
                break

    if not selected_bins:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32)

    sb_arr = np.asarray(selected_bins, dtype=np.int32)
    alpha = log_mag_frame[sb_arr - 1]
    beta = log_mag_frame[sb_arr]
    gamma = log_mag_frame[sb_arr + 1]

    denom = alpha - 2.0 * beta + gamma
    delta = np.where(np.abs(denom) > 1e-12, 0.5 * (alpha - gamma) / denom, 0.0)
    delta = np.clip(delta, -0.5, 0.5)

    true_bins = sb_arr.astype(np.float64) + delta
    true_freqs = (true_bins * (sr / n_fft)).astype(np.float32)
    true_mags = np.exp(beta - 0.25 * (alpha - gamma) * delta).astype(np.float32)
    return true_freqs, true_mags


def _track_partials_into_slots(
    frame_peaks: list[tuple[np.ndarray, np.ndarray]],
    voices: int,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Assign frame peaks into persistent slots 0..voices-1 for smooth trajectories."""
    n_frames = len(frame_peaks)
    slot_freqs = np.zeros((n_frames, voices), dtype=np.float32)
    slot_mags = np.zeros((n_frames, voices), dtype=np.float32)

    prev_freq = np.zeros(voices, dtype=np.float32)
    prev_mag = np.zeros(voices, dtype=np.float32)
    idle_age = np.full(voices, 1000, dtype=np.int32)

    continued_count = 0
    total_active_prev = 0

    for fi in range(n_frames):
        freqs, mags = frame_peaks[fi]
        n_p = freqs.size
        used_peak = np.zeros(n_p, dtype=bool)
        used_slot = np.zeros(voices, dtype=bool)

        active_slots = np.nonzero(prev_mag > 0.0)[0]
        total_active_prev += active_slots.size
        if active_slots.size > 0 and n_p > 0:
            active_order = active_slots[np.argsort(-prev_mag[active_slots])]
            for s in active_order:
                sf = prev_freq[s]
                max_diff = sf * CONTINUE_FREQ_RATIO
                best_p = -1
                best_diff = max_diff
                for p in range(n_p):
                    if not used_peak[p]:
                        diff = abs(float(freqs[p] - sf))
                        if diff <= best_diff:
                            best_diff = diff
                            best_p = p
                if best_p >= 0:
                    used_peak[best_p] = True
                    used_slot[s] = True
                    slot_freqs[fi, s] = freqs[best_p]
                    slot_mags[fi, s] = mags[best_p]
                    idle_age[s] = 0
                    continued_count += 1

        free_slots = np.nonzero(~used_slot)[0]
        if free_slots.size > 0 and n_p > 0:
            free_order = free_slots[np.argsort(-idle_age[free_slots])]
            free_idx = 0
            for p in range(n_p):
                if used_peak[p]:
                    continue
                if free_idx >= free_order.size:
                    break
                s = free_order[free_idx]
                free_idx += 1
                used_slot[s] = True
                slot_freqs[fi, s] = freqs[p]
                slot_mags[fi, s] = mags[p]
                idle_age[s] = 0

        idle_age[~used_slot] += 1
        prev_freq = slot_freqs[fi]
        prev_mag = slot_mags[fi]

    cont_rate = (continued_count / total_active_prev * 100.0) if total_active_prev > 0 else 0.0
    return slot_freqs, slot_mags, cont_rate


def convert_audio_to_bin(
    input_path: Path,
    output_path: Path,
    *,
    fps: int = FPS,
    sample_rate: int = SAMPLE_RATE,
    voices: int = VOICES_PER_FRAME,
) -> dict[str, float | int]:
    """Run Multi-Resolution HPSS + offline partial tracking + 16-band noise extraction."""
    hop_length = max(1, round(sample_rate / fps))

    print(f"Loading {input_path} (mono, {sample_rate} Hz)...")
    y, sr = librosa.load(str(input_path), sr=sample_rate, mono=True)
    duration = float(librosa.get_duration(y=y, sr=sr))

    print("Running lossless HPSS (margin=1.0)...")
    y_harm, y_perc = librosa.effects.hpss(y, margin=(1.0, 1.0))

    # Build 3 multi-resolution harmonic STFTs, normalized to a common amplitude scale.
    print("Running 3-band multi-resolution STFTs (8192/4096/2048)...")
    mr_data: list[tuple[np.ndarray, np.ndarray, float, float, int, float]] = []
    n_frames = 0
    for lo_hz, hi_hz, n_fft, win_len, min_sp_hz in MR_BANDS:
        # Scale by 2 / sum(hann_window) so peak magnitudes match true sine amplitudes across all 3 windows!
        win = np.hanning(win_len)
        amp_scale = 2.0 / float(np.sum(win))
        stft_m = librosa.stft(
            y_harm, n_fft=n_fft, win_length=win_len, hop_length=hop_length, window="hann"
        )
        mag = np.abs(stft_m) * amp_scale
        log_mag = np.log(mag + 1e-12)
        if n_frames == 0:
            n_frames = mag.shape[1]
        else:
            n_frames = min(n_frames, mag.shape[1])
        mr_data.append((mag, log_mag, lo_hz, hi_hz, n_fft, min_sp_hz))

    # Sharp transient STFT on percussive stem for 16-band noise envelope.
    perc_n_fft = 2048
    perc_win = 768  # 34.8 ms crisp drum transients
    perc_stft = librosa.stft(
        y_perc, n_fft=perc_n_fft, win_length=perc_win, hop_length=hop_length, window="hann"
    )
    perc_mag = np.abs(perc_stft)
    perc_freqs = librosa.fft_frequencies(sr=sr, n_fft=perc_n_fft)
    n_perc_frames = perc_mag.shape[1]
    perc_band_masks = [(perc_freqs >= lo) & (perc_freqs < hi) for (lo, hi) in NOISE_BANDS]

    # Also compute upper-band full-mix STFT energy so vocal air/sibilance isn't missed.
    full_stft = librosa.stft(
        y, n_fft=perc_n_fft, win_length=perc_win, hop_length=hop_length, window="hann"
    )
    full_mag = np.abs(full_stft)
    n_full_frames = full_mag.shape[1]

    print(f"Extracting multi-resolution peaks (top {voices}/frame) + 16-band noise envelopes...")
    frame_peaks: list[tuple[np.ndarray, np.ndarray]] = []
    all_noise = np.zeros((n_frames, NOISE_BAND_COUNT), dtype=np.float32)

    for fi in range(n_frames):
        f_parts: list[np.ndarray] = []
        m_parts: list[np.ndarray] = []
        for mag, log_mag, lo_hz, hi_hz, n_fft, min_sp_hz in mr_data:
            pf, pm = _extract_band_peaks(
                mag[:, fi],
                log_mag[:, fi],
                sr=sr,
                n_fft=n_fft,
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
                top_order = np.argsort(-all_m)[:voices]
                all_f = all_f[top_order]
                all_m = all_m[top_order]
            frame_peaks.append((all_f, all_m))
        else:
            frame_peaks.append(
                (np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32))
            )

        pfi = min(fi, n_perc_frames - 1)
        ffi = min(fi, n_full_frames - 1)
        for bi in range(NOISE_BAND_COUNT):
            mask = perc_band_masks[bi]
            p_vals = perc_mag[mask, pfi]
            p_rms = float(np.sqrt(np.mean(p_vals * p_vals))) if p_vals.size > 0 else 0.0
            # Above 3.1 kHz, blend full-mix energy so hi-hats, cymbals & breath track accurately.
            if bi >= 10:
                f_vals = full_mag[mask, ffi]
                f_rms = float(np.sqrt(np.mean(f_vals * f_vals))) if f_vals.size > 0 else 0.0
                all_noise[fi, bi] = 0.55 * p_rms + 0.45 * f_rms
            else:
                all_noise[fi, bi] = p_rms

    print("Tracking continuous sinusoidal partials into persistent slots 0..127...")
    slot_freqs, slot_mags, cont_rate = _track_partials_into_slots(frame_peaks, voices)
    print(f"Partial continuity rate: {cont_rate:.1f}%")

    # Normalize harmonic amplitudes at p99.5.
    active_mags = slot_mags[slot_mags > 0.0]
    if active_mags.size > 0:
        norm_ref = float(np.percentile(active_mags, 99.5))
        if norm_ref <= 0.0:
            norm_ref = float(np.max(active_mags))
        top_amps = np.clip(np.rint((slot_mags / norm_ref) * 255.0), 0, 255).astype(np.uint8)
        top_amps[top_amps < NOISE_GATE_U8] = 0
    else:
        top_amps = np.zeros_like(slot_mags, dtype=np.uint8)

    # Normalize each of the 16 noise bands independently at p99.0.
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
    frame_stride = voices * BYTES_PER_VOICE + NOISE_BAND_COUNT
    packed = bytearray(n_frames * frame_stride)

    offset = 0
    for fi in range(n_frames):
        f_row_q = freq_q[fi]
        a_row = top_amps[fi]
        for v in range(voices):
            voice_packer.pack_into(packed, offset, int(f_row_q[v]), int(a_row[v]))
            offset += BYTES_PER_VOICE
        noise_packer.pack_into(packed, offset, *(int(x) for x in noise_u8[fi]))
        offset += NOISE_BAND_COUNT

    output_path.write_bytes(packed)

    return {
        "duration_s": duration,
        "frames": n_frames,
        "voices": voices,
        "fps": fps,
        "hop_length": hop_length,
        "bytes": len(packed),
        "bytes_per_frame": frame_stride,
        "continuity_pct": cont_rate,
    }


def serve_directory(directory: Path, host: str, port: int) -> None:
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler,
        directory=str(directory.resolve()),
    )

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    with ReusableTCPServer((host, port), handler) as httpd:
        print(f"Serving {directory.resolve()} at http://{host}:{port}/")
        print("Press Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert an MP3 into Multi-Resolution Sines + 16-Band Noise binary frames."
    )
    parser.add_argument("input", type=Path, help="Path to input .mp3 audio file.")
    parser.add_argument("-o", "--output", type=Path, default=None)
    parser.add_argument("--fps", type=int, default=FPS)
    parser.add_argument("--voices", type=int, default=VOICES_PER_FRAME)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.input.is_file():
        print(f"Error: input file not found: {args.input}", file=sys.stderr)
        return 1
    output_path = args.output or args.input.with_suffix(".bin")
    stats = convert_audio_to_bin(args.input, output_path, fps=args.fps, voices=args.voices)
    print(
        f"Wrote {output_path} ({stats['bytes']:,} bytes, {stats['frames']} frames @ {stats['fps']} fps, "
        f"{stats['bytes_per_frame']} bytes/frame, {stats['continuity_pct']:.1f}% continuity)"
    )
    if args.serve:
        print(f"Studio HTTP URL: http://{args.host}:{args.port}/{os.path.basename(output_path)}")
        serve_directory(output_path.parent, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
