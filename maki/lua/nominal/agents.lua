-- The workers tool: gives tasks to any number of agents at the same time, nominal's own models as well as Claude (Claude Code)
-- and Gemini (Antigravity) on the user's own login there. Each worker is a program of its own (`nominal agent run`), so none of
-- maki's limits for tools, batches, subagents and background work apply: as many run as were asked for.
local util = require("nominal.util")
local providers = require("nominal.providers")
local workers = require("nominal.workers")
local ToolView = require("maki.tool_view")
local M = {}

local ALL = 28000 -- bytes of all reports together that go to the model: maki would cut the end off
local LEAST = 300
local CARD = 8 -- lines in the chat until it is clicked

local function list_of(input)
  return type(input.workers) == "table" and input.workers or {}
end

local function header(input)
  local n = #list_of(input)
  local buf = maki.ui.buf()
  buf:line({ { ("%d %s"):format(n, n == 1 and "worker" or "workers"), "tool" } })
  return buf
end

local function fresh_id()
  return ("n%06x"):format(math.random(0, 0xffffff))
end

-- What the model gets: every report, in the order it asked
local function reports(found)
  local each = math.max(ALL // math.max(#found, 1), LEAST)
  local out, cut = {}, false
  for _, w in ipairs(found) do
    local text = util.trim(w.report or "")
    if w.state ~= "done" then
      text = util.trim((w.state == "failed" and "FAILED: " .. (w.error or "") or "STOPPED before it was done.") .. "\n" .. text)
    elseif text == "" then
      text = "(no report)"
    end
    if #text > each then
      text, cut = text:sub(1, (utf8.offset(text, 0, each) or each) - 1) .. " [cut]", true
    end
    out[#out + 1] = ("## %s (%s, %s)\n%s"):format(w.name, w.id, workers.STATES[w.state][1], text)
  end
  if cut then
    out[#out + 1] = ('Whole reports: "%s" agent show <id>'):format((util.env("NOMINAL_BIN") or "nominal"):gsub("\\", "/"))
  end
  return table.concat(out, "\n\n")
end

-- maki keeps the keys from every program it starts. A worker is nominal again and reads the stored ones by itself, but one that
-- is only in the user's environment has to be handed on. The worker keeps it from its own commands, like this one does.
local KEYS = { -- as maki knows it, as nominal does
  vibe = { "MISTRAL_API_KEY_VIBE", "MISTRAL_API_KEY_VIBE" },
  api = { "MISTRAL_API_KEY_API", "MISTRAL_API_KEY_API" },
  freepi = { "FREEPI_API_KEY", "FREEPI_API_KEY" },
  google = { "GEMINI_API_KEY", "NOMINAL_GOOGLE_KEY" },
  claude = { "ANTHROPIC_API_KEY", "NOMINAL_CLAUDE_API_KEY" },
  ["local"] = { "LOCAL_API_KEY", "LM_API_TOKEN" },
}
local function environment(session)
  local out = { NOMINAL_CHAT = workers.chat_name(session) }
  for id in (util.env("NOMINAL_KEYS") or ""):gmatch("%S+") do
    if KEYS[id] then
      local key = util.env(KEYS[id][1])
      out[KEYS[id][2]] = key ~= "none" and key or nil -- "none" stands for a local server without a token
    end
  end
  return out
end

local function handler(input, ctx)
  local bin = util.env("NOMINAL_BIN")
  local asked = list_of(input)
  if not bin then
    return { llm_output = "error: this only works when started with nominal", is_error = true }
  elseif #asked == 0 then
    return { llm_output = "error: workers must be a list with at least one { name, task }", is_error = true }
  end
  for i, a in ipairs(asked) do
    if type(a) ~= "table" or util.trim(a.task) == "" then
      return { llm_output = ("error: worker %d has no task"):format(i), is_error = true }
    end
  end
  local session = ctx:session_id() or "none"
  local chat = maki.session.read({ session = session }) or {}
  -- The model assigned with # in /model may have changed since the last turn; the handler may park, so ask here
  providers.refresh_helper(session)
  local dir = maki.session.data_dir()
  maki.fs.mkdir(dir, { parents = true })

  local ids, stopped, finished = {}, false, false
  for i, a in ipairs(asked) do
    local id = fresh_id()
    ids[i] = id
    a.agent = a.agent ~= "" and a.agent or nil
    -- Without a wish they are of the model the user talks to; reading only goes to the one assigned with # in /model
    a.model = a.model ~= "" and a.model
      or not a.agent and (a.read_only == true and providers.helper() or chat.model) or nil
    workers.expect(session, id, { name = util.trim(a.name) ~= "" and util.trim(a.name) or util.short(a.task, 40), task = a.task, agent = a.agent, model = a.model, effort = a.effort })
  end
  require("nominal.stage").wake()

  local buf = maki.ui.buf()
  local open, shown = false, {}
  local function mine()
    local by, out = {}, {}
    for _, w in ipairs(workers.list(session)) do
      by[w.id] = w
    end
    for _, id in ipairs(ids) do
      out[#out + 1] = by[id]
    end
    return out
  end
  local function show()
    local size = maki.ui.terminal_size()
    local side = require("nominal.live").width(session) or require("nominal.meter").column(session) or 0
    local width = math.clamp((size and size.cols or 80) - side - 17, 40, 160)
    local lines, all, now = {}, mine(), require("nominal.motion").clock()
    shown = {}
    for i, w in ipairs(all) do
      if not open and i == CARD and #all > CARD then
        lines[#lines + 1] = { { (" and %d more, click to see them"):format(#all - i + 1), "dim" } }
        break
      end
      lines[#lines + 1] = workers.line(w, width, now)
      shown[#lines] = w.id
    end
    buf:set_lines(lines)
  end
  buf:on("click", function(ev)
    local id = shown[ev and ev.row or 0]
    if id then -- opens it in the main window
      return maki.async.spawn(function()
        require("nominal.inside").open(session, id)
      end)
    end
    open = not open
    show()
  end)
  show()
  ctx:live_buf(buf)

  maki.async.on_cancel(function()
    stopped = true
    -- maki ends their programs, so their files would say "running" from now on
    for _, id in ipairs(ids) do
      workers.cut(session, id)
    end
  end)
  local function receipt()
    return ("%d workers go on in the background. Their reports arrive on their own as one message when all are done: don't wait, poll or do their work yourself.")
      :format(#ids)
  end
  ctx:on_background(receipt)
  local note = ""
  if input.background == true then
    local moved, err = ctx:background()
    if not moved then
      note = "[Could not go on in the background: " .. tostring(err) .. "]\n\n"
    end
  end

  local jobs = {
    function()
      while not finished and not stopped do
        maki.async.sleep(700)
        show()
      end
    end,
  }
  local left = #ids
  for i, a in ipairs(asked) do
    jobs[#jobs + 1] = function()
      -- The first ones at once, the others a moment after each other, so that the window stays quick while a hundred of them start
      maki.async.sleep(math.max(i - 4, 0) * 100)
      local id, file = ids[i], maki.fs.joinpath(dir, "worker-" .. ids[i] .. ".txt")
      -- A file, because Windows limits how long a command line may be
      maki.fs.write(file, a.task)
      local cmd = { bin, "agent", "run", "--id", id, "--task-file", file, "--name", util.short(util.trim(a.name) ~= "" and a.name or a.task, 40) }
      for k, option in pairs({ agent = "--agent", model = "--model", effort = "--effort", cwd = "--cwd" }) do
        if type(a[k]) == "string" and a[k] ~= "" then
          table.move({ option, a[k] }, 1, 2, #cmd + 1, cmd)
        end
      end
      if a.minutes then
        table.move({ "--timeout", tostring(a.minutes) }, 1, 2, #cmd + 1, cmd)
      end
      -- Plan mode changes nothing, and neither do its workers
      if a.read_only == true or chat.mode == "plan" then
        cmd[#cmd + 1] = "--read-only"
      elseif a.worktree == true then
        cmd[#cmd + 1] = "--worktree"
      end
      local why
      local job, err = maki.fn.jobstart(cmd, { stdout = false, env = environment(session) })
      if job then
        local r = maki.fn.jobwait(job, 8 * 24 * 3600 * 1000)
        why = r and util.trim(r.stderr):gsub("^nominal: ", "")
      else
        why = err
      end
      maki.fs.rm(file)
      local w = workers.gone(session, id, "failed", util.trim(why) ~= "" and why or "it could not start")
      left -= 1
      finished = left == 0
      return w
    end
  end
  maki.async.gather(jobs)
  show()
  local found = mine()
  local n = workers.count(found)
  return { llm_output = note .. reports(found), is_error = n.failed == n.all, body = buf, annotation = n.failed > 0 and n.failed .. " failed" or "all done" }
end

-- maki.fn.executable wants the exact file name, which on Windows has an ending
local function installed(name)
  for _, ext in ipairs(util.env("OS") == "Windows_NT" and { ".exe", ".cmd", ".bat" } or { "" }) do
    if maki.fn.executable(name .. ext) == 1 then
      return true
    end
  end
  return false
end

function M.setup()
  local names, about = { "nominal" }, {}
  if installed("claude") then
    names[#names + 1] = "claude"
    about[#about + 1] = "- claude: Claude Opus through the user's Claude Code. Models: opus, sonnet, haiku, fable or a full id."
  end
  if installed("agy") then
    names[#names + 1] = "gemini"
    about[#about + 1] = "- gemini: Gemini 4 Neon through the user's Antigravity CLI (agy). "
      .. "Use it whenever the user asks for Gemini, agy or Antigravity. `agy models` lists the models."
  else
    maki.api.register_prompt_hint({
      slot = "tool_usage",
      content = "- The worker agent `gemini` is missing because the Antigravity CLI (agy) is not installed here. "
        .. "If the user asks for it, say so; don't replace it with another agent.",
    })
  end
  -- The model can't find out by itself that reading goes to another one. Asked only once: when a hint changes, maki sends all of
  -- them again into the chat, and to Claude and Gemini too, who don't have these tools.
  local told
  maki.api.register_prompt_hint({
    slot = "tool_usage",
    content = function(ctx)
      if not told then
        providers.refresh_helper(ctx and ctx.session_id)
        local h = providers.helper()
        told = h and ("- Long or broad reading (many files, long logs, summaries): start workers with `read_only` = true and without "
          .. "`model` and `agent`. They run on " .. h .. ", which the user chose for that. What takes a few calls you do yourself.") or ""
      end
      return told
    end,
  })
  local function word(about_it)
    return { type = "string", description = about_it }
  end
  maki.api.register_tool({
    name = "workers",
    kind = "agent",
    audiences = { "main" },
    timeout = false,
    description = "Start workers: agents with their own tools that work on their tasks at the same time. You get all their final reports. "
      .. "For work that splits into independent parts, research in many places, reviews, a second opinion, or when the user asks for "
      .. "workers, subagents or another AI. Put all of them into one call. At most 4 unless the user asks for more: then as many as they "
      .. "ask for, there is no technical limit.\n"
      .. "Without agent and model a worker is the same model as you. Agents:\n- nominal: any model from /model, as provider/model\n"
      .. table.concat(about, "\n")
      .. "\nA worker sees nothing of this conversation: put every path, fact and constraint into its task. It changes files and runs commands "
      .. "without asking. Workers that write at the same time need separate files. The user sees live what each one does, but not the "
      .. "reports: sum them up.",
    schema = {
      type = "object",
      properties = {
        workers = {
          type = "array",
          description = "One entry for each worker",
          items = {
            type = "object",
            properties = {
              name = word("2-4 words for the user: what it does"),
              task = word("The whole task"),
              agent = { type = "string", enum = names, description = "Which agent" },
              model = word("Only for another model than the default of the agent"),
              effort = word("low, medium, high, xhigh or max"),
              read_only = { type = "boolean", description = "It only reads: for research and reviews" },
              worktree = { type = "boolean", description = "In a git worktree of its own" },
              cwd = word("Folder, default: this one"),
              minutes = { type = "number", description = "Stop it after that long, default 60" },
            },
            required = { "name", "task" },
          },
        },
        background = {
          type = "boolean",
          description = "Only if you have other work to do meanwhile: you go on at once and the reports arrive as a message",
        },
      },
      required = { "workers" },
    },
    header = header,
    restore = function(_, _, output)
      return ToolView.restore(output, { max_lines = CARD, keep = "head" })
    end,
    handler = handler,
  })
end

return M
