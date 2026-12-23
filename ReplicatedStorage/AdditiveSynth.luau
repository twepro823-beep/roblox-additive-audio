--!strict
--!native

local RunService = game:GetService("RunService")
local SoundService = game:GetService("SoundService")

local SINE_ASSET_ID = "rbxassetid://125290196063877"
local NOISE_ASSET_ID = "rbxassetid://105789790269299" -- seamless looping pink noise (-3 dB/oct, warm & hiss-free!)
local BASE_FREQUENCY = 440
local VOICE_COUNT = 192
local BYTES_PER_VOICE = 3
local NOISE_BAND_COUNT = 16
local NOISE_BYTE_OFFSET = VOICE_COUNT * BYTES_PER_VOICE -- 576
local FRAME_STRIDE = NOISE_BYTE_OFFSET + NOISE_BAND_COUNT -- 592
local FREQ_SCALE_INV = 0.25 -- uint16 quarter-Hz -> Hz
local DEFAULT_FPS = 60
local DEFAULT_MASTER_VOLUME = 1.0
local DEFAULT_SINE_MIX = 1.0
local DEFAULT_NOISE_MIX = 1.0
local TARGET_GAIN = 0.82
local MAX_SUM_VOLUME = 2.05
local MAX_RMS_VOLUME = 0.60
local MIN_SPEED = 0.05
local MAX_SPEED = 20.0
local NOISE_GATE_RAW = 28 -- hard-gate low noise values so quiet passages have zero hiss/chiado

-- 16 log-spaced bandpass noise bands (~half-octave spacing across 120..10,000 Hz)
-- Tuned for Roblox AudioFilter Bandpass: crisp drum transients, zero background chiado
local NOISE_BAND_CONFIGS = {
	{ name = "Noise_01", frequency = 145, q = 2.8, gain = 0.045 },
	{ name = "Noise_02", frequency = 207, q = 2.8, gain = 0.045 },
	{ name = "Noise_03", frequency = 291, q = 2.8, gain = 0.040 },
	{ name = "Noise_04", frequency = 407, q = 2.8, gain = 0.035 },
	{ name = "Noise_05", frequency = 567, q = 2.8, gain = 0.035 },
	{ name = "Noise_06", frequency = 789, q = 2.8, gain = 0.035 },
	{ name = "Noise_07", frequency = 1091, q = 3.0, gain = 0.035 },
	{ name = "Noise_08", frequency = 1497, q = 3.0, gain = 0.040 },
	{ name = "Noise_09", frequency = 2028, q = 3.0, gain = 0.045 },
	{ name = "Noise_10", frequency = 2699, q = 3.2, gain = 0.050 },
	{ name = "Noise_11", frequency = 3543, q = 3.2, gain = 0.055 },
	{ name = "Noise_12", frequency = 4589, q = 3.2, gain = 0.060 },
	{ name = "Noise_13", frequency = 5791, q = 3.4, gain = 0.065 },
	{ name = "Noise_14", frequency = 7070, q = 3.4, gain = 0.070 },
	{ name = "Noise_15", frequency = 8305, q = 3.4, gain = 0.070 },
	{ name = "Noise_16", frequency = 9434, q = 3.2, gain = 0.065 },
}

export type SynthOptions = {
	sineAssetId: string?,
	noiseAssetId: string?,
	targetPart: BasePart?,
	masterVolume: number?,
	sineMix: number?,
	noiseMix: number?,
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
	_sineBus: AudioFader,
	_noiseBus: AudioFader,
	_wires: { Wire },
	_voiceLogFreq: { number },
	_voiceVol: { number },
	_targetLogFreq: { number },
	_targetVol: { number },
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
	_sineMix: number,
	_noiseMix: number,
	_playing: boolean,
	_connection: RBXScriptConnection?,
	_lastFrameIndex: number,

	setStream: (self: AdditiveSynth, startTime: number, totalFrames: number?, fps: number?) -> (),
	enqueueChunk: (self: AdditiveSynth, chunkIndex: number, startFrame: number, data: buffer) -> (),
	start: (self: AdditiveSynth) -> (),
	stop: (self: AdditiveSynth) -> (),
	silence: (self: AdditiveSynth) -> (),
	setMasterVolume: (self: AdditiveSynth, volume: number) -> (),
	setSineMix: (self: AdditiveSynth, mix: number) -> (),
	setNoiseMix: (self: AdditiveSynth, mix: number) -> (),
	destroy: (self: AdditiveSynth) -> (),
}

local AdditiveSynth = {}
AdditiveSynth.__index = AdditiveSynth

local BASE_LOG_FREQ = math.log(BASE_FREQUENCY)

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
	local sineMix = opts.sineMix or DEFAULT_SINE_MIX
	local noiseMix = opts.noiseMix or DEFAULT_NOISE_MIX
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

	-- Studio mastering bus: SineBus + NoiseBus -> MasterEQ -> MasterComp -> MasterLimiter -> targetSink
	local sineBus = Instance.new("AudioFader")
	sineBus.Name = "SineBus"
	sineBus.Volume = sineMix
	sineBus.Parent = container

	local noiseBus = Instance.new("AudioFader")
	noiseBus.Name = "NoiseBus"
	noiseBus.Volume = noiseMix
	noiseBus.Parent = container

	local masterEQ = Instance.new("AudioEqualizer")
	masterEQ.Name = "MasterEQ"
	masterEQ.LowGain = 1.0
	masterEQ.MidGain = 0.5
	masterEQ.HighGain = 1.5
	masterEQ.Parent = container

	local masterComp = Instance.new("AudioCompressor")
	masterComp.Name = "MasterComp"
	masterComp.Threshold = -16
	masterComp.Ratio = 2.8
	masterComp.Attack = 0.012
	masterComp.Release = 0.12
	masterComp.MakeupGain = 3.0
	masterComp.Parent = container

	local masterLimiter = Instance.new("AudioLimiter")
	masterLimiter.Name = "MasterLimiter"
	masterLimiter.MaxLevel = -0.5
	masterLimiter.Release = 0.04
	masterLimiter.Parent = container

	table.insert(wires, createWire(sineBus, masterEQ, container))
	table.insert(wires, createWire(noiseBus, masterEQ, container))
	table.insert(wires, createWire(masterEQ, masterComp, container))
	table.insert(wires, createWire(masterComp, masterLimiter, container))
	table.insert(wires, createWire(masterLimiter, targetSink, container))

	-- 192 Hungarian-tracked looping 440 Hz sine partial slots (log-frequency glide + quadratic companding)
	local voices: { AudioPlayer } = table.create(VOICE_COUNT)
	local voiceLogFreq: { number } = table.create(VOICE_COUNT, BASE_LOG_FREQ)
	local voiceVol: { number } = table.create(VOICE_COUNT, 0)
	local targetLogFreq: { number } = table.create(VOICE_COUNT, BASE_LOG_FREQ)
	local targetVol: { number } = table.create(VOICE_COUNT, 0)

	for i = 1, VOICE_COUNT do
		local player = Instance.new("AudioPlayer")
		player.Name = "Voice_" .. tostring(i)
		player.AssetId = sineAssetId
		player.Looping = true
		player.PlaybackSpeed = 1
		player.Volume = 0
		player.Parent = container
		player:Play()

		table.insert(wires, createWire(player, sineBus, container))
		voices[i] = player
	end

	-- 16 log-spaced bandpass-filtered white noise bands (pure percussive transients, zero chiado)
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
		table.insert(wires, createWire(filter, noiseBus, container))
		noisePlayers[i] = player
	end

	local self = setmetatable({
		_voices = voices,
		_noisePlayers = noisePlayers,
		_noiseVol = noiseVol,
		_noiseTargetVol = noiseTargetVol,
		_sineBus = sineBus,
		_noiseBus = noiseBus,
		_wires = wires,
		_voiceLogFreq = voiceLogFreq,
		_voiceVol = voiceVol,
		_targetLogFreq = targetLogFreq,
		_targetVol = targetVol,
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
		_sineMix = sineMix,
		_noiseMix = noiseMix,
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

function AdditiveSynth.setSineMix(self: AdditiveSynth, mix: number)
	self._sineMix = math.clamp(mix, 0, 2)
	self._sineBus.Volume = self._sineMix
end

function AdditiveSynth.setNoiseMix(self: AdditiveSynth, mix: number)
	self._noiseMix = math.clamp(mix, 0, 2)
	self._noiseBus.Volume = self._noiseMix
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

	local voiceLogFreq = self._voiceLogFreq
	local voiceVol = self._voiceVol
	local targetLogFreq = self._targetLogFreq
	local targetVol = self._targetVol
	local master = self._masterVolume

	local sumAmp = 0
	local sumSq = 0
	for i = 1, VOICE_COUNT do
		local voiceOffset = baseOffset + (i - 1) * BYTES_PER_VOICE
		local rawFreq = buffer.readu16(buf, voiceOffset)
		local rawAmp = buffer.readu8(buf, voiceOffset + 2)
		if rawFreq > 0 and rawAmp > 0 then
			-- Decode quadratic companding: amp = (u8/255)^2 (~4x finer quiet vocal precision!)
			local q = rawAmp / 255
			local amp = q * q
			local logF = math.log(rawFreq * FREQ_SCALE_INV)
			targetVol[i] = amp
			targetLogFreq[i] = logF
			sumAmp += amp
			sumSq += amp * amp
			if voiceVol[i] < 0.004 then
				voiceLogFreq[i] = logF
			end
		else
			targetVol[i] = 0
		end
	end

	local scale = 0
	if sumAmp > 0 then
		local rms = math.sqrt(sumSq)
		local peakCap = (MAX_SUM_VOLUME * master) / sumAmp
		local rmsCap = (MAX_RMS_VOLUME * master) / rms
		scale = math.min(TARGET_GAIN * master, peakCap, rmsCap)
	end

	for i = 1, VOICE_COUNT do
		local tv = targetVol[i]
		if tv > 0 then
			targetVol[i] = math.clamp(tv * scale, 0, 1)
		end
	end

	local noiseTargetVol = self._noiseTargetVol
	for i = 1, NOISE_BAND_COUNT do
		local nRaw = buffer.readu8(buf, baseOffset + NOISE_BYTE_OFFSET + (i - 1))
		if nRaw < NOISE_GATE_RAW then
			noiseTargetVol[i] = 0
		else
			local norm = (nRaw - NOISE_GATE_RAW) / (255 - NOISE_GATE_RAW)
			noiseTargetVol[i] = math.clamp((norm * norm) * NOISE_BAND_CONFIGS[i].gain * master, 0, 1)
		end
	end
end

local function stepVoices(self: AdditiveSynth, dt: number)
	local voices = self._voices
	local voiceLogFreq = self._voiceLogFreq
	local voiceVol = self._voiceVol
	local targetLogFreq = self._targetLogFreq
	local targetVol = self._targetVol

	local attackAlpha = math.clamp(dt * 65, 0, 1)
	local releaseAlpha = math.clamp(dt * 38, 0, 1)
	local freqAlpha = math.clamp(dt * 52, 0, 1)

	for i = 1, VOICE_COUNT do
		local curV = voiceVol[i]
		local tgtV = targetVol[i]
		local volAlpha = if tgtV > curV then attackAlpha else releaseAlpha
		local newV = curV + (tgtV - curV) * volAlpha
		if newV < 0.001 and tgtV == 0 then
			newV = 0
		end
		voiceVol[i] = newV

		local curLF = voiceLogFreq[i]
		local tgtLF = targetLogFreq[i]
		local newLF = if curV < 0.004 then tgtLF else curLF + (tgtLF - curLF) * freqAlpha
		voiceLogFreq[i] = newLF

		local player = voices[i]
		if newV == 0 then
			player.Volume = 0
		else
			player.PlaybackSpeed = math.clamp(math.exp(newLF - BASE_LOG_FREQ), MIN_SPEED, MAX_SPEED)
			player.Volume = newV
		end
	end

	local noisePlayers = self._noisePlayers
	local noiseVol = self._noiseVol
	local noiseTargetVol = self._noiseTargetVol
	local noiseAttack = math.clamp(dt * 85, 0, 1)
	local noiseRelease = math.clamp(dt * 50, 0, 1)

	for i = 1, NOISE_BAND_COUNT do
		local curN = noiseVol[i]
		local tgtN = noiseTargetVol[i]
		local nAlpha = if tgtN > curN then noiseAttack else noiseRelease
		local newN = curN + (tgtN - curN) * nAlpha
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
