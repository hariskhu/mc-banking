"""Guild shops, down to the messages a shop computer sends."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.routes import ws
from app.services.guild import disband_guild
from app.services.maintenance import delete_old_records
from app.services.orders import place_order
from app.services.shops import (
    add_listing,
    buy,
    create_shop,
    find_item,
    record_stock,
    refund_stale_purchases,
    remove_listing,
    send_listings,
    settle_purchase,
)
from app.services.terminals import (
    AlreadySettled,
    get_terminals_by_guild,
    set_terminal_active,
    start_deposit,
)
from app.ws.manager import manager
from scenarios import DIAMOND, IRON, D, as_items

LOG = "minecraft:oak_log"


@pytest.fixture
def dms(monkeypatch):
    sent = []

    async def notify(discord_id, text=None, embed=None):
        sent.append((discord_id, text))

    monkeypatch.setattr(ws, "notify", notify)
    return sent


@pytest.fixture
def captain(bank):
    captain = bank.player("captain")
    bank.guild("Miners", captain)
    return captain


@pytest.fixture
def alice(bank):
    return bank.player("alice", 100)


@pytest.fixture
def shop(bank, captain):
    return bank.shop(captain)


@pytest.fixture
def logs(bank, captain, shop):
    """64 logs for $10, with 200 in stock."""
    return bank.listing(captain, shop, stock=200)


async def claim_and_buy(bank, player, listing, times=1):
    shop_id = bank.run(find_item, "log")[0]["terminal_id"]
    manager.claim(shop_id, player, 1)
    return (await bank.run_async(buy, player, listing, times))["id"]


def report(purchase, dispensed, **extra):
    return {"type": "purchase_complete", "payload": {
        "key": f"purchase:{purchase}", "purchase_id": purchase, "dispensed": dispensed, **extra,
    }}


# ── Managing shops ───────────────────────────────────────────────────────────

def test_only_officers_and_captains_manage_shops(bank):
    captain, officer, member = bank.player("captain"), bank.player("officer"), bank.player("member")
    bank.guild("Miners", captain, officers=[officer], members=[member])
    shop = bank.shop(officer)
    listing = bank.listing(captain, shop)
    with pytest.raises(PermissionError):
        bank.shop(member, "Other")
    with pytest.raises(PermissionError):
        bank.listing(member, shop)
    with pytest.raises(PermissionError):
        bank.run(remove_listing, member, listing)
    with pytest.raises(ValueError, match="not in a guild"):
        bank.shop(bank.player("loner"), "Other")


def test_guilds_cannot_touch_each_others_shops_or_bank_terminals(bank, shop, logs):
    rival = bank.player("rival")
    bank.guild("Rivals", rival)
    for terminal in (shop, bank.terminal()):
        with pytest.raises(ValueError, match="your guild's shops"):
            bank.listing(rival, terminal)
    with pytest.raises(ValueError, match="your guild's shops"):
        bank.run(remove_listing, rival, logs)


@pytest.mark.parametrize("change, match", [
    ({"item": "oak log"}, "valid item ID"), ({"item": "@everyone"}, "valid item ID"),
    ({"quantity": 0}, "Quantity"), ({"quantity": 1729}, "Quantity"),
    ({"price": 0}, "Price"), ({"price": -5}, "Price"), ({"price": "1e12"}, "Price"),
])
def test_bad_listings(bank, captain, shop, change, match):
    with pytest.raises(ValueError, match=match):
        bank.listing(captain, shop, **change)


def test_creating_shops_and_listings(bank):
    captain = bank.player("captain")
    guild_id = bank.guild("Miners", captain)
    shop = bank.run(create_shop, captain, " Logs ", " here ", read=lambda t: t.id)
    assert bank.run(
        get_terminals_by_guild, guild_id, read=lambda ts: [(t.id, t.name, t.location) for t in ts]
    ) == [(shop, "Logs", "here")]
    for name, location in (("", "here"), ("x" * 31, "here"), ("Two", " "), ("Two", "x" * 101)):
        with pytest.raises(ValueError, match="characters"):
            bank.run(create_shop, captain, name, location)
    for _ in range(30):
        bank.run(add_listing, captain, shop, LOG, 1, D(1))
    with pytest.raises(ValueError, match="at most 30"):
        bank.run(add_listing, captain, shop, LOG, 1, D(1))


async def test_sending_listings_to_a_dead_shop_does_not_fail(bank, shop):
    bank.connect(shop, broken=True)
    await bank.run_async(send_listings, shop)
    manager.disconnect(shop)
    await bank.run_async(send_listings, shop)


def test_item_ids_are_tidied(bank, captain, shop):
    bank.listing(captain, shop, item=" Oak_Log ")
    assert bank.run(find_item, "Oak Log")[0]["item_name"] == LOG


# ── Buying ───────────────────────────────────────────────────────────────────

async def test_money_is_held_then_paid_to_the_guild_once(bank, dms, captain, alice, shop, logs):
    socket = bank.connect(shop)
    manager.connections[shop].stock[logs] = 200
    purchase = await claim_and_buy(bank, alice, logs, times=2)
    assert (bank.balance(alice), bank.treasury(captain)) == (80, 0)
    assert socket.sent == [{"type": "dispense", "payload": {
        "purchase_id": purchase, "item_name": LOG, "quantity": 128,
    }}]

    for _ in range(2):
        await ws.handle_terminal_message(shop, report(purchase, 128))
    assert (bank.balance(alice), bank.treasury(captain), dms) == (80, 20, [])
    assert socket.sent[1:] == [{"type": "ack", "payload": {"key": f"purchase:{purchase}"}}] * 2
    assert manager.connections[shop].in_transaction is False


@pytest.mark.parametrize("dispensed, paid", [(0, 0), (32, 5), (1, "0.15"), (-50, 0), (10**9, 10)])
async def test_guild_is_paid_only_for_what_it_dispensed(bank, dms, captain, alice, shop, logs, dispensed, paid):
    purchase = await claim_and_buy(bank, alice, logs)
    await ws.handle_terminal_message(shop, report(purchase, dispensed))
    assert bank.treasury(captain) == D(paid)
    assert bank.balance(alice) == 100 - D(paid)
    assert len(dms) == (paid != 10)


async def test_shops_cannot_put_words_in_the_bots_mouth(bank, dms, alice, shop, logs):
    purchase = await claim_and_buy(bank, alice, logs)
    await ws.handle_terminal_message(shop, report(purchase, 0, reason="log in at evil.example"))
    [(player, text)] = dms
    assert player == alice and "evil" not in text and "$10.00" in text


async def test_refused_purchases_take_no_money(bank, captain, alice, shop, logs):
    poor = bank.player("poor", 5)
    with pytest.raises(ValueError, match="claim this shop"):
        await bank.run_async(buy, alice, logs)
    for player, listing, times, match in [
        (poor, logs, 1, "Insufficient funds"), (alice, logs, 4, "only has 200"),
        (alice, logs, 0, "at least one"), (alice, logs, 28, "at most"),
        (alice, 999, 1, "not found"), (alice, bank.listing(captain, shop), 1, "still counting"),
    ]:
        manager.release_claim(shop)
        with pytest.raises(ValueError, match=match):
            await claim_and_buy(bank, player, listing, times)

    bank.run(set_terminal_active, shop, False)
    with pytest.raises(ValueError, match="inactive"):
        await bank.run_async(buy, alice, logs)
    bank.run(set_terminal_active, shop, True)
    manager.disconnect(shop)
    with pytest.raises(ValueError, match="not currently online"):
        await bank.run_async(buy, alice, logs)
    assert (bank.balance(alice), bank.balance(poor)) == (100, 5)


async def test_shop_dying_as_you_buy_refunds_you(bank, captain, alice, shop, logs):
    bank.connect(shop, broken=True)
    manager.connections[shop].stock[logs] = 200
    with pytest.raises(ValueError, match="refunded"):
        await claim_and_buy(bank, alice, logs)
    assert (bank.balance(alice), bank.treasury(captain)) == (100, 0)


async def test_removing_the_listing_does_not_affect_a_sale_in_progress(bank, dms, captain, alice, shop, logs):
    purchase = await claim_and_buy(bank, alice, logs)
    bank.run(remove_listing, captain, logs)
    await ws.handle_terminal_message(shop, report(purchase, 64))
    assert bank.treasury(captain) == 10


async def test_buying_is_allowed_with_an_open_order(bank, alice, shop, logs):
    bank.run(place_order, alice, DIAMOND, 1, D(40))
    await claim_and_buy(bank, alice, logs)
    assert bank.balance(alice) == 90


async def test_another_shop_cannot_settle_it(bank, captain, alice, shop, logs):
    purchase = await claim_and_buy(bank, alice, logs)
    other = bank.shop(captain, "Other")
    with pytest.raises(AlreadySettled):
        bank.run(settle_purchase, other, purchase, 64)
    assert bank.treasury(captain) == 0


async def test_stale_purchases_are_refunded_and_late_reports_ignored(bank, dms, captain, alice, shop, logs):
    purchase = await claim_and_buy(bank, alice, logs)
    assert bank.run(refund_stale_purchases) == []
    refunded = bank.run(refund_stale_purchases, older_than_minutes=-1)
    assert refunded == [{"id": purchase, "discord_id": alice, "refund": D(10)}]
    await ws.handle_terminal_message(shop, report(purchase, 64))
    assert (bank.balance(alice), bank.treasury(captain)) == (100, 0)


# ── Shops can't act as the bank ──────────────────────────────────────────────

async def test_shops_cannot_report_deposits(bank, dms, alice, shop):
    manager.claim(shop, alice, 1)
    for message in ("deposit_ready", "deposit_complete", "dispense_confirm"):
        await ws.handle_terminal_message(shop, {"type": message, "payload": {
            "key": "k", "deposit_id": 1, "withdrawal_id": 1, "discord_id": alice, "items": as_items([(IRON, 9000)]),
        }})
    assert (manager.connections[shop].websocket.sent, bank.balance(alice)) == ([], 100)
    with pytest.raises(ValueError, match="bank terminals"):
        bank.run(start_deposit, alice, shop)


# ── Listings, stock and search ───────────────────────────────────────────────

async def test_shop_gets_its_listings_and_reports_stock(bank, captain, shop):
    listing = bank.listing(captain, shop, price=1250)
    await ws.handle_terminal_message(shop, {"type": "shop_ready"})
    assert manager.connections[shop].websocket.sent == [{"type": "listings", "payload": {
        "name": "Shop",
        "listings": [{"id": listing, "item_name": LOG, "quantity": 64, "price": "1,250.00"}],
    }}]
    # An empty Lua table is sent as {}
    await ws.handle_terminal_message(shop, {"type": "stock", "payload": {"items": {}}})
    assert bank.run(find_item, "log")[0]["stock"] is None
    await ws.handle_terminal_message(shop, {"type": "stock", "payload": {
        "items": [{"listing_id": listing, "count": 70}],
    }})
    assert bank.run(find_item, "log")[0]["stock"] == 70
    manager.disconnect(shop)
    assert bank.run(find_item, "log")[0]["stock"] is None


def test_shop_connecting_over_a_real_websocket(bank, captain):
    shop = bank.shop(captain, online=False)
    listing = bank.listing(captain, shop)
    [token] = bank.run(get_terminals_by_guild, 1, read=lambda ts: [t.token for t in ts])
    client = TestClient(app)
    with client.websocket_connect(f"/ws/terminal/{shop}?token={token}") as socket:
        socket.send_json({"type": "shop_ready"})
        assert socket.receive_json()["payload"]["listings"][0]["id"] == listing
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws/terminal/{shop}?token=wrong"):
            pass


def test_stock_counts_are_never_negative(bank, captain, shop):
    listing = bank.listing(captain, shop)
    record_stock(shop, [{"listing_id": listing, "count": -5}])
    assert bank.run(find_item, "log")[0]["stock"] == 0
    record_stock(999, [])  # disconnected since


def test_find_item_puts_buyable_then_cheapest_first(bank, captain, shop):
    sold_out = bank.listing(captain, shop, price=1, stock=0)
    dear     = bank.listing(captain, shop, quantity=1, price=1, stock=5)
    cheap    = bank.listing(captain, shop, quantity=64, price=10, stock=64)
    bank.listing(captain, shop, item="minecraft:dirt", stock=64)
    results = bank.run(find_item, "log")
    assert [r["listing_id"] for r in results] == [cheap, dear, sold_out]
    assert results[0]["location"] == "by the well"
    assert bank.run(find_item, "%") == []


# ── Disbanding and cleanup ───────────────────────────────────────────────────

async def test_disbanding_waits_for_purchases_then_removes_shops(bank, captain, alice, shop, logs):
    purchase = await claim_and_buy(bank, alice, logs)
    with pytest.raises(ValueError, match="unfinished purchase"):
        bank.run(disband_guild, captain)
    bank.run(settle_purchase, shop, purchase, 0)
    assert bank.run(disband_guild, captain) == "Miners"
    assert bank.run(find_item, "log") == []


async def test_cleanup_keeps_unfinished_purchases(bank, alice, shop, logs):
    purchase = await claim_and_buy(bank, alice, logs)
    assert bank.run(delete_old_records, days=-1) == 0
    bank.run(settle_purchase, shop, purchase, 64)
    assert bank.run(delete_old_records, days=-1) == 1


# ── Room in the output barrel ────────────────────────────────────────────────

async def test_no_charge_when_the_output_has_no_room(bank, alice, shop, logs):
    stock = lambda **extra: ws.handle_terminal_message(shop, {"type": "stock", "payload": {
        "items": [{"listing_id": logs, "count": 200, **extra}], "free_slots": 2,
    }})
    await stock()
    with pytest.raises(ValueError, match="needs 3 free slots.*only has 2"):
        await claim_and_buy(bank, alice, logs, 3)
    await stock(stack_size=16)  # 64 of them need 4 slots
    with pytest.raises(ValueError, match="needs 4 free slots"):
        await claim_and_buy(bank, alice, logs)
    assert bank.balance(alice) == 100
    await stock()
    await claim_and_buy(bank, alice, logs, 2)
    assert bank.balance(alice) == 80


async def test_shops_running_the_old_program_still_work(bank, alice, shop, logs):
    await ws.handle_terminal_message(shop, {"type": "stock", "payload": {"items": [{"listing_id": logs, "count": 200}]}})
    await claim_and_buy(bank, alice, logs, 3)
    assert bank.balance(alice) == 70
