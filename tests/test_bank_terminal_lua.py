"""Runs the real bank_terminal.lua against stand-ins for the ComputerCraft APIs."""
import pytest

from computercraft import Computer


@pytest.fixture
def computer():
    return Computer("bank/bank_terminal.lua", ("receiver", "keepalive", "watcher"))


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
