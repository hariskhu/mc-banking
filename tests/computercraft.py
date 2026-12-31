"""Stand-ins for the ComputerCraft APIs, to run the real terminal programs against."""
import json
from pathlib import Path

from lupa.lua52 import LuaRuntime, lua_type

TERMINALS = Path(__file__).parent.parent / "terminals"

STUBS = """
SENT, LOOPS, THREADS, WS = {}, {}, {}, nil
local function inventory(name)
    local inv = { name = name, slots = {}, on_push = nil }
    function inv.size() return name == "vault" and 1620 or 27 end
    function inv.getItemDetail(slot) local s = inv.slots[slot]; return s and { name = s.name, maxCount = s.max or 64 } end
    function inv.list()
        local copy = {}
        for slot, item in pairs(inv.slots) do copy[slot] = { name = item.name, count = item.count, nbt = item.nbt } end
        return copy
    end
    function inv.pushItems(target, slot, limit)
        local item, to = inv.slots[slot], INV[target]
        if not item or to.full then return 0 end
        local left = math.min(item.count, limit or item.count)
        local n, max = 0, item.max or 64
        for i = 1, to.size() do
            local s = to.slots[i]
            if left > 0 and (not s or (s.name == item.name and s.nbt == item.nbt and s.count < max)) then
                if not s then
                    s = { name = item.name, count = 0, nbt = item.nbt, max = item.max }
                    to.slots[i] = s
                end
                local add = math.min(left, max - s.count)
                s.count, left, n = s.count + add, left - add, n + add
            end
        end
        item.count = item.count - n
        if item.count == 0 then inv.slots[slot] = nil end
        if inv.on_push then inv.on_push() end
        return n
    end
    return inv
end
INV = { barrel = INV and INV.barrel or inventory("barrel"), vault = INV and INV.vault or inventory("vault") }
INV.front, INV.back = INV.barrel, INV.vault  -- where a shop has them
FILES = FILES or {}
CLOCK = CLOCK or 0
SCREEN = {}
local cursor = 1
local monitor = {
    getSize = function() return 18, 12 end,
    clear = function() SCREEN = {} end,
    setCursorPos = function(x, y) cursor = y end,
    write = function(text) SCREEN[cursor] = text end,
    setTextColor = function() end,
    setBackgroundColor = function() end,
}

print = function() end
colors = setmetatable({}, { __index = function(_, k) return k end })
PULSES = {}
redstone = { setOutput = function(side, on) table.insert(PULSES, side .. (on and " on" or " off")) end }
sleep = function(n) coroutine.yield("sleep", n) end
os = { clock = function() return CLOCK end, pullEvent = function(e) return coroutine.yield("event", e) end, queueEvent = function() end }
peripheral = {
    find = function(kind)
        return ({ ["minecraft:barrel"] = INV.barrel, ["create:item_vault"] = INV.vault, monitor = monitor })[kind]
    end,
    wrap = function(side) return INV[side] end,
    getName = function(inv) return inv.name end,
}
fs = {
    exists = function(p) return FILES[p] ~= nil end,
    delete = function(p) FILES[p] = nil end,
    move = function(a, b) assert(FILES[b] == nil, "target exists"); FILES[b] = FILES[a]; FILES[a] = nil end,
    open = function(p, mode)
        if mode == "w" then FILES[p] = "" end
        return { write = function(t) FILES[p] = FILES[p] .. t end, readAll = function() return FILES[p] end, close = function() end }
    end,
}
textutils = { serialiseJSON = to_json, unserialiseJSON = from_json }
http = { websocket = function()
    WS = {
        send = function(t) if WS.down then error("closed") end; table.insert(SENT, t) end,
        receive = function() return coroutine.yield("receive") end,
        close = function() end,
    }
    return WS
end }
parallel = { waitForAny = function(...)
    if #LOOPS == 0 then for _, f in ipairs({...}) do table.insert(LOOPS, f) end; return end
    CONNECTED = {...}
    coroutine.yield("connected")
end }
"""


def to_python(value):
    if lua_type(value) != "table":
        return value
    keys = list(value.keys())
    if keys and all(isinstance(k, int) for k in keys):
        return [to_python(value[k]) for k in sorted(keys)]
    return {k: to_python(value[k]) for k in keys}


class Computer:
    def __init__(self, program, loops):
        """loops names what the program runs while connected, in order."""
        self.source = (TERMINALS / program).read_text()
        self.loops = loops
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        g = self.lua.globals()
        g.to_json = lambda v: json.dumps(to_python(v))
        g.from_json = lambda t: self.lua.table_from(json.loads(t), recursive=True)
        self.boot()

    def boot(self):
        """Starts the program. Inventories and files survive, as they would a reboot."""
        self.lua.execute(STUBS)
        self.lua.execute(self.source)
        self.start("connection", "LOOPS[1]")
        for i, loop in enumerate(self.loops, start=1):
            self.start(loop, f"CONNECTED[{i}]")
        self.start("worker", "LOOPS[2]")

    def start(self, loop, function):
        self.lua.execute(f"THREADS.{loop} = coroutine.create({function})")
        self.resume(loop)

    def resume(self, loop, *args):
        """Runs a loop until it next waits for something, and returns what it's waiting for."""
        result = self.lua.eval("function(t, ...) return coroutine.resume(THREADS[t], ...) end")(loop, *args)
        ok, *rest = result if isinstance(result, tuple) else (result,)
        assert ok, rest
        return rest

    def receive(self, type, **payload):
        self.resume("receiver", json.dumps({"type": type, "payload": payload}))
        while self.resume("worker")[0] != "event":
            pass

    def put(self, inventory, *stacks, **extra):
        """extra can set nbt, or max for how many fit in a slot."""
        for name, count in stacks:
            self.lua.eval("function(i, item) table.insert(INV[i].slots, item) end")(
                inventory, self.lua.table(name=name, count=count, **extra)
            )

    def contents(self, inventory):
        totals = {}
        for item in self.lua.globals().INV[inventory].slots.values():
            totals[item.name] = totals.get(item.name, 0) + item.count
        return totals

    @property
    def sent(self):
        return [json.loads(t) for t in self.lua.globals().SENT.values()]

    def reports(self):
        return [m["payload"] for m in self.sent if m["type"] in ("deposit_complete", "dispense_confirm", "purchase_complete")]

    @property
    def outbox(self):
        [name] = [f for f in self.lua.globals().FILES if f.endswith("_outbox.json")]
        return json.loads(self.lua.globals().FILES[name])

    @property
    def screen(self):
        return [line for _, line in sorted(self.lua.globals().SCREEN.items())]
