--!strict

local HttpService = game:GetService("HttpService")
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

-- Fetches the compact binary STFT data directly from GitHub (more compact than Base64):
-- Local fallback: "http://127.0.0.1:8080/mthw.bin"
local AUDIO_URL = "https://raw.githubusercontent.com/twepro823-beep/roblox-additive-audio/main/audio/mthw.bin"

local REMOTE_NAME = "PlayGlobalAudio"
local FPS = 60
local VOICE_COUNT = 64
local BYTES_PER_VOICE = 3
local FRAME_STRIDE = VOICE_COUNT * BYTES_PER_VOICE
local CHUNK_SECONDS = 10
local CHUNK_FRAMES = FPS * CHUNK_SECONDS
local START_DELAY_SECONDS = 1.5
local CHUNK_SEND_INTERVAL = 0.05

type ChunkPacket = {
	chunkIndex: number,
	startFrame: number,
	data: buffer,
}

local function getOrCreateRemote(): RemoteEvent
	local existing = ReplicatedStorage:FindFirstChild(REMOTE_NAME)
	if existing and existing:IsA("RemoteEvent") then
		return existing
	end
	local remote = Instance.new("RemoteEvent")
	remote.Name = REMOTE_NAME
	remote.Parent = ReplicatedStorage
	return remote
end

local function fetchAndChunkAudio(url: string): ({ ChunkPacket }, number)
	local ok, response = pcall(function()
		return HttpService:GetAsync(url)
	end)
	if not ok then
		error("[AudioServer] Failed to fetch audio binary from " .. url .. ": " .. tostring(response))
	end

	local fullBuffer = buffer.fromstring(response)
	local rawLength = buffer.len(fullBuffer)
	local totalFrames = math.floor(rawLength / FRAME_STRIDE)
	if totalFrames <= 0 then
		error("[AudioServer] Audio binary contains 0 complete frames (bytes=" .. tostring(rawLength) .. ")")
	end

	local chunks: { ChunkPacket } = {}
	local startFrame = 0
	local chunkIndex = 1

	while startFrame < totalFrames do
		local frameCount = math.min(CHUNK_FRAMES, totalFrames - startFrame)
		local byteOffset = startFrame * FRAME_STRIDE
		local byteLength = frameCount * FRAME_STRIDE

		local chunkBuf = buffer.create(byteLength)
		buffer.copy(chunkBuf, 0, fullBuffer, byteOffset, byteLength)

		chunks[chunkIndex] = {
			chunkIndex = chunkIndex,
			startFrame = startFrame,
			data = chunkBuf,
		}

		startFrame += frameCount
		chunkIndex += 1
	end

	return chunks, totalFrames
end

local remote = getOrCreateRemote()
local chunks, totalFrames = fetchAndChunkAudio(AUDIO_URL)
local chunkCount = #chunks
local startTime = workspace:GetServerTimeNow() + START_DELAY_SECONDS

print(
	string.format(
		"[AudioServer] Loaded %d frames (%.2fs) into %d chunks. Starting at server time %.2f",
		totalFrames,
		totalFrames / FPS,
		chunkCount,
		startTime
	)
)

local function sendStreamToPlayer(player: Player, firstChunkIndex: number)
	if player.Parent ~= Players then
		return
	end

	remote:FireClient(player, "init", {
		startTime = startTime,
		totalFrames = totalFrames,
		fps = FPS,
		chunkFrames = CHUNK_FRAMES,
		chunkCount = chunkCount,
	})

	task.spawn(function()
		for i = firstChunkIndex, chunkCount do
			if player.Parent ~= Players then
				return
			end
			remote:FireClient(player, "chunk", chunks[i])
			task.wait(CHUNK_SEND_INTERVAL)
		end
	end)
end

-- Broadcast to all currently connected players.
remote:FireAllClients("init", {
	startTime = startTime,
	totalFrames = totalFrames,
	fps = FPS,
	chunkFrames = CHUNK_FRAMES,
	chunkCount = chunkCount,
})

task.spawn(function()
	for i = 1, chunkCount do
		remote:FireAllClients("chunk", chunks[i])
		task.wait(CHUNK_SEND_INTERVAL)
	end
end)

-- Client handshake: guarantees late-loading clients always receive the stream.
remote.OnServerEvent:Connect(function(player: Player, action: string)
	if action ~= "ready" then
		return
	end
	local elapsed = workspace:GetServerTimeNow() - startTime
	local currentFrame = math.max(0, math.floor(elapsed * FPS))
	if currentFrame >= totalFrames then
		return
	end

	local firstChunkIndex = math.floor(currentFrame / CHUNK_FRAMES) + 1
	print(string.format("[AudioServer] Client %s ready; sending from chunk %d/%d", player.Name, firstChunkIndex, chunkCount))
	sendStreamToPlayer(player, firstChunkIndex)
end)

-- Late-joiner support: send remaining chunks with the original startTime.
Players.PlayerAdded:Connect(function(player: Player)
	local elapsed = workspace:GetServerTimeNow() - startTime
	local currentFrame = math.max(0, math.floor(elapsed * FPS))
	if currentFrame >= totalFrames then
		return
	end

	local firstChunkIndex = math.floor(currentFrame / CHUNK_FRAMES) + 1
	sendStreamToPlayer(player, firstChunkIndex)
end)
