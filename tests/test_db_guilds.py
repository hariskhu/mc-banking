"""Guild methods the bot uses: membership, roles, captaincy, lookups."""
import pytest
from sqlalchemy.exc import IntegrityError

from app.models.guild import GuildRole
from app.services.banking import guild_withdraw
from app.services.guild import (
    add_member,
    can_manage_members,
    can_withdraw,
    create_guild,
    disband_guild,
    get_all_guilds,
    get_guild,
    get_guild_by_name,
    get_guild_captain,
    get_guild_members,
    get_member_role,
    is_in_guild,
    leave_guild,
    remove_member,
    set_member_role,
    transfer_captaincy,
)
from scenarios import NOBODY, D, known_bug

CAPTAIN, OFFICER, MEMBER = GuildRole.captain, GuildRole.officer, GuildRole.member


@pytest.fixture
def miners(bank):
    people = {name: bank.player(name) for name in ("captain", "officer", "member", "outsider")}
    bank.guild("Miners", people["captain"], [people["officer"]], [people["member"]])
    return people


@pytest.fixture
def rival(bank, miners):
    """Captain of a second guild."""
    discord_id = bank.player("rival")
    bank.guild("Rivals", discord_id)
    return discord_id


def roster(bank, discord_id):
    return bank.run(
        get_guild_members, discord_id, read=lambda rows: {p.discord_id: m.role for p, m in rows}
    )


# ── create_guild ─────────────────────────────────────────────────────────────

def test_create_guild_makes_the_creator_captain_of_an_empty_treasury(bank):
    alice = bank.player("alice", 10)
    bank.run(create_guild, "Miners", alice)
    assert roster(bank, alice) == {alice: CAPTAIN}
    assert (bank.treasury(alice), bank.balance(alice)) == (0, 10)


def test_create_guild_name_taken(bank, miners):
    with pytest.raises(ValueError, match="already exists"):
        bank.run(create_guild, "Miners", miners["outsider"])
    assert not bank.in_guild(miners["outsider"])


def test_create_guild_while_in_one(bank, miners):
    with pytest.raises(ValueError, match="already in a guild"):
        bank.run(create_guild, "Second", miners["member"])
    assert [name for name, _ in bank.leaderboard()] == ["Miners"]


def test_create_guild_unregistered(bank):
    with pytest.raises(ValueError, match="not registered"):
        bank.run(create_guild, "Ghosts", NOBODY)
    assert bank.leaderboard() == []


@known_bug("guild accounts need a player with the same ID to exist", raises=IntegrityError)
def test_guild_ids_can_outgrow_player_ids(bank):
    alice = bank.player("alice")
    bank.run(create_guild, "First", alice)
    bank.run(disband_guild, alice)
    bank.run(create_guild, "Second", alice)
    assert bank.in_guild(alice)


# ── Lookups ──────────────────────────────────────────────────────────────────

def test_get_guild_finds_your_own(bank, miners, rival):
    assert bank.run(get_guild, miners["member"], read=lambda g: g.name) == "Miners"
    assert bank.run(get_guild, rival, read=lambda g: g.name) == "Rivals"


def test_get_guild_by_name(bank, miners, rival):
    by_name = bank.run(get_guild_by_name, "Rivals", read=lambda g: g.id)
    assert by_name == bank.run(get_guild, rival, read=lambda g: g.id)
    with pytest.raises(ValueError, match="No guild named"):
        bank.run(get_guild_by_name, "Nope")


def test_get_guild_captain(bank, miners, rival):
    for name, captain in (("Miners", miners["captain"]), ("Rivals", rival)):
        guild_id = bank.run(get_guild_by_name, name, read=lambda g: g.id)
        assert bank.run(get_guild_captain, guild_id, read=lambda p: p.discord_id) == captain


def test_get_guild_captain_unknown_guild(bank):
    with pytest.raises(ValueError, match="no captain"):
        bank.run(get_guild_captain, 999)


def test_get_guild_members_lists_only_your_guild(bank, miners, rival):
    assert roster(bank, miners["member"]) == {
        miners["captain"]: CAPTAIN, miners["officer"]: OFFICER, miners["member"]: MEMBER,
    }


def test_get_all_guilds_richest_first(bank):
    assert bank.run(get_all_guilds) == []
    for name, funds in (("Poor", 10), ("Rich", 300), ("Middle", 50)):
        bank.guild(name, bank.player(name), treasury=funds)
    assert bank.leaderboard() == [("Rich", 300), ("Middle", 50), ("Poor", 10)]


def test_is_in_guild(bank, miners):
    assert bank.run(is_in_guild, miners["member"]) is True
    assert bank.run(is_in_guild, miners["outsider"]) is False


@pytest.mark.parametrize("who, role, withdraws, manages", [
    ("captain", CAPTAIN, True, True),
    ("officer", OFFICER, True, False),
    ("member", MEMBER, False, False),
])
def test_role_permissions(bank, miners, who, role, withdraws, manages):
    assert bank.run(get_member_role, miners[who]) == role
    assert bank.run(can_withdraw, miners[who]) is withdraws
    assert bank.run(can_manage_members, miners[who]) is manages


@pytest.mark.parametrize("lookup", [
    get_guild, get_guild_members, get_member_role, can_withdraw, can_manage_members,
])
def test_lookups_without_a_guild(bank, miners, lookup):
    with pytest.raises(ValueError, match="not in a guild"):
        bank.run(lookup, miners["outsider"])


@pytest.mark.parametrize("lookup", [
    get_guild, get_guild_members, get_member_role, can_withdraw, can_manage_members, is_in_guild,
])
def test_lookups_unregistered(bank, lookup):
    with pytest.raises(ValueError, match="not registered"):
        bank.run(lookup, NOBODY)


# ── add_member / remove_member / leave_guild ─────────────────────────────────

def test_captain_adds_a_member(bank, miners):
    bank.run(add_member, miners["captain"], miners["outsider"])
    assert roster(bank, miners["captain"])[miners["outsider"]] == MEMBER


@pytest.mark.parametrize("who", ["officer", "member"])
def test_only_the_captain_adds_members(bank, miners, who):
    with pytest.raises(PermissionError):
        bank.run(add_member, miners[who], miners["outsider"])
    assert not bank.in_guild(miners["outsider"])


def test_cannot_add_someone_from_another_guild(bank, miners, rival):
    with pytest.raises(ValueError, match="already in a guild"):
        bank.run(add_member, miners["captain"], rival)
    assert bank.run(get_guild, rival, read=lambda g: g.name) == "Rivals"


def test_add_unregistered_player(bank, miners):
    with pytest.raises(ValueError, match="not registered"):
        bank.run(add_member, miners["captain"], NOBODY)


@pytest.mark.parametrize("who", ["officer", "member"])
def test_captain_removes_members(bank, miners, who):
    bank.run(remove_member, miners["captain"], miners[who])
    assert not bank.in_guild(miners[who])
    assert len(roster(bank, miners["captain"])) == 2


@pytest.mark.parametrize("by, target, error, match", [
    ("officer", "member", PermissionError, "captain"),
    ("member", "captain", PermissionError, "captain"),
    ("captain", "captain", ValueError, "leave_guild"),
    ("captain", "outsider", ValueError, "not in your guild"),
])
def test_remove_member_refused(bank, miners, by, target, error, match):
    with pytest.raises(error, match=match):
        bank.run(remove_member, miners[by], miners[target])
    assert len(roster(bank, miners["captain"])) == 3


def test_cannot_remove_someone_from_another_guild(bank, miners, rival):
    with pytest.raises(ValueError, match="not in your guild"):
        bank.run(remove_member, miners["captain"], rival)
    assert bank.in_guild(rival)


@pytest.mark.parametrize("who", ["officer", "member"])
def test_leaving_a_guild(bank, miners, who):
    bank.run(leave_guild, miners[who])
    assert not bank.in_guild(miners[who])
    bank.run(add_member, miners["captain"], miners[who])
    assert bank.role(miners[who]) == MEMBER


def test_captain_cannot_leave(bank, miners):
    with pytest.raises(ValueError, match="transfer captaincy"):
        bank.run(leave_guild, miners["captain"])
    assert bank.role(miners["captain"]) == CAPTAIN


def test_leave_without_a_guild(bank, miners):
    with pytest.raises(ValueError, match="not in a guild"):
        bank.run(leave_guild, miners["outsider"])


# ── set_member_role / transfer_captaincy ─────────────────────────────────────

def test_promote_and_demote(bank, miners):
    bank.run(set_member_role, miners["captain"], miners["member"], OFFICER)
    assert bank.role(miners["member"]) == OFFICER
    bank.run(set_member_role, miners["captain"], miners["member"], MEMBER)
    assert bank.role(miners["member"]) == MEMBER


@pytest.mark.parametrize("by, target, role, error, match", [
    ("officer", "member", OFFICER, PermissionError, "captain"),
    ("captain", "captain", MEMBER, ValueError, "your own role"),
    ("captain", "outsider", OFFICER, ValueError, "not in your guild"),
    ("captain", "member", CAPTAIN, ValueError, "transfer_captaincy"),
])
def test_set_role_refused(bank, miners, by, target, role, error, match):
    before = roster(bank, miners["captain"])
    with pytest.raises(error, match=match):
        bank.run(set_member_role, miners[by], miners[target], role)
    assert roster(bank, miners["captain"]) == before


@pytest.mark.parametrize("who", ["officer", "member"])
def test_transfer_captaincy_demotes_the_old_captain(bank, miners, who):
    bank.run(transfer_captaincy, miners["captain"], miners[who])
    assert bank.role(miners[who]) == CAPTAIN
    assert bank.role(miners["captain"]) == OFFICER
    guild_id = bank.run(get_guild, miners[who], read=lambda g: g.id)
    assert bank.run(get_guild_captain, guild_id, read=lambda p: p.discord_id) == miners[who]


def test_transfer_captaincy_refused(bank, miners, rival):
    before = roster(bank, miners["captain"])
    with pytest.raises(PermissionError):
        bank.run(transfer_captaincy, miners["officer"], miners["member"])
    for target in (miners["outsider"], rival):
        with pytest.raises(ValueError, match="not in your guild"):
            bank.run(transfer_captaincy, miners["captain"], target)
    assert roster(bank, miners["captain"]) == before


# ── disband_guild ────────────────────────────────────────────────────────────

def test_disband_frees_everyone_and_the_name(bank, miners):
    assert bank.run(disband_guild, miners["captain"]) == "Miners"
    assert not any(bank.in_guild(p) for p in miners.values())
    assert bank.leaderboard() == []
    bank.run(create_guild, "Miners", miners["member"])
    assert bank.role(miners["member"]) == CAPTAIN


def test_disband_with_money_inside(bank):
    alice = bank.player("alice")
    bank.guild("Miners", alice, treasury=50)
    with pytest.raises(ValueError, match="Drain"):
        bank.run(disband_guild, alice)
    assert bank.treasury(alice) == 50

    # Once drained it works, even though the guild has transaction history
    bank.run(guild_withdraw, alice, D(50))
    bank.run(disband_guild, alice)
    assert (bank.balance(alice), bank.leaderboard()) == (50, [])


@pytest.mark.parametrize("who", ["officer", "member", "outsider"])
def test_only_the_captain_disbands(bank, miners, who):
    with pytest.raises(PermissionError):
        bank.run(disband_guild, miners[who])
    assert len(roster(bank, miners["captain"])) == 3


def test_disband_leaves_other_guilds_alone(bank, miners, rival):
    bank.run(disband_guild, miners["captain"])
    assert bank.leaderboard() == [("Rivals", 0)]
    assert bank.role(rival) == CAPTAIN
