import secrets
import json
import logging
import math
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_DOWN
from sqlalchemy.orm import Session
from sqlalchemy import func, select
from app.models.transaction import Transaction, TransactionType
from app.models.terminal import Terminal, TerminalType, ShopListing, BuybackListing, ServiceListing, ServiceSide
from app.models.guild import Guild
from app.models.pending_withdrawal import PendingWithdrawal, WithdrawalStatus
from app.ws.manager import manager
from app.models.material import Material
from app.models.purchase_order import OrderStatus, PurchaseOrder
from app.models.pending_deposit import PendingDeposit, DepositStatus
from app.services.banking import _get_player_account
from app.services.materials import charge_withdrawal, credit_deposit

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class AlreadySettled(ValueError):
    """There's nothing pending to settle, so the terminal can stop reporting it."""


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def _get_terminal(session: Session, terminal_id: int) -> Terminal:
    terminal = session.get(Terminal, terminal_id)
    if not terminal:
        raise ValueError(f"Terminal {terminal_id} not found")
    return terminal


def _get_terminal_by_token(session: Session, token: str) -> Terminal:
    terminal = session.scalar(select(Terminal).where(Terminal.token == token))
    if not terminal:
        raise ValueError("Invalid terminal token")
    if not terminal.active:
        raise ValueError("Terminal is inactive")
    return terminal


def create_terminal(
    session: Session,
    name: str,
    type: TerminalType,
    guild_id: int | None = None,
    location: str | None = None,
) -> Terminal:
    if session.scalar(select(Terminal).where(Terminal.name == name)):
        raise ValueError(f"Terminal '{name}' already exists")

    if type != TerminalType.bank and guild_id is None:
        raise ValueError("Non-bank terminals must be associated with a guild")

    if guild_id and not session.get(Guild, guild_id):
        raise ValueError(f"Guild {guild_id} not found")

    terminal = Terminal(
        name=name,
        type=type,
        token=generate_token(),
        guild_id=guild_id,
        location=location,
    )
    session.add(terminal)
    session.commit()
    return terminal


def regenerate_token(session: Session, terminal_id: int) -> Terminal:
    terminal = _get_terminal(session, terminal_id)
    terminal.token = generate_token()
    session.commit()
    return terminal


def set_terminal_active(session: Session, terminal_id: int, active: bool) -> Terminal:
    terminal = _get_terminal(session, terminal_id)
    terminal.active = active
    session.commit()
    return terminal


# ── Shop listings ─────────────────────────────────────────────────────────────

def add_shop_listing(
    session: Session,
    terminal_id: int,
    item_name: str,
    quantity: int,
    price: Decimal,
    nbt: str | None = None,
) -> ShopListing:
    terminal = _get_terminal(session, terminal_id)
    if terminal.type != TerminalType.shop:
        raise ValueError("Terminal is not a shop")

    listing = ShopListing(
        terminal_id=terminal_id,
        item_name=item_name,
        nbt=nbt,
        quantity=quantity,
        price=price,
    )
    session.add(listing)
    session.commit()
    return listing


def remove_shop_listing(session: Session, listing_id: int):
    listing = session.get(ShopListing, listing_id)
    if not listing:
        raise ValueError("Listing not found")
    session.delete(listing)
    session.commit()


# ── Buyback listings ──────────────────────────────────────────────────────────

def add_buyback_listing(
    session: Session,
    terminal_id: int,
    mc_id: str,
    price_per_item: Decimal,
    limit: int | None = None,
) -> BuybackListing:
    terminal = _get_terminal(session, terminal_id)
    if terminal.type != TerminalType.buyback:
        raise ValueError("Terminal is not a buyback")

    listing = BuybackListing(
        terminal_id=terminal_id,
        mc_id=mc_id,
        price_per_item=price_per_item,
        limit=limit,
    )
    session.add(listing)
    session.commit()
    return listing


def remove_buyback_listing(session: Session, listing_id: int):
    listing = session.get(BuybackListing, listing_id)
    if not listing:
        raise ValueError("Listing not found")
    session.delete(listing)
    session.commit()


# ── Service listings ──────────────────────────────────────────────────────────

def add_service_listing(
    session: Session,
    terminal_id: int,
    name: str,
    side: ServiceSide,
    signal_strength: int,
    duration_ticks: int,
    price: Decimal,
) -> ServiceListing:
    terminal = _get_terminal(session, terminal_id)
    if terminal.type != TerminalType.service:
        raise ValueError("Terminal is not a service terminal")

    existing_sides = session.scalars(
        select(ServiceListing).where(ServiceListing.terminal_id == terminal_id)
    ).all()
    if len(existing_sides) >= 4:
        raise ValueError("Service terminals can have at most 4 listings")
    if any(s.side == side for s in existing_sides):
        raise ValueError(f"Side {side.value} is already in use on this terminal")

    if not 1 <= signal_strength <= 15:
        raise ValueError("Signal strength must be between 1 and 15")
    if duration_ticks <= 0:
        raise ValueError("Duration must be positive")

    listing = ServiceListing(
        terminal_id=terminal_id,
        name=name,
        side=side,
        signal_strength=signal_strength,
        duration_ticks=duration_ticks,
        price=price,
    )
    session.add(listing)
    session.commit()
    return listing


def remove_service_listing(session: Session, listing_id: int):
    listing = session.get(ServiceListing, listing_id)
    if not listing:
        raise ValueError("Listing not found")
    session.delete(listing)
    session.commit()


# ── Queries ───────────────────────────────────────────────────────────────────

def get_all_terminals(session: Session) -> list[Terminal]:
    return session.scalars(select(Terminal).order_by(Terminal.type, Terminal.name)).all()


def get_terminals_by_guild(session: Session, guild_id: int) -> list[Terminal]:
    return session.scalars(
        select(Terminal).where(Terminal.guild_id == guild_id)
    ).all()


def get_shop_listings(session: Session, terminal_id: int) -> list[ShopListing]:
    return session.scalars(
        select(ShopListing)
        .where(ShopListing.terminal_id == terminal_id, ShopListing.active == True)
    ).all()


def get_buyback_listings(session: Session, terminal_id: int) -> list[BuybackListing]:
    return session.scalars(
        select(BuybackListing)
        .where(BuybackListing.terminal_id == terminal_id, BuybackListing.active == True)
    ).all()


def get_service_listings(session: Session, terminal_id: int) -> list[ServiceListing]:
    return session.scalars(
        select(ServiceListing)
        .where(ServiceListing.terminal_id == terminal_id, ServiceListing.active == True)
    ).all()

def slots_needed_for_withdrawal(mc_id: str, quantity: int) -> int:
    COMPRESS_FORMS = {
        "create:copper_nugget":   {"per_ingot": 9,  "per_block": 81},
        "create:zinc_nugget":     {"per_ingot": 9,  "per_block": 81},
        "minecraft:iron_nugget":  {"per_ingot": 9,  "per_block": 81},
        "minecraft:gold_nugget":  {"per_ingot": 9,  "per_block": 81},
        "minecraft:diamond":      {"per_ingot": None, "per_block": 9},
    }

    forms = COMPRESS_FORMS.get(mc_id)
    if not forms:
        return math.ceil(quantity / 64)

    remaining = quantity
    slots     = 0

    # Blocks
    blocks = math.floor(remaining / forms["per_block"])
    if blocks > 0:
        slots     += math.ceil(blocks / 64)
        remaining -= blocks * forms["per_block"]

    # Ingots
    if forms["per_ingot"] and remaining > 0:
        ingots = math.floor(remaining / forms["per_ingot"])
        if ingots > 0:
            slots     += math.ceil(ingots / 64)
            remaining -= ingots * forms["per_ingot"]

    # Base units
    if remaining > 0:
        slots += math.ceil(remaining / 64)

    return slots

# -------- BANK TERMINALS --------
BARREL_SLOTS = 27


def check_bank_terminal(session: Session, terminal_id: int):
    """Raises unless items can be dispensed there right now."""
    terminal = _get_terminal(session, terminal_id)
    if terminal.type != TerminalType.bank:
        raise ValueError("Withdrawals can only be made at bank terminals")
    if not terminal.active:
        raise ValueError("This terminal is currently inactive")
    if not manager.is_connected(terminal_id):
        raise ValueError("This terminal is not currently online")


def check_no_open_orders(session: Session, discord_id: str):
    """Players with an open purchase order can't also withdraw directly."""
    if session.scalar(
        select(PurchaseOrder.id)
        .where(PurchaseOrder.discord_id == discord_id, PurchaseOrder.status == OrderStatus.open)
        .limit(1)
    ):
        raise ValueError(
            "You can't withdraw while you have an open purchase order. "
            "See `/orders`, or use `/cancel_order` first."
        )


def record_free_slots(terminal_id: int, free_slots: int):
    """Kept in memory only. Terminals resend it when they reconnect."""
    if conn := manager.connections.get(terminal_id):
        conn.free_slots = max(int(free_slots), 0)


def check_free_slots(terminal_id: int, slots: int):
    """Raises if the output barrel is known to have too little room.

    The terminal checks again before dispensing, since the barrel may have changed by then.
    """
    conn = manager.connections.get(terminal_id)
    if conn and conn.free_slots is not None and slots > conn.free_slots:
        raise ValueError(
            f"That needs {slots} free slot{'' if slots == 1 else 's'} in the output barrel, but it only has "
            f"{conn.free_slots}. Empty the barrel and try again in a few seconds, or take less at a time."
        )


def check_barrel_space(terminal_id: int, items: list[dict]):
    """Raises if a withdrawal won't fit in a bank terminal's barrel."""
    slots = sum(slots_needed_for_withdrawal(item["mc_id"], item["quantity"]) for item in items)
    if slots > BARREL_SLOTS:
        raise ValueError(
            f"Withdrawal requires {slots} barrel slots but a barrel only has {BARREL_SLOTS}. "
            f"Try withdrawing in smaller amounts."
        )
    check_free_slots(terminal_id, slots)


async def request_withdrawal(
    session: Session,
    discord_id: str,
    terminal_id: int,
    items: list[dict],
) -> PendingWithdrawal:
    check_bank_terminal(session, terminal_id)
    check_no_open_orders(session, discord_id)

    check_barrel_space(terminal_id, items)

    # The charge and its record are saved together, so a crash can't take money without a trace
    charge = charge_withdrawal(session, discord_id, items)
    withdrawal = PendingWithdrawal(
        discord_id=discord_id,
        terminal_id=terminal_id,
        items=json.dumps([
            {"mc_id": item["mc_id"], "quantity": int(item["quantity"]), "cost": str(b["cost"])}
            for item, b in zip(items, charge["breakdown"])
        ]),
        cost=charge["total_cost"],
        status=WithdrawalStatus.pending,
    )
    session.add(withdrawal)
    session.commit()
    await send_dispense(withdrawal)
    return withdrawal


async def send_dispense(withdrawal: PendingWithdrawal):
    terminal_id = withdrawal.terminal_id
    if conn := manager.connections.get(terminal_id):
        conn.in_transaction = True
    await manager.send(terminal_id, {
        "type": "dispense",
        "payload": {
            "withdrawal_id": withdrawal.id,
            "discord_id": withdrawal.discord_id,
            "items": [
                {"mc_id": item["mc_id"], "quantity": item["quantity"]}
                for item in json.loads(withdrawal.items)
            ],
        },
    })


def get_pending_withdrawals(session: Session, terminal_id: int | None = None) -> list[PendingWithdrawal]:
    stmt = select(PendingWithdrawal).where(PendingWithdrawal.status == WithdrawalStatus.pending)
    if terminal_id:
        stmt = stmt.where(PendingWithdrawal.terminal_id == terminal_id)
    return session.scalars(stmt.order_by(PendingWithdrawal.created_at)).all()


def _get_pending_withdrawal(session: Session, withdrawal_id: int) -> PendingWithdrawal:
    """Locked, so a withdrawal can't be confirmed and refunded at the same time."""
    withdrawal = session.get(PendingWithdrawal, withdrawal_id, with_for_update=True)
    if not withdrawal:
        raise AlreadySettled("Pending withdrawal not found")
    if withdrawal.status != WithdrawalStatus.pending:
        raise AlreadySettled(f"Withdrawal is already {withdrawal.status.value}")
    return withdrawal


def _settle(session: Session, withdrawal: PendingWithdrawal, dispensed: dict[str, int]) -> Decimal:
    """Closes the withdrawal, returning undispensed items to supply and what they cost to the player.

    Undispensed items from a purchase order stay set aside instead, so it can be collected again.
    """
    order = (
        session.get(PurchaseOrder, withdrawal.order_id, with_for_update=True)
        if withdrawal.order_id else None
    )
    requested     = json.loads(withdrawal.items)
    total_value   = Decimal("0")
    missing_value = Decimal("0")
    all_missing   = True

    account = _get_player_account(session, withdrawal.discord_id)

    for item in requested:
        quantity = item["quantity"]
        arrived  = min(max(dispensed.get(item["mc_id"], 0), 0), quantity)
        # The same material can be listed twice, so use up what was dispensed
        dispensed[item["mc_id"]] = dispensed.get(item["mc_id"], 0) - arrived
        missing  = quantity - arrived
        cost     = Decimal(item["cost"])

        total_value += cost
        if arrived:
            all_missing = False
        if missing and not order:
            missing_value += cost * missing / quantity
            material = session.scalar(
                select(Material).where(Material.mc_id == item["mc_id"]).with_for_update()
            )
            material.current_supply += missing

    if order:
        refund = Decimal("0")
        order.uncollected = missing  # orders are for a single material
        if missing:
            order.status = OrderStatus.ready
        else:
            order.status    = OrderStatus.collected
            order.closed_at = func.now()
    elif all_missing:
        refund = withdrawal.cost
    elif missing_value:
        refund = (withdrawal.cost * missing_value / total_value).quantize(Decimal("0.01"), ROUND_DOWN)
    else:
        refund = Decimal("0")

    if refund:
        account.balance += refund
        session.add(Transaction(
            from_account=None,
            to_account=account.id,
            amount=refund,
            type=TransactionType.deposit,
            note=f"Refund for {'failed' if all_missing else 'partial'} withdrawal #{withdrawal.id}",
        ))

    withdrawal.status = WithdrawalStatus.failed if all_missing else WithdrawalStatus.confirmed
    if not all_missing:
        withdrawal.confirmed_at = datetime.now(timezone.utc)
    session.commit()
    return refund


def refund_pending_withdrawal(session: Session, withdrawal_id: int) -> PendingWithdrawal:
    """Refunds exactly what was paid, whatever the price is now."""
    withdrawal = _get_pending_withdrawal(session, withdrawal_id)
    _settle(session, withdrawal, {})
    return withdrawal


def confirm_withdrawal(
    session: Session, terminal_id: int, withdrawal_id: int, items: list[dict]
) -> dict:
    """Settles a withdrawal from what the terminal says it dispensed.

    Returns the player's Discord ID, the refund for anything missing, and the purchase order that's
    ready to collect again, if any.
    """
    withdrawal = _get_pending_withdrawal(session, withdrawal_id)
    if withdrawal.terminal_id != terminal_id:
        raise AlreadySettled("Withdrawal belongs to another terminal")
    refund = _settle(session, withdrawal, _count_items(items))
    order = session.get(PurchaseOrder, withdrawal.order_id) if withdrawal.order_id else None
    return {
        "discord_id": withdrawal.discord_id,
        "refund": refund,
        "order_to_collect": order.id if order and order.status == OrderStatus.ready else None,
    }


def _count_items(items: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item["mc_id"]] = counts.get(item["mc_id"], 0) + int(item["quantity"])
    return counts


# -------- DEPOSITS --------
def start_deposit(session: Session, discord_id: str, terminal_id: int) -> int:
    """Records that the player confirmed. Nothing is credited until complete_deposit."""
    # Guilds control their own shops' computers, so only the bank's can say what was deposited
    if _get_terminal(session, terminal_id).type != TerminalType.bank:
        raise ValueError("Deposits can only be made at bank terminals")
    _get_player_account(session, discord_id)
    deposit = PendingDeposit(discord_id=discord_id, terminal_id=terminal_id)
    session.add(deposit)
    session.commit()
    return deposit.id


def complete_deposit(session: Session, terminal_id: int, deposit_id: int, items: list[dict]) -> dict:
    """Credits what the terminal actually collected. Raises AlreadySettled if already handled."""
    deposit = session.get(PendingDeposit, deposit_id, with_for_update=True)
    if not deposit or deposit.terminal_id != terminal_id:
        raise AlreadySettled("Pending deposit not found")
    if deposit.status != DepositStatus.pending:
        raise AlreadySettled(f"Deposit is already {deposit.status.value}")

    discord_id = deposit.discord_id
    if any(quantity > 0 for quantity in _count_items(items).values()):
        result = credit_deposit(session, discord_id, items)
        deposit.status = DepositStatus.completed
    else:
        result = {"total": Decimal("0"), "breakdown": [], "guild": None}
        deposit.status = DepositStatus.failed
    session.commit()
    return {"discord_id": discord_id, **result}


def cancel_deposit(session: Session, deposit_id: int):
    """For when the terminal never received the instruction to collect."""
    deposit = session.get(PendingDeposit, deposit_id, with_for_update=True)
    if deposit and deposit.status == DepositStatus.pending:
        deposit.status = DepositStatus.failed
    session.commit()


def fail_stale_withdrawals(session: Session, older_than_minutes: int = 10) -> list[PendingWithdrawal]:
    """Refunds all pending withdrawals older than the given threshold."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)
    stale = session.scalars(
        select(PendingWithdrawal)
        .where(
            PendingWithdrawal.status == WithdrawalStatus.pending,
            PendingWithdrawal.created_at < cutoff,
        )
    ).all()

    refunded = []
    for w in stale:
        try:
            refund_pending_withdrawal(session, w.id)
            refunded.append(w)
        except Exception as e:
            session.rollback()
            logger.error(f"Failed to refund withdrawal {w.id}: {e}")

    return refunded

