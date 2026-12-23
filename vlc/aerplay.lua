--[[ Play on Apple TV (AerPlay)

A VLC extension: View > Play on Apple TV (AerPlay). Pick a TV, and the video VLC has open
carries on there from the same moment, sent by AerPlay. A TV that has never been paired
shows its code, and the code is typed into this dialog.

Needs AerPlay (its `aerplay` command, in ~/.local/bin or /usr/bin). Install with ./install.sh, or copy
this file to ~/.local/share/vlc/lua/extensions/ and restart VLC.
]]

-- The user's own copy of the `aerplay` command if there is one, else the system package's.
local function find_aerplay()
  local own = (os.getenv("HOME") or "") .. "/.local/bin/aerplay"
  local file = io.open(own, "r")
  if not file then return "/usr/bin/aerplay" end
  file:close()
  return own
end

local AERPLAY                     -- found when the extension opens: VLC lists extensions without os and io
local dialog, picker, status
local tvs = {}                    -- what the dropdown lists, in order
local pairing = nil               -- while a TV is showing its code: { tv, pipe, errors, widgets }

function descriptor()
  return {
    title = "Play on Apple TV (AerPlay)",
    version = "1.1",
    author = "AerPlay",
    description = "Send the video that is open in VLC to an Apple TV, from where it is now.",
    capabilities = {},
  }
end

-- Wrap a string so the shell passes it through untouched.
local function quote(text)
  return "'" .. string.gsub(text, "'", "'\\''") .. "'"
end

local function say(text)
  status:set_text(text)
  dialog:update()
end

-- Ask AerPlay which TVs are on the network. The one used last comes first, so it is preselected.
local function find_tvs()
  local found, first = {}, nil
  local pipe = io.popen(quote(AERPLAY) .. " --list-devices 2>/dev/null")
  if not pipe then return found end
  for line in pipe:lines() do
    local name, paired, last = string.match(line, "^(.-)\t(.-)\t(.-)$")
    if name and name ~= "" then
      local entry = { name = name, paired = (paired == "paired") }
      if last == "last" then first = entry else table.insert(found, entry) end
    end
  end
  pipe:close()
  if first then table.insert(found, 1, first) end
  return found
end

-- Take the code row away and end the pairing attempt, if one is open.
local function end_pairing()
  if not pairing then return nil end
  local done = pairing
  pairing = nil
  for _, widget in ipairs(done.widgets) do
    dialog:del_widget(widget)
  end
  return done
end

local function fill_picker()
  local open = end_pairing()
  if open then open.pipe:close() end      -- no code given: AerPlay cancels, the TV clears its screen
  say("Looking for TVs…")
  picker:clear()
  tvs = find_tvs()
  for index, tv in ipairs(tvs) do
    picker:add_value(tv.paired and tv.name or (tv.name .. "  (needs pairing)"), index)
  end
  if #tvs == 0 then
    say("No TVs found. Is AerPlay installed, and the TV on?")
  else
    say("")
  end
end

-- Hand the open video to AerPlay, to carry on at this moment on the TV.
local function send(tv)
  local item = vlc.input.item()
  if not item then
    say("Open a video in VLC first.")
    return
  end
  local seconds = 0
  local input = vlc.object.input()
  if input then
    seconds = math.floor((vlc.var.get(input, "time") or 0) / 1000000)
  end
  if vlc.playlist.status() == "playing" then
    vlc.playlist.pause()                -- the TV takes over from here
  end
  local command = quote(AERPLAY) .. " --cast --device " .. quote(tv.name) .. " --at " .. seconds
    .. " " .. quote(item:uri()) .. " >/dev/null 2>&1 &"
  os.execute(command)
  say("Sent to " .. tv.name .. ". AerPlay has the controls.")
end

-- The Pair button: give AerPlay the code that the TV is showing.
local function finish_pairing()
  if not pairing then return end
  local code = string.gsub(pairing.code:get_text() or "", "%s", "")
  if code == "" then
    say("Type the code shown on " .. pairing.tv.name .. ".")
    return
  end
  local done = end_pairing()
  say("Pairing…")
  done.pipe:write(code .. "\n")
  local ok = done.pipe:close()            -- waits for AerPlay; true when the TV accepted the code
  local reason = ""
  local errors = io.open(done.errors, "r")
  if errors then
    reason = string.gsub(errors:read("*a") or "", "^aerplay: ", "")
    reason = string.gsub(reason, "%s+$", "")
    reason = string.gsub(reason, "^%l", string.upper)
    errors:close()
  end
  os.remove(done.errors)
  if ok then
    done.tv.paired = true
    send(done.tv)
  else
    say((reason ~= "" and reason or "Pairing failed") .. ". Press Play on TV to try again.")
  end
end

-- An unpaired TV: have it show its code, and put a field for the code in this dialog.
local function begin_pairing(tv)
  local errors = os.tmpname()
  local pipe = io.popen(quote(AERPLAY) .. " pair " .. quote(tv.name) .. " >/dev/null 2>" .. quote(errors), "w")
  if not pipe then
    say("Could not start AerPlay.")
    return
  end
  pairing = { tv = tv, pipe = pipe, errors = errors, widgets = {} }
  table.insert(pairing.widgets, dialog:add_label("Code on the TV:", 1, 3, 1, 1))
  pairing.code = dialog:add_text_input("", 2, 3, 2, 1)
  table.insert(pairing.widgets, pairing.code)
  table.insert(pairing.widgets, dialog:add_button("Pair", finish_pairing, 4, 3, 1, 1))
  say(tv.name .. " will show a code in a few seconds. You only do this once.")
end

local function play_on_tv()
  local tv = tvs[picker:get_value()]
  if not tv then
    say("Pick a TV first.")
    return
  end
  if not vlc.input.item() then
    say("Open a video in VLC first.")
    return
  end
  local open = end_pairing()
  if open then open.pipe:close() end      -- a different attempt was waiting: drop it
  if tv.paired then
    send(tv)
  else
    begin_pairing(tv)
  end
end

function activate()
  AERPLAY = find_aerplay()
  dialog = vlc.dialog("Play on Apple TV")
  dialog:add_label("TV:", 1, 1, 1, 1)
  picker = dialog:add_dropdown(2, 1, 2, 1)
  dialog:add_button("Look Again", fill_picker, 4, 1, 1, 1)
  dialog:add_button("Play on TV", play_on_tv, 2, 2, 2, 1)
  status = dialog:add_label("", 1, 4, 4, 1)
  dialog:show()
  fill_picker()
end

function deactivate()
  local open = end_pairing()
  if open then open.pipe:close() end
  if dialog then
    dialog:delete()
    dialog = nil
  end
end

function close()
  vlc.deactivate()
end

function meta_changed()
end
