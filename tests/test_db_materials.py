"""Material market methods the bot uses.

These check how prices behave rather than exact prices, so tuning the economy won't break them.
"""
import pytest

from app.services.materials import (
    format_amount,
    get_all_spot_prices,
    get_material,
    process_deposit,
    process_withdrawal,
    quote_deposit,
    quote_withdrawal,
    seed_materials,
)
from scenarios import COPPER, DIAMOND, GOLD, IRON, NOBODY, ZINC, D

MARKET = [COPPER, ZINC, GOLD, DIAMOND]  # iron is the unit of account, so its price is fixed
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
    assert {r["mc_id"] for r in rates} == {IRON, *MARKET}
    assert all(r["current_supply"] == 0 and r["ideal_supply"] > 0 for r in rates)
    assert all(r["name"] and r["spot_price"] > 0 for r in rates)


def test_iron_is_always_a_dollar_an_ingot(bank):
    alice = bank.player("alice")
    for _ in range(3):
        assert bank.price(IRON) == 1
        assert bank.deposit(alice, (IRON, 900_000))["total"] == 100_000
    bank.withdraw(alice, (IRON, 2_700_000))
    assert (bank.price(IRON), bank.balance(alice), bank.supply(IRON)) == (1, 0, 0)


def test_iron_farms_leave_other_prices_alone(stocked):
    before = {m: stocked.price(m) for m in MARKET}
    stocked.deposit(stocked.player("alice"), (IRON, 900_000))
    assert {m: stocked.price(m) for m in MARKET} == before


@pytest.mark.parametrize("mc_id", MARKET)
def test_a_typical_haul_moves_the_price_a_little(bank, mc_id):
    """An eighth of the target is a typical haul."""
    alice, ideal = bank.player("alice"), bank.rates()[mc_id]["ideal_supply"]
    bank.deposit(alice, (mc_id, ideal))
    start = bank.price(mc_id)
    bank.deposit(alice, (mc_id, ideal // 8))
    assert D("0.95") < bank.price(mc_id) / start < D("0.97")


@pytest.mark.parametrize("mc_id", MARKET)
def test_empty_vault_pays_at_most_double(bank, mc_id):
    rate, alice = bank.rates()[mc_id], bank.player("alice")
    assert rate["spot_price"] == 2 * rate["base_price"]
    units = rate["units_per_ingot"]
    assert bank.deposit(alice, (mc_id, 10 * units))["total"] == 20 * rate["base_price"]


def test_quotes_match_what_happens(stocked):
    bank, alice = stocked, stocked.player("alice", 1000)
    paid = bank.run(quote_deposit, GOLD, 180)
    assert bank.deposit(alice, (GOLD, 180))["total"] == paid
    cost = bank.run(quote_withdrawal, GOLD, 180)
    assert bank.withdraw(alice, (GOLD, 180))["total_cost"] == cost
    with pytest.raises(ValueError, match="Insufficient vault supply"):
        bank.run(quote_withdrawal, GOLD, bank.supply(GOLD) + 1)


@pytest.mark.parametrize("units, per_ingot, text", [
    (108, 9, "12 ingots"), (12, 9, "1 ingot, 3 nuggets"), (1, 9, "1 nugget"),
    (0, 9, "0 ingots"), (9000, 9, "1,000 ingots"), (1234, 1, "1,234"),
])
def test_format_amount(units, per_ingot, text):
    assert format_amount(units, per_ingot) == text


def test_restarting_keeps_supplies(bank):
    bank.deposit(bank.player("alice"), (GOLD, 90))
    before = bank.rates()
    bank.run(seed_materials)
    assert bank.rates() == before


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

def test_deposit_iron(bank):
    alice = bank.player("alice", 5)
    result = bank.run(process_deposit, alice, [{"mc_id": IRON, "quantity": 23}])
    assert result["total"] == D("2.55")  # 2 ingots, 5 nuggets, rounded down
    assert bank.balance(alice) == D("7.55")
    assert bank.supply(IRON) == 23


def test_deposit_several_materials(stocked):
    bank, alice = stocked, stocked.player("alice")
    before = {m: bank.supply(m) for m in (DIAMOND, IRON, GOLD)}
    result = bank.deposit(alice, (DIAMOND, 3), (IRON, 100))

    assert [(b["material"], b["quantity"]) for b in result["breakdown"]] == [
        ("Diamond", 3), ("Iron", 100),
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
    result = bank.deposit(alice, (DIAMOND, 0), (IRON, 9))
    assert len(result["breakdown"]) == 1
    assert (bank.balance(alice), bank.supply(DIAMOND)) == (1, 0)


def test_deposit_with_an_unknown_item_changes_nothing(bank):
    alice = bank.player("alice", 5)
    with pytest.raises(ValueError, match="Unknown material"):
        bank.deposit(alice, (IRON, 9), ("minecraft:dirt", 64))
    assert (bank.balance(alice), bank.supply(IRON)) == (5, 0)


def test_deposit_unregistered(bank):
    with pytest.raises(ValueError, match="No player account"):
        bank.deposit(NOBODY, (IRON, 9))
    assert bank.supply(IRON) == 0


# ── process_withdrawal ───────────────────────────────────────────────────────

def test_withdraw_iron(stocked):
    bank, alice = stocked, stocked.player("alice", 5)
    before = bank.supply(IRON)
    result = bank.run(process_withdrawal, alice, [{"mc_id": IRON, "quantity": 23}])
    assert result["total_cost"] == D("2.56")  # 2 ingots, 5 nuggets, rounded up
    assert bank.balance(alice) == D("2.44")
    assert bank.supply(IRON) == before - 23


@pytest.mark.parametrize("mc_id", [IRON, *MARKET])
def test_splitting_trades_never_profits(stocked, mc_id):
    bank, alice = stocked, stocked.player("alice", 1000)
    for _ in range(9):
        bank.deposit(alice, (mc_id, 1))
    bank.withdraw(alice, (mc_id, 9))
    assert bank.balance(alice) <= 1000
    bank.deposit(alice, (mc_id, 9))
    for _ in range(9):
        bank.withdraw(alice, (mc_id, 1))
    assert bank.balance(alice) <= 1000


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
    iron, diamonds = bank.supply(IRON), bank.supply(DIAMOND)
    with pytest.raises(ValueError, match="Insufficient vault supply"):
        bank.withdraw(alice, (IRON, 10), (DIAMOND, diamonds + 1))
    assert bank.balance(alice) == 1_000_000
    assert (bank.supply(IRON), bank.supply(DIAMOND)) == (iron, diamonds)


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
        bank.withdraw(NOBODY, (IRON, 1))
    assert bank.balance(alice) == 5


def test_no_free_money_when_the_vault_is_nearly_empty(bank):
    alice = bank.player("alice")
    bank.deposit(alice, (DIAMOND, 7))
    bank.deposit(alice, (DIAMOND, 1))
    bank.withdraw(alice, (DIAMOND, 8))
    assert bank.balance(alice) <= CENT
