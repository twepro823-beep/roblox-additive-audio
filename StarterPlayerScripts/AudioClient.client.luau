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
	sineAssetId = "rbxassetid://YOUR_440HZ_SINE_ID",
	masterVolume = 0.45,
})

playGlobalAudio.OnClientEvent:Connect(function(action: string, payload: any)
	if action == "init" then
		local initData = payload :: InitPayload
		synth:setStream(initData.startTime, initData.totalFrames, initData.fps)
		synth:start()
	elseif action == "chunk" then
		local chunkData = payload :: ChunkPayload
		synth:enqueueChunk(chunkData.chunkIndex, chunkData.startFrame, chunkData.data)
		synth:start()
	end
end)

script.Destroying:Connect(function()
	synth:destroy()
end)
