"""Guild deposits and hourly salaries."""
from datetime import datetime, timedelta, timezone

import pytest

from app.database import SessionLocal
from app.models.guild_payroll import GuildPayroll
from app.services.banking import get_transaction_history, guild_withdraw
from app.services.guild import disband_guild, find_guild, leave_guild, remove_member
from app.services.materials import process_deposit
from app.services.payroll import DEFAULT_SALARY, get_salary, run_payday, set_salary
from app.services.terminals import complete_deposit, refund_pending_withdrawal, start_deposit
from scenarios import DIAMOND, NOBODY, D, as_items

START = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)


def payday(bank, hour, minute=0):
    """Runs payday some hours after the guilds were created. Returns who was told it was missed."""
    missed = bank.run(run_payday, START + timedelta(hours=hour, minutes=minute))
    return [discord_id for m in missed for discord_id in m.discord_ids]


@pytest.fixture
def miners(bank):
    people = {name: bank.player(name) for name in ("captain", "officer", "member", "outsider")}
    bank.guild("Miners", people["captain"], [people["officer"]], [people["member"]], treasury=100)
    return people


def balances(bank, miners):
    return [bank.balance(miners[name]) for name in ("captain", "officer", "member", "outsider")]


# ── Deposits ─────────────────────────────────────────────────────────────────

def test_members_deposits_go_to_the_guild(bank, miners):
    result = bank.run(process_deposit, miners["member"], as_items([(DIAMOND, 2)]))
    assert (result["total"], result["guild"]) == (80, "Miners")
    assert (bank.treasury(miners["member"]), bank.balance(miners["member"])) == (180, 0)


def test_other_players_deposits_are_their_own(bank, miners):
    result = bank.run(process_deposit, miners["outsider"], as_items([(DIAMOND, 2)]))
    assert (result["guild"], bank.balance(miners["outsider"]), bank.treasury(miners["captain"])) == (None, 80, 100)


def test_leaving_before_the_items_are_collected(bank, miners):
    spawn = bank.terminal()
    deposit = bank.run(start_deposit, miners["member"], spawn)
    bank.run(leave_guild, miners["member"])
    result = bank.run(complete_deposit, spawn, deposit, as_items([(DIAMOND, 1)]))
    assert (result["guild"], bank.balance(miners["member"]), bank.treasury(miners["captain"])) == (None, 40, 100)


async def test_refunds_go_to_whoever_paid(bank, miners):
    bank.deposit(miners["outsider"], (DIAMOND, 5))
    bank.run(guild_withdraw, miners["officer"], D(50))
    withdrawal = await bank.request(miners["officer"], bank.terminal(), (DIAMOND, 1))
    bank.run(refund_pending_withdrawal, withdrawal)
    assert (bank.balance(miners["officer"]), bank.treasury(miners["officer"])) == (50, 50)


def test_find_guild(bank, miners):
    name = lambda g: g and g.name
    assert bank.run(find_guild, miners["member"], read=name) == "Miners"
    assert bank.run(find_guild, miners["outsider"], read=name) is None
    assert bank.run(find_guild, NOBODY, read=name) is None


# ── Payday ───────────────────────────────────────────────────────────────────

def test_everyone_is_paid_the_same(bank, miners):
    before = bank.total_money()
    assert payday(bank, 1) == []
    assert balances(bank, miners) == [5, 5, 5, 0]
    assert bank.treasury(miners["captain"]) == 85
    assert bank.total_money() == before
    [note] = bank.run(get_transaction_history, miners["member"], read=lambda ts: [t.note for t in ts])
    assert note == "Salary from Miners"


def test_paid_once_an_hour_however_often_it_runs(bank, miners):
    payday(bank, 0, 59)
    assert balances(bank, miners) == [0, 0, 0, 0]
    for minute in (0, 1, 30, 59):
        payday(bank, 1, minute)
    assert balances(bank, miners) == [5, 5, 5, 0]
    payday(bank, 2)
    assert balances(bank, miners) == [10, 10, 10, 0]


def test_a_clock_going_backwards_pays_nothing(bank, miners):
    payday(bank, 2)
    payday(bank, 1)
    assert balances(bank, miners) == [5, 5, 5, 0]


def test_hours_missed_while_down_are_not_paid_back(bank, miners):
    payday(bank, 10)
    assert balances(bank, miners) == [5, 5, 5, 0]


def test_guild_older_than_payroll_waits_for_the_next_hour(bank):
    alice = bank.player("alice")
    bank.guild("Miners", alice, treasury=100)
    with SessionLocal() as session:
        session.query(GuildPayroll).delete()
        session.commit()
    assert bank.run(get_salary, alice) == 5
    payday(bank, 1, 30)
    assert bank.balance(alice) == 0
    payday(bank, 2)
    assert bank.balance(alice) == 5


def test_kicked_members_are_not_paid(bank, miners):
    bank.run(remove_member, miners["captain"], miners["member"])
    payday(bank, 1)
    assert balances(bank, miners) == [5, 5, 0, 0]


def test_short_treasury_pays_nobody_and_says_so_once(bank, miners):
    bank.run(set_salary, miners["captain"], D("33.34"))  # 100.02 for three
    in_guild = {miners[name] for name in ("captain", "officer", "member")}
    assert set(payday(bank, 1)) == in_guild
    assert payday(bank, 2) == payday(bank, 3) == []
    assert balances(bank, miners) == [0, 0, 0, 0] and bank.treasury(miners["captain"]) == 100

    # Paying again means the next miss is worth telling them about
    bank.deposit(miners["member"], (DIAMOND, 1))
    assert payday(bank, 4) == []
    assert balances(bank, miners) == [D("33.34")] * 3 + [0]
    assert set(payday(bank, 5)) == in_guild
    assert payday(bank, 6) == []


def test_exactly_enough_is_enough(bank, miners):
    bank.run(guild_withdraw, miners["captain"], D(85))
    assert payday(bank, 1) == []
    assert (bank.treasury(miners["captain"]), bank.balance(miners["member"])) == (0, 5)


def test_one_guilds_problem_does_not_stop_the_others(bank, miners):
    rival = bank.player("rival")
    bank.guild("Rivals", rival, treasury=100)
    bank.run(guild_withdraw, miners["captain"], D(100))
    assert len(payday(bank, 1)) == 3
    assert bank.balance(rival) == 5


# ── Changing the salary ──────────────────────────────────────────────────────

def test_captain_changes_the_salary(bank, miners):
    assert bank.run(get_salary, miners["member"]) == DEFAULT_SALARY == 5
    bank.run(set_salary, miners["captain"], D("12.50"))
    assert bank.run(get_salary, miners["member"]) == D("12.50")
    payday(bank, 1)
    assert balances(bank, miners) == [D("12.50")] * 3 + [0]


def test_salary_can_be_set_before_the_first_payday(bank):
    alice = bank.player("alice")
    bank.guild("Miners", alice, treasury=100)
    bank.run(set_salary, alice, D(20))
    payday(bank, 1)
    assert bank.balance(alice) == 20


def test_zero_turns_salaries_off(bank, miners):
    bank.run(set_salary, miners["captain"], D(0))
    bank.run(guild_withdraw, miners["captain"], D(100))
    assert payday(bank, 1) == []
    assert balances(bank, miners) == [100, 0, 0, 0]


@pytest.mark.parametrize("who, amount, error", [
    ("officer", 10, PermissionError), ("member", 10, PermissionError), ("outsider", 10, ValueError),
    ("captain", -1, ValueError), ("captain", 1_000_001, ValueError),
])
def test_set_salary_refused(bank, miners, who, amount, error):
    with pytest.raises(error):
        bank.run(set_salary, miners[who], D(amount))
    assert bank.run(get_salary, miners["captain"]) == 5


def test_disbanding_removes_payroll(bank, miners):
    bank.run(guild_withdraw, miners["captain"], D(100))
    bank.run(disband_guild, miners["captain"])
    with SessionLocal() as session:
        assert session.query(GuildPayroll).count() == 0
    assert payday(bank, 1) == []
