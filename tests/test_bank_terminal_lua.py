"""Runs the real bank_terminal.lua against stand-ins for the ComputerCraft APIs."""
import json
from pathlib import Path

import pytest
from lupa.lua52 import LuaRuntime, lua_type

SOURCE = (Path(__file__).parent.parent / "terminals/bank/bank_terminal.lua").read_text()

STUBS = """
SENT, LOOPS, THREADS, WS = {}, {}, {}, nil
local function inventory(name)
    local inv = { name = name, slots = {}, on_push = nil }
    function inv.list()
        local copy = {}
        for slot, item in pairs(inv.slots) do copy[slot] = { name = item.name, count = item.count } end
        return copy
    end
    function inv.pushItems(target, slot, limit)
        local item, to = inv.slots[slot], INV[target]
        if not item or to.full then return 0 end
        local n = math.min(item.count, limit or item.count)
        table.insert(to.slots, { name = item.name, count = n })
        item.count = item.count - n
        if item.count == 0 then inv.slots[slot] = nil end
        if inv.on_push then inv.on_push() end
        return n
    end
    return inv
end
INV = { barrel = INV and INV.barrel or inventory("barrel"), vault = INV and INV.vault or inventory("vault") }
FILES = FILES or {}

print = function() end
colors = setmetatable({}, { __index = function(_, k) return k end })
redstone = { setOutput = function() end }
sleep = function(n) coroutine.yield("sleep", n) end
os = { pullEvent = function(e) return coroutine.yield("event", e) end, queueEvent = function() end }
peripheral = {
    find = function(kind)
        return ({ ["minecraft:barrel"] = INV.barrel, ["create:item_vault"] = INV.vault })[kind]
    end,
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
    def __init__(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        g = self.lua.globals()
        g.to_json = lambda v: json.dumps(to_python(v))
        g.from_json = lambda t: self.lua.table_from(json.loads(t), recursive=True)
        self.boot()

    def boot(self):
        """Starts the program. Inventories and files survive, as they would a reboot."""
        self.lua.execute(STUBS)
        self.lua.execute(SOURCE)
        self.start("connection", "LOOPS[1]")
        for i, loop in enumerate(("receiver", "keepalive", "watcher"), start=1):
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

    def put(self, inventory, *stacks):
        for name, count in stacks:
            self.lua.eval("function(i, n, c) table.insert(INV[i].slots, {name=n, count=c}) end")(inventory, name, count)

    def contents(self, inventory):
        totals = {}
        for item in self.lua.globals().INV[inventory].slots.values():
            totals[item.name] = totals.get(item.name, 0) + item.count
        return totals

    @property
    def sent(self):
        return [json.loads(t) for t in self.lua.globals().SENT.values()]

    def reports(self):
        return [m["payload"] for m in self.sent if m["type"] in ("deposit_complete", "dispense_confirm")]

    @property
    def outbox(self):
        return json.loads(self.lua.globals().FILES["bank_outbox.json"])


@pytest.fixture
def computer():
    return Computer()


def amounts(report):
    return {i["mc_id"]: i["quantity"] for i in report["items"]} if report["items"] else {}


def test_deposit_reports_what_reached_the_vault(computer):
    computer.put("barrel", ("minecraft:iron_block", 1), ("minecraft:iron_ingot", 2),
                 ("minecraft:diamond_block", 1), ("minecraft:dirt", 5))
    computer.receive("deposit_accepted", deposit_id=7, discord_id="1")
    [report] = computer.reports()
    assert (report["deposit_id"], report["key"]) == (7, "deposit:7")
    assert amounts(report) == {"minecraft:iron_nugget": 99, "minecraft:diamond": 9}
    assert computer.contents("barrel") == {"minecraft:dirt": 5}


def test_items_taken_back_before_confirming_are_not_reported(computer):
    computer.receive("deposit_accepted", deposit_id=7, discord_id="1")
    assert amounts(computer.reports()[0]) == {}


def test_full_vault_reports_nothing(computer):
    computer.put("barrel", ("minecraft:diamond", 3))
    computer.lua.globals().INV.vault.full = True
    computer.receive("deposit_accepted", deposit_id=7, discord_id="1")
    assert amounts(computer.reports()[0]) == {}
    assert computer.contents("barrel") == {"minecraft:diamond": 3}


def test_dispense_reports_a_shortfall(computer):
    computer.put("vault", ("minecraft:iron_block", 1), ("minecraft:iron_ingot", 1))
    computer.receive("dispense", withdrawal_id=3, discord_id="1",
                     items=[{"mc_id": "minecraft:iron_nugget", "quantity": 108}])
    [report] = computer.reports()
    assert (report["withdrawal_id"], amounts(report)) == (3, {"minecraft:iron_nugget": 90})
    assert computer.contents("barrel") == {"minecraft:iron_block": 1, "minecraft:iron_ingot": 1}


def test_full_barrel_dispenses_nothing_and_says_why(computer):
    computer.put("vault", ("minecraft:diamond", 5))
    computer.put("barrel", *[("minecraft:dirt", 1)] * 27)
    computer.receive("dispense", withdrawal_id=3, discord_id="1",
                     items=[{"mc_id": "minecraft:diamond", "quantity": 5}])
    [report] = computer.reports()
    assert amounts(report) == {} and "too full" in report["reason"]
    assert computer.contents("vault") == {"minecraft:diamond": 5}


def test_report_repeats_until_acknowledged(computer):
    computer.put("barrel", ("minecraft:diamond", 3))
    computer.lua.execute("WS.down = true")
    computer.receive("deposit_accepted", deposit_id=7, discord_id="1")
    assert computer.reports() == []
    computer.lua.execute("WS.down = false")
    computer.resume("keepalive")
    computer.resume("keepalive")
    assert len(computer.reports()) == 2
    computer.receive("ack", key="deposit:7", total="60.00")
    computer.resume("keepalive")
    assert len(computer.reports()) == 2
    assert not computer.outbox


def test_reboot_partway_through_a_deposit_keeps_what_moved(computer):
    computer.put("barrel", ("minecraft:diamond", 3), ("minecraft:gold_ingot", 2))
    computer.lua.execute("INV.barrel.on_push = function() error('power cut') end")
    computer.receive("deposit_accepted", deposit_id=7, discord_id="1")
    assert computer.reports() == []
    computer.lua.execute("INV.barrel.on_push = nil")
    # The first stack left the barrel, but the crash came before it could be written down
    assert len(computer.contents("barrel")) == 1

    computer.boot()
    assert computer.reports()[0]["deposit_id"] == 7


def test_dispensed_items_are_not_taken_as_a_new_deposit(computer):
    computer.put("vault", ("minecraft:diamond", 5))
    computer.receive("claim_active", discord_id="1", display_name="alice")
    computer.receive("dispense", withdrawal_id=3, discord_id="1",
                     items=[{"mc_id": "minecraft:diamond", "quantity": 5}])
    for _ in range(10):
        computer.resume("watcher")
    assert not [m for m in computer.sent if m["type"] == "deposit_ready"]


def test_claimed_barrel_is_reported_for_confirmation(computer):
    computer.receive("claim_active", discord_id="1", display_name="alice")
    computer.put("barrel", ("minecraft:gold_ingot", 2))
    for _ in range(3):
        computer.resume("watcher")
    [message] = [m for m in computer.sent if m["type"] == "deposit_ready"]
    assert message["payload"]["discord_id"] == "1"
    assert amounts(message["payload"]) == {"minecraft:gold_nugget": 18}
