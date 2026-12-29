"""Material market methods the bot uses.

These check how prices behave rather than exact prices, so tuning the economy won't break them.
"""
import pytest

from app.services.materials import (
    get_all_spot_prices,
    get_material,
    process_deposit,
    process_withdrawal,
)
from scenarios import COPPER, DIAMOND, GOLD, IRON, NOBODY, ZINC, D, known_bug

MARKET = [ZINC, IRON, GOLD, DIAMOND]
CENT = D("0.01")


@pytest.fixture
def stocked(bank):
    """A vault half full of everything, supplied by a player who isn't part of the test."""
    supplier = bank.player("supplier")
    ideal = {mc_id: r["ideal_supply"] for mc_id, r in bank.rates().items()}
    bank.deposit(supplier, *((mc_id, amount // 2) for mc_id, amount in ideal.items()))
    return bank


# ── get_all_spot_prices / get_material ───────────────────────────────────────

def test_market_starts_with_every_material_and_an_empty_vault(bank):
    rates = bank.run(get_all_spot_prices)
    assert {r["mc_id"] for r in rates} == {COPPER, *MARKET}
    assert all(r["current_supply"] == 0 and r["ideal_supply"] > 0 for r in rates)
    assert all(r["name"] and r["spot_price"] > 0 for r in rates)


def test_copper_is_always_worth_a_cent(bank):
    assert bank.price(COPPER) == CENT
    bank.deposit(bank.player("alice"), (COPPER, 1_000_000))
    assert bank.price(COPPER) == CENT


@pytest.mark.parametrize("mc_id", MARKET)
def test_price_is_the_base_price_at_ideal_supply(bank, mc_id):
    bank.deposit(bank.player("alice"), (mc_id, bank.rates()[mc_id]["ideal_supply"]))
    rate = bank.rates()[mc_id]
    assert rate["spot_price"] == rate["base_price"]


@pytest.mark.parametrize("mc_id", MARKET)
def test_price_follows_supply(stocked, mc_id):
    bank, alice = stocked, stocked.player("alice", 1_000_000)
    amount = bank.supply(mc_id) // 2
    start = bank.price(mc_id)
    bank.deposit(alice, (mc_id, amount))
    assert bank.price(mc_id) < start
    bank.withdraw(alice, (mc_id, amount))
    assert bank.price(mc_id) == start
    bank.withdraw(alice, (mc_id, amount))
    assert bank.price(mc_id) > start


def test_get_material(bank):
    assert bank.run(get_material, DIAMOND, read=lambda m: (m.mc_id, m.name)) == (DIAMOND, "Diamond")
    with pytest.raises(ValueError, match="Unknown material"):
        bank.run(get_material, "minecraft:dirt")


# ── process_deposit ──────────────────────────────────────────────────────────

def test_deposit_copper(bank):
    alice = bank.player("alice", 5)
    result = bank.run(process_deposit, alice, [{"mc_id": COPPER, "quantity": 250}])
    assert result["total"] == D("2.50")
    assert bank.balance(alice) == D("7.50")
    assert bank.supply(COPPER) == 250


def test_deposit_several_materials(stocked):
    bank, alice = stocked, stocked.player("alice")
    before = {m: bank.supply(m) for m in (DIAMOND, IRON, GOLD)}
    result = bank.deposit(alice, (DIAMOND, 3), (IRON, 100))

    assert [(b["material"], b["quantity"]) for b in result["breakdown"]] == [
        ("Diamond", 3), ("Iron Nugget", 100),
    ]
    assert result["total"] == sum(b["value"] for b in result["breakdown"]) > 0
    assert abs(bank.balance(alice) - result["total"]) < CENT
    assert bank.supply(DIAMOND) == before[DIAMOND] + 3
    assert bank.supply(IRON) == before[IRON] + 100
    assert bank.supply(GOLD) == before[GOLD]


def test_big_deposits_earn_less_per_item(stocked):
    bank, alice, bob = stocked, stocked.player("alice"), stocked.player("bob")
    first = bank.deposit(alice, (DIAMOND, 50))["total"]
    second = bank.deposit(bob, (DIAMOND, 50))["total"]
    assert second < first


def test_deposit_ignores_empty_stacks(bank):
    alice = bank.player("alice")
    result = bank.deposit(alice, (DIAMOND, 0), (COPPER, 100))
    assert len(result["breakdown"]) == 1
    assert (bank.balance(alice), bank.supply(DIAMOND)) == (1, 0)


def test_deposit_with_an_unknown_item_changes_nothing(bank):
    alice = bank.player("alice", 5)
    with pytest.raises(ValueError, match="Unknown material"):
        bank.deposit(alice, (COPPER, 100), ("minecraft:dirt", 64))
    assert (bank.balance(alice), bank.supply(COPPER)) == (5, 0)


def test_deposit_unregistered(bank):
    with pytest.raises(ValueError, match="No player account"):
        bank.deposit(NOBODY, (COPPER, 100))
    assert bank.supply(COPPER) == 0


# ── process_withdrawal ───────────────────────────────────────────────────────

def test_withdraw_copper(stocked):
    bank, alice = stocked, stocked.player("alice", 5)
    before = bank.supply(COPPER)
    result = bank.run(process_withdrawal, alice, [{"mc_id": COPPER, "quantity": 250}])
    assert result["total_cost"] == D("2.50")
    assert bank.balance(alice) == D("2.50")
    assert bank.supply(COPPER) == before - 250


def test_withdraw_several_materials(stocked):
    bank, alice = stocked, stocked.player("alice", 1000)
    before = {m: bank.supply(m) for m in (DIAMOND, IRON)}
    result = bank.withdraw(alice, (DIAMOND, 3), (IRON, 100))
    assert abs(result["total_cost"] - sum(b["cost"] for b in result["breakdown"])) <= CENT
    assert bank.balance(alice) == 1000 - result["total_cost"]
    assert bank.supply(DIAMOND) == before[DIAMOND] - 3
    assert bank.supply(IRON) == before[IRON] - 100


@pytest.mark.parametrize("mc_id", MARKET)
def test_buying_back_what_you_sold_costs_the_same(stocked, mc_id):
    bank, alice = stocked, stocked.player("alice", 100)
    bank.deposit(alice, (mc_id, 50))
    bank.withdraw(alice, (mc_id, 50))
    assert abs(bank.balance(alice) - 100) <= CENT


def test_withdraw_more_than_the_vault_holds(stocked):
    bank, alice = stocked, stocked.player("alice", 1_000_000)
    copper, diamonds = bank.supply(COPPER), bank.supply(DIAMOND)
    with pytest.raises(ValueError, match="Insufficient vault supply"):
        bank.withdraw(alice, (COPPER, 10), (DIAMOND, diamonds + 1))
    assert bank.balance(alice) == 1_000_000
    assert (bank.supply(COPPER), bank.supply(DIAMOND)) == (copper, diamonds)


def test_withdraw_more_than_you_can_afford(stocked):
    bank, alice = stocked, stocked.player("alice", "0.01")
    diamonds = bank.supply(DIAMOND)
    with pytest.raises(ValueError, match="Insufficient funds"):
        bank.withdraw(alice, (DIAMOND, 1))
    assert (bank.balance(alice), bank.supply(DIAMOND)) == (CENT, diamonds)


def test_withdraw_unknown_or_unregistered(stocked):
    bank, alice = stocked, stocked.player("alice", 5)
    with pytest.raises(ValueError, match="Unknown material"):
        bank.withdraw(alice, ("minecraft:dirt", 1))
    with pytest.raises(ValueError, match="No player account"):
        bank.withdraw(NOBODY, (COPPER, 1))
    assert bank.balance(alice) == 5


@known_bug("units below the price cap's supply floor are priced at $0")
def test_no_free_money_when_the_vault_is_nearly_empty(bank):
    alice = bank.player("alice")
    bank.deposit(alice, (DIAMOND, 7))
    bank.deposit(alice, (DIAMOND, 1))
    bank.withdraw(alice, (DIAMOND, 8))
    assert bank.balance(alice) <= CENT
