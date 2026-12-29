"""Banking methods the bot uses: accounts, balances, transfers, guild money."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services.banking import (
    admin_change_player_bal,
    get_guild_bal,
    get_player,
    get_player_bal,
    guild_deposit,
    guild_withdraw,
    guild_withdraw_approved,
    player_transfer,
    register_player,
    update_username,
)
from scenarios import NOBODY, D, known_bug

NOT_POSITIVE = [D("0"), D("-5")]


# ── register_player / get_player / update_username ───────────────────────────

def test_register_opens_an_empty_account(bank):
    bank.run(register_player, "1001")
    assert bank.balance("1001") == 0


def test_register_without_a_minecraft_name(bank):
    bank.run(register_player, "1001")
    assert bank.run(get_player, "1001", read=lambda p: p.mc_username) is None


def test_register_twice_fails_and_keeps_the_balance(bank):
    alice = bank.player("alice", 50)
    with pytest.raises(ValueError, match="already registered"):
        bank.run(register_player, alice)
    assert bank.balance(alice) == 50


def test_get_player_returns_the_right_player(bank):
    bank.player("alice")
    bob = bank.player("bob")
    found = bank.run(get_player, bob, read=lambda p: (p.discord_id, p.mc_username))
    assert found == (bob, "bob")


def test_get_player_unregistered(bank):
    with pytest.raises(ValueError, match="not registered"):
        bank.run(get_player, NOBODY)


def test_update_username_changes_only_that_player(bank):
    alice, bob = bank.player("alice"), bank.player("bob")
    bank.run(update_username, alice, "alice2")
    assert bank.run(get_player, alice, read=lambda p: p.mc_username) == "alice2"
    assert bank.run(get_player, bob, read=lambda p: p.mc_username) == "bob"


def test_update_username_unregistered(bank):
    with pytest.raises(ValueError, match="not registered"):
        bank.run(update_username, NOBODY, "ghost")


# ── get_player_bal / get_guild_bal / admin_change_player_bal ─────────────────

def test_player_balance_unregistered(bank):
    with pytest.raises(ValueError, match="No player account"):
        bank.run(get_player_bal, NOBODY)


def test_guild_balance_is_shared_by_all_members(bank):
    alice, bob = bank.player("alice"), bank.player("bob", 10)
    bank.guild("Miners", alice, members=[bob], treasury=75)
    assert bank.run(get_guild_bal, alice) == 75
    assert bank.run(get_guild_bal, bob) == 75
    assert bank.balance(bob) == 10


def test_guild_balance_without_a_guild(bank):
    alice = bank.player("alice", 10)
    with pytest.raises(ValueError, match="not in a guild"):
        bank.run(get_guild_bal, alice)


def test_guild_balance_unregistered(bank):
    with pytest.raises(ValueError, match="not registered"):
        bank.run(get_guild_bal, NOBODY)


def test_admin_change_adds_and_subtracts(bank):
    alice, bob = bank.player("alice"), bank.player("bob", 5)
    assert bank.run(admin_change_player_bal, alice, D("20.50")) == D("20.50")
    assert bank.run(admin_change_player_bal, alice, D("-0.25")) == D("20.25")
    assert bank.balance(alice) == D("20.25")
    assert bank.balance(bob) == 5


def test_admin_change_unregistered(bank):
    with pytest.raises(ValueError, match="No player account"):
        bank.run(admin_change_player_bal, NOBODY, D(5))


# ── player_transfer ──────────────────────────────────────────────────────────

def test_transfer_moves_exact_cents(bank):
    alice, bob, carol = bank.player("alice", 100), bank.player("bob", 50), bank.player("carol", 7)
    bank.run(player_transfer, alice, bob, D("30.01"))
    assert bank.balance(alice) == D("69.99")
    assert bank.balance(bob) == D("80.01")
    assert bank.balance(carol) == 7


def test_transfer_entire_balance(bank):
    alice, bob = bank.player("alice", 100), bank.player("bob")
    bank.run(player_transfer, alice, bob, D(100))
    assert (bank.balance(alice), bank.balance(bob)) == (0, 100)


def test_transfer_more_than_balance(bank):
    alice, bob = bank.player("alice", 100), bank.player("bob", 50)
    with pytest.raises(ValueError, match="Insufficient"):
        bank.run(player_transfer, alice, bob, D("100.01"))
    assert (bank.balance(alice), bank.balance(bob)) == (100, 50)


@pytest.mark.parametrize("amount", NOT_POSITIVE)
def test_transfer_must_be_positive(bank, amount):
    alice, bob = bank.player("alice", 100), bank.player("bob", 50)
    with pytest.raises(ValueError, match="positive"):
        bank.run(player_transfer, alice, bob, amount)
    assert (bank.balance(alice), bank.balance(bob)) == (100, 50)


def test_transfer_to_self(bank):
    alice = bank.player("alice", 100)
    with pytest.raises(ValueError, match="yourself"):
        bank.run(player_transfer, alice, alice, D(10))
    assert bank.balance(alice) == 100


def test_transfer_with_an_unregistered_player(bank):
    alice = bank.player("alice", 100)
    with pytest.raises(ValueError, match="not registered"):
        bank.run(player_transfer, alice, NOBODY, D(10))
    with pytest.raises(ValueError, match="not registered"):
        bank.run(player_transfer, NOBODY, alice, D(10))
    assert bank.balance(alice) == 100


def test_simultaneous_transfers_cannot_overspend(bank):
    alice, bob = bank.player("alice", 100), bank.player("bob")

    def send(_):
        try:
            bank.run(player_transfer, alice, bob, D(30))
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(5) as pool:
        succeeded = sum(pool.map(send, range(5)))
    assert succeeded == 3
    assert (bank.balance(alice), bank.balance(bob)) == (10, 90)


@known_bug("transfers match accounts by owner ID alone, so guild 1 is confused with player 1")
def test_transfer_reaches_the_player_not_a_guild_with_the_same_id(bank):
    alice, bob = bank.player("alice"), bank.player("bob", 100)
    bank.guild("Miners", alice)
    bank.run(player_transfer, bob, alice, D(30))
    assert (bank.balance(alice), bank.treasury(alice)) == (30, 0)


# ── guild_deposit / guild_withdraw / guild_withdraw_approved ─────────────────

@pytest.fixture
def miners(bank):
    """A guild with $500, a captain, an officer and a member with $100 each, plus an outsider."""
    people = {name: bank.player(name, 100) for name in ("captain", "officer", "member", "outsider")}
    bank.guild("Miners", people["captain"], [people["officer"]], [people["member"]], treasury=500)
    return people


@pytest.mark.parametrize("who", ["captain", "officer", "member"])
def test_any_member_can_deposit_to_the_guild(bank, miners, who):
    bank.run(guild_deposit, miners[who], D("40.50"))
    assert bank.balance(miners[who]) == D("59.50")
    assert bank.treasury(miners["captain"]) == D("540.50")


@pytest.mark.parametrize("who", ["captain", "officer"])
def test_leaders_can_withdraw_from_the_guild(bank, miners, who):
    bank.run(guild_withdraw, miners[who], D("40.50"))
    assert bank.balance(miners[who]) == D("140.50")
    assert bank.treasury(miners["captain"]) == D("459.50")


def test_members_cannot_withdraw_directly(bank, miners):
    with pytest.raises(PermissionError):
        bank.run(guild_withdraw, miners["member"], D(1))
    assert (bank.balance(miners["member"]), bank.treasury(miners["captain"])) == (100, 500)


def test_approved_withdrawal_pays_the_member(bank, miners):
    bank.run(guild_withdraw_approved, miners["member"], D(200))
    assert (bank.balance(miners["member"]), bank.treasury(miners["captain"])) == (300, 300)


@pytest.mark.parametrize("move", [guild_deposit, guild_withdraw, guild_withdraw_approved])
def test_outsiders_cannot_move_guild_money(bank, miners, move):
    with pytest.raises(PermissionError):
        bank.run(move, miners["outsider"], D(1))
    assert (bank.balance(miners["outsider"]), bank.treasury(miners["captain"])) == (100, 500)


@pytest.mark.parametrize("move", [guild_deposit, guild_withdraw, guild_withdraw_approved])
def test_guild_money_unregistered(bank, miners, move):
    with pytest.raises(ValueError, match="not registered"):
        bank.run(move, NOBODY, D(1))


@pytest.mark.parametrize("amount", NOT_POSITIVE)
@pytest.mark.parametrize("move", [guild_deposit, guild_withdraw, guild_withdraw_approved])
def test_guild_money_must_be_positive(bank, miners, move, amount):
    with pytest.raises(ValueError, match="positive"):
        bank.run(move, miners["captain"], amount)
    assert (bank.balance(miners["captain"]), bank.treasury(miners["captain"])) == (100, 500)


@pytest.mark.parametrize("move, amount", [
    (guild_deposit, D("100.01")),
    (guild_withdraw, D("500.01")),
    (guild_withdraw_approved, D("500.01")),
])
def test_guild_money_cannot_be_overdrawn(bank, miners, move, amount):
    with pytest.raises(ValueError, match="Insufficient"):
        bank.run(move, miners["captain"], amount)
    assert (bank.balance(miners["captain"]), bank.treasury(miners["captain"])) == (100, 500)


def test_guild_money_only_touches_your_own_guild(bank, miners):
    rival = bank.player("rival")
    bank.guild("Rivals", rival, treasury=50)
    bank.run(guild_withdraw, miners["captain"], D(100))
    assert (bank.treasury(rival), bank.treasury(miners["captain"])) == (50, 400)
