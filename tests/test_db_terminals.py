"""Terminal and withdrawal methods the bot uses. A fake socket stands in for the CC computer."""
import pytest

from app.models.terminal import TerminalType
from app.services.terminals import (
    create_terminal,
    fail_stale_withdrawals,
    get_all_terminals,
    get_pending_withdrawals,
    refund_pending_withdrawal,
    regenerate_token,
    request_withdrawal,
    set_terminal_active,
)
from scenarios import COPPER, DIAMOND, D, as_items, known_bug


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
    """Has $1,000, in a bank that holds plenty of copper and diamonds."""
    bank.deposit(bank.player("supplier"), (COPPER, 200_000), (DIAMOND, 150))
    return bank.player("alice", 1000)


async def test_withdrawal_charges_and_tells_the_terminal(bank, alice):
    spawn = bank.terminal(online=False)
    socket = bank.connect(spawn)
    copper = bank.supply(COPPER)

    withdrawal = await bank.request(alice, spawn, (COPPER, 500))

    assert bank.balance(alice) == 995
    assert bank.supply(COPPER) == copper - 500
    assert bank.pending() == [withdrawal]
    assert socket.sent == [{
        "type": "dispense",
        "payload": {"discord_id": alice, "items": as_items([(COPPER, 500)])},
    }]


@pytest.mark.parametrize("problem, items, match", [
    ("offline", (COPPER, 1), "not currently online"),
    ("disabled", (COPPER, 1), "inactive"),
    ("unknown", (COPPER, 1), "not found"),
    ("shop", (COPPER, 1), "bank terminals"),
    (None, (COPPER, 150_000), "barrel slots"),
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
        await bank.request(alice, spawn, (COPPER, 500))
    [withdrawal] = bank.pending()
    bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.balance(alice) == 1000


# ── Pending withdrawals and refunds ──────────────────────────────────────────

async def test_pending_withdrawals_by_terminal(bank, alice):
    spawn, market = bank.terminal("Spawn"), bank.terminal("Market")
    first = await bank.request(alice, spawn, (COPPER, 1))
    second = await bank.request(alice, market, (COPPER, 2))
    read = lambda ws: [(w.id, w.discord_id, w.terminal_id) for w in ws]
    assert bank.run(get_pending_withdrawals, read=read) == [
        (first, alice, spawn), (second, alice, market),
    ]
    assert bank.run(get_pending_withdrawals, market, read=read) == [(second, alice, market)]


async def test_refund_happens_once(bank, alice):
    withdrawal = await bank.request(alice, bank.terminal(), (COPPER, 500))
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


@known_bug("refunds are priced as a new deposit instead of returning what was paid")
async def test_refund_returns_exactly_what_was_paid(bank, alice):
    withdrawal = await bank.request(alice, bank.terminal(), (DIAMOND, 5))
    bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.balance(alice) == 1000


@known_bug("refunding copper doesn't add it back to the recorded supply")
async def test_refund_puts_copper_back(bank, alice):
    before = bank.supply(COPPER)
    withdrawal = await bank.request(alice, bank.terminal(), (COPPER, 500))
    bank.run(refund_pending_withdrawal, withdrawal)
    assert bank.supply(COPPER) == before


def test_refund_unknown_withdrawal(bank):
    with pytest.raises(ValueError, match="not found"):
        bank.run(refund_pending_withdrawal, 999)


async def test_stale_cleanup_only_refunds_old_withdrawals(bank, alice):
    spawn = bank.terminal()
    made = [await bank.request(alice, spawn, (COPPER, n)) for n in (100, 200)]
    read = lambda ws: [w.id for w in ws]

    assert bank.run(fail_stale_withdrawals, read=read) == []
    assert (bank.pending(), bank.balance(alice)) == (made, D(997))

    # A cutoff one minute in the future makes both count as old
    assert sorted(bank.run(fail_stale_withdrawals, older_than_minutes=-1, read=read)) == made
    assert (bank.pending(), bank.balance(alice)) == ([], 1000)
