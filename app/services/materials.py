from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from sqlalchemy.orm import Session
from sqlalchemy import select
from app.models.account import Account
from app.models.material import Material
from app.models.transaction import Transaction, TransactionType
from app.services.banking import _get_player_account
from app.services.guild import find_guild
import math

CENT = Decimal("0.01")
PRICE_CAP_MULTIPLIER = 2  # prices stop rising at this many times the base price
ELASTICITY = Decimal("0.35")

# A full 3x3x9 Create vault has 1,620 slots, each holding 576 ingots (or diamonds) stored as blocks
VAULT_SLOTS     = 1_620
INGOTS_PER_SLOT = 576

# Diamonds are the unit of account, since they can't be farmed: always $40, so their elasticity is 0
# and their ideal supply is only a reserve goal. The rest are worth $0 once they fill their slots, so
# there's a limit to what a farm can earn. The remaining 567 slots are for diamonds.
MATERIALS = [
    # name, base unit, units per ingot, price per ingot, ideal supply in ingots, elasticity, vault slots
    ("Iron",    "minecraft:iron_nugget", 9, Decimal("0.25"),  16_000, ELASTICITY,   324),
    ("Copper",  "create:copper_nugget",  9, Decimal("0.20"),  16_000, ELASTICITY,   324),
    ("Zinc",    "create:zinc_nugget",    9, Decimal("0.50"),   8_000, ELASTICITY,   324),
    ("Gold",    "minecraft:gold_nugget", 9, Decimal("2.00"),   2_000, ELASTICITY,   81),
    ("Diamond", "minecraft:diamond",     1, Decimal("40.00"),    400, Decimal("0"), None),
]

# In base units. Kept out of the database, whose existing tables can't gain columns.
FULL_SUPPLY = {
    mc_id: slots * INGOTS_PER_SLOT * units
    for _, mc_id, units, _, _, _, slots in MATERIALS if slots
}


def seed_materials(session: Session):
    """Creates missing materials and applies the settings above to existing ones, keeping supplies."""
    for name, mc_id, units, price, ideal, elasticity, _ in MATERIALS:
        material = session.scalar(select(Material).where(Material.mc_id == mc_id))
        if not material:
            material = Material(mc_id=mc_id, current_supply=0)
            session.add(material)
        material.name            = name
        material.units_per_ingot = units
        material.base_price      = price
        material.ideal_supply    = ideal * units
        material.elasticity      = elasticity
    session.commit()


def get_material(session: Session, mc_id: str) -> Material:
    material = session.scalar(select(Material).where(Material.mc_id == mc_id))
    if not material:
        raise ValueError(f"Unknown material: {mc_id}")
    return material


def format_amount(units: int, units_per_ingot: int) -> str:
    """Base units as players see them, e.g. "12 ingots, 3 nuggets", or a plain count for diamonds."""
    if units_per_ingot == 1:
        return f"{units:,}"
    ingots, nuggets = divmod(units, units_per_ingot)
    parts = []
    if ingots or not nuggets:
        parts.append(f"{ingots:,} ingot{'' if ingots == 1 else 's'}")
    if nuggets:
        parts.append(f"{nuggets} nugget{'' if nuggets == 1 else 's'}")
    return ", ".join(parts)


# ── Pricing ───────────────────────────────────────────────────────────────────

def _cap_supply(material: Material) -> float:
    """The supply at or below which the price is capped."""
    return material.ideal_supply / PRICE_CAP_MULTIPLIER ** (1 / float(material.elasticity))


def _room_left(material: Material, supply: float) -> float:
    """The share of the room above the ideal supply that's still free, from 1 down to 0."""
    full = FULL_SUPPLY[material.mc_id]
    return max(full - supply, 0) / (full - material.ideal_supply)


def is_full(material: Material) -> bool:
    """Whether the vault has as much as it wants, so more is worth nothing."""
    return material.elasticity != 0 and material.current_supply >= FULL_SUPPLY[material.mc_id]


def spot_price(material: Material) -> Decimal:
    """Dollars per ingot (or diamond) at the current supply."""
    if material.elasticity == 0:
        return material.base_price
    supply, ideal = material.current_supply, material.ideal_supply
    if supply > ideal:
        ratio = _room_left(material, supply) ** 2
    else:
        ratio = (ideal / max(supply, _cap_supply(material))) ** float(material.elasticity)
    return (material.base_price * Decimal(str(ratio))).quantize(Decimal("0.0001"), ROUND_HALF_UP)


def _value_between(material: Material, low: int, high: int) -> Decimal:
    """What the units between two supply levels are worth: the price curve integrated over them."""
    unit_price = material.base_price / material.units_per_ingot
    if material.elasticity == 0:
        return unit_price * (high - low)

    e     = float(material.elasticity)
    ideal = float(material.ideal_supply)
    cap   = _cap_supply(material)

    # In units at the base price: a flat part where the price is capped, the curve up to the ideal
    # supply, then the fall to nothing when the vault is full
    capped = PRICE_CAP_MULTIPLIER * (min(high, cap) - min(low, cap))
    start, end = min(max(low, cap), ideal), min(max(high, cap), ideal)
    if abs(e - 1) < 1e-9:
        curved = ideal * math.log(end / start)
    else:
        curved = ideal ** e / (1 - e) * (end ** (1 - e) - start ** (1 - e))
    room    = FULL_SUPPLY[material.mc_id] - ideal
    falling = room / 3 * (_room_left(material, max(low, ideal)) ** 3 - _room_left(material, max(high, ideal)) ** 3)
    return unit_price * Decimal(str(capped + curved + falling))


def _deposit_value(material: Material, quantity: int) -> Decimal:
    supply = material.current_supply
    value  = _value_between(material, supply, supply + quantity)
    # The first rounding removes floating point noise. The second favours the bank, so nobody can
    # profit from splitting up trades.
    return value.quantize(Decimal("0.000001"), ROUND_HALF_UP).quantize(CENT, ROUND_FLOOR)


def _withdrawal_cost(material: Material, quantity: int) -> Decimal:
    supply = material.current_supply
    if supply < quantity:
        raise ValueError(
            f"Insufficient vault supply of {material.name} "
            f"(have {format_amount(supply, material.units_per_ingot)}, "
            f"need {format_amount(quantity, material.units_per_ingot)})"
        )
    value = _value_between(material, supply - quantity, supply)
    return value.quantize(Decimal("0.000001"), ROUND_HALF_UP).quantize(CENT, ROUND_CEILING)


def quote_deposit(session: Session, mc_id: str, quantity: int) -> Decimal:
    """What depositing this much would pay right now."""
    return _deposit_value(get_material(session, mc_id), quantity)


def quote_withdrawal(session: Session, mc_id: str, quantity: int) -> Decimal:
    """What withdrawing this much would cost right now. Raises if the vault doesn't hold it."""
    return _withdrawal_cost(get_material(session, mc_id), quantity)


# ── Deposits and withdrawals ──────────────────────────────────────────────────

def _lock_materials(session: Session, items: list[dict]) -> dict[str, Material]:
    """Always locks in the same order, so two trades can't each wait on the other."""
    wanted = {item["mc_id"] for item in items if int(item["quantity"]) > 0}
    materials = {
        m.mc_id: m for m in session.scalars(
            select(Material).where(Material.mc_id.in_(wanted)).order_by(Material.id)
            .with_for_update().execution_options(populate_existing=True)
        )
    }
    for mc_id in wanted - materials.keys():
        raise ValueError(f"Unknown material: {mc_id}")
    return materials


def process_deposit(session: Session, discord_id: str, items: list[dict]) -> dict:
    result = credit_deposit(session, discord_id, items)
    session.commit()
    return result


def _get_deposit_account(session: Session, discord_id: str) -> tuple[Account, str | None]:
    """Where a player's deposits go: their guild's treasury, or their own account. Locked.

    Also returns the guild's name.
    """
    if guild := find_guild(session, discord_id):
        name = guild.name
        treasury = session.scalar(select(Account).where(Account.guild_id == guild.id).with_for_update())
        if treasury:  # gone if the guild was disbanded while waiting for the lock
            return treasury, name
    return _get_player_account(session, discord_id), None


def credit_deposit(session: Session, discord_id: str, items: list[dict]) -> dict:
    """Pays the player's guild if they're in one, otherwise the player.

    Doesn't commit, so callers can record something else in the same transaction.
    """
    account, guild_name = _get_deposit_account(session, discord_id)
    materials = _lock_materials(session, items)
    breakdown = []

    for item in items:
        quantity = int(item["quantity"])
        if quantity <= 0:
            continue
        material = materials[item["mc_id"]]
        value    = _deposit_value(material, quantity)
        material.current_supply += quantity
        breakdown.append(_breakdown_row(material, quantity, value=value))

    total = sum((b["value"] for b in breakdown), Decimal("0"))
    account.balance += total
    session.add(Transaction(
        from_account=None,
        to_account=account.id,
        amount=total,
        type=TransactionType.deposit,
        note=f"Material deposit: {_describe(breakdown)}",
    ))
    return {"total": total, "breakdown": breakdown, "guild": guild_name}


def process_withdrawal(session: Session, discord_id: str, items: list[dict]) -> dict:
    result = charge_withdrawal(session, discord_id, items)
    session.commit()
    return result


def charge_withdrawal(session: Session, discord_id: str, items: list[dict]) -> dict:
    """Doesn't commit, so callers can record something else in the same transaction."""
    # The savepoint undoes everything if any item can't be withdrawn or paid for
    with session.begin_nested():
        return _charge(session, discord_id, items)


def _charge(session: Session, discord_id: str, items: list[dict]) -> dict:
    if any(int(item["quantity"]) <= 0 for item in items):
        raise ValueError("Quantity must be positive")

    account   = _get_player_account(session, discord_id)
    materials = _lock_materials(session, items)
    breakdown = []

    for item in items:
        quantity = int(item["quantity"])
        material = materials[item["mc_id"]]
        cost     = _withdrawal_cost(material, quantity)
        material.current_supply -= quantity
        breakdown.append(_breakdown_row(material, quantity, cost=cost))

    total_cost = sum((b["cost"] for b in breakdown), Decimal("0"))
    if account.balance < total_cost:
        raise ValueError(f"Insufficient funds. Costs ${total_cost:,.2f}, balance is ${account.balance:,.2f}")

    account.balance -= total_cost
    session.add(Transaction(
        from_account=account.id,
        to_account=None,
        amount=total_cost,
        type=TransactionType.withdrawal,
        note=f"Material withdrawal: {_describe(breakdown)}",
    ))
    return {"total_cost": total_cost, "breakdown": breakdown}


def _breakdown_row(material: Material, quantity: int, **amount) -> dict:
    return {
        "material": material.name,
        "quantity": quantity,
        "units_per_ingot": material.units_per_ingot,
        "new_supply": material.current_supply,
        "spot_price": spot_price(material),
        **amount,
    }


def _describe(breakdown: list[dict]) -> str:
    text = "; ".join(f"{b['material']} {format_amount(b['quantity'], b['units_per_ingot'])}" for b in breakdown)
    return text[:200]


def get_all_spot_prices(session: Session) -> list[dict]:
    """Prices are per ingot (or diamond), supplies are in base units."""
    return [
        {
            "name": m.name,
            "mc_id": m.mc_id,
            "units_per_ingot": m.units_per_ingot,
            "spot_price": spot_price(m),
            "base_price": m.base_price,
            "current_supply": m.current_supply,
            "ideal_supply": m.ideal_supply,
            "fixed_price": m.elasticity == 0,
        }
        for m in session.scalars(select(Material).order_by(Material.id))
    ]
