-- Read one month counter for the rollup and restore usage Redis has lost, atomically.
--
-- The marker key records the counter value the last rollup read. Within one Redis
-- dataset the counter only grows, so counter >= marker always holds; a missing marker
-- or a counter below it means the counter restarted (FLUSHALL, a restart without
-- persistence, a deleted key) and now holds only the traffic seen since then. That
-- traffic is added on top of the persisted floor instead of being absorbed by it.
--
-- KEYS[1] = quota counter  qg:q:{key_id}:{month}
-- KEYS[2] = rollup marker  qg:r:{key_id}:{month}
-- KEYS[3] = soft flag      qg:f:{key_id}:{month}
-- ARGV[1] = persisted floor (rollups.used, 0 when there is nothing to restore)
-- ARGV[2] = expire-at for all three keys (month end + 45 days, epoch seconds)
-- ARGV[3] = soft threshold in units (0 when the soft warning is off)
-- ARGV[4] = 1 when the floor predates markers (legacy row): trust the counter as is
-- Returns {counter after the call, units restored}.

local ckey = KEYS[1]
local mkey = KEYS[2]
local fkey = KEYS[3]
local floor = tonumber(ARGV[1])
local expire_at = ARGV[2]
local soft = tonumber(ARGV[3])
local legacy = ARGV[4] == '1'

local current = tonumber(redis.call('GET', ckey) or 0)
local marker = tonumber(redis.call('GET', mkey) or 0)
if legacy then
  -- No marker was ever written for this row, so a missing one proves nothing; fall
  -- back to raising the counter to the floor.
  marker = current
elseif current < marker then
  -- The counter restarted while its marker survived: none of the floor is in it.
  marker = 0
end

local restored = 0
if floor > marker then
  restored = floor - marker
  local before = current
  -- INCRBY, never SET: checks running between the GET above and here cannot exist
  -- (the script is atomic), and the post-loss traffic already in the counter is kept.
  current = redis.call('INCRBY', ckey, restored)
  redis.call('EXPIREAT', ckey, expire_at)
  if soft > 0 and before < soft and current >= soft then
    -- The restore itself crossed the soft threshold, which the check script never
    -- sees; set the flag so reconciliation enqueues the warning.
    if redis.call('SETNX', fkey, 1) == 1 then
      redis.call('EXPIREAT', fkey, expire_at)
    end
  end
end

if current > 0 then
  redis.call('SET', mkey, current, 'EXAT', expire_at)
end
return {current, restored}
