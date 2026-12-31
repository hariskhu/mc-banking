"""Purchase orders, and the cleanup that keeps old records from piling up."""
import pytest

from app.services.banking import admin_change_player_bal, guild_deposit, guild_withdraw, player_transfer
from app.services.maintenance import database_size_mb, delete_old_records
from app.services.materials import quote_withdrawal
from app.services.orders import (
    cancel_order,
    collect_order,
    fill_open_orders,
    get_order,
    get_reserved,
    place_order,
)
from app.models.purchase_order import OrderStatus
from app.services.terminals import (
    check_no_open_orders,
    confirm_withdrawal,
    record_free_slots,
    refund_pending_withdrawal,
)
from scenarios import COPPER, DIAMOND, GOLD, IRON, NOBODY, D, as_items


@pytest.fixture
def supplier(bank):
    """Has stocked 20 diamonds, which always cost $40, and 180 gold ingots, which cost $4 when this scarce."""
    supplier = bank.player("supplier")
    bank.deposit(supplier, (DIAMOND, 20), (GOLD, 1620))
    return supplier


@pytest.fixture
def alice(bank, supplier):
    return bank.player("alice", 1000)


def order(bank, player, mc_id, quantity, maximum):
    return bank.run(place_order, player, mc_id, quantity, D(maximum))


def fill(bank):
    return [(e.order_id, e.filled) for e in bank.run(fill_open_orders)]


def statuses(bank, player):
    order = bank.run(get_order, player)
    return {order["id"]: order["status"]} if order else {}


# ── Placing and cancelling ───────────────────────────────────────────────────

def test_order_takes_no_money_until_it_fills(bank, alice):
    first = order(bank, alice, GOLD, 900, 300)
    assert fill(bank) == []
    assert (bank.balance(alice), bank.supply(GOLD)) == (1000, 1620)
    shown = bank.run(get_order, alice)
    assert (shown["id"], shown["description"], shown["waiting_for"]) == (first, "Gold (100 ingots)", "price (now $400.00)")


@pytest.mark.parametrize("mc_id, quantity, maximum, match", [
    (DIAMOND, 0, 5, "positive"),
    (DIAMOND, 5, 0, "positive"),
    (DIAMOND, 10, "399.99", "never fill"),
    (IRON, 81 * 64 * 28, 100_000, "barrel"),
    ("minecraft:dirt", 1, 5, "Unknown material"),
])
def test_order_refused(bank, alice, mc_id, quantity, maximum, match):
    with pytest.raises(ValueError, match=match):
        order(bank, alice, mc_id, quantity, maximum)
    assert bank.run(get_order, alice) is None


def test_order_unregistered(bank, supplier):
    with pytest.raises(ValueError, match="No player account"):
        order(bank, NOBODY, DIAMOND, 1, 5)


async def test_one_order_at_a_time(bank, alice):
    """Until it's cancelled or every item has been collected."""
    spawn = bank.terminal()
    order(bank, alice, COPPER, 9, "0.01")
    with pytest.raises(ValueError, match="already have an open order"):
        order(bank, alice, DIAMOND, 10, 400)
    bank.run(cancel_order, alice)

    order(bank, alice, DIAMOND, 10, 400)
    fill(bank)
    with pytest.raises(ValueError, match="still waiting for you"):
        order(bank, alice, COPPER, 9, 1)
    withdrawal = await collect(bank, alice, spawn)
    with pytest.raises(ValueError, match="still waiting for you"):
        order(bank, alice, COPPER, 9, 1)
    bank.run(confirm_withdrawal, spawn, withdrawal, as_items([(DIAMOND, 9)]))
    with pytest.raises(ValueError, match="still waiting for you"):
        order(bank, alice, COPPER, 9, 1)
    bank.run(confirm_withdrawal, spawn, await collect(bank, alice, spawn), as_items([(DIAMOND, 1)]))
    order(bank, alice, COPPER, 9, 1)


def test_cancel(bank, alice, supplier):
    mine = order(bank, alice, GOLD, 9, 1)
    with pytest.raises(ValueError, match="no open order"):
        bank.run(cancel_order, supplier)
    assert bank.run(cancel_order, alice) == mine
    assert bank.run(get_order, alice) is None
    order(bank, alice, DIAMOND, 1, 50)
    fill(bank)
    with pytest.raises(ValueError, match="already filled"):
        bank.run(cancel_order, alice)


async def test_open_order_only_blocks_bank_withdrawals(bank, alice, supplier):
    bank.guild("Miners", alice, members=[supplier])
    spawn = bank.terminal()
    order(bank, alice, GOLD, 9, 1)
    with pytest.raises(ValueError, match="open purchase order"):
        bank.run(check_no_open_orders, alice)
    with pytest.raises(ValueError, match="open purchase order"):
        await bank.request(alice, spawn, (DIAMOND, 1))

    bank.run(player_transfer, alice, supplier, D(100))
    bank.run(guild_deposit, alice, D(200))
    bank.run(guild_withdraw, alice, D(50))
    assert (bank.balance(alice), bank.treasury(alice)) == (750, 150)

    bank.run(cancel_order, alice)
    await bank.request(alice, spawn, (DIAMOND, 1))
    assert bank.balance(alice) == 710


# ── Filling ──────────────────────────────────────────────────────────────────

def test_fills_when_the_price_drops(bank, alice, supplier):
    mine = order(bank, alice, GOLD, 900, 300)
    bank.deposit(supplier, (GOLD, 3780))
    assert fill(bank) == []  # 600 ingots in the vault: about $3.05 each, and more as they're bought
    bank.deposit(supplier, (GOLD, 5400))
    cost = bank.run(quote_withdrawal, GOLD, 900)
    assert cost < 300

    assert fill(bank) == [(mine, True)]
    assert (bank.balance(alice), bank.supply(GOLD)) == (1000 - cost, 9900)
    assert statuses(bank, alice) == {mine: OrderStatus.ready}
    assert bank.run(get_reserved) == {GOLD: 900}
    assert fill(bank) == []


def test_exactly_the_maximum_is_enough(bank, alice):
    mine = order(bank, alice, DIAMOND, 10, 400)
    assert fill(bank) == [(mine, True)]
    assert bank.balance(alice) == 600


def test_oldest_goes_first_and_others_are_tried_next(bank, alice):
    bob, carol, dave = (bank.player(name, 1000) for name in ("bob", "carol", "dave"))
    too_cheap = order(bank, alice, GOLD, 900, 100)
    first = order(bank, bob, GOLD, 1215, 700)
    no_stock_left = order(bank, carol, GOLD, 1215, 700)
    small = order(bank, dave, GOLD, 405, 700)
    assert fill(bank) == [(first, True), (small, True)]
    assert statuses(bank, alice) == {too_cheap: OrderStatus.open}
    waiting = bank.run(get_order, carol)
    assert (waiting["id"], waiting["waiting_for"], waiting["ahead"]) == (no_stock_left, "stock", 1)


def test_diamond_orders_wait_for_stock(bank, alice, supplier):
    mine = order(bank, alice, DIAMOND, 25, 1000)
    assert fill(bank) == []
    bank.deposit(supplier, (DIAMOND, 5))
    assert fill(bank) == [(mine, True)]
    assert bank.balance(alice) == 0


def test_cannot_afford_it_yet(bank, alice):
    """Skipped, told once, and keeps its place in line."""
    poor = bank.player("poor", 10)
    first, second = order(bank, poor, DIAMOND, 15, 700), order(bank, alice, DIAMOND, 5, 700)
    assert fill(bank) == [(first, False), (second, True)]
    assert fill(bank) == []
    assert bank.balance(poor) == 10
    bob = bank.player("bob", 1000)
    third = order(bank, bob, DIAMOND, 15, 700)
    bank.run(admin_change_player_bal, poor, D(1000))
    assert fill(bank) == [(first, True)]
    assert statuses(bank, bob) == {third: OrderStatus.open}


# ── Collecting ───────────────────────────────────────────────────────────────

@pytest.fixture
def filled(bank, alice):
    mine = order(bank, alice, DIAMOND, 10, 400)
    fill(bank)
    return mine


async def collect(bank, player, terminal):
    await bank.run_async(collect_order, player, terminal)
    return bank.pending()[-1]


async def test_collect(bank, alice, filled):
    spawn = bank.terminal(online=False)
    socket = bank.connect(spawn)
    withdrawal = await collect(bank, alice, spawn)
    assert socket.sent == [{"type": "dispense", "payload": {
        "withdrawal_id": withdrawal, "discord_id": alice, "items": as_items([(DIAMOND, 10)]),
    }}]
    with pytest.raises(ValueError, match="already being dispensed"):
        await collect(bank, alice, spawn)

    bank.run(confirm_withdrawal, spawn, withdrawal, as_items([(DIAMOND, 10)]))
    assert (bank.balance(alice), bank.supply(DIAMOND)) == (600, 10)
    assert (bank.run(get_order, alice), bank.run(get_reserved)) == (None, {})


async def test_what_is_not_dispensed_can_be_collected_again(bank, alice, filled):
    spawn = bank.terminal()
    result = bank.run(confirm_withdrawal, spawn, await collect(bank, alice, spawn), as_items([(DIAMOND, 4)]))
    assert result == {"discord_id": alice, "refund": 0, "order_to_collect": filled}
    assert bank.run(get_order, alice)["description"] == "Diamond (6)"
    bank.run(refund_pending_withdrawal, await collect(bank, alice, spawn))
    assert bank.run(get_reserved) == {DIAMOND: 6}
    bank.run(confirm_withdrawal, spawn, await collect(bank, alice, spawn), as_items([(DIAMOND, 6)]))
    # Paid once, and no diamonds appeared or vanished
    assert (bank.balance(alice), bank.supply(DIAMOND), bank.run(get_reserved)) == (600, 10, {})


async def test_collect_refused(bank, alice, supplier, filled):
    spawn = bank.terminal(online=False)
    with pytest.raises(ValueError, match="not currently online"):
        await collect(bank, alice, spawn)
    bank.connect(spawn)
    with pytest.raises(ValueError, match="no order to collect"):
        await collect(bank, supplier, spawn)
    order(bank, supplier, COPPER, 9, 1)
    with pytest.raises(ValueError, match="hasn't filled"):
        await collect(bank, supplier, spawn)
    bank.connect(spawn, broken=True)
    with pytest.raises(ValueError, match="still ready"):
        await collect(bank, alice, spawn)
    assert statuses(bank, alice) == {filled: OrderStatus.ready}


async def test_collecting_needs_room_in_the_barrel(bank, alice, filled):
    spawn = bank.terminal()
    record_free_slots(spawn, 1)
    with pytest.raises(ValueError, match="needs 2 free slots"):
        await collect(bank, alice, spawn)
    assert statuses(bank, alice) == {filled: OrderStatus.ready}
    assert bank.pending() == []


# ── Cleanup ──────────────────────────────────────────────────────────────────

async def test_cleanup_keeps_everything_unfinished(bank, alice, supplier, filled):
    spawn = bank.terminal()
    done = await bank.request(alice, spawn, (DIAMOND, 1))
    bank.run(confirm_withdrawal, spawn, done, as_items([(DIAMOND, 1)]))
    pending = await bank.request(alice, spawn, (DIAMOND, 1))
    order(bank, supplier, COPPER, 9, 1)
    bank.run(cancel_order, supplier)
    waiting = order(bank, supplier, COPPER, 9, 1)

    assert bank.run(delete_old_records) == 0
    # A cutoff in the future makes everything count as old
    assert bank.run(delete_old_records, days=-1) == 2
    assert statuses(bank, alice) == {filled: OrderStatus.ready}
    assert statuses(bank, supplier) == {waiting: OrderStatus.open}
    assert bank.pending() == [pending]


async def test_cleanup_after_collecting(bank, alice, filled):
    spawn = bank.terminal()
    bank.run(confirm_withdrawal, spawn, await collect(bank, alice, spawn), as_items([(DIAMOND, 10)]))
    assert bank.run(delete_old_records, days=-1) == 2
    assert bank.balance(alice) == 600


def test_database_size(bank):
    assert bank.run(database_size_mb) > 0
