--@mthw
--!strict

local HttpService = game:GetService("HttpService")
local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local AUDIO_URL = "https://raw.githubusercontent.com/twepro823-beep/roblox-audio-data/main/mthw.bin"
local REMOTE_NAME = "PlayGlobalAudio"
local FPS = 60
local VOICES = 192
local NOISE_BANDS = 16
local FRAME_BYTES = VOICES * 3 + NOISE_BANDS
local CHUNK_FRAMES = FPS * 10
local START_DELAY = 1.5
local SEND_WAIT = 0.05

type Chunk = {
	chunkIndex: number,
	startFrame: number,
	data: buffer,
}

local function getRemote(): RemoteEvent
	local found = ReplicatedStorage:FindFirstChild(REMOTE_NAME)
	if found and found:IsA("RemoteEvent") then
		return found
	end
	local remote = Instance.new("RemoteEvent")
	remote.Name = REMOTE_NAME
	remote.Parent = ReplicatedStorage
	return remote
end

local function loadAudio(url: string): ({ Chunk }, number)
	local ok, body = pcall(function()
		return HttpService:GetAsync(url)
	end)
	if not ok then
		error("audio fetch failed: " .. tostring(body))
	end

	local full = buffer.fromstring(body)
	local totalFrames = math.floor(buffer.len(full) / FRAME_BYTES)
	if totalFrames <= 0 then
		error("empty audio buffer")
	end

	local chunks: { Chunk } = {}
	local frame = 0
	local idx = 1

	while frame < totalFrames do
		local count = math.min(CHUNK_FRAMES, totalFrames - frame)
		local len = count * FRAME_BYTES
		local part = buffer.create(len)
		buffer.copy(part, 0, full, frame * FRAME_BYTES, len)

		chunks[idx] = {
			chunkIndex = idx,
			startFrame = frame,
			data = part,
		}

		frame += count
		idx += 1
	end

	return chunks, totalFrames
end

local remote = getRemote()
local chunks, totalFrames = loadAudio(AUDIO_URL)
local chunkCount = #chunks
local startTime = workspace:GetServerTimeNow() + START_DELAY
local sent: { [Player]: boolean } = {}

local function streamTo(player: Player, firstChunk: number)
	if player.Parent ~= Players or sent[player] then
		return
	end
	sent[player] = true

	remote:FireClient(player, "init", {
		startTime = startTime,
		totalFrames = totalFrames,
		fps = FPS,
		chunkFrames = CHUNK_FRAMES,
		chunkCount = chunkCount,
	})

	task.spawn(function()
		for i = firstChunk, chunkCount do
			if player.Parent ~= Players then
				return
			end
			remote:FireClient(player, "chunk", chunks[i])
			task.wait(SEND_WAIT)
		end
	end)
end

local function trySend(player: Player)
	local elapsed = workspace:GetServerTimeNow() - startTime
	local currentFrame = math.max(0, math.floor(elapsed * FPS))
	if currentFrame >= totalFrames then
		return
	end
	streamTo(player, math.floor(currentFrame / CHUNK_FRAMES) + 1)
end

Players.PlayerRemoving:Connect(function(player: Player)
	sent[player] = nil
end)

remote.OnServerEvent:Connect(function(player: Player, action: string)
	if action == "ready" then
		trySend(player)
	end
end)

Players.PlayerAdded:Connect(trySend)
