"""Terminal and withdrawal methods the bot uses. A fake socket stands in for the CC computer."""
import pytest

from app.models.terminal import TerminalType
from app.services.terminals import (
    AlreadySettled,
    cancel_deposit,
    check_barrel_space,
    complete_deposit,
    confirm_withdrawal,
    create_terminal,
    fail_stale_withdrawals,
    get_all_terminals,
    get_pending_withdrawals,
    record_free_slots,
    refund_pending_withdrawal,
    regenerate_token,
    request_withdrawal,
    set_terminal_active,
    start_deposit,
)
from scenarios import DIAMOND, IRON, D, as_items


def listing(bank):
    return bank.run(get_all_terminals, read=lambda ts: {t.name: (t.id, t.type, t.active) for t in ts})


def token(bank, terminal_id):
    return bank.run(get_all_terminals, read=lambda ts: {t.id: t.token for t in ts})[terminal_id]


# ── Managing terminals ───────────────────────────────────────────────────────

def test_create_bank_terminal(bank):
    assert listing(bank) == {}
    created = bank.run(
        create_terminal, "Spawn", TerminalType.bank, location="by the well",
        read=lambda t: (t.id, t.token, t.location),
    )
    assert listing(bank) == {"Spawn": (created[0], TerminalType.bank, True)}
    assert len(created[1]) >= 32
    assert created[2] == "by the well"


def test_terminal_names_are_unique(bank):
    bank.terminal("Spawn")
    with pytest.raises(ValueError, match="already exists"):
        bank.run(create_terminal, "Spawn", TerminalType.bank)
    assert len(listing(bank)) == 1


def test_shop_terminals_need_a_real_guild(bank):
    guild_id = bank.guild("Miners", bank.player("alice"))
    with pytest.raises(ValueError, match="associated with a guild"):
        bank.run(create_terminal, "Shop", TerminalType.shop)
    with pytest.raises(ValueError, match="not found"):
        bank.run(create_terminal, "Shop", TerminalType.shop, guild_id=999)
    bank.run(create_terminal, "Shop", TerminalType.shop, guild_id=guild_id)
    assert listing(bank)["Shop"][1] == TerminalType.shop


def test_regenerate_token_changes_only_that_terminal(bank):
    spawn, market = bank.terminal("Spawn"), bank.terminal("Market")
    old = token(bank, spawn), token(bank, market)
    assert old[0] != old[1]
    new = bank.run(regenerate_token, spawn, read=lambda t: t.token)
    assert new != old[0]
    assert (token(bank, spawn), token(bank, market)) == (new, old[1])


def test_disable_and_enable(bank):
    spawn = bank.terminal("Spawn")
    bank.run(set_terminal_active, spawn, False)
    assert listing(bank)["Spawn"][2] is False
    bank.run(set_terminal_active, spawn, True)
    assert listing(bank)["Spawn"][2] is True


def test_unknown_terminal(bank):
    with pytest.raises(ValueError, match="not found"):
        bank.run(regenerate_token, 999)
    with pytest.raises(ValueError, match="not found"):
        bank.run(set_terminal_active, 999, False)


# ── request_withdrawal ───────────────────────────────────────────────────────

@pytest.fixture
def alice(bank):
    """Has $1,000, in a bank that holds plenty of iron and diamonds."""
    bank.deposit(bank.player("supplier"), (IRON, 18_000), (DIAMOND, 150))
    return bank.player("alice", 1000)


async def test_withdrawal_charges_and_tells_the_terminal(bank, alice):
    spawn = bank.terminal(online=False)
    socket = bank.connect(spawn)
    iron = bank.supply(IRON)

    withdrawal = await bank.request(alice, spawn, (IRON, 45))

    assert bank.balance(alice) == D("997.50")
    assert bank.supply(IRON) == iron - 45
    assert bank.pending() == [withdrawal]
    assert socket.sent == [{
        "type": "dispense",
        "payload": {"withdrawal_id": withdrawal, "discord_id": alice, "items": as_items([(IRON, 45)])},
    }]


@pytest.mark.parametrize("problem, items, match", [
    ("offline", (IRON, 1), "not currently online"),
    ("disabled", (IRON, 1), "inactive"),
    ("unknown", (IRON, 1), "not found"),
    ("shop", (IRON, 1), "bank terminals"),
    (None, (IRON, 150_000), "barrel slots"),
    (None, (DIAMOND, 140), "Insufficient funds"),
    (None, (DIAMOND, 151), "Insufficient vault supply"),
])
async def test_refused_withdrawal_changes_nothing(bank, alice, problem, items, match):
    spawn = bank.terminal(online=False)
    if problem == "unknown":
        spawn = 999
    if problem == "shop":
        guild_id = bank.guild("Miners", alice)
        spawn = bank.run(
            create_terminal, "Shop", TerminalType.shop, guild_id=guild_id, read=lambda t: t.id
        )
    if problem == "disabled":
        bank.run(set_terminal_active, spawn, False)
    socket = None if problem == "offline" else bank.connect(spawn)
    supply = bank.supply(items[0])

    with pytest.raises(ValueError, match=match):
        await bank.run_async(request_withdrawal, alice, spawn, as_items([items]))

    assert bank.balance(alice) == 1000
    assert bank.supply(items[0]) == supply
    assert bank.pending() == []
    assert socket is None or socket.sent == []


async def test_withdrawal_can_be_refunded_if_the_terminal_drops_out(bank, alice):
    spawn = bank.terminal(online=False)
    bank.connect(spawn, broken=True)
    with pytest.raises(ConnectionError):
        await bank.request(alice, spawn, (IRON, 45))
    [withdrawal] = bank.pending()
    bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.balance(alice) == 1000


# ── Pending withdrawals and refunds ──────────────────────────────────────────

async def test_pending_withdrawals_by_terminal(bank, alice):
    spawn, market = bank.terminal("Spawn"), bank.terminal("Market")
    first = await bank.request(alice, spawn, (IRON, 1))
    second = await bank.request(alice, market, (IRON, 2))
    read = lambda ws: [(w.id, w.discord_id, w.terminal_id) for w in ws]
    assert bank.run(get_pending_withdrawals, read=read) == [
        (first, alice, spawn), (second, alice, market),
    ]
    assert bank.run(get_pending_withdrawals, market, read=read) == [(second, alice, market)]


async def test_refund_happens_once(bank, alice):
    withdrawal = await bank.request(alice, bank.terminal(), (IRON, 45))
    refunded = bank.run(refund_pending_withdrawal, withdrawal, read=lambda w: w.discord_id)
    assert refunded == alice
    assert (bank.balance(alice), bank.pending()) == (1000, [])
    with pytest.raises(ValueError, match="already"):
        bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.balance(alice) == 1000


async def test_refund_puts_materials_back(bank, alice):
    before = bank.supply(DIAMOND)
    withdrawal = await bank.request(alice, bank.terminal(), (DIAMOND, 5))
    assert bank.supply(DIAMOND) == before - 5
    bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.supply(DIAMOND) == before


async def test_refund_returns_exactly_what_was_paid(bank, alice):
    withdrawal = await bank.request(alice, bank.terminal(), (DIAMOND, 5))
    bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.balance(alice) == 1000


async def test_refund_puts_iron_back(bank, alice):
    before = bank.supply(IRON)
    withdrawal = await bank.request(alice, bank.terminal(), (IRON, 45))
    bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.supply(IRON) == before


def test_refund_unknown_withdrawal(bank):
    with pytest.raises(ValueError, match="not found"):
        bank.run(refund_pending_withdrawal, 999)


async def test_stale_cleanup_only_refunds_old_withdrawals(bank, alice):
    spawn = bank.terminal()
    made = [await bank.request(alice, spawn, (IRON, n)) for n in (9, 18)]
    read = lambda ws: [w.id for w in ws]

    assert bank.run(fail_stale_withdrawals, read=read) == []
    assert (bank.pending(), bank.balance(alice)) == (made, D("998.50"))

    # A cutoff one minute in the future makes both count as old
    assert sorted(bank.run(fail_stale_withdrawals, older_than_minutes=-1, read=read)) == made
    assert (bank.pending(), bank.balance(alice)) == ([], 1000)


# ── What the terminal reports it dispensed ───────────────────────────────────

async def test_full_dispense_refunds_nothing(bank, alice):
    spawn = bank.terminal()
    withdrawal = await bank.request(alice, spawn, (IRON, 45))
    result = bank.run(confirm_withdrawal, spawn, withdrawal, as_items([(IRON, 45)]))
    assert result == {"discord_id": alice, "refund": 0, "order_to_collect": None}
    assert (bank.balance(alice), bank.pending()) == (D("997.50"), [])


async def test_partial_dispense_refunds_what_is_missing(bank, alice):
    spawn, before = bank.terminal(), bank.supply(IRON)
    withdrawal = await bank.request(alice, spawn, (IRON, 45), (DIAMOND, 2))
    diamonds_cost = D("997.50") - bank.balance(alice)
    refund = bank.run(confirm_withdrawal, spawn, withdrawal, as_items([(DIAMOND, 2), (IRON, 18)]))["refund"]
    assert abs(refund - D("1.50")) <= D("0.01")
    assert bank.balance(alice) == D("997.50") - diamonds_cost + refund
    assert bank.supply(IRON) == before - 18


async def test_nothing_dispensed_refunds_everything(bank, alice):
    spawn, before = bank.terminal(), bank.supply(DIAMOND)
    withdrawal = await bank.request(alice, spawn, (DIAMOND, 5))
    bank.run(confirm_withdrawal, spawn, withdrawal, [])
    assert (bank.balance(alice), bank.supply(DIAMOND)) == (1000, before)


async def test_reports_settle_the_right_withdrawal_once(bank, alice):
    spawn, market = bank.terminal("Spawn"), bank.terminal("Market")
    first = await bank.request(alice, spawn, (IRON, 9))
    second = await bank.request(alice, spawn, (IRON, 18))
    with pytest.raises(AlreadySettled, match="another terminal"):
        bank.run(confirm_withdrawal, market, first, [])
    bank.run(confirm_withdrawal, spawn, first, as_items([(IRON, 9)]))
    assert bank.pending() == [second]
    with pytest.raises(AlreadySettled, match="already"):
        bank.run(confirm_withdrawal, spawn, first, [])
    assert bank.balance(alice) == D("998.50")


# ── Deposits ─────────────────────────────────────────────────────────────────

def test_deposit_pays_for_what_was_collected(bank):
    alice, spawn = bank.player("alice"), bank.terminal()
    deposit = bank.run(start_deposit, alice, spawn)
    assert bank.balance(alice) == 0
    result = bank.run(complete_deposit, spawn, deposit, as_items([(IRON, 54)]))
    assert (result["discord_id"], result["total"]) == (alice, 3)
    assert (bank.balance(alice), bank.supply(IRON)) == (3, 54)


def test_deposit_is_credited_once(bank):
    alice, spawn, market = bank.player("alice"), bank.terminal("Spawn"), bank.terminal("Market")
    deposit, items = bank.run(start_deposit, alice, spawn), as_items([(IRON, 54)])
    with pytest.raises(AlreadySettled, match="not found"):
        bank.run(complete_deposit, market, deposit, items)
    bank.run(complete_deposit, spawn, deposit, items)
    with pytest.raises(AlreadySettled, match="already"):
        bank.run(complete_deposit, spawn, deposit, items)
    assert bank.balance(alice) == 3


def test_empty_or_cancelled_deposits_pay_nothing(bank):
    alice, spawn = bank.player("alice"), bank.terminal()
    result = bank.run(complete_deposit, spawn, bank.run(start_deposit, alice, spawn), [])
    assert result["total"] == 0
    cancelled = bank.run(start_deposit, alice, spawn)
    bank.run(cancel_deposit, cancelled)
    with pytest.raises(AlreadySettled):
        bank.run(complete_deposit, spawn, cancelled, as_items([(IRON, 9)]))
    assert bank.balance(alice) == 0


def test_uncredited_deposit_can_be_retried(bank):
    """A report the bank can't process must stay open, or the player's items would vanish."""
    alice, spawn = bank.player("alice"), bank.terminal()
    deposit = bank.run(start_deposit, alice, spawn)
    with pytest.raises(ValueError, match="Unknown material") as error:
        bank.run(complete_deposit, spawn, deposit, as_items([("minecraft:dirt", 1)]))
    assert not isinstance(error.value, AlreadySettled)
    bank.run(complete_deposit, spawn, deposit, as_items([(IRON, 18)]))
    assert bank.balance(alice) == 1


# ── Room in the barrel ───────────────────────────────────────────────────────

async def test_no_charge_when_the_barrel_has_no_room(bank, alice):
    spawn = bank.terminal()
    record_free_slots(spawn, 1)
    with pytest.raises(ValueError, match="needs 2 free slots.*only has 1"):
        await bank.request(alice, spawn, (DIAMOND, 10))  # a block and a diamond
    assert (bank.balance(alice), bank.pending()) == (1000, [])
    record_free_slots(spawn, 2)
    await bank.request(alice, spawn, (DIAMOND, 10))
    assert bank.balance(alice) == 600


def test_barrel_space_is_only_checked_once_reported(bank):
    """Terminals running the old program never report it, and still check for themselves."""
    spawn, full_barrel = bank.terminal(), as_items([(IRON, 81 * 64 * 27)])
    check_barrel_space(spawn, full_barrel)
    record_free_slots(spawn, 27)
    check_barrel_space(spawn, full_barrel)
    record_free_slots(spawn, 26)
    with pytest.raises(ValueError, match="only has 26"):
        check_barrel_space(spawn, full_barrel)
    bank.connect(spawn)  # a new connection starts over
    check_barrel_space(spawn, full_barrel)
