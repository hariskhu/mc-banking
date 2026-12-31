"""Guild shops: listings, purchases and item search.

Guilds run their own shop computers, so nothing a shop says is trusted with money. Prices come from
the database, and a shop can only release or refund what a buyer already paid.
"""
import logging
import math
import re
from datetime import timedelta
from decimal import Decimal, ROUND_DOWN
from sqlalchemy.orm import Session
from sqlalchemy import func, select
from app.models.account import Account
from app.models.guild import GuildRole
from app.models.shop_purchase import PurchaseStatus, ShopPurchase
from app.models.terminal import ShopListing, Terminal, TerminalType
from app.models.transaction import Transaction, TransactionType
from app.services.banking import _get_player_account, clean_note
from app.services.guild import get_guild, get_member_role
from app.services.terminals import (
    BARREL_SLOTS,
    AlreadySettled,
    _get_terminal,
    add_shop_listing,
    check_free_slots,
    create_terminal,
    get_shop_listings,
    record_free_slots,
    remove_shop_listing,
)
from app.ws.manager import manager

logger = logging.getLogger(__name__)

CENT         = Decimal("0.01")
MAX_PRICE    = Decimal("1000000000")
MAX_LISTINGS = 30                 # per shop
MAX_ITEMS    = BARREL_SLOTS * 64  # per purchase
ITEM_ID      = re.compile(r"[a-z0-9_.-]+:[a-z0-9_./-]+")


def clean_item_id(item_id: str) -> str:
    item_id = item_id.strip().lower()
    if ":" not in item_id:
        item_id = f"minecraft:{item_id}"
    if len(item_id) > 128 or not ITEM_ID.fullmatch(item_id):
        raise ValueError("That isn't a valid item ID. It should look like `minecraft:oak_log`.")
    return item_id


# ── Managing shops ────────────────────────────────────────────────────────────

def _managed_guild_id(session: Session, discord_id: str) -> int:
    if get_member_role(session, discord_id) not in (GuildRole.officer, GuildRole.captain):
        raise PermissionError("Only officers and captains can manage guild shops")
    return get_guild(session, discord_id).id


def _get_managed_shop(session: Session, discord_id: str, terminal_id: int) -> Terminal:
    guild_id = _managed_guild_id(session, discord_id)
    terminal = _get_terminal(session, terminal_id)
    if terminal.type != TerminalType.shop or terminal.guild_id != guild_id:
        raise ValueError("That isn't one of your guild's shops")
    return terminal


def create_shop(session: Session, discord_id: str, name: str, location: str) -> Terminal:
    guild_id = _managed_guild_id(session, discord_id)
    name, location = name.strip(), location.strip()
    if not 0 < len(name) <= 30:
        raise ValueError("Shop name must be 1 to 30 characters")
    if not 0 < len(location) <= 100:
        raise ValueError("Location must be 1 to 100 characters")
    return create_terminal(session, name, TerminalType.shop, guild_id=guild_id, location=location)


def add_listing(
    session: Session, discord_id: str, terminal_id: int, item_id: str, quantity: int, price: Decimal
) -> ShopListing:
    """Sells `quantity` of an item at a time, for `price` altogether."""
    _get_managed_shop(session, discord_id, terminal_id)
    item_id = clean_item_id(item_id)
    if not 0 < quantity <= MAX_ITEMS:
        raise ValueError(f"Quantity must be 1 to {MAX_ITEMS:,}")
    if not CENT <= price <= MAX_PRICE:
        raise ValueError(f"Price must be $0.01 to ${MAX_PRICE:,}")
    if len(get_shop_listings(session, terminal_id)) >= MAX_LISTINGS:
        raise ValueError(f"A shop can have at most {MAX_LISTINGS} listings")
    return add_shop_listing(session, terminal_id, item_id, quantity, price.quantize(CENT))


def remove_listing(session: Session, discord_id: str, listing_id: int) -> int:
    """Returns the ID of the shop it was in."""
    listing = session.get(ShopListing, listing_id)
    if not listing:
        raise ValueError("Listing not found")
    terminal_id = listing.terminal_id
    _get_managed_shop(session, discord_id, terminal_id)
    remove_shop_listing(session, listing_id)
    return terminal_id


async def send_listings(session: Session, terminal_id: int):
    """Tells a shop what it sells. Shops also ask for this whenever they connect."""
    if not manager.is_connected(terminal_id):
        return
    listings = []
    for listing in sorted(get_shop_listings(session, terminal_id), key=lambda l: l.id):
        entry = {
            "id": listing.id,
            "item_name": listing.item_name,
            "quantity": listing.quantity,
            "price": f"{listing.price:,.2f}",
        }
        if listing.nbt:
            entry["nbt"] = listing.nbt
        listings.append(entry)
    try:
        await manager.send(terminal_id, {
            "type": "listings",
            "payload": {"name": _get_terminal(session, terminal_id).name, "listings": listings},
        })
    except Exception as e:
        logger.warning(f"Could not send listings to shop {terminal_id}: {e}")


def record_stock(terminal_id: int, stock: list[dict], free_slots: int | None = None):
    """Kept in memory only. It disappears with the connection, and shops resend it when they reconnect."""
    if conn := manager.connections.get(terminal_id):
        conn.stock = {int(s["listing_id"]): max(int(s["count"]), 0) for s in stock[:MAX_LISTINGS]}
        conn.stack_sizes = {int(s["listing_id"]): max(int(s.get("stack_size", 64)), 1) for s in stock[:MAX_LISTINGS]}
        if free_slots is not None:
            record_free_slots(terminal_id, free_slots)


def _stock_of(listing: ShopListing) -> int | None:
    """None if the shop is offline or hasn't counted it yet."""
    conn = manager.connections.get(listing.terminal_id)
    return conn.stock.get(listing.id) if conn else None


def find_item(session: Session, search: str, limit: int = 10) -> list[dict]:
    """Listings whose item ID contains the search. What can be bought now is first, then cheapest per item."""
    search = re.sub(r"\s+", "_", search.strip().lower())
    if not search:
        raise ValueError("Enter an item to search for")
    rows = session.execute(
        select(ShopListing, Terminal)
        .join(Terminal, Terminal.id == ShopListing.terminal_id)
        .where(
            ShopListing.item_name.contains(search, autoescape=True),
            ShopListing.active == True,
            Terminal.active == True,
        )
    ).all()
    results = [
        {
            "listing_id": listing.id,
            "item_name": listing.item_name,
            "quantity": listing.quantity,
            "price": listing.price,
            "stock": _stock_of(listing),
            "shop": terminal.name,
            "terminal_id": terminal.id,
            "location": terminal.location,
        }
        for listing, terminal in rows
    ]
    results.sort(key=lambda r: (
        (r["stock"] or 0) < r["quantity"], r["price"] / r["quantity"], r["listing_id"]
    ))
    return results[:limit]


# ── Purchases ─────────────────────────────────────────────────────────────────

async def buy(session: Session, discord_id: str, listing_id: int, bundles: int = 1) -> dict:
    """Holds the buyer's money and tells the shop to dispense. settle_purchase decides where it goes."""
    listing = session.get(ShopListing, listing_id)
    if not listing or not listing.active:
        raise ValueError("Listing not found")
    terminal    = _get_terminal(session, listing.terminal_id)
    terminal_id = terminal.id
    if not terminal.active:
        raise ValueError("This shop is currently inactive")
    if not manager.is_connected(terminal_id):
        raise ValueError("This shop is not currently online")
    if manager.get_claimant(terminal_id) != discord_id:
        raise ValueError(f"You must claim this shop first with `/claim_terminal {terminal_id}`.")

    if bundles <= 0:
        raise ValueError("You must buy at least one")
    quantity = listing.quantity * bundles
    if quantity > MAX_ITEMS:
        raise ValueError(f"You can buy at most {MAX_ITEMS:,} items at a time")
    stock = _stock_of(listing)
    if stock is None:
        raise ValueError("The shop is still counting its stock. Try again in a moment.")
    if stock < quantity:
        raise ValueError(f"The shop only has {stock:,} in stock")
    stack_size = manager.connections[terminal_id].stack_sizes.get(listing_id, 64)
    check_free_slots(terminal_id, math.ceil(quantity / stack_size))

    price   = (listing.price * bundles).quantize(CENT)
    account = _get_player_account(session, discord_id)
    if account.balance < price:
        raise ValueError(f"Insufficient funds. That costs ${price:,.2f} and your balance is ${account.balance:,.2f}.")

    # The charge and its record are saved together, so a crash can't take money without a trace
    purchase = ShopPurchase(
        discord_id=discord_id,
        terminal_id=terminal_id,
        item_name=listing.item_name,
        quantity=quantity,
        price=price,
        status=PurchaseStatus.pending,
    )
    session.add(purchase)
    session.flush()
    account.balance -= price
    _log(session, purchase, terminal, "Held for", price, from_account=account.id)

    request = {"purchase_id": purchase.id, "item_name": listing.item_name, "quantity": quantity}
    if listing.nbt:
        request["nbt"] = listing.nbt
    result = {"id": purchase.id, "terminal_id": terminal_id, "item_name": listing.item_name,
              "quantity": quantity, "price": price}
    session.commit()

    try:
        manager.connections[terminal_id].in_transaction = True
        await manager.send(terminal_id, {"type": "dispense", "payload": request})
    except Exception as e:
        _settle(session, _get_pending_purchase(session, result["id"]), 0)
        raise ValueError("The shop went offline. Your money has been refunded.") from e
    return result


def _log(session: Session, purchase: ShopPurchase, terminal: Terminal, action: str, amount: Decimal, **accounts):
    session.add(Transaction(
        amount=amount,
        type=TransactionType.transfer,
        note=clean_note(f"{action} purchase #{purchase.id}: {purchase.quantity}x {purchase.item_name} at {terminal.name}"),
        **accounts,
    ))


def _get_pending_purchase(session: Session, purchase_id: int) -> ShopPurchase:
    """Locked, so the same money can't be paid out and refunded."""
    purchase = session.get(ShopPurchase, purchase_id, with_for_update=True, populate_existing=True)
    if not purchase:
        raise AlreadySettled("Purchase not found")
    if purchase.status != PurchaseStatus.pending:
        raise AlreadySettled(f"Purchase is already {purchase.status.value}")
    return purchase


def _settle(session: Session, purchase: ShopPurchase, dispensed: int) -> Decimal:
    """Pays the guild for what was dispensed and refunds the rest. Returns the refund."""
    dispensed = min(max(dispensed, 0), purchase.quantity)
    paid      = (purchase.price * dispensed / purchase.quantity).quantize(CENT, ROUND_DOWN)
    refund    = purchase.price - paid
    terminal  = _get_terminal(session, purchase.terminal_id)

    if refund:
        account = _get_player_account(session, purchase.discord_id)
        account.balance += refund
        _log(session, purchase, terminal, "Refund for", refund, to_account=account.id)
    if paid:
        treasury = session.scalar(
            select(Account).where(Account.guild_id == terminal.guild_id).with_for_update()
        )
        treasury.balance += paid
        _log(session, purchase, terminal, "Payment for", paid, to_account=treasury.id)

    purchase.status = PurchaseStatus.completed if paid else PurchaseStatus.refunded
    session.commit()
    return refund


def settle_purchase(session: Session, terminal_id: int, purchase_id: int, dispensed: int) -> dict:
    """Settles a purchase from what the shop says it dispensed. Raises AlreadySettled if already handled."""
    purchase = _get_pending_purchase(session, purchase_id)
    if purchase.terminal_id != terminal_id:
        raise AlreadySettled("Purchase belongs to another shop")
    refund = _settle(session, purchase, dispensed)
    return {"discord_id": purchase.discord_id, "refund": refund}


def refund_stale_purchases(session: Session, older_than_minutes: int = 10) -> list[dict]:
    """Refunds purchases whose shop never reported back."""
    cutoff = func.now() - timedelta(minutes=older_than_minutes)
    stale = session.scalars(
        select(ShopPurchase.id)
        .where(ShopPurchase.status == PurchaseStatus.pending, ShopPurchase.created_at < cutoff)
        .order_by(ShopPurchase.id)
    ).all()
    refunded = []
    for purchase_id in stale:
        try:
            purchase = _get_pending_purchase(session, purchase_id)
            refund   = _settle(session, purchase, 0)
            refunded.append({"id": purchase_id, "discord_id": purchase.discord_id, "refund": refund})
        except Exception as e:
            session.rollback()
            logger.error(f"Failed to refund purchase {purchase_id}: {e}")
    return refunded
