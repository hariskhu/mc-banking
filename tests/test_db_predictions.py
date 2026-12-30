"""Prediction market methods the bot uses."""
import pytest

from app.services.predictions import (
    PredictionSide,
    create_prediction,
    get_active_prediction,
    get_bets,
    get_prediction_totals,
    place_bet,
    refund_prediction,
    resolve_prediction,
)
from scenarios import NOBODY, D

YES, NO = PredictionSide.yes, PredictionSide.no


@pytest.fixture
def players(bank):
    return [bank.player(name, 100) for name in ("alice", "bob", "carol")]


@pytest.fixture
def prediction(bank, players):
    return bank.run(create_prediction, "Will it rain?", players[0], read=lambda p: p.id)


def bet(bank, player, amount, side):
    bank.run(place_bet, player, D(amount), side)


def balances(bank, players):
    return [bank.balance(p) for p in players]


def active(bank):
    return bank.run(get_active_prediction, read=lambda p: p and (p.id, p.question))


# ── create_prediction / get_active_prediction ────────────────────────────────

def test_create_makes_it_active(bank, players):
    assert active(bank) is None
    pid = bank.run(create_prediction, "Will it rain?", players[0], read=lambda p: p.id)
    assert active(bank) == (pid, "Will it rain?")


def test_only_one_active_at_a_time(bank, players, prediction):
    with pytest.raises(ValueError, match="already an active"):
        bank.run(create_prediction, "Another?", players[0])
    assert active(bank) == (prediction, "Will it rain?")


@pytest.mark.parametrize("close", [
    lambda bank, pid: bank.run(resolve_prediction, pid, YES),
    lambda bank, pid: bank.run(refund_prediction, pid),
], ids=["resolved", "refunded"])
def test_closing_makes_room_for_the_next(bank, players, prediction, close):
    close(bank, prediction)
    assert active(bank) is None
    pid = bank.run(create_prediction, "Next?", players[0], read=lambda p: p.id)
    assert active(bank) == (pid, "Next?")
    assert bank.run(get_bets, pid) == []


# ── place_bet / get_bets / get_prediction_totals ─────────────────────────────

def test_bets_take_money_and_show_up(bank, players, prediction):
    alice, bob, _ = players
    bet(bank, alice, "30.50", YES)
    bet(bank, alice, 5, NO)
    bet(bank, bob, 40, NO)

    assert balances(bank, players) == [D("64.50"), 60, 100]
    assert bank.run(get_prediction_totals, prediction) == {YES: D("30.50"), NO: 45}
    listed = bank.run(get_bets, prediction, read=lambda bs: [(b.discord_id, b.side, b.amount) for b in bs])
    assert sorted(listed, key=lambda b: b[2]) == [
        (alice, NO, 5), (alice, YES, D("30.50")), (bob, NO, 40),
    ]


def test_totals_with_no_bets(bank, prediction):
    assert bank.run(get_prediction_totals, prediction) == {YES: 0, NO: 0}


def test_bet_refused(bank, players, prediction):
    alice = players[0]
    with pytest.raises(ValueError, match="Insufficient"):
        bet(bank, alice, "100.01", YES)
    for amount in (0, -5):
        with pytest.raises(ValueError, match="positive"):
            bet(bank, alice, amount, YES)
    with pytest.raises(ValueError, match="No player account"):
        bet(bank, NOBODY, 5, YES)
    assert bank.balance(alice) == 100
    assert bank.run(get_bets, prediction) == []


def test_bet_without_an_active_prediction(bank, players):
    with pytest.raises(ValueError, match="no active prediction"):
        bet(bank, players[0], 5, YES)
    assert bank.balance(players[0]) == 100


# ── resolve_prediction ───────────────────────────────────────────────────────

def test_winners_split_the_pot_by_stake(bank, players, prediction):
    alice, bob, carol = players
    bet(bank, alice, 30, YES)
    bet(bank, bob, 10, YES)
    bet(bank, carol, 40, NO)

    results = bank.run(resolve_prediction, prediction, YES)

    assert balances(bank, players) == [130, 110, 60]
    assert {p: (r["won"], r["payout"]) for p, r in results.items()} == {
        alice: (True, 60), bob: (True, 20), carol: (False, 0),
    }


def test_betting_both_sides(bank, players, prediction):
    alice, bob, _ = players
    bet(bank, alice, 10, YES)
    bet(bank, alice, 20, NO)
    bet(bank, bob, 30, YES)

    result = bank.run(resolve_prediction, prediction, NO)[alice]

    assert (result["winning_bet"], result["losing_bet"], result["payout"]) == (20, 10, 60)
    assert balances(bank, players) == [130, 70, 100]


def test_nobody_won_means_everyone_is_refunded(bank, players, prediction):
    alice, bob, _ = players
    bet(bank, alice, 10, YES)
    bet(bank, bob, 20, YES)

    results = bank.run(resolve_prediction, prediction, NO)

    assert balances(bank, players) == [100, 100, 100]
    assert {p: (r["won"], r["refund"]) for p, r in results.items()} == {
        alice: (None, 10), bob: (None, 20),
    }


@pytest.mark.parametrize("losing_bet", [1, 2, "0.01"])
def test_payouts_add_up_to_the_pot(bank, players, prediction, losing_bet):
    loser = bank.player("dave", 100)
    for player in players:
        bet(bank, player, 1, YES)
    bet(bank, loser, losing_bet, NO)
    bank.run(resolve_prediction, prediction, YES)
    assert bank.total_money() == 400
    payouts = balances(bank, players)
    assert max(payouts) - min(payouts) <= D("0.01")


# ── refund_prediction ────────────────────────────────────────────────────────

def test_refund_returns_every_bet(bank, players, prediction):
    alice, bob, _ = players
    bet(bank, alice, 10, YES)
    bet(bank, alice, 15, NO)
    bet(bank, bob, "20.25", NO)

    refunded = bank.run(refund_prediction, prediction, read=lambda bs: [b.discord_id for b in bs])

    assert sorted(refunded) == [alice, alice, bob]
    assert balances(bank, players) == [100, 100, 100]


@pytest.mark.parametrize("first", ["resolve", "refund"])
def test_cannot_pay_out_twice(bank, players, prediction, first):
    alice, bob, _ = players
    bet(bank, alice, 10, YES)
    bet(bank, bob, 10, NO)
    if first == "resolve":
        bank.run(resolve_prediction, prediction, YES)
    else:
        bank.run(refund_prediction, prediction)
    after = balances(bank, players)

    with pytest.raises(ValueError, match="already closed"):
        bank.run(resolve_prediction, prediction, YES)
    with pytest.raises(ValueError, match="already closed"):
        bank.run(refund_prediction, prediction)
    assert balances(bank, players) == after


def test_unknown_prediction(bank):
    with pytest.raises(ValueError, match="not found"):
        bank.run(resolve_prediction, 999, YES)
    with pytest.raises(ValueError, match="not found"):
        bank.run(refund_prediction, 999)
