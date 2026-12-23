--!strict
--!native

local RunService = game:GetService("RunService")
local SoundService = game:GetService("SoundService")

local SINE_ASSET_ID = "rbxassetid://125290196063877"
local BASE_FREQUENCY = 440
local VOICE_COUNT = 64
local BYTES_PER_VOICE = 3
local FRAME_STRIDE = VOICE_COUNT * BYTES_PER_VOICE
local DEFAULT_FPS = 60
local DEFAULT_MASTER_VOLUME = 1.0

export type SynthOptions = {
	sineAssetId: string?,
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
	_wires: { Wire },
	_container: Folder,
	_emitter: AudioEmitter?,
	_listener: AudioListener?,
	_output: AudioDeviceOutput?,
	_ownsListener: boolean,
	_chunks: { ChunkEntry },
	_startTime: number?,
	_totalFrames: number?,
	_fps: number,
	_gain: number,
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

	local voices: { AudioPlayer } = table.create(VOICE_COUNT)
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

	local self = setmetatable({
		_voices = voices,
		_wires = wires,
		_container = container,
		_emitter = emitter,
		_listener = listener,
		_output = output,
		_ownsListener = ownsListener,
		_chunks = {},
		_startTime = nil,
		_totalFrames = nil,
		_fps = fps,
		_gain = masterVolume / 4,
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
	for i = 1, VOICE_COUNT do
		voices[i].Volume = 0
	end
end

function AdditiveSynth.setMasterVolume(self: AdditiveSynth, volume: number)
	self._gain = math.clamp(volume, 0, 4) / 4
end

local function findChunkForFrame(chunks: { ChunkEntry }, frameIndex: number): ChunkEntry?
	for _, chunk in chunks do
		if frameIndex >= chunk.startFrame and frameIndex < chunk.startFrame + chunk.frameCount then
			return chunk
		end
	end
	return nil
end

local function applyFrame(self: AdditiveSynth, chunk: ChunkEntry, localFrame: number)
	local buf = chunk.data
	local baseOffset = localFrame * FRAME_STRIDE
	local voices = self._voices
	local gain = self._gain

	for i = 1, VOICE_COUNT do
		local voiceOffset = baseOffset + (i - 1) * BYTES_PER_VOICE
		local freq = buffer.readu16(buf, voiceOffset)
		local amp = buffer.readu8(buf, voiceOffset + 2)
		local player = voices[i]

		if amp == 0 or freq == 0 then
			player.Volume = 0
		else
			player.PlaybackSpeed = freq / BASE_FREQUENCY
			player.Volume = math.clamp((amp / 255) * gain, 0, 1)
		end
	end
end

function AdditiveSynth.start(self: AdditiveSynth)
	if self._playing then
		return
	end
	self._playing = true

	self._connection = RunService.Heartbeat:Connect(function()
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

		if frameIndex == self._lastFrameIndex then
			return
		end

		local chunk = findChunkForFrame(self._chunks, frameIndex)
		if not chunk then
			if self._lastFrameIndex ~= -2 then
				self:silence()
				self._lastFrameIndex = -2
			end
			return
		end

		self._lastFrameIndex = frameIndex
		applyFrame(self, chunk, frameIndex - chunk.startFrame)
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
