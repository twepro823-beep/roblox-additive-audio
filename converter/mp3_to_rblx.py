#!/usr/bin/env python3
"""Convert an MP3 (or other audio file) into packed additive-synthesis frames for Roblox.

Binary format (little-endian, headerless stream of frames):
  - Sample rate during STFT: 22050 Hz (mono)
  - FFT window size: 2048
  - Frame rate: 60 fps (hop_length = round(22050 / 60) = 368)
  - Voices per frame: 64 loudest frequency bins
  - Bytes per voice: 3 bytes -> struct.pack("<HB", freq_hz, amplitude_u8)
  - Bytes per frame: 64 * 3 = 192 bytes
  - Bytes per second: 192 * 60 = 11,520 bytes (10s chunk = 115,200 bytes)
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
N_FFT = 2048
FPS = 60
VOICES_PER_FRAME = 64
BYTES_PER_VOICE = 3
BYTES_PER_FRAME = VOICES_PER_FRAME * BYTES_PER_VOICE


def convert_audio_to_bin(
    input_path: Path,
    output_path: Path,
    *,
    fps: int = FPS,
    n_fft: int = N_FFT,
    sample_rate: int = SAMPLE_RATE,
    voices: int = VOICES_PER_FRAME,
    min_freq: float = 20.0,
) -> dict[str, float | int]:
    """Run STFT on input audio, keep top-N bins per frame, and write packed .bin file."""
    hop_length = max(1, round(sample_rate / fps))

    print(f"Loading {input_path} (mono, {sample_rate} Hz)...")
    y, sr = librosa.load(str(input_path), sr=sample_rate, mono=True)
    duration = float(librosa.get_duration(y=y, sr=sr))

    print(
        f"Running STFT (n_fft={n_fft}, hop_length={hop_length}, target_fps={fps})..."
    )
    stft_matrix = librosa.stft(y, n_fft=n_fft, hop_length=hop_length)
    magnitudes = np.abs(stft_matrix)  # shape: (n_bins, n_frames)
    freqs = librosa.fft_frequencies(sr=sr, n_fft=n_fft)  # shape: (n_bins,)

    # Exclude DC/sub-audible bins and keep frequencies representable in uint16.
    valid_mask = (freqs >= min_freq) & (freqs <= 65535.0)
    magnitudes = magnitudes[valid_mask, :]
    valid_freqs = np.rint(freqs[valid_mask]).astype(np.uint16)

    n_bins, n_frames = magnitudes.shape
    k = min(voices, n_bins)

    if n_frames == 0:
        raise ValueError("Input audio produced 0 STFT frames.")

    # Transpose to (n_frames, n_bins) for fast row-wise top-k selection.
    mag_t = magnitudes.T

    # Find indices of the top-k loudest bins per frame, sorted descending by magnitude.
    part_idx = np.argpartition(mag_t, -k, axis=1)[:, -k:]
    part_mags = np.take_along_axis(mag_t, part_idx, axis=1)
    order = np.argsort(-part_mags, axis=1)
    top_idx = np.take_along_axis(part_idx, order, axis=1)
    top_mags = np.take_along_axis(part_mags, order, axis=1)

    global_max = float(np.max(top_mags))
    if global_max > 0.0:
        top_amps = np.clip(np.rint((top_mags / global_max) * 255.0), 0, 255).astype(
            np.uint8
        )
    else:
        top_amps = np.zeros_like(top_mags, dtype=np.uint8)

    top_freqs = valid_freqs[top_idx]

    # Build packed little-endian output: <HB per voice (freq uint16, amp uint8).
    output_path.parent.mkdir(parents=True, exist_ok=True)
    packer = struct.Struct("<HB")
    packed = bytearray(n_frames * voices * BYTES_PER_VOICE)

    offset = 0
    for frame_i in range(n_frames):
        frame_freqs = top_freqs[frame_i]
        frame_amps = top_amps[frame_i]
        for v in range(k):
            packer.pack_into(packed, offset, int(frame_freqs[v]), int(frame_amps[v]))
            offset += BYTES_PER_VOICE
        # Zero-pad remaining voices if k < voices.
        offset += (voices - k) * BYTES_PER_VOICE

    output_path.write_bytes(packed)

    return {
        "duration_s": duration,
        "frames": n_frames,
        "voices": voices,
        "fps": fps,
        "hop_length": hop_length,
        "bytes": len(packed),
        "bytes_per_frame": voices * BYTES_PER_VOICE,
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
        description="Convert an MP3 file into additive-synthesis binary frames for Roblox."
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
        help=f"Top frequency bins per frame (default: {VOICES_PER_FRAME}).",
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
