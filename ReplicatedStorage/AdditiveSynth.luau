--!strict
--!native

local RunService = game:GetService("RunService")
local SoundService = game:GetService("SoundService")

local SINE_ASSET_ID = "rbxassetid://125290196063877"
local NOISE_ASSET_ID = "rbxassetid://137248396516271"
local BASE_FREQUENCY = 440
local VOICE_COUNT = 128
local BYTES_PER_VOICE = 3
local NOISE_BAND_COUNT = 3
local NOISE_BYTE_OFFSET = VOICE_COUNT * BYTES_PER_VOICE -- 384
local FRAME_STRIDE = NOISE_BYTE_OFFSET + NOISE_BAND_COUNT -- 387
local FREQ_SCALE_INV = 0.25 -- uint16 quarter-Hz -> Hz
local DEFAULT_FPS = 60
local DEFAULT_MASTER_VOLUME = 1.0
local TARGET_GAIN = 0.90
local MAX_SUM_VOLUME = 3.6
local MAX_RMS_VOLUME = 0.78
local FREQ_MATCH_RATIO = 0.035
local MIN_SPEED = 0.05
local MAX_SPEED = 16.0

local NOISE_BAND_CONFIGS = {
	{ name = "Noise_Mid", frequency = 725, q = 0.75, gain = 0.14 },
	{ name = "Noise_Pres", frequency = 2350, q = 0.85, gain = 0.16 },
	{ name = "Noise_Air", frequency = 6200, q = 0.75, gain = 0.24 },
}

export type SynthOptions = {
	sineAssetId: string?,
	noiseAssetId: string?,
	targetPart: BasePart?,
	masterVolume: number?,
	fps: number?,
}

type ChunkEntry = {
	startFrame: number,
	frameCount: number,
	data: buffer,
}

export type AdditiveSynth = {
	_voices: { AudioPlayer },
	_noisePlayers: { AudioPlayer },
	_noiseVol: { number },
	_noiseTargetVol: { number },
	_wires: { Wire },
	_voiceFreq: { number },
	_voiceVol: { number },
	_targetFreq: { number },
	_targetVol: { number },
	_usedVoice: { boolean },
	_usedBin: { boolean },
	_binFreq: { number },
	_binAmp: { number },
	_container: Folder,
	_emitter: AudioEmitter?,
	_listener: AudioListener?,
	_output: AudioDeviceOutput?,
	_ownsListener: boolean,
	_chunks: { [number]: ChunkEntry },
	_startTime: number?,
	_totalFrames: number?,
	_fps: number,
	_masterVolume: number,
	_playing: boolean,
	_connection: RBXScriptConnection?,
	_lastFrameIndex: number,

	setStream: (self: AdditiveSynth, startTime: number, totalFrames: number?, fps: number?) -> (),
	enqueueChunk: (self: AdditiveSynth, chunkIndex: number, startFrame: number, data: buffer) -> (),
	start: (self: AdditiveSynth) -> (),
	stop: (self: AdditiveSynth) -> (),
	silence: (self: AdditiveSynth) -> (),
	setMasterVolume: (self: AdditiveSynth, volume: number) -> (),
	destroy: (self: AdditiveSynth) -> (),
}

local AdditiveSynth = {}
AdditiveSynth.__index = AdditiveSynth

local function createWire(source: Instance, target: Instance, parent: Instance): Wire
	local wire = Instance.new("Wire")
	wire.SourceInstance = source
	wire.TargetInstance = target
	wire.Parent = parent
	return wire
end

function AdditiveSynth.new(options: SynthOptions?): AdditiveSynth
	local opts: SynthOptions = options or {}
	local sineAssetId = opts.sineAssetId or SINE_ASSET_ID
	local noiseAssetId = opts.noiseAssetId or NOISE_ASSET_ID
	local masterVolume = opts.masterVolume or DEFAULT_MASTER_VOLUME
	local fps = opts.fps or DEFAULT_FPS
	local targetPart = opts.targetPart

	local container = Instance.new("Folder")
	container.Name = "AdditiveSynthPool"
	container.Parent = SoundService

	local emitter: AudioEmitter? = nil
	local listener: AudioListener? = nil
	local output: AudioDeviceOutput? = nil
	local ownsListener = false
	local wires: { Wire } = {}
	local targetSink: Instance

	if targetPart then
		local newEmitter = Instance.new("AudioEmitter")
		newEmitter.Name = "AdditiveSynthEmitter"
		newEmitter.Parent = targetPart
		emitter = newEmitter
		targetSink = newEmitter

		local camera = workspace.CurrentCamera
		if camera then
			local existingListener = camera:FindFirstChildOfClass("AudioListener")
			if existingListener then
				listener = existingListener
			else
				local newListener = Instance.new("AudioListener")
				newListener.Name = "AdditiveSynthListener"
				newListener.Parent = camera
				listener = newListener
				ownsListener = true

				local newOutput = Instance.new("AudioDeviceOutput")
				newOutput.Name = "AdditiveSynthOutput"
				newOutput.Parent = container
				output = newOutput

				table.insert(wires, createWire(newListener, newOutput, container))
			end
		end
	else
		local newOutput = Instance.new("AudioDeviceOutput")
		newOutput.Name = "AdditiveSynthOutput"
		newOutput.Parent = container
		output = newOutput
		targetSink = newOutput
	end

	-- 128 pooled looping 440 Hz sine wave voices
	local voices: { AudioPlayer } = table.create(VOICE_COUNT)
	local voiceFreq: { number } = table.create(VOICE_COUNT, BASE_FREQUENCY)
	local voiceVol: { number } = table.create(VOICE_COUNT, 0)
	local targetFreq: { number } = table.create(VOICE_COUNT, BASE_FREQUENCY)
	local targetVol: { number } = table.create(VOICE_COUNT, 0)
	local usedVoice: { boolean } = table.create(VOICE_COUNT, false)
	local usedBin: { boolean } = table.create(VOICE_COUNT, false)
	local binFreq: { number } = table.create(VOICE_COUNT, 0)
	local binAmp: { number } = table.create(VOICE_COUNT, 0)

	for i = 1, VOICE_COUNT do
		local player = Instance.new("AudioPlayer")
		player.Name = "Voice_" .. tostring(i)
		player.AssetId = sineAssetId
		player.Looping = true
		player.PlaybackSpeed = 1
		player.Volume = 0
		player.Parent = container
		player:Play()

		table.insert(wires, createWire(player, targetSink, container))
		voices[i] = player
	end

	-- 3 bandpass-filtered white noise channels for percussion, breath, and air
	local noisePlayers: { AudioPlayer } = table.create(NOISE_BAND_COUNT)
	local noiseVol: { number } = table.create(NOISE_BAND_COUNT, 0)
	local noiseTargetVol: { number } = table.create(NOISE_BAND_COUNT, 0)

	for i = 1, NOISE_BAND_COUNT do
		local cfg = NOISE_BAND_CONFIGS[i]
		local player = Instance.new("AudioPlayer")
		player.Name = cfg.name
		player.AssetId = noiseAssetId
		player.Looping = true
		player.PlaybackSpeed = 1
		player.Volume = 0
		player.Parent = container
		player:Play()

		local filter = Instance.new("AudioFilter")
		filter.Name = cfg.name .. "_Filter"
		filter.FilterType = Enum.AudioFilterType.Bandpass
		filter.Frequency = cfg.frequency
		filter.Q = cfg.q
		filter.Parent = container

		table.insert(wires, createWire(player, filter, container))
		table.insert(wires, createWire(filter, targetSink, container))
		noisePlayers[i] = player
	end

	local self = setmetatable({
		_voices = voices,
		_noisePlayers = noisePlayers,
		_noiseVol = noiseVol,
		_noiseTargetVol = noiseTargetVol,
		_wires = wires,
		_voiceFreq = voiceFreq,
		_voiceVol = voiceVol,
		_targetFreq = targetFreq,
		_targetVol = targetVol,
		_usedVoice = usedVoice,
		_usedBin = usedBin,
		_binFreq = binFreq,
		_binAmp = binAmp,
		_container = container,
		_emitter = emitter,
		_listener = listener,
		_output = output,
		_ownsListener = ownsListener,
		_chunks = {},
		_startTime = nil,
		_totalFrames = nil,
		_fps = fps,
		_masterVolume = masterVolume,
		_playing = false,
		_connection = nil,
		_lastFrameIndex = -1,
	}, AdditiveSynth)

	return self :: AdditiveSynth
end

function AdditiveSynth.setStream(self: AdditiveSynth, startTime: number, totalFrames: number?, fps: number?)
	table.clear(self._chunks)
	self._startTime = startTime
	self._totalFrames = totalFrames
	if fps and fps > 0 then
		self._fps = fps
	end
	self._lastFrameIndex = -1
	self:silence()
end

function AdditiveSynth.enqueueChunk(self: AdditiveSynth, chunkIndex: number, startFrame: number, data: buffer)
	local frameCount = math.floor(buffer.len(data) / FRAME_STRIDE)
	if frameCount <= 0 then
		return
	end

	self._chunks[chunkIndex] = {
		startFrame = startFrame,
		frameCount = frameCount,
		data = data,
	}
end

function AdditiveSynth.silence(self: AdditiveSynth)
	local voices = self._voices
	local voiceVol = self._voiceVol
	local targetVol = self._targetVol
	for i = 1, VOICE_COUNT do
		voiceVol[i] = 0
		targetVol[i] = 0
		voices[i].Volume = 0
	end
	local noisePlayers = self._noisePlayers
	local noiseVol = self._noiseVol
	local noiseTargetVol = self._noiseTargetVol
	for i = 1, NOISE_BAND_COUNT do
		noiseVol[i] = 0
		noiseTargetVol[i] = 0
		noisePlayers[i].Volume = 0
	end
end

function AdditiveSynth.setMasterVolume(self: AdditiveSynth, volume: number)
	self._masterVolume = math.clamp(volume, 0, 3)
end

local function findChunkForFrame(chunks: { [number]: ChunkEntry }, frameIndex: number): ChunkEntry?
	for _, chunk in chunks do
		if frameIndex >= chunk.startFrame and frameIndex < chunk.startFrame + chunk.frameCount then
			return chunk
		end
	end
	return nil
end

local function updateTargets(self: AdditiveSynth, chunk: ChunkEntry, localFrame: number)
	local buf = chunk.data
	local baseOffset = localFrame * FRAME_STRIDE

	local binFreq = self._binFreq
	local binAmp = self._binAmp
	local usedVoice = self._usedVoice
	local usedBin = self._usedBin
	local voiceFreq = self._voiceFreq
	local voiceVol = self._voiceVol
	local targetFreq = self._targetFreq
	local targetVol = self._targetVol
	local master = self._masterVolume

	-- 1. Read 128 harmonic sine peaks (quarter-Hz freq, linear amp).
	local sumAmp = 0
	local sumSq = 0
	for b = 1, VOICE_COUNT do
		local voiceOffset = baseOffset + (b - 1) * BYTES_PER_VOICE
		local freq = buffer.readu16(buf, voiceOffset) * FREQ_SCALE_INV
		local rawAmp = buffer.readu8(buf, voiceOffset + 2)

		binFreq[b] = freq
		if freq > 0 and rawAmp > 0 then
			local amp = rawAmp / 255
			binAmp[b] = amp
			sumAmp += amp
			sumSq += amp * amp
		else
			binAmp[b] = 0
		end
		usedVoice[b] = false
		usedBin[b] = false
	end

	-- 2. Read 3 residual noise band amplitudes (mid/snare, presence/breath, air/hi-hats).
	local noiseTargetVol = self._noiseTargetVol
	for i = 1, NOISE_BAND_COUNT do
		local nRaw = buffer.readu8(buf, baseOffset + NOISE_BYTE_OFFSET + (i - 1))
		noiseTargetVol[i] = math.clamp((nRaw / 255) * NOISE_BAND_CONFIGS[i].gain * master, 0, 1)
	end

	-- RMS + peak limiter so output stays loud, clear, and distortion-free.
	local scale = 0
	if sumAmp > 0 then
		local rms = math.sqrt(sumSq)
		local peakCap = (MAX_SUM_VOLUME * master) / sumAmp
		local rmsCap = (MAX_RMS_VOLUME * master) / rms
		scale = math.min(TARGET_GAIN * master, peakCap, rmsCap)
	end

	-- Pass 1: Keep active voices locked onto matching harmonic frequencies (zero pitch jump).
	for b = 1, VOICE_COUNT do
		local f = binFreq[b]
		local a = binAmp[b]
		if a <= 0 then
			continue
		end

		local bestVoice = 0
		local bestDiff = f * FREQ_MATCH_RATIO

		for v = 1, VOICE_COUNT do
			if not usedVoice[v] and voiceVol[v] > 0.002 then
				local diff = math.abs(voiceFreq[v] - f)
				if diff < bestDiff then
					bestDiff = diff
					bestVoice = v
				end
			end
		end

		if bestVoice ~= 0 then
			usedVoice[bestVoice] = true
			usedBin[b] = true
			targetFreq[bestVoice] = f
			targetVol[bestVoice] = math.clamp(a * scale, 0, 1)
		end
	end

	-- Pass 2: Assign remaining peaks to the quietest free voices.
	for b = 1, VOICE_COUNT do
		if usedBin[b] or binAmp[b] <= 0 then
			continue
		end

		local quietestVoice = 0
		local quietestVol = math.huge
		for v = 1, VOICE_COUNT do
			if not usedVoice[v] and voiceVol[v] < quietestVol then
				quietestVol = voiceVol[v]
				quietestVoice = v
			end
		end

		if quietestVoice ~= 0 then
			usedVoice[quietestVoice] = true
			usedBin[b] = true
			targetFreq[quietestVoice] = binFreq[b]
			targetVol[quietestVoice] = math.clamp(binAmp[b] * scale, 0, 1)
			if voiceVol[quietestVoice] < 0.005 then
				voiceFreq[quietestVoice] = binFreq[b]
			end
		end
	end

	for v = 1, VOICE_COUNT do
		if not usedVoice[v] then
			targetVol[v] = 0
		end
	end
end

local function stepVoices(self: AdditiveSynth, dt: number)
	local voices = self._voices
	local voiceFreq = self._voiceFreq
	local voiceVol = self._voiceVol
	local targetFreq = self._targetFreq
	local targetVol = self._targetVol

	local attackAlpha = math.clamp(dt * 55, 0, 1)
	local releaseAlpha = math.clamp(dt * 34, 0, 1)
	local freqAlpha = math.clamp(dt * 42, 0, 1)

	for i = 1, VOICE_COUNT do
		local curV = voiceVol[i]
		local tgtV = targetVol[i]
		local volAlpha = if tgtV > curV then attackAlpha else releaseAlpha
		local newV = curV + (tgtV - curV) * volAlpha
		if newV < 0.001 and tgtV == 0 then
			newV = 0
		end
		voiceVol[i] = newV

		local curF = voiceFreq[i]
		local tgtF = targetFreq[i]
		local newF = if curV < 0.005 then tgtF else curF + (tgtF - curF) * freqAlpha
		voiceFreq[i] = newF

		local player = voices[i]
		if newV == 0 then
			player.Volume = 0
		else
			player.PlaybackSpeed = math.clamp(newF / BASE_FREQUENCY, MIN_SPEED, MAX_SPEED)
			player.Volume = newV
		end
	end

	-- Fast transient response on the 3 filtered noise bands
	local noisePlayers = self._noisePlayers
	local noiseVol = self._noiseVol
	local noiseTargetVol = self._noiseTargetVol
	local noiseAlpha = math.clamp(dt * 60, 0, 1)

	for i = 1, NOISE_BAND_COUNT do
		local curN = noiseVol[i]
		local tgtN = noiseTargetVol[i]
		local newN = curN + (tgtN - curN) * noiseAlpha
		if newN < 0.001 and tgtN == 0 then
			newN = 0
		end
		noiseVol[i] = newN
		noisePlayers[i].Volume = newN
	end
end

function AdditiveSynth.start(self: AdditiveSynth)
	if self._playing then
		return
	end
	self._playing = true

	self._connection = RunService.Heartbeat:Connect(function(dt: number)
		local startTime = self._startTime
		if not startTime then
			return
		end

		local elapsed = workspace:GetServerTimeNow() - startTime
		if elapsed < 0 then
			if self._lastFrameIndex ~= -1 then
				self:silence()
				self._lastFrameIndex = -1
			end
			return
		end

		local frameIndex = math.floor(elapsed * self._fps)
		local totalFrames = self._totalFrames
		if totalFrames and frameIndex >= totalFrames then
			self:stop()
			return
		end

		if frameIndex ~= self._lastFrameIndex then
			local chunk = findChunkForFrame(self._chunks, frameIndex)
			if chunk then
				self._lastFrameIndex = frameIndex
				updateTargets(self, chunk, frameIndex - chunk.startFrame)
			else
				if self._lastFrameIndex ~= -2 then
					for v = 1, VOICE_COUNT do
						self._targetVol[v] = 0
					end
					for n = 1, NOISE_BAND_COUNT do
						self._noiseTargetVol[n] = 0
					end
					self._lastFrameIndex = -2
				end
			end
		end

		stepVoices(self, dt)
	end)
end

function AdditiveSynth.stop(self: AdditiveSynth)
	self._playing = false
	if self._connection then
		self._connection:Disconnect()
		self._connection = nil
	end
	self._lastFrameIndex = -1
	self:silence()
end

function AdditiveSynth.destroy(self: AdditiveSynth)
	self:stop()
	for _, player in self._voices do
		player:Stop()
	end
	for _, player in self._noisePlayers do
		player:Stop()
	end
	if self._emitter then
		self._emitter:Destroy()
		self._emitter = nil
	end
	if self._ownsListener and self._listener then
		self._listener:Destroy()
		self._listener = nil
	end
	self._container:Destroy()
end

return AdditiveSynth
