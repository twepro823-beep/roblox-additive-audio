#!/usr/bin/env python3
"""Convert an MP3 (or other audio file) into Sines + Noise (SMS) frames for Roblox.

Binary format (little-endian, headerless stream of frames):
  - Sample rate during STFT: 22050 Hz (mono)
  - STFT: n_fft=4096, win_length=2048 (92.9 ms Hann window, 5.38 Hz bin grid)
  - Frame rate: 60 fps (hop_length = round(22050 / 60) = 368)
  - Per-frame payload (FRAME_STRIDE = 387 bytes):
      * 128 harmonic sine voices x 3 bytes: struct.pack("<HB", freq_quarter_hz, amp_u8)
        where freq_hz = freq_quarter_hz * 0.25 (0.25 Hz resolution, 40..3800 Hz)
      * 3 residual noise bands x 1 byte: struct.pack("<BBB", mid_u8, pres_u8, air_u8)
        - mid:  250..1200 Hz  (snare body / claps / low-mid grit)
        - pres: 1200..3500 Hz (vocal breath / consonants / snare snap)
        - air:  3500..9000 Hz (hi-hats / cymbals / sparkle / air)
  - Bytes per second: 387 * 60 = 23,220 bytes (10s chunk = 232,200 bytes)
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
FPS = 60
VOICES_PER_FRAME = 128
BYTES_PER_VOICE = 3
NOISE_BANDS: tuple[tuple[float, float], ...] = (
    (250.0, 1200.0),
    (1200.0, 3500.0),
    (3500.0, 9000.0),
)
BYTES_PER_FRAME = VOICES_PER_FRAME * BYTES_PER_VOICE + len(NOISE_BANDS)
FREQ_SCALE = 4.0
MIN_FREQ_HZ = 40.0
MAX_FREQ_HZ = 3800.0
MIN_PEAK_SPACING_BINS = 3
NOISE_GATE_U8 = 3
NOISE_BAND_GATE_U8 = 6
PEAK_MASK_HALF_WIDTH = 2  # Hann main-lobe mask radius when computing residual noise


def _extract_frame_peaks(
    mag_frame: np.ndarray,
    log_mag_frame: np.ndarray,
    rank_weights: np.ndarray,
    *,
    sr: int,
    n_fft: int,
    min_bin: int,
    max_bin: int,
    voices: int,
    min_spacing: int,
) -> tuple[np.ndarray, np.ndarray, list[int]]:
    """Find top-N true spectral peaks with log-magnitude parabolic interpolation."""
    center = mag_frame[min_bin : max_bin + 1]
    left = mag_frame[min_bin - 1 : max_bin]
    right = mag_frame[min_bin + 1 : max_bin + 2]
    is_peak = (center > left) & (center >= right) & (center > 0.0)
    peak_bins = np.nonzero(is_peak)[0] + min_bin

    out_freqs = np.zeros(voices, dtype=np.float32)
    out_mags = np.zeros(voices, dtype=np.float32)
    if peak_bins.size == 0:
        return out_freqs, out_mags, []

    ranked_mags = mag_frame[peak_bins] * rank_weights[peak_bins]
    order = np.argsort(-ranked_mags)
    peak_bins = peak_bins[order]

    selected_bins: list[int] = []
    for b in peak_bins:
        bi = int(b)
        if all(abs(bi - sb) >= min_spacing for sb in selected_bins):
            selected_bins.append(bi)
            if len(selected_bins) >= voices:
                break

    k = len(selected_bins)
    if k == 0:
        return out_freqs, out_mags, []

    sb_arr = np.asarray(selected_bins, dtype=np.int32)
    alpha = log_mag_frame[sb_arr - 1]
    beta = log_mag_frame[sb_arr]
    gamma = log_mag_frame[sb_arr + 1]

    denom = alpha - 2.0 * beta + gamma
    delta = np.where(np.abs(denom) > 1e-12, 0.5 * (alpha - gamma) / denom, 0.0)
    delta = np.clip(delta, -0.5, 0.5)

    true_bins = sb_arr.astype(np.float64) + delta
    true_freqs = true_bins * (sr / n_fft)
    true_mags = np.exp(beta - 0.25 * (alpha - gamma) * delta)

    out_freqs[:k] = true_freqs.astype(np.float32)
    out_mags[:k] = true_mags.astype(np.float32)
    return out_freqs, out_mags, selected_bins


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
    """Run Sines + Noise (SMS) STFT decomposition and write packed .bin file."""
    hop_length = max(1, round(sample_rate / fps))

    print(f"Loading {input_path} (mono, {sample_rate} Hz)...")
    y, sr = librosa.load(str(input_path), sr=sample_rate, mono=True)
    duration = float(librosa.get_duration(y=y, sr=sr))

    print(
        f"Running STFT (n_fft={n_fft}, win_length={WIN_LENGTH}, hop_length={hop_length}, target_fps={fps}, window=hann)..."
    )
    stft_matrix = librosa.stft(
        y, n_fft=n_fft, win_length=WIN_LENGTH, hop_length=hop_length, window="hann"
    )
    raw_magnitudes = np.abs(stft_matrix)  # used for sharp transient noise residual

    # 3-frame temporal smoothing for clean harmonic peak tracking without 1-frame blips.
    if raw_magnitudes.shape[1] >= 3:
        smooth_magnitudes = raw_magnitudes.copy()
        smooth_magnitudes[:, 1:-1] = (
            0.2 * raw_magnitudes[:, :-2]
            + 0.6 * raw_magnitudes[:, 1:-1]
            + 0.2 * raw_magnitudes[:, 2:]
        )
    else:
        smooth_magnitudes = raw_magnitudes

    log_magnitudes = np.log(smooth_magnitudes + 1e-12)
    freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft)

    rank_weights = np.where(
        freqs <= 1800.0,
        1.0,
        np.clip(1.0 - (freqs - 1800.0) / 3500.0, 0.4, 1.0),
    ).astype(np.float32)

    n_bins, n_frames = smooth_magnitudes.shape
    if n_frames == 0:
        raise ValueError("Input audio produced 0 STFT frames.")

    min_bin = max(1, int(np.ceil(min_freq * n_fft / sr)))
    max_bin = min(n_bins - 2, int(np.floor(max_freq * n_fft / sr)))

    band_masks = [
        (freqs >= lo) & (freqs < hi) for (lo, hi) in NOISE_BANDS
    ]

    all_freqs = np.zeros((n_frames, voices), dtype=np.float32)
    all_mags = np.zeros((n_frames, voices), dtype=np.float32)
    all_noise = np.zeros((n_frames, len(NOISE_BANDS)), dtype=np.float32)

    print(
        f"Extracting {voices} interpolated harmonic peaks + {len(NOISE_BANDS)} residual noise bands/frame..."
    )
    for frame_i in range(n_frames):
        f_row, m_row, selected_bins = _extract_frame_peaks(
            smooth_magnitudes[:, frame_i],
            log_magnitudes[:, frame_i],
            rank_weights,
            sr=sr,
            n_fft=n_fft,
            min_bin=min_bin,
            max_bin=max_bin,
            voices=voices,
            min_spacing=min_spacing_bins,
        )
        all_freqs[frame_i] = f_row
        all_mags[frame_i] = m_row

        # Mask out captured harmonic main lobes from the raw frame to measure residual noise energy.
        residual = raw_magnitudes[:, frame_i].copy()
        for sb in selected_bins:
            lo_i = max(0, sb - PEAK_MASK_HALF_WIDTH)
            hi_i = min(n_bins, sb + PEAK_MASK_HALF_WIDTH + 1)
            residual[lo_i:hi_i] = 0.0

        for bi, mask in enumerate(band_masks):
            band_vals = residual[mask]
            if band_vals.size > 0:
                all_noise[frame_i, bi] = float(np.sqrt(np.mean(band_vals * band_vals)))

    # Normalize harmonic peaks at p98.5.
    active_mags = all_mags[all_mags > 0.0]
    if active_mags.size > 0:
        norm_ref = float(np.percentile(active_mags, 98.5))
        if norm_ref <= 0.0:
            norm_ref = float(np.max(active_mags))
        top_amps = np.clip(np.rint((all_mags / norm_ref) * 255.0), 0, 255).astype(np.uint8)
        top_amps[top_amps < NOISE_GATE_U8] = 0
    else:
        top_amps = np.zeros_like(all_mags, dtype=np.uint8)

    # Normalize each residual noise band independently at p99.0.
    noise_u8 = np.zeros_like(all_noise, dtype=np.uint8)
    for bi in range(len(NOISE_BANDS)):
        col = all_noise[:, bi]
        nz = col[col > 0.0]
        if nz.size > 0:
            n_ref = float(np.percentile(nz, 99.0))
            if n_ref > 0.0:
                q = np.clip(np.rint((col / n_ref) * 255.0), 0, 255).astype(np.uint8)
                q[q < NOISE_BAND_GATE_U8] = 0
                noise_u8[:, bi] = q

    freq_q = np.clip(np.rint(all_freqs * FREQ_SCALE), 0, 65535).astype(np.uint16)
    freq_q[top_amps == 0] = 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    voice_packer = struct.Struct("<HB")
    noise_packer = struct.Struct("<BBB")
    frame_stride = voices * BYTES_PER_VOICE + len(NOISE_BANDS)
    packed = bytearray(n_frames * frame_stride)

    offset = 0
    for frame_i in range(n_frames):
        f_row_q = freq_q[frame_i]
        a_row = top_amps[frame_i]
        for v in range(voices):
            voice_packer.pack_into(packed, offset, int(f_row_q[v]), int(a_row[v]))
            offset += BYTES_PER_VOICE
        n_row = noise_u8[frame_i]
        noise_packer.pack_into(packed, offset, int(n_row[0]), int(n_row[1]), int(n_row[2]))
        offset += 3

    output_path.write_bytes(packed)

    return {
        "duration_s": duration,
        "frames": n_frames,
        "voices": voices,
        "fps": fps,
        "hop_length": hop_length,
        "bytes": len(packed),
        "bytes_per_frame": frame_stride,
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
        description="Convert an MP3 file into Sines + Noise binary frames for Roblox."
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
        help=f"STFT FFT window size (default: {N_FFT}).",
    )
    parser.add_argument(
        "--voices",
        type=int,
        default=VOICES_PER_FRAME,
        help=f"Top harmonic peaks per frame (default: {VOICES_PER_FRAME}).",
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
