--!strict

local ReplicatedStorage = game:GetService("ReplicatedStorage")

local AdditiveSynth = require(ReplicatedStorage:WaitForChild("AdditiveSynth") :: ModuleScript)
local playGlobalAudio = ReplicatedStorage:WaitForChild("PlayGlobalAudio") :: RemoteEvent

type InitPayload = {
	startTime: number,
	totalFrames: number?,
	fps: number?,
	chunkFrames: number?,
	chunkCount: number?,
}

type ChunkPayload = {
	chunkIndex: number,
	startFrame: number,
	data: buffer,
}

-- For 3D spatial playback, pass targetPart = workspace:WaitForChild("Speaker") as a BasePart.
local synth = AdditiveSynth.new({
	sineAssetId = "rbxassetid://125290196063877",
	noiseAssetId = "rbxassetid://137248396516271",
	masterVolume = 1.0,
	sineMix = 1.0,
	noiseMix = 1.0,
})

local loggedFirstChunk = false

playGlobalAudio.OnClientEvent:Connect(function(action: string, payload: any)
	if action == "init" then
		local initData = payload :: InitPayload
		loggedFirstChunk = false
		print(
			string.format(
				"[AudioClient] Init received: %d frames @ %d fps (startTime=%.2f)",
				initData.totalFrames or 0,
				initData.fps or 60,
				initData.startTime
			)
		)
		synth:setStream(initData.startTime, initData.totalFrames, initData.fps)
		synth:start()
	elseif action == "chunk" then
		local chunkData = payload :: ChunkPayload
		if not loggedFirstChunk then
			loggedFirstChunk = true
			print(
				string.format(
					"[AudioClient] First chunk received (#%d, startFrame=%d, bytes=%d)",
					chunkData.chunkIndex,
					chunkData.startFrame,
					buffer.len(chunkData.data)
				)
			)
		end
		synth:enqueueChunk(chunkData.chunkIndex, chunkData.startFrame, chunkData.data)
		synth:start()
	end
end)

-- Notify the server we are connected so we never miss the initial broadcast.
playGlobalAudio:FireServer("ready")

script.Destroying:Connect(function()
	synth:destroy()
end)
