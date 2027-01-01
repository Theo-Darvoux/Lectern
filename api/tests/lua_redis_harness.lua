-- Test harness: execute the real storage Lua scripts with /usr/bin/lua against an
-- in-memory Redis emulation, without a Redis server.
--
-- Usage: lua lua_redis_harness.lua <script_path> <state_file> [ARGV...]
--
-- State file lines (whitespace separated):
--   total <int>
--   size <reservation_id> <int>
--   expiry <reservation_id> <int>
--
-- Stdout: "result <value>" then the updated state in the same line format.
-- KEYS are fixed to the three storage reservation keys, in script order:
-- KEYS[1]=expiries (zset), KEYS[2]=sizes (hash), KEYS[3]=total (string).

local script_path = arg[1]
local state_path = arg[2]

KEYS = { "expiries", "sizes", "total" }
ARGV = {}
for i = 3, #arg do
  ARGV[i - 2] = arg[i]
end

local strings = {}
local hashes = { sizes = {} }
local zsets = { expiries = {} }

local function load_state()
  local file = assert(io.open(state_path, "r"))
  for line in file:lines() do
    local parts = {}
    for token in line:gmatch("%S+") do
      parts[#parts + 1] = token
    end
    if parts[1] == "total" then
      strings.total = tonumber(parts[2])
    elseif parts[1] == "size" then
      hashes.sizes[parts[2]] = tonumber(parts[3])
    elseif parts[1] == "expiry" then
      zsets.expiries[parts[2]] = tonumber(parts[3])
    end
  end
  file:close()
end

local function score_bound(value)
  if value == "-inf" then
    return -math.huge
  end
  if value == "+inf" then
    return math.huge
  end
  return tonumber(value)
end

local function zrangebyscore(zset, min, max)
  local members = {}
  for member, score in pairs(zset) do
    if score >= min and score <= max then
      members[#members + 1] = member
    end
  end
  table.sort(members)
  return members
end

redis = {
  call = function(command, key, ...)
    local args = { ... }
    if command == "GET" then
      local value = strings[key]
      if value == nil then
        return false
      end
      return value
    elseif command == "SET" then
      strings[key] = tonumber(args[1])
      return "OK"
    elseif command == "HGET" then
      local hash = hashes[key] or {}
      local value = hash[args[1]]
      if value == nil then
        return false
      end
      return value
    elseif command == "HSET" then
      hashes[key] = hashes[key] or {}
      hashes[key][args[1]] = tonumber(args[2])
      return 1
    elseif command == "HDEL" then
      local hash = hashes[key] or {}
      hash[args[1]] = nil
      return 1
    elseif command == "ZADD" then
      zsets[key] = zsets[key] or {}
      zsets[key][args[2]] = tonumber(args[1])
      return 1
    elseif command == "ZRANGEBYSCORE" then
      return zrangebyscore(zsets[key] or {}, score_bound(args[1]), score_bound(args[2]))
    elseif command == "ZREMRANGEBYSCORE" then
      local zset = zsets[key] or {}
      local min, max = score_bound(args[1]), score_bound(args[2])
      local removed = 0
      for member, score in pairs(zset) do
        if score >= min and score <= max then
          zset[member] = nil
          removed = removed + 1
        end
      end
      return removed
    elseif command == "ZREM" then
      local zset = zsets[key] or {}
      zset[args[1]] = nil
      return 1
    end
    error("unsupported redis command: " .. tostring(command))
  end,
}

load_state()
local result = dofile(script_path)

io.write("result ", tostring(result), "\n")
if strings.total ~= nil then
  io.write("total ", tostring(strings.total), "\n")
end
for id, size in pairs(hashes.sizes) do
  io.write("size ", id, " ", tostring(size), "\n")
end
for id, expiry in pairs(zsets.expiries) do
  io.write("expiry ", id, " ", tostring(expiry), "\n")
end
