"""Builds scenario data for the test_db_* tests.

Everything goes through the service functions the bot calls, never through models or columns,
so these tests should survive schema changes.
"""
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models.guild import GuildRole
from app.services import banking, guild, materials, shops, terminals
from app.models.terminal import Terminal, TerminalType
from app.ws.manager import TerminalConnection, manager

COPPER  = "create:copper_nugget"
ZINC    = "create:zinc_nugget"
IRON    = "minecraft:iron_nugget"
GOLD    = "minecraft:gold_nugget"
DIAMOND = "minecraft:diamond"

NOBODY = "999999"  # a Discord ID that never registers


def D(value) -> Decimal:
    return Decimal(str(value))


def known_bug(reason: str, raises=AssertionError):
    """The test describes correct behaviour that doesn't work yet.

    Strict: once the bug is fixed the test is reported as a failure until this mark is removed.
    """
    return pytest.mark.xfail(strict=True, reason=reason, raises=raises)


class FakeSocket:
    """Stands in for the in-game computer's WebSocket."""

    def __init__(self, broken: bool = False):
        self.broken = broken
        self.sent = []

    async def send_json(self, data):
        if self.broken:
            raise ConnectionError("terminal went away")
        self.sent.append(data)

    async def close(self, *args, **kwargs):
        pass


class Bank:
    def __init__(self):
        self.players: list[str] = []

    def run(self, fn, *args, read=None, **kwargs):
        """Call a service function in its own session, as each bot command does.

        `read` pulls plain values out of returned rows before the session closes.
        """
        with SessionLocal() as session:
            result = fn(session, *args, **kwargs)
            return read(result) if read else result

    async def run_async(self, fn, *args, read=None, **kwargs):
        with SessionLocal() as session:
            result = await fn(session, *args, **kwargs)
            return read(result) if read else result

    # ── Players ──────────────────────────────────────────────────────────────

    def player(self, name: str, balance=0) -> str:
        """Registers a player and returns their Discord ID."""
        discord_id = str(1001 + len(self.players))
        self.run(banking.register_player, discord_id, name)
        self.players.append(discord_id)
        if balance:
            self.run(banking.admin_change_player_bal, discord_id, D(balance))
        return discord_id

    def balance(self, discord_id: str) -> Decimal:
        return self.run(banking.get_player_bal, discord_id)

    # ── Guilds ───────────────────────────────────────────────────────────────

    def guild(self, name: str, captain: str, officers=(), members=(), treasury=0) -> int:
        """Creates a guild and returns its ID."""
        guild_id = self.run(guild.create_guild, name, captain, read=lambda g: g.id)
        for discord_id in (*officers, *members):
            self.run(guild.add_member, captain, discord_id)
        for discord_id in officers:
            self.run(guild.set_member_role, captain, discord_id, GuildRole.officer)
        if treasury:
            self.run(banking.admin_change_player_bal, captain, D(treasury))
            self.run(banking.guild_deposit, captain, D(treasury))
        return guild_id

    def treasury(self, any_member: str) -> Decimal:
        return self.run(banking.get_guild_bal, any_member)

    def role(self, discord_id: str) -> GuildRole:
        return self.run(guild.get_member_role, discord_id)

    def in_guild(self, discord_id: str) -> bool:
        return self.run(guild.is_in_guild, discord_id)

    def leaderboard(self) -> list[tuple[str, Decimal]]:
        return self.run(guild.get_all_guilds, read=lambda rows: [(g.name, bal) for g, bal in rows])

    # ── Materials ────────────────────────────────────────────────────────────

    def deposit(self, discord_id: str, *items: tuple[str, int]) -> dict:
        return self.run(materials.process_deposit, discord_id, as_items(items))

    def withdraw(self, discord_id: str, *items: tuple[str, int]) -> dict:
        return self.run(materials.process_withdrawal, discord_id, as_items(items))

    def rates(self) -> dict[str, dict]:
        return {r["mc_id"]: r for r in self.run(materials.get_all_spot_prices)}

    def price(self, mc_id: str) -> Decimal:
        return self.rates()[mc_id]["spot_price"]

    def supply(self, mc_id: str) -> int:
        return self.rates()[mc_id]["current_supply"]

    # ── Terminals ────────────────────────────────────────────────────────────

    def terminal(self, name="Spawn", online=True) -> int:
        """Creates a bank terminal and returns its ID."""
        terminal_id = self.run(
            terminals.create_terminal, name, TerminalType.bank, read=lambda t: t.id
        )
        if online:
            self.connect(terminal_id)
        return terminal_id

    def shop(self, manager_id: str, name="Shop", online=True) -> int:
        """Creates a shop for the guild that manager_id runs, and returns its ID."""
        shop_id = self.run(shops.create_shop, manager_id, name, "by the well", read=lambda t: t.id)
        if online:
            self.connect(shop_id)
        return shop_id

    def listing(self, manager_id: str, shop_id: int, item="minecraft:oak_log", quantity=64, price=10, stock=None) -> int:
        """Adds a listing, optionally with stock reported by the shop, and returns its ID."""
        listing_id = self.run(
            shops.add_listing, manager_id, shop_id, item, quantity, D(price), read=lambda l: l.id
        )
        if stock is not None:
            manager.connections[shop_id].stock[listing_id] = stock
        return listing_id

    def connect(self, terminal_id: int, broken=False) -> FakeSocket:
        socket = FakeSocket(broken)
        with SessionLocal() as session:
            terminal = session.get(Terminal, terminal_id)
            type = terminal.type if terminal else TerminalType.bank
        manager.connections[terminal_id] = TerminalConnection(terminal_id, socket, type)
        return socket

    async def request(self, discord_id: str, terminal_id: int, *items: tuple[str, int]) -> int:
        """Requests a withdrawal at a terminal and returns the withdrawal ID."""
        return await self.run_async(
            terminals.request_withdrawal, discord_id, terminal_id, as_items(items),
            read=lambda w: w.id,
        )

    def pending(self, terminal_id: int | None = None) -> list[int]:
        return self.run(
            terminals.get_pending_withdrawals, terminal_id, read=lambda ws: [w.id for w in ws]
        )

    # ── Whole economy ────────────────────────────────────────────────────────

    def total_money(self) -> Decimal:
        return (
            sum((self.balance(p) for p in self.players), D(0))
            + sum((bal for _, bal in self.leaderboard()), D(0))
        )


def as_items(items) -> list[dict]:
    return [{"mc_id": mc_id, "quantity": quantity} for mc_id, quantity in items]
