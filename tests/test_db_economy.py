"""One long scenario across every service, plus a check that nothing the bot uses goes untested."""
import ast
from pathlib import Path

import pytest

from app.models.guild import GuildRole
from app.services.banking import (
    admin_change_player_bal,
    guild_deposit,
    guild_withdraw,
    guild_withdraw_approved,
    player_transfer,
)
from app.services.guild import disband_guild, set_member_role
from app.services.predictions import (
    PredictionSide,
    create_prediction,
    place_bet,
    refund_prediction,
    resolve_prediction,
)
from app.services.terminals import refund_pending_withdrawal
from scenarios import COPPER, DIAMOND, IRON, D

ROOT = Path(__file__).parent.parent


async def test_server_week(bank):
    """Money may only enter or leave through admin changes and the vault."""
    # The guild below gets ID 1, the same as this player. They stay out of transfers because of
    # the bug covered by test_transfer_reaches_the_player_not_a_guild_with_the_same_id.
    supplier = bank.player("supplier")
    alice, bob, carol = (bank.player(name) for name in ("alice", "bob", "carol"))

    # Day 1: everyone brings materials
    expected = D(0)
    expected += bank.deposit(supplier, (COPPER, 500_000), (DIAMOND, 150), (IRON, 30_000))["total"]
    for player in (alice, bob, carol):
        expected += bank.deposit(player, (COPPER, 50_000))["total"]
    assert bank.balance(alice) == 500
    # Each multi-item deposit may round by up to half a cent
    assert bank.total_money() == pytest.approx(expected, abs=D("0.01"))
    expected = bank.total_money()

    # Day 2: trading and a guild
    bank.run(player_transfer, alice, bob, D("125.50"))
    bank.guild("Miners", alice, members=[bob, carol])
    bank.run(guild_deposit, alice, D(200))
    bank.run(guild_deposit, bob, D(100))
    bank.run(guild_withdraw_approved, carol, D(50))
    assert (bank.balance(alice), bank.balance(bob), bank.balance(carol)) == (D("174.50"), D("525.50"), 550)
    assert bank.treasury(carol) == 250
    assert bank.total_money() == expected

    # Day 3: a bet that pays out and one that's called off
    prediction = bank.run(create_prediction, "Dragon dead by Friday?", alice, read=lambda p: p.id)
    bank.run(place_bet, alice, D(50), PredictionSide.yes)
    bank.run(place_bet, bob, D(100), PredictionSide.no)
    assert bank.total_money() == expected - 150
    bank.run(resolve_prediction, prediction, PredictionSide.yes)
    prediction = bank.run(create_prediction, "Will it rain?", alice, read=lambda p: p.id)
    bank.run(place_bet, carol, D(50), PredictionSide.yes)
    bank.run(refund_prediction, prediction)
    assert (bank.balance(alice), bank.balance(bob), bank.balance(carol)) == (D("274.50"), D("425.50"), 550)
    assert bank.total_money() == expected

    # Day 4: one withdrawal goes through, another fails and is refunded
    spawn = bank.terminal()
    await bank.request(bob, spawn, (COPPER, 10_000))
    expected -= 100
    failed = await bank.request(carol, spawn, (COPPER, 20_000))
    assert bank.total_money() == expected - 200
    bank.run(refund_pending_withdrawal, failed)
    assert bank.total_money() == expected

    # Day 5: an admin grant, a failed purchase, and the guild winds down
    bank.run(admin_change_player_bal, carol, D(25))
    expected += 25
    with pytest.raises(ValueError):
        bank.run(player_transfer, carol, bob, D(10_000))
    bank.run(set_member_role, alice, carol, GuildRole.officer)
    bank.run(guild_withdraw, carol, D(250))
    bank.run(disband_guild, alice)

    assert (bank.balance(alice), bank.balance(bob), bank.balance(carol)) == (D("274.50"), D("325.50"), 825)
    assert bank.leaderboard() == []
    assert bank.total_money() == expected


def test_every_service_method_the_bot_imports_is_tested():
    """Fails when the bot starts using a service method that no test_db_* file calls."""
    def service_imports(path):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app.services."):
                yield from (a.name for a in node.names if a.name[0].islower())

    def names_used(path):
        return {n.id for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Name)}

    used = {
        name
        for folder in ("bot", "app/routes")
        for path in (ROOT / folder).rglob("*.py")
        if path.is_file()
        for name in service_imports(path)
    }
    tested = set().union(*(names_used(p) for p in Path(__file__).parent.glob("test_db_*.py")))
    assert used, "found no service imports, so this check isn't looking in the right place"
    assert used - tested == set()
