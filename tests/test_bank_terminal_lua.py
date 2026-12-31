"""Runs the real bank_terminal.lua against stand-ins for the ComputerCraft APIs."""
import pytest

from computercraft import Computer


@pytest.fixture
def computer():
    return Computer("bank/bank_terminal.lua", ("receiver", "keepalive", "watcher", "barrel"))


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


def dispense(computer, ingots, vault):
    computer.put("vault", *vault)
    computer.receive("dispense", withdrawal_id=3, discord_id="1",
                     items=[{"mc_id": "minecraft:iron_nugget", "quantity": ingots * 9}])
    [report] = computer.reports()
    return amounts(report).get("minecraft:iron_nugget", 0) // 9, report.get("reason", "")


def test_a_barrel_can_be_filled_completely(computer):
    assert dispense(computer, 27 * 576, [("minecraft:iron_block", 64)] * 30) == (27 * 576, "")


def test_one_used_slot_is_enough_to_refuse(computer):
    computer.put("barrel", ("minecraft:dirt", 1))
    dispensed, reason = dispense(computer, 27 * 576, [("minecraft:iron_block", 64)] * 30)
    assert dispensed == 0 and "too full" in reason
    assert computer.contents("barrel") == {"minecraft:dirt": 1}


def test_loose_ingots_that_will_not_fit_are_refused_not_half_dispensed(computer):
    """As blocks 3,000 ingots take 7 slots, but the vault hasn't made any yet."""
    dispensed, reason = dispense(computer, 3000, [("minecraft:iron_ingot", 64)] * 60)
    assert dispensed == 0 and "packed" in reason
    assert computer.contents("barrel") == {}


def test_loose_ingots_that_fit_are_dispensed(computer):
    blocks_and_ingots = [("minecraft:iron_block", 10)] + [("minecraft:iron_ingot", 64)] * 20
    assert dispense(computer, 1000, blocks_and_ingots) == (1000, "")
    assert computer.contents("barrel") == {"minecraft:iron_block": 10, "minecraft:iron_ingot": 910}


def test_barrel_space_is_reported_when_it_changes(computer):
    reports = lambda: [m["payload"]["free_slots"] for m in computer.sent if m["type"] == "barrel"]
    assert reports() == [27]
    computer.resume("barrel")
    computer.put("barrel", ("minecraft:dirt", 1), ("minecraft:dirt", 1))
    computer.resume("barrel")
    computer.resume("barrel")
    assert reports() == [27, 25]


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
