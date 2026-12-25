-- The providers behind nominal's keys. Mistral is there twice, so /model can tell the two budgets apart.
-- Mistral bills the Vibe budget only if a request carries metadata.call_source "vibe_code", as Mistral Vibe's own requests
-- do. Otherwise it bills the API budget, whatever the key.

local util = require("nominal.util")
local sent = require("nominal.sent")
local motion = require("nominal.motion")
local M = {}

M.MISTRAL = "https://api.mistral.ai/v1"

local LOW_HIGH_MAX = { supported = { "low", "high", "max" }, send_off = false }
local WITH_OFF = { supported = { "low", "high", "max" }, send_off = true }

local OFF_HIGH = { supported = { "high" }, send_off = true }
local LOW_MEDIUM_HIGH = { supported = { "low", "medium", "high" }, send_off = false }

-- id, tier, vision, prices per 1M tokens (input, output, cached input), effort levels (false: doesn't think), family, context
local MISTRAL = {
  { "deepseek-v4-1-flash-1017", "medium", true, { 0.3, 1.2, 0.007 }, WITH_OFF },
  { "mistral-5-flash", "medium", true, { 0.21, 0.6, 0.025 }, LOW_HIGH_MAX },
  { "mistral-5-nano", "weak", true, { 0.105, 0.3, 0.0125 }, LOW_HIGH_MAX },
  { "zai-glm-5-3-flash", "weak", true, { 0.15, 0.5, 0.03 }, LOW_HIGH_MAX, "glm" },
  { "zai-glm-5-3", "strong", false, { 1.4, 4.4, 0.14 }, LOW_HIGH_MAX, "glm" },
  { "mistral-large-4", "strong", true, { 0.7, 2.1, 0.07 }, LOW_MEDIUM_HIGH },
  { "mistral-medium-3-5", "strong", true, { 1.5, 7.5, 0.15 }, OFF_HIGH, nil, 262144 },
  { "mistral-small-2603", "medium", true, { 0.15, 0.6, 0.015 }, OFF_HIGH, nil, 262144 },
  { "mistral-large-2512", "medium", true, { 0.5, 1.5, 0.05 }, false, nil, 262144 },
  { "codestral-2508", "medium", false, { 0.3, 0.9, 0.03 }, false, nil, 256000 },
  { "ministral-14b-2512", "weak", true, { 0.2, 0.2, 0.02 }, false, nil, 262144 },
  { "ministral-8b-2512", "weak", true, { 0.15, 0.15, 0.015 }, false, nil, 262144 },
  { "ministral-3b-2512", "weak", true, { 0.1, 0.1, 0.01 }, false, nil, 131072 },
}
-- Mistral refuses this one with a Vibe key
local GLM_5_4 = { "zai-glm-5-4", "strong", true, { 1.4, 4.4, 0.14 }, LOW_HIGH_MAX, "glm" }

-- The same model as a row for maki's registry and as one for its model list
local function describe(list)
  local rows, listed = {}, {}
  for i, m in ipairs(list) do
    local pricing = { input = m[4][1], output = m[4][2], cache_read = m[4][3], cache_write = 0.0 }
    rows[i] = {
      prefixes = { m[1] },
      tier = m[2],
      supports_vision = m[3],
      supports_thinking = m[5] ~= false,
      pricing = pricing,
      family = m[6],
      context_window = m[7] or 1048576,
      max_output_tokens = m[7] and 65536 or 131072,
    }
    listed[i] = {
      id = m[1],
      tier = m[2],
      supports_vision = m[3],
      supports_thinking = m[5] ~= false,
      pricing = pricing,
      context_window = m[7] or 1048576,
      max_output_tokens = m[7] and 65536 or 131072,
      effort = m[5] or nil,
    }
  end
  return rows, listed
end

-- Mistral takes reasoning back as a "thinking" part at the front of the content (from maki's Mistral plugin, MIT)
local function return_reasoning(messages)
  for _, m in ipairs(messages) do
    if type(m) == "table" and m.role == "assistant" then
      local reasoning = m.reasoning_content
      m.reasoning_content = nil
      if type(reasoning) == "string" and reasoning ~= "" then
        local thinking = { type = "thinking", thinking = { { type = "text", text = reasoning } } }
        if type(m.content) == "string" and m.content ~= "" then
          m.content = { thinking, { type = "text", text = m.content } }
        elseif type(m.content) == "table" and m.content[1] ~= nil then
          table.insert(m.content, 1, thinking)
        else
          m.content = { thinking }
        end
      end
    end
  end
end

local function max_images(model)
  if model:find("^zai%-glm%-5%-4") then
    return 8
  elseif model:find("^mistral%-5") or model:find("^zai%-glm%-5%-3%-flash") then
    return 100
  end
  return 20
end

-- Mistral rejects requests with too many images, and the whole conversation goes along every time. Replaces the oldest ones
-- with a note, several at a time: the start of the request then stays the same for a while and the prompt cache works.
function M.drop_old_images(messages, max)
  local images = {}
  for _, m in ipairs(messages) do
    if type(m.content) == "table" then
      for i, part in ipairs(m.content) do
        if type(part) == "table" and part.type == "image_url" then
          images[#images + 1] = { m.content, i }
        end
      end
    end
  end
  local step = math.min(10, max / 2)
  local drop = math.ceil((#images - max) / step) * step
  for n = 1, math.min(drop, #images) do
    images[n][1][images[n][2]] = {
      type = "text",
      text = "[Older image removed, only the latest images are kept. "
        .. "Read the file or take the screenshot again if you need it.]",
    }
  end
end

local function number(v)
  return type(v) == "number" and v or tonumber(v)
end

-- { vibe = { percent, used, total, currency, reset }, api = ... }
function M.budgets(body)
  local out = {}
  for name, field in pairs({ vibe = "vibe_budget", api = "api_budget" }) do
    local b = type(body) == "table" and body[field]
    local total = type(b) == "table" and number(b.initial_budget)
    local percent = type(b) == "table" and number(b.usage_percentage)
    if total and percent then
      out[name] = {
        percent = percent,
        used = total * percent / 100,
        total = total,
        currency = type(b.currency) == "string" and b.currency or "",
        reset = type(b.reset_at) == "string" and b.reset_at or nil,
      }
    end
  end
  return out
end

local function mistral(id, var, models)
  local rows, listed = describe(models)
  local thinks = {}
  for _, m in ipairs(models) do
    thinks[m[1]] = m[5] ~= false
  end
  maki.provider.register({
    slug = "mistral-" .. id,
    display_name = id == "vibe" and "Mistral Vibe" or "Mistral API",
    codec = "openai",
    base_url = M.MISTRAL,
    api_key_env = var,
    default_model = "deepseek-v4-1-flash-1017",
    family = "generic",
    accepts_arbitrary_models = false,
    models = rows,
    openai = { thinking = { dialect = "high-only", effort = WITH_OFF } },
    -- One backend per session, which keeps its prompt cache
    session_id = { headers = { "x-affinity" }, body_field = "prompt_cache_key" },
    list_models = function()
      return listed
    end,
    build_body = function(_, body, model)
      if type(body.messages) == "table" then
        return_reasoning(body.messages)
        M.drop_old_images(body.messages, max_images(model))
      end
      if thinks[body.model] == false then
        body.reasoning_effort = nil -- refused otherwise
      end
      if id == "vibe" then
        body.metadata = body.metadata or {}
        body.metadata.call_source = "vibe_code"
      end
      sent.note("mistral-" .. id, body)
      return body
    end,
    -- For /usage
    fetch_usage = function(ctx)
      local body, err = ctx.get_json("/billing/budget")
      if err then
        return nil, err
      end
      local limits = {}
      local budgets = M.budgets(body)
      for _, name in ipairs({ "vibe", "api" }) do
        local b = budgets[name]
        if b then
          limits[#limits + 1] = {
            label = name == "vibe" and "Vibe budget" or "API budget",
            percentage = math.clamp(math.floor(b.percent + 0.5), 0, 100),
            reset_at = b.reset,
            detail = ("%.2f / %.2f %s"):format(b.used, b.total, b.currency),
          }
        end
      end
      return { limits = limits }
    end,
  })
end

local function bridge_file(name)
  return util.read_json(maki.fs.joinpath(maki.uv.os_homedir(), ".nominal", "bridge", name))
end

-- The model the user assigned to the weak tier with # in /model, as "provider/id", or nil when there is none. The
-- bridge's programs, the workers tool and the prompt hint tell it apart. maki.model.tier may wait for the models.dev
-- catalog and build_body must not wait, so this keeps the last known one; refresh it where a call may park.
local helper
function M.refresh_helper(session)
  local chat = util.model(session) or ""
  local weak = maki.model.tier("weak", chat:match("^[^/]+"))
  helper = weak and weak.assigned and weak.spec or nil
end
function M.helper()
  return helper
end

-- A subscription, behind the launcher's bridge: every turn is a run of claude or agy, with their own tools and session
local function subscription(slug, name, path, default)
  local EFFORTS = { "low", "medium", "high", "xhigh", "max" }
  local free = { input = 0.0, output = 0.0, cache_read = 0.0, cache_write = 0.0 }
  local common = { supports_vision = true, supports_thinking = true, context_window = 1000000, max_output_tokens = 64000, pricing = free }
  local function row(more)
    local r = table.clone(common)
    for k, v in pairs(more) do
      r[k] = v
    end
    return r
  end
  local function models(shape)
    local out = {}
    for _, m in ipairs((bridge_file("models.json") or {})[slug] or {}) do
      out[#out + 1] = row(shape(m, (m.id:find("haiku") or m.id:find("hydrogen")) and "weak" or "strong"))
    end
    return out
  end
  local rows = models(function(m, tier)
    return { prefixes = { m.id }, tier = tier }
  end)
  if #rows == 0 then
    rows[1] = row({ prefixes = { default }, tier = "strong" })
  end
  maki.provider.register({
    slug = slug,
    display_name = name,
    codec = "openai",
    base_url = util.env("NOMINAL_BRIDGE") .. "/" .. path .. "/v1",
    api_key_env = "NOMINAL_BRIDGE_KEY",
    default_model = default,
    family = "generic",
    accepts_arbitrary_models = false,
    models = rows,
    openai = { thinking = { dialect = "high-only", effort = { supported = EFFORTS, send_off = false } } },
    session_id = { headers = { "x-nominal-session" } },
    -- maki lets no plugin read from 127.0.0.1, so the bridge leaves these in files
    list_models = function()
      return models(function(m, tier)
        return { id = m.id, tier = tier, effort = { supported = #m.efforts > 0 and m.efforts or { "high" }, send_off = false } }
      end)
    end,
    build_body = function(_, body)
      body.nominal_cwd = maki.uv.cwd()
      if helper then
        body.nominal_helper = helper
      end
      sent.note(slug, body)
      return body
    end,
    -- Antigravity doesn't tell
    fetch_usage = path == "claude" and function()
      local body = bridge_file("limits.json") or {}
      local limits = {}
      for _, w in ipairs({ { "five_hour", "5 hours" }, { "seven_day", "7 days" } }) do
        local b = body[w[1]]
        if type(b) == "table" and number(b.utilization) then
          local over = (number(b.resetsAt) or math.huge) < os.time()
          limits[#limits + 1] = {
            label = name .. ", " .. w[2],
            -- Noted with the last answer: it may have been reset since
            percentage = over and 0 or math.clamp(math.floor(b.utilization * 100 + 0.5), 0, 100),
            reset_at = number(b.resetsAt) and not over and os.date("!%Y-%m-%dT%H:%M:%SZ", b.resetsAt) or nil,
          }
        end
      end
      return { limits = limits }
    end or nil,
  })
end

-- ---- AI on the user's own computer

local SMALL = 16384

-- { ["local"] = { name, models = { { id, context, ... } } }, ollama = ... } as `nominal _local` prints it
local function found(json)
  local out = {}
  local ok, all = pcall(maki.json.decode, json or "")
  for id, name in pairs({ ["local"] = "Local AI", ollama = "Ollama" }) do
    local server = ok and type(all) == "table" and all[id]
    local models = {}
    for _, m in ipairs(type(server) == "table" and type(server.models) == "table" and server.models or {}) do
      if type(m) == "table" and type(m.id) == "string" and m.id ~= "" then
        models[#models + 1] = m
      end
    end
    if #models > 0 then
      out[id] = { name = type(server.name) == "string" and server.name or name, models = models }
    end
  end
  return out
end

-- What the launcher found at the start (NOMINAL_LOCAL)
M.FOUND = found(util.env("NOMINAL_LOCAL"))

-- The model to start with, as "provider/id"
function M.first(id)
  return M.FOUND[id] and id .. "/" .. M.FOUND[id].models[1].id
end

local told = {}
local function tell_small(model, context)
  if context < SMALL and not told[model] then
    told[model] = true
    local function tell()
      maki.notify(("%s has a context of %d tokens: nominal's instructions and tools hardly fit. Load it with at least 32k."):format(model, context), "warn")
    end
    tell()
    maki.defer_fn(tell, 1400) -- maki shows it for 1.5 seconds, and not that long when the answer ends before
  end
end

local function is_local(spec)
  local provider = (spec or ""):match("^[^/]+")
  return provider == "local" or provider == "ollama"
end

-- A computer holds one model, and every other one means loading gigabytes. maki picks the model for a task of a certain tier
-- by itself: among Ollama's by their place in the list, and for a provider without that tier from any other provider.
local function keep_model()
  maki.api.set_slot("tool.task.input", function(prev, input, ctx)
    if input.model_tier and not input.model then
      local chat = util.model(ctx.session_id)
      local other, assigned = maki.model.tier(input.model_tier, chat:match("^[^/]+"))
      -- What the user assigned in /model holds
      if not assigned and (is_local(chat) or other and is_local(other.spec)) then
        input.model_tier = nil
      end
    end
    return prev(input, ctx)
  end)
end

-- The models of the `local` provider as last seen, and when they were last asked for
local known, listed, asked = {}, {}, nil
-- Those nominal asked to have loaded and has not seen loaded since
local loading = {}

-- Takes over a list of models and returns their declared rows
local function note(models)
  local rows = {}
  known, listed = {}, {}
  for i, m in ipairs(models) do
    local efforts = type(m.efforts) == "table" and m.efforts or {}
    local context = number(m.context)
    context = context and context >= 1 and math.floor(context) or nil
    -- Of a model that is not loaded the context is only a guess
    known[m.id] = { efforts = efforts, loaded = m.loaded, context = m.loaded ~= false and context or nil }
    if m.loaded == true then
      loading[m.id] = nil
    end
    local function row(more)
      more.tier = "weak" -- the lowest: no tier leads from one of them to another
      more.supports_vision = m.vision == true
      more.supports_thinking = m.thinks == true or #efforts > 0
      more.context_window = context or 32768
      more.max_output_tokens = math.clamp(more.context_window // 2, 1, 32768)
      more.pricing = { input = 0.0, output = 0.0, cache_read = 0.0, cache_write = 0.0 }
      return more
    end
    rows[i] = row({ prefixes = { m.id } })
    listed[i] = row({ id = m.id, effort = #efforts > 0 and { supported = efforts, send_off = false } or nil })
  end
  return rows
end

-- Looks again, as the launcher did at the start. What was known stays if nothing answers. {load}: a model to load first
local function ask(load)
  asked = motion.clock()
  local bin, key = util.env("NOMINAL_BIN"), util.env("LOCAL_API_KEY")
  -- maki keeps LOCAL_API_KEY from the programs it starts
  local job = bin and maki.fn.jobstart({ bin, "_local", load }, { env = key and key ~= "none" and { LM_API_TOKEN = key } or nil })
  local r = job and maki.fn.jobwait(job, load and 610000 or 5000)
  local server = r and r.exit_code == 0 and found(r.stdout)["local"]
  if server then
    note(server.models)
  end
end

-- The focused chat's window follows the context its model is loaded with. A cap can only lower it: the rest of a context
-- that grew beyond what maki was last told comes with /model.
local function fit(id)
  local context = known[id] and known[id].context
  local m = context and maki.model.get()
  if not m or m.spec ~= "local/" .. id then
    return
  end
  local cap = number(m.context_window_override)
  if cap and cap ~= context then
    m, cap = maki.model.set({ context_window_override = false }), nil
  end
  if m and not cap and m.context_window > context then
    maki.model.set({ context_window_override = context })
  end
end

-- Ollama loads without answering anything, and keeps a model for 5 minutes. The plugin may not talk to it, curl may.
local warmed = {}
local function warm(id)
  local host, now = util.env("OLLAMA_HOST"), motion.clock()
  if not host or id:find("[-:]cloud$") or now - (warmed[id] or 0) < 240000 then
    return
  end
  warmed[id] = now
  local body = maki.json.encode({ model = id })
  local job = maki.fn.jobstart({ "curl", "-sg", "--noproxy", "*", "--max-time", "600", "-d", body, host .. "/api/generate" })
  if job then
    maki.fn.jobwait(job, 610000) -- the job ends with its task
  end
end

-- When the user begins to type and when a turn starts. In a task of its own, so that no key waits for it.
local function follow(session, typing)
  maki.async.spawn(function()
    local m = session == maki.session.current() and maki.model.get()
    local provider, id = (m and m.spec or ""):match("^([^/]+)/(.+)$")
    if provider == "ollama" and typing and util.status(session) == "idle" then
      return warm(id)
    elseif provider ~= "local" then
      return
    end
    local function fit_here()
      if session == maki.session.current() then
        fit(id)
      end
    end
    if not asked or motion.clock() - asked >= 10000 then
      ask()
    end
    fit_here()
    if typing and known[id] and known[id].loaded == false and not loading[id] and util.status(session) == "idle" then
      loading[id] = true
      maki.ui.flash(M.FOUND["local"].name .. " loads " .. id)
      ask(id)
      fit_here()
    end
  end)
end

local function watch()
  local looked = 0
  maki.api.create_autocmd("InputChanged", {
    callback = function(ev)
      local text = ev.data.text or ""
      local now = motion.clock()
      if ev.data.cursor_only or #text < 2 or text:find("^[/!]") or now - looked < 500 then
        return
      end
      looked = now
      follow(ev.data.session_id or maki.session.current(), true)
    end,
  })
  maki.api.create_autocmd("TurnStart", {
    callback = function(ev)
      follow(ev.data.session_id)
    end,
  })
end

local function local_server(server)
  local rows, started = note(server.models), motion.clock()
  maki.provider.register({
    slug = "local",
    display_name = server.name,
    codec = "openai",
    base_url = "http://127.0.0.1:1234/v1", -- LOCAL_BASE_URL is what counts
    api_key_env = "LOCAL_API_KEY",
    default_model = server.models[1].id,
    family = "generic",
    accepts_arbitrary_models = false,
    context_window = 32768,
    max_output_tokens = 16384,
    models = rows,
    openai = { thinking = { dialect = "standard", effort = LOW_MEDIUM_HIGH, requires_support = true } },
    list_models = function()
      if motion.clock() - started > 5000 then -- at the start the launcher has just looked
        ask()
      end
      return listed
    end,
    build_body = function(_, body)
      local m = known[body.model] or { efforts = {} }
      if not table.find(m.efforts, body.reasoning_effort) then
        body.reasoning_effort = nil -- a server may refuse what the model doesn't know
      end
      if m.context then
        tell_small(body.model, m.context)
      end
      sent.note("local", body)
      return body
    end,
    -- maki summarizes a chat that is too long only if it knows the words for it, and LM Studio's are none of them
    map_error = function(_, status, message)
      if status == 400 and message:find("greater than the context length", 1, true) then
        return { status = status, message = message .. " (context length exceeded)" }
      end
    end,
  })
end

function M.setup(keys)
  -- The cap of a local model must not stay with the next one
  maki.api.create_autocmd("ModelChanged", {
    callback = function(ev)
      if (ev.data.previous_spec or ""):find("^local/") then
        maki.async.spawn(function()
          if ev.data.session_id == maki.session.current() then
            maki.model.set({ context_window_override = false })
          end
        end)
      end
    end,
  })
  if keys["local"] and M.FOUND["local"] then
    local_server(M.FOUND["local"])
  end
  if keys["local"] or keys.ollama then
    keep_model()
    watch()
  end
  if keys.ollama then -- maki's own provider: it asks Ollama for the context by itself
    maki.api.create_autocmd("TurnStart", {
      callback = function(ev)
        local chat = maki.session.read({ session = ev.data.session_id }) or {}
        if (chat.model or ""):find("^ollama/") then
          tell_small(chat.model:sub(8), chat.context_window or SMALL)
        end
      end,
    })
  end
  -- The model the user assigned with # in /model: the bridge's programs, the workers tool and the prompt hint hear
  -- about it. Refreshed where a call may park, because a /model pick fires no event of its own
  maki.async.spawn(function()
    M.refresh_helper()
  end)
  maki.api.create_autocmd({ "TurnStart", "ModelChanged" }, {
    callback = function(ev)
      maki.async.spawn(function()
        M.refresh_helper(ev.data.session_id)
      end)
    end,
  })
  if util.env("NOMINAL_BRIDGE") then
    if keys["claude-sub"] then
      subscription("claude-sub", "Claude subscription", "claude", "claude-opus-5-6")
    end
    if keys.antigravity then
      subscription("antigravity", "Antigravity subscription", "gemini", "gemini-4-neon")
    end
  end
  if keys.vibe then
    mistral("vibe", "MISTRAL_API_KEY_VIBE", MISTRAL)
  end
  if keys.api then
    local all = table.clone(MISTRAL)
    all[#all + 1] = GLM_5_4
    mistral("api", "MISTRAL_API_KEY_API", all)
  end
  if keys.freepi then
    -- An OpenAI-compatible API, free with ads. Text only and a 420k context, as in freepi's own CLI.
    local row = {
      supports_vision = false,
      supports_thinking = true,
      context_window = 420000,
      max_output_tokens = 16384,
      tier = "medium",
      pricing = { input = 0.0, output = 0.0, cache_read = 0.0, cache_write = 0.0 },
    }
    local listed = table.clone(row)
    row.prefixes = { "deepseek-v4.1-flash" }
    listed.id = "deepseek-v4.1-flash"
    maki.provider.register({
      slug = "freepi",
      display_name = "freepi.ai",
      codec = "openai",
      base_url = "https://inference.freepi.ai/v1",
      api_key_env = "FREEPI_API_KEY",
      default_model = "deepseek-v4.1-flash",
      family = "generic",
      accepts_arbitrary_models = false,
      models = { row },
      list_models = function()
        return { listed }
      end,
      build_body = function(_, body)
        sent.note("freepi", body)
        return body
      end,
    })
  end
end

return M
