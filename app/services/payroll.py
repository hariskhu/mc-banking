"""Hourly guild salaries: every member gets the same amount from the treasury."""
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from app.models.account import Account
from app.models.guild import Guild, GuildMember
from app.models.guild_payroll import DEFAULT_SALARY, GuildPayroll, payday_hour
from app.models.player import Player
from app.models.transaction import Transaction, TransactionType
from app.services.banking import clean_note
from app.services.guild import can_manage_members, get_guild

logger = logging.getLogger(__name__)

MAX_SALARY = Decimal("1000000")


@dataclass
class MissedPayday:
    """The first payday a guild couldn't afford since it last paid."""
    guild_name: str
    salary: Decimal
    needed: Decimal
    treasury: Decimal
    discord_ids: list[str]


def _lock_payroll(session: Session, guild_id: int, now: datetime | None = None) -> GuildPayroll:
    """Creates it for guilds older than payroll, making the next hour their first payday."""
    session.execute(
        insert(GuildPayroll)
        .values(guild_id=guild_id, hourly_salary=DEFAULT_SALARY, last_payday=payday_hour(now), missed_notified=False)
        .on_conflict_do_nothing()
    )
    return session.get(GuildPayroll, guild_id, with_for_update=True, populate_existing=True)


def get_salary(session: Session, discord_id: str) -> Decimal:
    """The hourly salary in the player's guild."""
    payroll = session.get(GuildPayroll, get_guild(session, discord_id).id)
    return payroll.hourly_salary if payroll else DEFAULT_SALARY


def set_salary(session: Session, discord_id: str, amount: Decimal):
    """What each member is paid every hour, starting with the next payday. 0 turns salaries off."""
    if not can_manage_members(session, discord_id):
        raise PermissionError("Only the captain can change the salary")
    if not 0 <= amount <= MAX_SALARY:
        raise ValueError(f"Salary must be $0 to ${MAX_SALARY:,}")
    _lock_payroll(session, get_guild(session, discord_id).id).hourly_salary = amount
    session.commit()


def run_payday(session: Session, now: datetime | None = None) -> list[MissedPayday]:
    """Pays every guild that hasn't been paid this hour. Returns the guilds to tell about a missed payday.

    Safe to call at any time. Hours that passed while the bot was down aren't paid back.
    """
    missed = []
    for guild_id in session.scalars(select(Guild.id).order_by(Guild.id)).all():
        try:
            if event := _pay_guild(session, guild_id, now):
                missed.append(event)
            session.commit()  # also releases the locks
        except Exception:
            session.rollback()
            logger.exception(f"Payday failed for guild {guild_id}")
    return missed


def _pay_guild(session: Session, guild_id: int, now: datetime | None) -> MissedPayday | None:
    payroll, hour = _lock_payroll(session, guild_id, now), payday_hour(now)
    if payroll.last_payday >= hour:
        return None
    payroll.last_payday = hour
    salary = payroll.hourly_salary
    if not salary:
        payroll.missed_notified = False
        return None

    guild   = session.get(Guild, guild_id)
    members = {
        player.id: player.discord_id for player in session.scalars(
            select(Player).join(GuildMember, GuildMember.player_id == Player.id)
            .where(GuildMember.guild_id == guild_id)
        )
    }
    # Locked in the same order as player transfers, so the two can't each wait on the other
    accounts = session.scalars(
        select(Account)
        .where((Account.guild_id == guild_id) | Account.player_id.in_(list(members)))
        .order_by(Account.id)
        .with_for_update().execution_options(populate_existing=True)
    ).all()
    treasury = next(a for a in accounts if a.guild_id == guild_id)
    needed   = salary * len(members)

    if treasury.balance < needed:
        if payroll.missed_notified:
            return None
        payroll.missed_notified = True
        return MissedPayday(guild.name, salary, needed, treasury.balance, list(members.values()))

    payroll.missed_notified = False
    treasury.balance -= needed
    for account in accounts:
        if account is treasury:
            continue
        account.balance += salary
        session.add(Transaction(
            from_account=treasury.id,
            to_account=account.id,
            amount=salary,
            type=TransactionType.transfer,
            note=clean_note(f"Salary from {guild.name}"),
        ))
    return None
