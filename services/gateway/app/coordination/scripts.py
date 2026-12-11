"""The Lua scripts behind distributed admission (SPEC.md sections 8.3 and 12.3).

Each script reads and writes one entity's keys atomically, so concurrent gateways
never both take the last slot. Times are milliseconds passed in by the caller
(``now``), which keeps the scripts deterministic and testable; the gateways'
clocks are assumed to be NTP-synchronised.

Rates use a sliding-window counter: the current and the previous fixed window,
the previous one weighted by how much of it still overlaps the last minute. It is
an approximation of a true sliding log in O(1) memory, never more than one
window's worth too strict or too lenient at a boundary.

Concurrency uses leased semaphores: a sorted set of lease ids scored by expiry.
A crashed holder's lease expires, so a slot can never leak for good.

Return values are ``{code, number}`` pairs; the codes are the constants in
``app/coordination/state.py``.
"""

# KEYS: rpm current, rpm previous, tpm current, tpm previous, concurrency set
# ARGV: now, window, rpm limit (0: none), tpm limit (0: none), tokens,
#       concurrency limit (0: none), lease id, lease expiry, counter ttl
ADMIT_KEY = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local rpm = tonumber(ARGV[3])
local tpm = tonumber(ARGV[4])
local tokens = tonumber(ARGV[5])
local conc = tonumber(ARGV[6])
local ttl = tonumber(ARGV[9])
local overlap = 1 - (now % window) / window
local wait = window - (now % window)

local function weighted(current, previous)
  local c = tonumber(redis.call('GET', current) or '0')
  local p = tonumber(redis.call('GET', previous) or '0')
  return c + p * overlap
end

if rpm > 0 and weighted(KEYS[1], KEYS[2]) + 1 > rpm then
  return {1, wait}
end
if tpm > 0 and weighted(KEYS[3], KEYS[4]) + tokens > tpm then
  return {2, wait}
end
if conc > 0 then
  redis.call('ZREMRANGEBYSCORE', KEYS[5], '-inf', now)
  if redis.call('ZCARD', KEYS[5]) >= conc then
    return {3, 1000}
  end
end

if rpm > 0 then
  redis.call('INCR', KEYS[1])
  redis.call('PEXPIRE', KEYS[1], ttl)
end
if tpm > 0 and tokens > 0 then
  redis.call('INCRBY', KEYS[3], tokens)
  redis.call('PEXPIRE', KEYS[3], ttl)
end
if conc > 0 then
  local expiry = tonumber(ARGV[8])
  redis.call('ZADD', KEYS[5], expiry, ARGV[7])
  -- Relative, so the set outlives its newest lease whatever the server's clock says.
  redis.call('PEXPIRE', KEYS[5], expiry - now)
end
return {0, 0}
"""

# KEYS: tpm current
# ARGV: token delta (may be negative), counter ttl
ADJUST_TOKENS = """
local value = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
if value < 0 then
  redis.call('SET', KEYS[1], 0)
end
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
return {0, 0}
"""

# KEYS: circuit hash, concurrency set, rpm current, rpm previous
# ARGV: now, concurrency limit, lease id, lease expiry, rpm cap (0: none), window,
#       half-open probe limit, circuit ttl, lease ttl
ADMIT_DEPLOYMENT = """
local now = tonumber(ARGV[1])
local conc = tonumber(ARGV[2])
local cap = tonumber(ARGV[5])
local window = tonumber(ARGV[6])
local probe_limit = tonumber(ARGV[7])
local circuit_ttl = tonumber(ARGV[8])
local lease_ttl = tonumber(ARGV[9])

local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
local was_open = false
local probe = 0
if state == 'open' then
  local open_until = tonumber(redis.call('HGET', KEYS[1], 'open_until') or '0')
  if now < open_until then
    return {1, open_until - now}
  end
  was_open = true
  state = 'half_open'
end
if state == 'half_open' then
  local probes = 0
  if not was_open then
    probes = tonumber(redis.call('HGET', KEYS[1], 'probes') or '0')
    local probe_at = tonumber(redis.call('HGET', KEYS[1], 'probe_at') or '0')
    -- A probe whose holder vanished frees its permit once its lease would have.
    if probes >= probe_limit and now - probe_at >= lease_ttl then
      probes = 0
    end
  end
  if probes >= probe_limit then
    return {2, 1000}
  end
  probe = 1
end

redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if redis.call('ZCARD', KEYS[2]) >= conc then
  return {3, 1000}
end

if cap > 0 then
  local overlap = 1 - (now % window) / window
  local c = tonumber(redis.call('GET', KEYS[3]) or '0')
  local p = tonumber(redis.call('GET', KEYS[4]) or '0')
  if c + p * overlap + 1 > cap then
    return {4, window - (now % window)}
  end
  redis.call('INCR', KEYS[3])
  redis.call('PEXPIRE', KEYS[3], window * 2)
end

if probe == 1 then
  if was_open then
    redis.call('HSET', KEYS[1], 'state', 'half_open', 'probes', 1, 'probe_at', now)
  else
    local current = tonumber(redis.call('HGET', KEYS[1], 'probes') or '0')
    local probe_at = tonumber(redis.call('HGET', KEYS[1], 'probe_at') or '0')
    if current >= probe_limit and now - probe_at >= lease_ttl then
      current = 0
    end
    redis.call('HSET', KEYS[1], 'probes', current + 1, 'probe_at', now)
  end
  redis.call('PEXPIRE', KEYS[1], circuit_ttl)
end

local expiry = tonumber(ARGV[4])
redis.call('ZADD', KEYS[2], expiry, ARGV[3])
redis.call('PEXPIRE', KEYS[2], lease_ttl)
return {0, probe}
"""

# KEYS: circuit hash, concurrency set
# ARGV: now, lease id, outcome (0 neutral, 1 success, 2 failure), probe (0/1),
#       window, minimum samples, failure ratio, cooldown, circuit ttl
# Returns {0, 0} with no state change, {1, 0} when the circuit opened, {2, 0} when it closed.
FINISH_DEPLOYMENT = """
local now = tonumber(ARGV[1])
local outcome = tonumber(ARGV[3])
local probe = tonumber(ARGV[4])
local window = tonumber(ARGV[5])
local min_samples = tonumber(ARGV[6])
local ratio = tonumber(ARGV[7])
local cooldown = tonumber(ARGV[8])
local ttl = tonumber(ARGV[9])

redis.call('ZREM', KEYS[2], ARGV[2])
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'

if probe == 1 then
  local probes = tonumber(redis.call('HGET', KEYS[1], 'probes') or '0')
  if probes > 0 then
    redis.call('HSET', KEYS[1], 'probes', probes - 1)
  end
  if state == 'half_open' then
    if outcome == 1 then
      redis.call('HSET', KEYS[1], 'state', 'closed', 'total', 0, 'failures', 0,
        'window_start', now, 'probes', 0)
      redis.call('PEXPIRE', KEYS[1], ttl)
      return {2, 0}
    elseif outcome == 2 then
      redis.call('HSET', KEYS[1], 'state', 'open', 'open_until', now + cooldown, 'probes', 0)
      redis.call('PEXPIRE', KEYS[1], ttl)
      return {1, 0}
    end
  end
  return {0, 0}
end

-- Only a closed circuit counts outcomes: what finishes after it tripped is history.
if outcome == 0 or state ~= 'closed' then
  return {0, 0}
end
local window_start = tonumber(redis.call('HGET', KEYS[1], 'window_start') or '0')
if now - window_start >= window then
  redis.call('HSET', KEYS[1], 'window_start', now, 'total', 0, 'failures', 0)
end
local total = redis.call('HINCRBY', KEYS[1], 'total', 1)
local failures = tonumber(redis.call('HGET', KEYS[1], 'failures') or '0')
if outcome == 2 then
  failures = redis.call('HINCRBY', KEYS[1], 'failures', 1)
end
if total >= min_samples and failures / total >= ratio then
  redis.call('HSET', KEYS[1], 'state', 'open', 'open_until', now + cooldown,
    'total', 0, 'failures', 0, 'probes', 0)
  redis.call('PEXPIRE', KEYS[1], ttl)
  return {1, 0}
end
redis.call('PEXPIRE', KEYS[1], ttl)
return {0, 0}
"""
