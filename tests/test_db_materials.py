"""Material market methods the bot uses.

These check how prices behave rather than exact prices, so tuning the economy won't break them.
"""
import pytest

from app.services.materials import (
    FULL_SUPPLY,
    INGOTS_PER_SLOT,
    MATERIALS,
    VAULT_SLOTS,
    format_amount,
    get_all_spot_prices,
    get_material,
    is_full,
    process_deposit,
    process_withdrawal,
    quote_deposit,
    quote_withdrawal,
    seed_materials,
)
from scenarios import COPPER, DIAMOND, GOLD, IRON, NOBODY, ZINC, D

MARKET = [IRON, COPPER, ZINC, GOLD]  # diamonds are the unit of account, so their price is fixed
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
    assert {r["mc_id"] for r in rates} == {DIAMOND, *MARKET}
    assert all(r["current_supply"] == 0 and r["ideal_supply"] > 0 for r in rates)
    assert all(r["name"] and r["spot_price"] > 0 for r in rates)


def test_diamonds_are_always_40_dollars(bank):
    alice = bank.player("alice")
    for _ in range(3):
        assert bank.price(DIAMOND) == 40
        assert bank.deposit(alice, (DIAMOND, 10_000))["total"] == 400_000
    bank.withdraw(alice, (DIAMOND, 30_000))
    assert (bank.price(DIAMOND), bank.balance(alice), bank.supply(DIAMOND)) == (40, 0, 0)


def test_farms_leave_other_prices_alone(stocked):
    others = [m for m in (*MARKET, DIAMOND) if m != IRON]
    before = {m: stocked.price(m) for m in others}
    stocked.deposit(stocked.player("alice"), (IRON, 900_000))
    assert {m: stocked.price(m) for m in others} == before


@pytest.mark.parametrize("mc_id", MARKET)
def test_a_full_vault_pays_nothing(bank, mc_id):
    """However much a farm makes, a material can only ever pay out so much."""
    alice, full = bank.player("alice"), FULL_SUPPLY[mc_id]
    bank.deposit(alice, (mc_id, full - 1))
    assert not bank.run(get_material, mc_id, read=is_full)
    assert 0 <= bank.price(mc_id) < D("0.01")
    earned = bank.balance(alice)
    assert bank.deposit(alice, (mc_id, 1_000_000))["total"] == 0
    assert (bank.price(mc_id), bank.balance(alice)) == (0, earned)
    assert bank.run(get_material, mc_id, read=is_full)

    # Buying it all back costs at least what it paid, so the round trip earns nothing
    cost = bank.run(quote_withdrawal, mc_id, full + 999_999)
    assert earned <= cost <= earned + 2 * CENT


@pytest.mark.parametrize("mc_id, most", [(IRON, 20_000), (COPPER, 16_000), (GOLD, 36_000), (ZINC, 36_000)])
def test_the_most_a_material_can_pay(bank, mc_id, most):
    total = bank.deposit(bank.player("alice"), (mc_id, FULL_SUPPLY[mc_id]))["total"]
    assert 0.95 * most < total < most


@pytest.mark.parametrize("mc_id", MARKET)
def test_price_never_rises_or_jumps_as_the_vault_fills(bank, mc_id):
    alice, full = bank.player("alice"), FULL_SUPPLY[mc_id]
    prices = [bank.price(mc_id)]
    for _ in range(100):
        bank.deposit(alice, (mc_id, full // 100 + 1))
        prices.append(bank.price(mc_id))
    assert prices == sorted(prices, reverse=True) and prices[-1] == 0
    # Either side of the target, where the two curves meet
    ideal = bank.rates()[mc_id]["ideal_supply"]
    bank.withdraw(alice, (mc_id, bank.supply(mc_id) - ideal + 1))
    just_below = bank.price(mc_id)
    bank.deposit(alice, (mc_id, 2))
    assert 0 <= just_below - bank.price(mc_id) < D("0.001")


def test_materials_fit_in_the_vault_together():
    assert sum(slots or 0 for *_, slots in MATERIALS) < VAULT_SLOTS
    assert all(FULL_SUPPLY[m] % INGOTS_PER_SLOT == 0 for m in MARKET)


def test_is_full_is_never_true_of_diamonds(bank):
    bank.deposit(bank.player("alice"), (DIAMOND, 10_000_000))
    assert not bank.run(get_material, DIAMOND, read=is_full)


@pytest.mark.parametrize("mc_id", MARKET)
def test_a_typical_haul_moves_the_price_a_little(bank, mc_id):
    """An eighth of the target is a typical haul."""
    alice, ideal = bank.player("alice"), bank.rates()[mc_id]["ideal_supply"]
    bank.deposit(alice, (mc_id, ideal))
    start = bank.price(mc_id)
    bank.deposit(alice, (mc_id, ideal // 8))
    assert D("0.97") < bank.price(mc_id) / start < D("0.99")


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
    assert result["total"] == D("1.27")  # 2 ingots, 5 nuggets at $0.50 an ingot, rounded down
    assert bank.balance(alice) == D("6.27")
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
    first = bank.deposit(alice, (GOLD, 2250))["total"]
    second = bank.deposit(bob, (GOLD, 2250))["total"]
    assert second < first


def test_deposit_ignores_empty_stacks(bank):
    alice = bank.player("alice")
    result = bank.deposit(alice, (DIAMOND, 0), (IRON, 18))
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
    quote = bank.run(quote_withdrawal, IRON, 23)
    result = bank.run(process_withdrawal, alice, [{"mc_id": IRON, "quantity": 23}])
    assert result["total_cost"] == quote > 23 * bank.rates()[IRON]["base_price"] / 9
    assert bank.balance(alice) == 5 - quote
    assert bank.supply(IRON) == before - 23


@pytest.mark.parametrize("mc_id", [DIAMOND, *MARKET])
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
    alice = bank.player("alice", 10)
    bank.deposit(alice, (GOLD, 7))
    bank.deposit(alice, (GOLD, 1))
    bank.withdraw(alice, (GOLD, 8))
    assert bank.balance(alice) <= 10
