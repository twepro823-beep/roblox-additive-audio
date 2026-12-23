#!/usr/bin/env python3
"""Convert an MP3 into HPSS + offline partial-tracked Sines + 8-band Noise frames for Roblox.

Binary format (little-endian, headerless stream of frames):
  - Sample rate during STFT: 22050 Hz (mono)
  - Separation: HPSS (librosa.effects.hpss) splits Harmonic vs Percussive stems
  - Harmonic STFT: n_fft=4096, win_length=2048 (92.9 ms Hann, 5.38 Hz grid), hop=368 (~60 fps)
  - Offline partial tracker: assigns peaks into persistent slots 0..127 so each Luau voice
    continuously tracks the same note/harmonic (minimal pitch jumps, zero O(N^2) runtime cost!)
  - Per-frame payload (FRAME_STRIDE = 392 bytes):
      * 128 pre-tracked harmonic slots x 3 bytes: struct.pack("<HB", freq_quarter_hz, amp_u8)
        where freq_hz = freq_quarter_hz * 0.25 (0.25 Hz resolution, 40..4200 Hz)
      * 8 log-spaced noise bands x 1 byte: struct.pack("<8B", ...)
        (percussive stem energy + subtle harmonic upper-band residual for vocal breath)
  - Bytes per second: 392 * 60 = 23,520 bytes (10s chunk = 235,200 bytes)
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
N_FFT = 4096
WIN_LENGTH = 2048
PERC_N_FFT = 2048
PERC_WIN_LENGTH = 1024  # sharper ~46.4 ms window for punchy drum transients
FPS = 60
VOICES_PER_FRAME = 128
BYTES_PER_VOICE = 3
NOISE_BANDS: tuple[tuple[float, float], ...] = (
    (160.0, 320.0),    # 1: kick punch / low tom
    (320.0, 600.0),    # 2: snare thump / body
    (600.0, 1100.0),   # 3: clap / snare crack
    (1100.0, 2000.0),  # 4: mid snap / transient bite
    (2000.0, 3400.0),  # 5: vocal presence / consonants
    (3400.0, 5200.0),  # 6: snare sizzle / crispness
    (5200.0, 7400.0),  # 7: hi-hats
    (7400.0, 10000.0), # 8: air / cymbal shimmer
)
NOISE_BAND_COUNT = len(NOISE_BANDS)
BYTES_PER_FRAME = VOICES_PER_FRAME * BYTES_PER_VOICE + NOISE_BAND_COUNT  # 392
FREQ_SCALE = 4.0
MIN_FREQ_HZ = 40.0
MAX_FREQ_HZ = 6800.0  # covers full vocal presence & synth harmonics (PlaybackSpeed <= 15.45)
MIN_PEAK_SPACING_BINS = 3  # ~16.1 Hz minimum spacing to prevent beating/warble
CONTINUE_FREQ_RATIO = 0.045  # max relative freq drift to continue an existing partial slot
NOISE_GATE_U8 = 2
NOISE_BAND_GATE_U8 = 4
PEAK_MASK_HALF_WIDTH = 2


def _extract_frame_peaks(
    mag_frame: np.ndarray,
    log_mag_frame: np.ndarray,
    rank_weights: np.ndarray,
    *,
    sr: int,
    n_fft: int,
    min_bin: int,
    max_bin: int,
    max_peaks: int,
    min_spacing: int,
) -> tuple[np.ndarray, np.ndarray, list[int]]:
    """Find top-N true spectral peaks with log-magnitude parabolic interpolation."""
    center = mag_frame[min_bin : max_bin + 1]
    left = mag_frame[min_bin - 1 : max_bin]
    right = mag_frame[min_bin + 1 : max_bin + 2]
    is_peak = (center > left) & (center >= right) & (center > 0.0)
    peak_bins = np.nonzero(is_peak)[0] + min_bin

    if peak_bins.size == 0:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32), []

    ranked_mags = mag_frame[peak_bins] * rank_weights[peak_bins]
    order = np.argsort(-ranked_mags)
    peak_bins = peak_bins[order]

    selected_bins: list[int] = []
    for b in peak_bins:
        bi = int(b)
        if all(abs(bi - sb) >= min_spacing for sb in selected_bins):
            selected_bins.append(bi)
            if len(selected_bins) >= max_peaks:
                break

    if not selected_bins:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32), []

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
    return true_freqs, true_mags, selected_bins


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

        # Pass 1: continue active slots strongest-first to lock melodies/vocals tightly.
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

        # Pass 2: birth unassigned peaks into longest-idle free slots (prevents tail cutoffs).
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

        # Increment idle age for unused slots.
        unused_slots = ~used_slot
        idle_age[unused_slots] += 1
        prev_freq = slot_freqs[fi]
        prev_mag = slot_mags[fi]

    cont_rate = (continued_count / total_active_prev * 100.0) if total_active_prev > 0 else 0.0
    return slot_freqs, slot_mags, cont_rate


def convert_audio_to_bin(
    input_path: Path,
    output_path: Path,
    *,
    fps: int = FPS,
    n_fft: int = N_FFT,
    sample_rate: int = SAMPLE_RATE,
    voices: int = VOICES_PER_FRAME,
    min_freq: float = MIN_FREQ_HZ,
    max_freq: float = MAX_FREQ_HZ,
    min_spacing_bins: int = MIN_PEAK_SPACING_BINS,
) -> dict[str, float | int]:
    """Run HPSS + offline partial tracking + 8-band percussive noise extraction."""
    hop_length = max(1, round(sample_rate / fps))

    print(f"Loading {input_path} (mono, {sample_rate} Hz)...")
    y, sr = librosa.load(str(input_path), sr=sample_rate, mono=True)
    duration = float(librosa.get_duration(y=y, sr=sr))

    print("Running lossless HPSS (margin=1.0 -> y_harm + y_perc == y, zero lost energy)...")
    y_harm, y_perc = librosa.effects.hpss(y, margin=(1.0, 1.0))

    print(
        f"Running harmonic STFT (n_fft={n_fft}, win_length={WIN_LENGTH}, hop_length={hop_length})..."
    )
    harm_stft = librosa.stft(
        y_harm, n_fft=n_fft, win_length=WIN_LENGTH, hop_length=hop_length, window="hann"
    )
    harm_raw = np.abs(harm_stft)

    # No extra 3-frame blur: win_length=2048 Hann + offline partial tracker already keep
    # notes smooth while preserving sharp vocal consonants and synth attacks!
    harm_smooth = harm_raw
    log_harm = np.log(harm_smooth + 1e-12)
    harm_freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft)
    # True unweighted magnitude ranking matches the real song's spectral balance faithfully.
    rank_weights = np.ones_like(harm_freqs, dtype=np.float32)

    n_bins, n_frames = harm_smooth.shape
    if n_frames == 0:
        raise ValueError("Input audio produced 0 STFT frames.")

    min_bin = max(1, int(np.ceil(min_freq * n_fft / sr)))
    max_bin = min(n_bins - 2, int(np.floor(max_freq * n_fft / sr)))

    print(
        f"Running percussive STFT (n_fft={PERC_N_FFT}, win_length={PERC_WIN_LENGTH}, hop_length={hop_length})..."
    )
    perc_stft = librosa.stft(
        y_perc,
        n_fft=PERC_N_FFT,
        win_length=PERC_WIN_LENGTH,
        hop_length=hop_length,
        window="hann",
    )
    perc_mag = np.abs(perc_stft)
    perc_freqs = librosa.fft_frequencies(sr=sr, n_fft=PERC_N_FFT)
    n_perc_frames = perc_mag.shape[1]

    perc_band_masks = [(perc_freqs >= lo) & (perc_freqs < hi) for (lo, hi) in NOISE_BANDS]
    harm_band_masks = [(harm_freqs >= lo) & (harm_freqs < hi) for (lo, hi) in NOISE_BANDS]

    print(f"Extracting peaks ({voices}/frame) and 8-band noise envelopes...")
    frame_peaks: list[tuple[np.ndarray, np.ndarray]] = []
    all_noise = np.zeros((n_frames, NOISE_BAND_COUNT), dtype=np.float32)

    for fi in range(n_frames):
        f_row, m_row, selected_bins = _extract_frame_peaks(
            harm_smooth[:, fi],
            log_harm[:, fi],
            rank_weights,
            sr=sr,
            n_fft=n_fft,
            min_bin=min_bin,
            max_bin=max_bin,
            max_peaks=voices,
            min_spacing=min_spacing_bins,
        )
        frame_peaks.append((f_row, m_row))

        # Subtle harmonic residual for breathy vocal consonants above 2 kHz.
        residual = harm_raw[:, fi].copy()
        for sb in selected_bins:
            lo_i = max(0, sb - PEAK_MASK_HALF_WIDTH)
            hi_i = min(n_bins, sb + PEAK_MASK_HALF_WIDTH + 1)
            residual[lo_i:hi_i] = 0.0

        pfi = min(fi, n_perc_frames - 1)
        for bi in range(NOISE_BAND_COUNT):
            p_vals = perc_mag[perc_band_masks[bi], pfi]
            p_rms = float(np.sqrt(np.mean(p_vals * p_vals))) if p_vals.size > 0 else 0.0
            # Blend in 25% of harmonic upper-band residual for realistic vocal air.
            if bi >= 4:
                h_vals = residual[harm_band_masks[bi]]
                h_rms = float(np.sqrt(np.mean(h_vals * h_vals))) if h_vals.size > 0 else 0.0
                all_noise[fi, bi] = p_rms + 0.25 * h_rms
            else:
                all_noise[fi, bi] = p_rms

    print("Tracking continuous sinusoidal partials into persistent slots 0..127...")
    slot_freqs, slot_mags, cont_rate = _track_partials_into_slots(frame_peaks, voices)
    print(f"Partial continuity rate: {cont_rate:.1f}% of active voice-frames continued cleanly")

    # Normalize harmonic amplitudes using the 99.5th percentile for accurate dynamic fidelity.
    active_mags = slot_mags[slot_mags > 0.0]
    if active_mags.size > 0:
        norm_ref = float(np.percentile(active_mags, 99.5))
        if norm_ref <= 0.0:
            norm_ref = float(np.max(active_mags))
        top_amps = np.clip(np.rint((slot_mags / norm_ref) * 255.0), 0, 255).astype(np.uint8)
        top_amps[top_amps < NOISE_GATE_U8] = 0
    else:
        top_amps = np.zeros_like(slot_mags, dtype=np.uint8)

    # Normalize each of the 8 noise bands independently at p99.0.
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
    """Start a lightweight local HTTP server for serving .bin files to Roblox Studio."""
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
        description="Convert an MP3 into HPSS + partial-tracked Sines + 8-band Noise binary frames."
    )
    parser.add_argument("input", type=Path, help="Path to input .mp3 audio file.")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Path to output .bin file (defaults to <input>.bin).",
    )
    parser.add_argument(
        "--fps", type=int, default=FPS, help=f"Target frame rate (default: {FPS})."
    )
    parser.add_argument(
        "--n-fft",
        type=int,
        default=N_FFT,
        help=f"Harmonic STFT FFT window size (default: {N_FFT}).",
    )
    parser.add_argument(
        "--voices",
        type=int,
        default=VOICES_PER_FRAME,
        help=f"Persistent harmonic partial slots per frame (default: {VOICES_PER_FRAME}).",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="After converting, serve the output directory over local HTTP.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host for --serve HTTP server (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port for --serve HTTP server (default: 8080).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    input_path: Path = args.input
    if not input_path.is_file():
        print(f"Error: input file not found: {input_path}", file=sys.stderr)
        return 1

    output_path = args.output or input_path.with_suffix(".bin")
    stats = convert_audio_to_bin(
        input_path,
        output_path,
        fps=args.fps,
        n_fft=args.n_fft,
        voices=args.voices,
    )

    print(
        f"Wrote {output_path} ({stats['bytes']:,} bytes, "
        f"{stats['frames']} frames @ {stats['fps']} fps, "
        f"{stats['bytes_per_frame']} bytes/frame, "
        f"{stats['continuity_pct']:.1f}% partial continuity, "
        f"{stats['duration_s']:.2f}s audio)"
    )

    if args.serve:
        print(
            f"Studio HTTP URL: http://{args.host}:{args.port}/{os.path.basename(output_path)}"
        )
        serve_directory(output_path.parent, args.host, args.port)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
