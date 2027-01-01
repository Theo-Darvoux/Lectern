-- Atomically renew an in-flight upload's capacity reservation.
--
-- Same keys and args as storage_reserve.lua. An active reservation that already
-- covers the requested size only gets its lease extended, with no new capacity
-- check: its bytes are already accounted in the total. An expired or missing
-- reservation is re-reserved exactly like storage_reserve.lua, so an upload
-- whose lease lapsed can be refused when the capacity was taken meanwhile.
-- Either way the reservation is never counted twice: the previous size held
-- under the same id is subtracted before the requested size is added.
local expiries = KEYS[1]
local sizes = KEYS[2]
local total_key = KEYS[3]

local reservation_id = ARGV[1]
local requested_size = tonumber(ARGV[2])
local expires_at = tonumber(ARGV[3])
local now = tonumber(ARGV[4])
local capacity = tonumber(ARGV[5])
local stored = tonumber(ARGV[6])

local total = tonumber(redis.call('GET', total_key)) or 0
local expired = redis.call('ZRANGEBYSCORE', expiries, '-inf', now)
for _, expired_id in ipairs(expired) do
    local expired_size = tonumber(redis.call('HGET', sizes, expired_id)) or 0
    total = math.max(0, total - expired_size)
    redis.call('HDEL', sizes, expired_id)
end
if #expired > 0 then
    redis.call('ZREMRANGEBYSCORE', expiries, '-inf', now)
end

local previous_size = tonumber(redis.call('HGET', sizes, reservation_id)) or 0
if previous_size >= requested_size then
    -- Active reservation already covering the declared size: renew the lease only.
    if previous_size > requested_size then
        total = math.max(0, total - (previous_size - requested_size))
        redis.call('HSET', sizes, reservation_id, requested_size)
    end
    redis.call('ZADD', expiries, expires_at, reservation_id)
    redis.call('SET', total_key, total)
    return 1
end

local next_total = total - previous_size + requested_size
if stored + next_total > capacity then
    redis.call('SET', total_key, total)
    return 0
end

redis.call('HSET', sizes, reservation_id, requested_size)
redis.call('ZADD', expiries, expires_at, reservation_id)
redis.call('SET', total_key, next_total)
return 1
