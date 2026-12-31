"""Purchase orders: buy a material automatically once it's cheap enough."""
import json
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from sqlalchemy.orm import Session
from sqlalchemy import func, select
from app.models.material import Material
from app.models.pending_withdrawal import PendingWithdrawal, WithdrawalStatus
from app.models.purchase_order import OrderStatus, PurchaseOrder
from app.services.banking import _get_player_account
from app.services.materials import (
    CENT,
    _lock_materials,
    _withdrawal_cost,
    charge_withdrawal,
    format_amount,
    get_material,
)
from app.services.terminals import (
    BARREL_SLOTS,
    check_barrel_space,
    check_bank_terminal,
    refund_pending_withdrawal,
    send_dispense,
    slots_needed_for_withdrawal,
)

# A player can have one order that's in any of these states
UNFINISHED = [OrderStatus.open, OrderStatus.ready, OrderStatus.collecting]


@dataclass
class OrderEvent:
    """Something the player should be told about."""
    order_id: int
    discord_id: str
    filled: bool  # False: it could have filled, but they can't afford it
    description: str
    cost: Decimal


def _describe(order: PurchaseOrder, material: Material, units: int | None = None) -> str:
    amount = format_amount(order.quantity if units is None else units, material.units_per_ingot)
    return f"{material.name} ({amount})"


def _unfinished_order(session: Session, discord_id: str) -> PurchaseOrder | None:
    """Locked."""
    return session.scalar(
        select(PurchaseOrder)
        .where(PurchaseOrder.discord_id == discord_id, PurchaseOrder.status.in_(UNFINISHED))
        .with_for_update()
    )


def place_order(session: Session, discord_id: str, mc_id: str, quantity: int, max_total: Decimal) -> int:
    """Quantity is in base units. Takes no money until the order fills."""
    if quantity <= 0:
        raise ValueError("Quantity must be positive")
    if max_total <= 0:
        raise ValueError("Maximum price must be positive")

    _get_player_account(session, discord_id)  # must be registered; also stops simultaneous orders
    material = get_material(session, mc_id)

    if slots_needed_for_withdrawal(mc_id, quantity) > BARREL_SLOTS:
        raise ValueError("That's more than fits in a terminal's barrel. Split it into smaller orders.")

    if material.elasticity == 0:
        cost = (material.base_price * quantity / material.units_per_ingot).quantize(CENT, ROUND_CEILING)
        if max_total < cost:
            raise ValueError(
                f"{material.name} always costs ${material.base_price:,.2f}, so this order would never fill. "
                f"It needs a maximum of at least ${cost:,.2f}."
            )

    if existing := _unfinished_order(session, discord_id):
        raise ValueError(
            "You already have an open order. Wait for it to fill, or use `/cancel_order` first."
            if existing.status == OrderStatus.open
            else "Your last order is still waiting for you. Use `/collect` before placing another."
        )

    order = PurchaseOrder(discord_id=discord_id, mc_id=mc_id, quantity=quantity, max_total=max_total)
    session.add(order)
    session.commit()
    return order.id


def cancel_order(session: Session, discord_id: str) -> int:
    """Returns the cancelled order's ID."""
    order = _unfinished_order(session, discord_id)
    if not order:
        raise ValueError("You have no open order")
    if order.status != OrderStatus.open:
        raise ValueError("Your order has already filled. Use `/collect` to pick it up.")
    order.status    = OrderStatus.cancelled
    order.closed_at = func.now()
    session.commit()
    return order.id


def fill_open_orders(session: Session) -> list[OrderEvent]:
    """Fills every order that can be, oldest first.

    One pass is enough: filling an order only lowers supply, raises the price and spends money,
    so it can't make an order that was already passed over fillable.
    """
    order_ids = session.scalars(
        select(PurchaseOrder.id).where(PurchaseOrder.status == OrderStatus.open).order_by(PurchaseOrder.id)
    ).all()
    events = []
    for order_id in order_ids:
        event = _try_to_fill(session, order_id)
        session.commit()  # also releases the locks
        if event:
            events.append(event)
    return events


def _try_to_fill(session: Session, order_id: int) -> OrderEvent | None:
    order = session.get(PurchaseOrder, order_id, with_for_update=True)
    if not order or order.status != OrderStatus.open:
        return None

    items    = [{"mc_id": order.mc_id, "quantity": order.quantity}]
    account  = _get_player_account(session, order.discord_id)
    material = _lock_materials(session, items)[order.mc_id]

    if material.current_supply < order.quantity:
        return None
    cost = _withdrawal_cost(material, order.quantity)
    if cost > order.max_total:
        return None

    if account.balance < cost:
        if order.short_notified:
            return None
        order.short_notified = True
        return OrderEvent(order.id, order.discord_id, False, _describe(order, material), cost)

    charge_withdrawal(session, order.discord_id, items)
    order.status      = OrderStatus.ready
    order.cost        = cost
    order.uncollected = order.quantity
    return OrderEvent(order.id, order.discord_id, True, _describe(order, material), cost)


def get_order(session: Session, discord_id: str) -> dict | None:
    """The player's unfinished order, with what it's waiting for."""
    row = session.execute(
        select(PurchaseOrder, Material)
        .join(Material, Material.mc_id == PurchaseOrder.mc_id)
        .where(PurchaseOrder.discord_id == discord_id, PurchaseOrder.status.in_(UNFINISHED))
    ).first()
    if not row:
        return None

    order, material = row
    if order.status == OrderStatus.open:
        description = _describe(order, material)
        ahead = session.scalar(
            select(func.count()).select_from(PurchaseOrder).where(
                PurchaseOrder.mc_id == order.mc_id,
                PurchaseOrder.status == OrderStatus.open,
                PurchaseOrder.id < order.id,
            )
        )
        if material.current_supply < order.quantity:
            waiting_for = "stock"
        elif (cost := _withdrawal_cost(material, order.quantity)) > order.max_total:
            waiting_for = f"price (now ${cost:,.2f})"
        else:
            waiting_for = f"your balance to reach ${cost:,.2f}"
    else:
        description, ahead, waiting_for = _describe(order, material, order.uncollected), 0, None
    return {
        "id": order.id,
        "status": order.status,
        "description": description,
        "max_total": order.max_total,
        "cost": order.cost,
        "ahead": ahead,
        "waiting_for": waiting_for,
    }


async def collect_order(session: Session, discord_id: str, terminal_id: int) -> str:
    """Dispenses the player's filled order. Returns its description."""
    check_bank_terminal(session, terminal_id)

    order = _unfinished_order(session, discord_id)
    if not order:
        raise ValueError("You have no order to collect")
    if order.status == OrderStatus.open:
        raise ValueError("Your order hasn't filled yet. See `/orders`.")
    if order.status == OrderStatus.collecting:
        raise ValueError("Your order is already being dispensed")

    check_barrel_space(terminal_id, [{"mc_id": order.mc_id, "quantity": order.uncollected}])

    description = _describe(order, get_material(session, order.mc_id), order.uncollected)
    order.status = OrderStatus.collecting
    withdrawal = PendingWithdrawal(
        discord_id=discord_id,
        terminal_id=terminal_id,
        order_id=order.id,
        items=json.dumps([{"mc_id": order.mc_id, "quantity": order.uncollected, "cost": "0"}]),
        cost=Decimal("0"),  # paid when the order filled
        status=WithdrawalStatus.pending,
    )
    session.add(withdrawal)
    session.commit()

    try:
        await send_dispense(withdrawal)
    except Exception as e:
        refund_pending_withdrawal(session, withdrawal.id)  # makes the order collectable again
        raise ValueError("The terminal went offline. Your order is still ready to collect.") from e
    return description


def get_reserved(session: Session) -> dict[str, int]:
    """Base units in the vault that belong to filled orders, by material."""
    rows = session.execute(
        select(PurchaseOrder.mc_id, func.sum(PurchaseOrder.uncollected))
        .where(PurchaseOrder.status.in_([OrderStatus.ready, OrderStatus.collecting]))
        .group_by(PurchaseOrder.mc_id)
    )
    return {mc_id: int(units) for mc_id, units in rows}
