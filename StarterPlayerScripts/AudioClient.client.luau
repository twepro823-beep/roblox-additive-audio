--@mthw
--!strict

local ReplicatedStorage = game:GetService("ReplicatedStorage")

local AdditiveSynth = require(ReplicatedStorage:WaitForChild("AdditiveSynth") :: ModuleScript)
local remote = ReplicatedStorage:WaitForChild("PlayGlobalAudio") :: RemoteEvent

type InitData = {
	startTime: number,
	totalFrames: number?,
	fps: number?,
}

type ChunkData = {
	chunkIndex: number,
	startFrame: number,
	data: buffer,
}

local synth = AdditiveSynth.new({
	sineAssetId = "rbxassetid://125290196063877",
	noiseAssetId = "rbxassetid://105789790269299",
	masterVolume = 1.0,
	sineMix = 1.0,
	noiseMix = 1.0,
})

remote.OnClientEvent:Connect(function(action: string, payload: any)
	if action == "init" then
		local data = payload :: InitData
		synth:setStream(data.startTime, data.totalFrames, data.fps)
		synth:start()
	elseif action == "chunk" then
		local chunk = payload :: ChunkData
		synth:enqueueChunk(chunk.chunkIndex, chunk.startFrame, chunk.data)
		synth:start()
	end
end)

remote:FireServer("ready")

script.Destroying:Connect(function()
	synth:destroy()
end)
