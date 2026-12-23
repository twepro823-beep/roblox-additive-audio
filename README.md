# Roblox Additive Audio (`--@mthw`)

Custom multiplayer MP3 playback engine for Roblox using **Multi-Resolution Sines + 16-Band Pink Noise (MR-SMS)** streamed from GitHub binary data and synced via `workspace:GetServerTimeNow()`.

## Project Layout

```text
roblox-additive-audio/
├── audio/
│   ├── sine440.wav           # Upload this to Roblox (1s seamless 440 Hz sine)
│   ├── pink_noise.wav        # Upload this to Roblox (1s seamless -3 dB/oct pink noise)
│   ├── white_noise.wav       # Optional backup noise asset
│   ├── mthw.mp3              # Example mono source track
│   └── mthw.bin              # Converted 44.1 kHz / 60 fps MR-SMS binary (592 bytes/frame)
├── converter/
│   ├── mp3_to_rblx.py        # Audio -> .bin converter (44.1 kHz, 192 voices, 16 noise bands)
│   ├── eval_audio.py         # Multi-section objective audio evaluator
│   ├── serve.py              # Local HTTP server for Studio testing
│   └── requirements.txt
├── ReplicatedStorage/
│   └── AdditiveSynth.luau    # --@mthw synth engine + EQ/Compressor/Limiter chain
├── ServerScriptService/
│   └── AudioServer.server.luau
└── StarterPlayerScripts/
    └── AudioClient.client.luau
```

## Audio Files for Reuploading

Download and upload these two tiny 1-second synthesis base files from [`audio/`](audio/):

- **[`audio/sine440.wav`](audio/sine440.wav)** — seamless looping 440 Hz mono sine wave (`44.1 kHz`, PCM 16-bit)
- **[`audio/pink_noise.wav`](audio/pink_noise.wav)** — seamless looping `-3 dB/oct` pink noise for warm, hiss-free percussion (`44.1 kHz`, PCM 16-bit)

*(These are pure mathematical waveforms — you do NOT upload the song itself.)*

## How to Proceed (Step-by-Step Tutorial)

### 1. Upload the 2 Base Assets
1. Open **Creator Dashboard → Creations → Development Items → Audio**.
2. Upload `audio/sine440.wav` and copy its numeric Asset ID.
3. Upload `audio/pink_noise.wav` and copy its numeric Asset ID.

### 2. Put Your Asset IDs in the Scripts
Replace the IDs in:
- `ReplicatedStorage/AdditiveSynth.luau` (`SINE_ID` and `NOISE_ID`)
- `StarterPlayerScripts/AudioClient.client.luau` (`sineAssetId` and `noiseAssetId`)

```lua
local SINE_ID = "rbxassetid://YOUR_SINE_440_ID"
local NOISE_ID = "rbxassetid://YOUR_PINK_NOISE_ID"
```

### 3. Place the Scripts in Roblox Studio
- `ReplicatedStorage/AdditiveSynth.luau` → `ModuleScript` named `AdditiveSynth` in `ReplicatedStorage`
- `ServerScriptService/AudioServer.server.luau` → `Script` named `AudioServer` in `ServerScriptService`
- `StarterPlayerScripts/AudioClient.client.luau` → `LocalScript` named `AudioClient` in `StarterPlayer.StarterPlayerScripts`

*(A `RemoteEvent` named `PlayGlobalAudio` is created automatically inside `ReplicatedStorage` if missing.)*

### 4. Enable HTTP Requests in Studio
Go to **Game Settings → Security** and enable **Allow HTTP Requests**.

### 5. Point `AUDIO_URL` to Your `.bin` File
In `ServerScriptService/AudioServer.server.luau`:
- **From GitHub (works in live servers too):**
  ```lua
  local AUDIO_URL = "https://raw.githubusercontent.com/YOUR_USER/YOUR_REPO/main/mthw.bin"
  ```
- **From your local PC (for quick testing):**
  ```bash
  python3 converter/serve.py --dir audio --port 8080
  ```
  ```lua
  local AUDIO_URL = "http://127.0.0.1:8080/mthw.bin"
  ```

### 6. Hit Play
Everyone in the server (including late joiners) downloads the chunked stream and stays synced to `workspace:GetServerTimeNow()`.

---

## Converting Your Own Track

```bash
# 1. Install converter dependencies
python3 -m venv converter/.venv
converter/.venv/bin/pip install -r converter/requirements.txt

# 2. (Optional) Convert .m4a / .wav / etc. to .mp3
ffmpeg -y -i input.m4a -vn -ac 1 -ar 44100 -b:a 192k audio/track.mp3

# 3. Convert to MR-SMS .bin (44.1 kHz, exact 60.0000 fps, 192 voices, 16 noise bands)
converter/.venv/bin/python converter/mp3_to_rblx.py audio/track.mp3 -o audio/track.bin

# 4. Upload audio/track.bin to a public GitHub repo (or raw host) and update AUDIO_URL
```

### Binary Format (`592 bytes/frame` @ exact `60.0000 fps`)
- `192` pre-tracked harmonic partial slots × `3 bytes` (`struct.pack("<HB", freq_quarter_hz, amp_comp_u8)`)
  - `freq_hz = freq_quarter_hz * 0.25` (`0.25 Hz` resolution, `35..8800 Hz`)
  - `amp_linear = (amp_comp_u8 / 255)^2` (quadratic companding)
- `16` log-spaced pure-percussive noise bands × `1 byte` (`struct.pack("<16B", ...)`)

### Optional 3D Speaker Mode
Pass a `BasePart` as `targetPart` in `StarterPlayerScripts/AudioClient.client.luau`:
```lua
local synth = AdditiveSynth.new({
	sineAssetId = "rbxassetid://YOUR_SINE_440_ID",
	noiseAssetId = "rbxassetid://YOUR_PINK_NOISE_ID",
	targetPart = workspace:WaitForChild("Speaker"),
})
```
