-- Everything about speed: /speed compares your models by what was measured here, and a Claude
-- subscription gets its program started while you still type, so that the answer begins sooner.
local util = require("nominal.util")
local info = require("nominal.info")
local providers = require("nominal.providers")
local shader = require("nominal.shader")
local motion = require("nominal.motion")
local ListPicker = require("maki.list_picker")
local M = {}

-- ---- /speed

maki.api.register_command({
  name = "/speed",
  description = "How fast your models really are here, the fastest first. Enter switches to one",
  handler = function()
    local list = {}
    for spec, s in pairs(info.speeds()) do
      list[#list + 1] = { spec = spec, s = s }
    end
    if #list == 0 then
      return maki.ui.flash("Nothing measured yet. Every answer is measured, so ask something first")
    end
    table.sort(list, function(a, b)
      return a.s.rate > b.s.rate
    end)
    local items = {}
    for i, l in ipairs(list) do
      local full = math.clamp(math.floor(l.s.rate / list[1].s.rate * 14 + 0.5), 1, 14)
      items[i] = {
        label = ("%-24s %s%s %4d tok/s"):format(util.short(info.name(l.spec), 24), ("▰"):rep(full), ("▱"):rep(14 - full), l.s.rate + 0.5),
        detail = (l.s.first and ("starts after %.1fs, "):format(l.s.first / 1000) or "with waiting, ") .. l.s.n .. (l.s.n == 1 and " answer" or " answers"),
        section = l.spec:match("^([^/]+)"),
        spec = l.spec,
      }
      items[i].section = nil
    end
    local r = ListPicker.open(items, { title = " Speed of your models · Enter switches " })
    if r.type == "choice" and r.item then
      local ok, err = maki.model.set(r.item.spec)
      if not ok then
        maki.ui.flash(tostring(err))
      end
    end
  end,
})

-- ---- /effects

maki.api.register_command({
  name = "/effects",
  description = "Light and movement: /effects off, /effects on, /effects glow (pictures by the graphics card in Windows Terminal, on or off)",
  nargs = "*",
  handler = function(opts)
    local arg = util.trim(opts.args)
    if arg == "glow" then
      local out, err = util.helper("glow")
      return maki.ui.flash(util.trim(out or err))
    end
    local on = arg == "on" or (arg ~= "off" and not shader.on())
    shader.set(on)
    maki.ui.flash(on and "Effects are on" or "Effects are off: nothing moves by itself")
  end,
})

-- ---- Claude is started when you begin to type. The bridge does it, asked through a file: maki lets no plugin talk to 127.0.0.1.

local port = (util.env("NOMINAL_BRIDGE") or ""):match(":(%d+)$")
local asked, when = nil, 0
if port then
  maki.api.create_autocmd("InputChanged", {
    callback = function(ev)
      local text = ev.data.text or ""
      if ev.data.cursor_only or #text < 2 or text:find("^[/!]") then
        return
      end
      local now = motion.clock()
      if now - when < 500 then
        return
      end
      when = now
      maki.async.spawn(function()
        local m = maki.model.get() or {}
        local session = ev.data.session_id or maki.session.current()
        if not session or not (m.spec or ""):find("^claude%-sub/") or util.status(session) ~= "idle" then
          return
        end
        local s = maki.session.read({ session = session }) or {}
        -- The helper is part of the system text the program is started with, so it comes along here
        providers.refresh_helper(session)
        local want = {
          chat = session, model = m.id, effort = m.thinking_shown or m.thinking, cwd = maki.uv.cwd(),
          plan = s.mode == "plan", helper = providers.helper(),
        }
        -- Once for each message is enough, and again after a long pause
        local key = table.concat({ session, want.model, tostring(want.effort), want.cwd, tostring(want.plan), tostring(want.helper),
          tostring(#(require("nominal.meter").chat(session).turns)), tostring(os.time() // 480) }, "|")
        if key ~= asked then
          asked = key
          maki.fs.atomic_write(maki.fs.joinpath(maki.uv.os_homedir(), ".nominal", "bridge", "warm-" .. port .. ".json"), maki.json.encode(want))
        end
      end)
    end,
  })
end

return M
