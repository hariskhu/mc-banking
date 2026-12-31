"""Runs the real shop_terminal.lua against stand-ins for the ComputerCraft APIs."""
import pytest

from computercraft import Computer

LOG, SWORD = "minecraft:oak_log", "minecraft:diamond_sword"


@pytest.fixture
def shop():
    computer = Computer("shop/shop_terminal.lua", ("receiver", "keepalive", "stock", "display"))
    computer.receive("listings", name="Logs R Us", listings=[
        {"id": 4, "item_name": LOG, "quantity": 64, "price": "10.00"},
        {"id": 5, "item_name": SWORD, "quantity": 1, "price": "1,250.00"},
    ])
    return computer


def buy(shop, item=LOG, quantity=64, purchase_id=3, **extra):
    shop.receive("dispense", purchase_id=purchase_id, item_name=item, quantity=quantity, **extra)


def stock(shop):
    reports = [m["payload"]["items"] for m in shop.sent if m["type"] == "stock"]
    return {s["listing_id"]: s["count"] for s in reports[-1]}, len(reports)


def test_asks_for_its_listings_on_connecting(shop):
    assert shop.sent[0] == {"type": "shop_ready"}


def test_stock_is_reported_only_when_it_changes(shop):
    assert stock(shop) == ({4: 0, 5: 0}, 1)
    shop.put("back", (LOG, 64), (LOG, 10), ("minecraft:dirt", 5))
    shop.resume("stock")
    shop.resume("stock")
    assert stock(shop) == ({4: 74, 5: 0}, 2)


def test_dispenses_into_the_output(shop):
    shop.put("back", (LOG, 40), (LOG, 40))
    buy(shop)
    assert shop.reports() == [{"key": "purchase:3", "purchase_id": 3, "dispensed": 64}]
    assert (shop.contents("front"), shop.contents("back")) == ({LOG: 64}, {LOG: 16})


def test_short_stock_dispenses_nothing(shop):
    shop.put("back", (LOG, 63))
    buy(shop)
    [report] = shop.reports()
    assert (report["dispensed"], report["reason"]) == (0, "out_of_stock")
    assert shop.contents("back") == {LOG: 63}


def test_enchanted_items_are_not_sold_as_plain_ones(shop):
    shop.put("back", (SWORD, 1), nbt="abc")
    shop.resume("stock")
    assert stock(shop)[0][5] == 0
    buy(shop, SWORD, 1)
    assert shop.reports()[0]["reason"] == "out_of_stock"
    buy(shop, SWORD, 1, purchase_id=4, nbt="abc")
    assert shop.reports()[1]["dispensed"] == 1


def test_full_output_allows_for_stack_sizes(shop):
    shop.put("front", *[("minecraft:dirt", 1)] * 26)
    shop.put("back", (SWORD, 1), (SWORD, 1), max=1)
    buy(shop, SWORD, 2)
    assert (shop.reports()[0]["dispensed"], shop.reports()[0]["reason"]) == (0, "output_full")
    buy(shop, SWORD, 1, purchase_id=4)
    assert shop.reports()[1]["dispensed"] == 1


def test_stock_reports_include_stack_sizes_and_output_space(shop):
    shop.put("back", (SWORD, 1), max=1)
    shop.put("front", ("minecraft:dirt", 1))
    shop.resume("stock")
    payload = [m["payload"] for m in shop.sent if m["type"] == "stock"][-1]
    assert {s["listing_id"]: s["stack_size"] for s in payload["items"]} == {4: 64, 5: 1}
    assert payload["free_slots"] == 26


def test_emptying_the_output_is_reported(shop):
    shop.put("front", ("minecraft:dirt", 1))
    shop.resume("stock")
    shop.lua.execute("INV.front.slots = {}")
    shop.resume("stock")
    assert [m["payload"]["free_slots"] for m in shop.sent if m["type"] == "stock"] == [27, 26, 27]


def test_report_repeats_until_acknowledged(shop):
    shop.put("back", (LOG, 64))
    shop.lua.execute("WS.down = true")
    buy(shop)
    assert shop.reports() == []
    shop.lua.execute("WS.down = false")
    shop.resume("keepalive")
    assert len(shop.reports()) == 1
    shop.receive("ack", key="purchase:3")
    shop.resume("keepalive")
    assert len(shop.reports()) == 1
    assert not shop.outbox


def test_breaking_partway_reports_what_was_recorded(shop):
    shop.put("back", (LOG, 40), (LOG, 40))
    shop.lua.execute("local n = 0; INV.back.on_push = function() n = n + 1; if n == 2 then error('gone') end end")
    buy(shop)
    [report] = shop.reports()
    assert (report["dispensed"], report["reason"]) == (40, "incomplete")


def test_reboot_reports_unacknowledged_purchases(shop):
    shop.put("back", (LOG, 64))
    buy(shop)
    shop.boot()
    assert [r["dispensed"] for r in shop.reports()] == [64]


def test_claims_and_sales_play_the_note_block_below(shop):
    pulses = lambda: list(shop.lua.globals().PULSES.values())
    shop.receive("claim_active", display_name="alice", discord_id="1")
    assert pulses() == ["bottom on", "bottom off"]
    shop.put("back", (LOG, 64))
    buy(shop)
    assert pulses() == ["bottom on", "bottom off"] * 2
    assert shop.reports()[0]["dispensed"] == 64


def test_monitor(shop):
    shop.put("back", (LOG, 64))
    shop.resume("display")
    assert shop.screen == [
        "Logs R Us", "Terminal ID: -1", "#4 Oak Log", "  64 for $10.00",
        "#5 Diamond Sword", "  SOLD OUT", "/claim_terminal",
    ]
    shop.receive("claim_active", display_name="alice", discord_id="1")
    assert (shop.screen[1], shop.screen[-1]) == ("For alice", "/buy <number>")
    shop.lua.execute("CLOCK = CLOCK + 121")
    shop.resume("display")
    assert shop.screen[1] == "Terminal ID: -1"


def test_monitor_pages_and_empty_shop(shop):
    shop.receive("listings", name="S", listings=[
        {"id": i, "item_name": LOG, "quantity": 1, "price": "1.00"} for i in range(1, 6)
    ])
    first = [l for l in shop.screen if l.startswith("#")]
    shop.resume("display")
    assert first == [f"#{i} Oak Log" for i in range(1, 5)]
    assert [l for l in shop.screen if l.startswith("#")] == ["#5 Oak Log"]
    shop.receive("listings", name="S", listings=[])
    assert "Nothing for sale" in shop.screen


def test_status_stays_up_after_a_purchase(shop):
    shop.put("back", (LOG, 64))
    buy(shop)
    shop.resume("display")
    assert "Thank you!" in shop.screen
    shop.lua.execute("CLOCK = CLOCK + 11")
    shop.resume("display")
    assert "Thank you!" not in shop.screen
