--@mthw
--!strict
--!native

local RunService = game:GetService("RunService")
local SoundService = game:GetService("SoundService")

local SINE_ID = "rbxassetid://125290196063877"
local NOISE_ID = "rbxassetid://105789790269299"
local BASE_FREQ = 440
local VOICES = 192
local VOICE_BYTES = 3
local NOISE_BANDS = 16
local NOISE_OFFSET = VOICES * VOICE_BYTES
local FRAME_BYTES = NOISE_OFFSET + NOISE_BANDS
local QUARTER_HZ = 0.25
local DEFAULT_FPS = 60
local BASE_LOG_FREQ = math.log(BASE_FREQ)
local NOISE_GATE = 28

local BANDS = {
	{ name = "Noise_01", freq = 145, q = 2.8, gain = 0.045 },
	{ name = "Noise_02", freq = 207, q = 2.8, gain = 0.045 },
	{ name = "Noise_03", freq = 291, q = 2.8, gain = 0.040 },
	{ name = "Noise_04", freq = 407, q = 2.8, gain = 0.035 },
	{ name = "Noise_05", freq = 567, q = 2.8, gain = 0.035 },
	{ name = "Noise_06", freq = 789, q = 2.8, gain = 0.035 },
	{ name = "Noise_07", freq = 1091, q = 3.0, gain = 0.035 },
	{ name = "Noise_08", freq = 1497, q = 3.0, gain = 0.040 },
	{ name = "Noise_09", freq = 2028, q = 3.0, gain = 0.045 },
	{ name = "Noise_10", freq = 2699, q = 3.2, gain = 0.050 },
	{ name = "Noise_11", freq = 3543, q = 3.2, gain = 0.055 },
	{ name = "Noise_12", freq = 4589, q = 3.2, gain = 0.060 },
	{ name = "Noise_13", freq = 5791, q = 3.4, gain = 0.065 },
	{ name = "Noise_14", freq = 7070, q = 3.4, gain = 0.070 },
	{ name = "Noise_15", freq = 8305, q = 3.4, gain = 0.070 },
	{ name = "Noise_16", freq = 9434, q = 3.2, gain = 0.065 },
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

type Chunk = {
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
	_chunks: { [number]: Chunk },
	_startTime: number?,
	_totalFrames: number?,
	_fps: number,
	_masterVolume: number,
	_sineMix: number,
	_noiseMix: number,
	_playing: boolean,
	_connection: RBXScriptConnection?,
	_lastFrame: number,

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

local function wire(source: Instance, target: Instance, parent: Instance): Wire
	local w = Instance.new("Wire")
	w.SourceInstance = source
	w.TargetInstance = target
	w.Parent = parent
	return w
end

function AdditiveSynth.new(options: SynthOptions?): AdditiveSynth
	local opts: SynthOptions = options or {}
	local sineId = opts.sineAssetId or SINE_ID
	local noiseId = opts.noiseAssetId or NOISE_ID
	local masterVolume = opts.masterVolume or 1.0
	local sineMix = opts.sineMix or 1.0
	local noiseMix = opts.noiseMix or 1.0
	local fps = opts.fps or DEFAULT_FPS
	local targetPart = opts.targetPart

	local folder = Instance.new("Folder")
	folder.Name = "AdditiveSynthPool"
	folder.Parent = SoundService

	local emitter: AudioEmitter? = nil
	local listener: AudioListener? = nil
	local output: AudioDeviceOutput? = nil
	local ownsListener = false
	local wires: { Wire } = {}
	local sink: Instance

	if targetPart then
		local newEmitter = Instance.new("AudioEmitter")
		newEmitter.Name = "AdditiveSynthEmitter"
		newEmitter.Parent = targetPart
		emitter = newEmitter
		sink = newEmitter

		local cam = workspace.CurrentCamera
		if cam then
			local existing = cam:FindFirstChildOfClass("AudioListener")
			if existing then
				listener = existing
			else
				local newListener = Instance.new("AudioListener")
				newListener.Name = "AdditiveSynthListener"
				newListener.Parent = cam
				listener = newListener
				ownsListener = true

				local newOutput = Instance.new("AudioDeviceOutput")
				newOutput.Name = "AdditiveSynthOutput"
				newOutput.Parent = folder
				output = newOutput

				table.insert(wires, wire(newListener, newOutput, folder))
			end
		end
	else
		local newOutput = Instance.new("AudioDeviceOutput")
		newOutput.Name = "AdditiveSynthOutput"
		newOutput.Parent = folder
		output = newOutput
		sink = newOutput
	end

	local sineBus = Instance.new("AudioFader")
	sineBus.Name = "SineBus"
	sineBus.Volume = sineMix
	sineBus.Parent = folder

	local noiseBus = Instance.new("AudioFader")
	noiseBus.Name = "NoiseBus"
	noiseBus.Volume = noiseMix
	noiseBus.Parent = folder

	local eq = Instance.new("AudioEqualizer")
	eq.Name = "MasterEQ"
	eq.LowGain = 1.0
	eq.MidGain = 0.5
	eq.HighGain = 1.5
	eq.Parent = folder

	local comp = Instance.new("AudioCompressor")
	comp.Name = "MasterComp"
	comp.Threshold = -16
	comp.Ratio = 2.8
	comp.Attack = 0.012
	comp.Release = 0.12
	comp.MakeupGain = 3.0
	comp.Parent = folder

	local limiter = Instance.new("AudioLimiter")
	limiter.Name = "MasterLimiter"
	limiter.MaxLevel = -0.5
	limiter.Release = 0.04
	limiter.Parent = folder

	table.insert(wires, wire(sineBus, eq, folder))
	table.insert(wires, wire(noiseBus, eq, folder))
	table.insert(wires, wire(eq, comp, folder))
	table.insert(wires, wire(comp, limiter, folder))
	table.insert(wires, wire(limiter, sink, folder))

	local voices: { AudioPlayer } = table.create(VOICES)
	local voiceLogFreq: { number } = table.create(VOICES, BASE_LOG_FREQ)
	local voiceVol: { number } = table.create(VOICES, 0)
	local targetLogFreq: { number } = table.create(VOICES, BASE_LOG_FREQ)
	local targetVol: { number } = table.create(VOICES, 0)

	for i = 1, VOICES do
		local player = Instance.new("AudioPlayer")
		player.Name = "Voice_" .. tostring(i)
		player.AssetId = sineId
		player.Looping = true
		player.PlaybackSpeed = 1
		player.Volume = 0
		player.Parent = folder
		player:Play()

		table.insert(wires, wire(player, sineBus, folder))
		voices[i] = player
	end

	local noisePlayers: { AudioPlayer } = table.create(NOISE_BANDS)
	local noiseVol: { number } = table.create(NOISE_BANDS, 0)
	local noiseTargetVol: { number } = table.create(NOISE_BANDS, 0)

	for i = 1, NOISE_BANDS do
		local cfg = BANDS[i]
		local player = Instance.new("AudioPlayer")
		player.Name = cfg.name
		player.AssetId = noiseId
		player.Looping = true
		player.PlaybackSpeed = 1
		player.Volume = 0
		player.Parent = folder
		player:Play()

		local filter = Instance.new("AudioFilter")
		filter.Name = cfg.name .. "_Filter"
		filter.FilterType = Enum.AudioFilterType.Bandpass
		filter.Frequency = cfg.freq
		filter.Q = cfg.q
		filter.Parent = folder

		table.insert(wires, wire(player, filter, folder))
		table.insert(wires, wire(filter, noiseBus, folder))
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
		_container = folder,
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
		_lastFrame = -1,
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
	self._lastFrame = -1
	self:silence()
end

function AdditiveSynth.enqueueChunk(self: AdditiveSynth, chunkIndex: number, startFrame: number, data: buffer)
	local frameCount = math.floor(buffer.len(data) / FRAME_BYTES)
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
	for i = 1, VOICES do
		self._voiceVol[i] = 0
		self._targetVol[i] = 0
		self._voices[i].Volume = 0
	end
	for i = 1, NOISE_BANDS do
		self._noiseVol[i] = 0
		self._noiseTargetVol[i] = 0
		self._noisePlayers[i].Volume = 0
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

local function findChunk(chunks: { [number]: Chunk }, frame: number): Chunk?
	for _, chunk in chunks do
		if frame >= chunk.startFrame and frame < chunk.startFrame + chunk.frameCount then
			return chunk
		end
	end
	return nil
end

local function loadFrame(self: AdditiveSynth, chunk: Chunk, localFrame: number)
	local buf = chunk.data
	local offset = localFrame * FRAME_BYTES
	local voiceLogFreq = self._voiceLogFreq
	local voiceVol = self._voiceVol
	local targetLogFreq = self._targetLogFreq
	local targetVol = self._targetVol
	local master = self._masterVolume

	local sumAmp = 0
	local sumSq = 0

	for i = 1, VOICES do
		local pos = offset + (i - 1) * VOICE_BYTES
		local rawFreq = buffer.readu16(buf, pos)
		local rawAmp = buffer.readu8(buf, pos + 2)
		if rawFreq > 0 and rawAmp > 0 then
			local q = rawAmp / 255
			local amp = q * q
			local logF = math.log(rawFreq * QUARTER_HZ)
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
		scale = math.min(0.82 * master, (2.05 * master) / sumAmp, (0.60 * master) / rms)
	end

	for i = 1, VOICES do
		local tv = targetVol[i]
		if tv > 0 then
			targetVol[i] = math.clamp(tv * scale, 0, 1)
		end
	end

	local noiseTargetVol = self._noiseTargetVol
	for i = 1, NOISE_BANDS do
		local raw = buffer.readu8(buf, offset + NOISE_OFFSET + (i - 1))
		if raw < NOISE_GATE then
			noiseTargetVol[i] = 0
		else
			local norm = (raw - NOISE_GATE) / (255 - NOISE_GATE)
			noiseTargetVol[i] = math.clamp((norm * norm) * BANDS[i].gain * master, 0, 1)
		end
	end
end

local function step(self: AdditiveSynth, dt: number)
	local voices = self._voices
	local voiceLogFreq = self._voiceLogFreq
	local voiceVol = self._voiceVol
	local targetLogFreq = self._targetLogFreq
	local targetVol = self._targetVol

	local attack = math.clamp(dt * 65, 0, 1)
	local release = math.clamp(dt * 38, 0, 1)
	local freqStep = math.clamp(dt * 52, 0, 1)

	for i = 1, VOICES do
		local curV = voiceVol[i]
		local tgtV = targetVol[i]
		local alpha = if tgtV > curV then attack else release
		local nextV = curV + (tgtV - curV) * alpha
		if nextV < 0.001 and tgtV == 0 then
			nextV = 0
		end
		voiceVol[i] = nextV

		local curF = voiceLogFreq[i]
		local tgtF = targetLogFreq[i]
		local nextF = if curV < 0.004 then tgtF else curF + (tgtF - curF) * freqStep
		voiceLogFreq[i] = nextF

		local player = voices[i]
		if nextV == 0 then
			player.Volume = 0
		else
			player.PlaybackSpeed = math.clamp(math.exp(nextF - BASE_LOG_FREQ), 0.05, 20.0)
			player.Volume = nextV
		end
	end

	local noisePlayers = self._noisePlayers
	local noiseVol = self._noiseVol
	local noiseTargetVol = self._noiseTargetVol
	local nAttack = math.clamp(dt * 85, 0, 1)
	local nRelease = math.clamp(dt * 50, 0, 1)

	for i = 1, NOISE_BANDS do
		local curN = noiseVol[i]
		local tgtN = noiseTargetVol[i]
		local alpha = if tgtN > curN then nAttack else nRelease
		local nextN = curN + (tgtN - curN) * alpha
		if nextN < 0.001 and tgtN == 0 then
			nextN = 0
		end
		noiseVol[i] = nextN
		noisePlayers[i].Volume = nextN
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
			if self._lastFrame ~= -1 then
				self:silence()
				self._lastFrame = -1
			end
			return
		end

		local frame = math.floor(elapsed * self._fps)
		local total = self._totalFrames
		if total and frame >= total then
			self:stop()
			return
		end

		if frame ~= self._lastFrame then
			local chunk = findChunk(self._chunks, frame)
			if chunk then
				self._lastFrame = frame
				loadFrame(self, chunk, frame - chunk.startFrame)
			elseif self._lastFrame ~= -2 then
				for i = 1, VOICES do
					self._targetVol[i] = 0
				end
				for i = 1, NOISE_BANDS do
					self._noiseTargetVol[i] = 0
				end
				self._lastFrame = -2
			end
		end

		step(self, dt)
	end)
end

function AdditiveSynth.stop(self: AdditiveSynth)
	self._playing = false
	if self._connection then
		self._connection:Disconnect()
		self._connection = nil
	end
	self._lastFrame = -1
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
