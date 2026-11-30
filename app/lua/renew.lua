-- Compare-and-extend advisory lock renewal.
-- KEYS[1] = lock key (e.g., "qg:lock:rollup")
-- ARGV[1] = lock token (the value set by the lock acquisition)
-- ARGV[2] = new time to live in milliseconds
-- Returns 1 if the lock was held by this token and its TTL was reset; 0 otherwise, in which
-- case the key is left untouched (it has expired or belongs to another holder).

local key = KEYS[1]
local token = ARGV[1]
local ttl_ms = tonumber(ARGV[2])

if redis.call("GET", key) == token then
    redis.call("PEXPIRE", key, ttl_ms)
    return 1
else
    return 0
end
