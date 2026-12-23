# Roblox Additive Synthesis Audio Player

End-to-end custom MP3 audio playback system for Roblox using additive synthesis (`AudioPlayer`, `Wire`, `AudioDeviceOutput` / `AudioEmitter` + `AudioListener`) with multiplayer server-time synchronization and chunked streaming.

## Project Structure

```text
roblox-additive-audio/
├── converter/
│   ├── mp3_to_rblx.py      # STFT converter (librosa + numpy) with --serve flag
│   ├── serve.py            # Standalone lightweight local HTTP server
│   └── requirements.txt
├── audio/
│   ├── mthw.mp3            # Converted mono 22050 Hz MP3 from mthw.m4a
│   └── mthw.bin            # Packed additive-synthesis frames (64 voices, 60 fps)
├── ReplicatedStorage/
│   └── AdditiveSynth.luau  # --!strict --!native modern Audio API synth engine
├── ServerScriptService/
│   └── AudioServer.server.luau
└── StarterPlayerScripts/
    └── AudioClient.client.luau
```

## Binary Format

Headerless stream of little-endian frames:
- Sample rate: `22050 Hz` (mono)
- STFT: `n_fft=2048`, `hop_length=368` (~`60 fps`)
- Voices per frame: `64` loudest frequency bins (`20 Hz` to Nyquist)
- Per-voice packing: `struct.pack("<HB", freq_hz, amplitude_u8)` (3 bytes)
- Frame stride: `192` bytes (`11,520` bytes/sec, `115,200` bytes per 10s chunk)

## Setup Checklist

1. **Generate & Upload a 440 Hz Sine Wave**
   - Generate a short looping 440 Hz mono sine wave (e.g., 1 second, zero-crossing start/end so it loops cleanly) in Audacity or `ffmpeg`:
     ```bash
     ffmpeg -f lavfi -i "sine=frequency=440:duration=1" -ac 1 -ar 44100 sine440.wav
     ```
   - Upload `sine440.wav` to Roblox (Creator Dashboard → Creations → Development Items → Audio).
   - Replace `YOUR_440HZ_SINE_ID` in:
     - `ReplicatedStorage/AdditiveSynth.luau`
     - `StarterPlayerScripts/AudioClient.client.luau`

2. **Enable HTTP Requests in Roblox Studio**
   - Open **Game Settings → Security** and turn on **Allow HTTP Requests**.

3. **Run / Point to a Test Track**
   - **Option A — GitHub Raw URL (works in live servers too):**
     Set `AUDIO_URL` in `ServerScriptService/AudioServer.server.luau` to:
     ```lua
     local AUDIO_URL = "https://raw.githubusercontent.com/twepro823-beep/roblox-additive-audio/main/audio/mthw.bin"
     ```
   - **Option B — Local HTTP Server (for Studio testing):**
     ```bash
     python3 converter/serve.py --dir audio --port 8080
     ```
     And set `AUDIO_URL` to:
     ```lua
     local AUDIO_URL = "http://127.0.0.1:8080/mthw.bin"
     ```

4. **Place Scripts in Studio**
   - `ReplicatedStorage/AdditiveSynth.luau` → `ModuleScript` named `AdditiveSynth` in `ReplicatedStorage`
   - `ServerScriptService/AudioServer.server.luau` → `Script` named `AudioServer` in `ServerScriptService`
   - `StarterPlayerScripts/AudioClient.client.luau` → `LocalScript` named `AudioClient` in `StarterPlayer.StarterPlayerScripts`

5. **Optional 3D Spatial Mode**
   - Pass `targetPart = workspace:WaitForChild("Speaker")` into `AdditiveSynth.new(...)` in `AudioClient.client.luau`.

## Converting Another Track

```bash
# Convert .m4a (or any format) to mono 22050 Hz .mp3:
ffmpeg -y -i input.m4a -vn -ac 1 -ar 22050 -b:a 192k audio/track.mp3

# Decode .mp3 to .bin (and optionally start local HTTP server):
converter/.venv/bin/python converter/mp3_to_rblx.py audio/track.mp3 -o audio/track.bin --serve
```
