from sqlalchemy import Boolean, String, ForeignKey, DateTime, Enum, Numeric, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from decimal import Decimal
import enum

class OrderStatus(enum.Enum):
    open       = "open"        # waiting for the price, stock or the player's balance
    ready      = "ready"       # paid for and set aside, waiting to be collected
    collecting = "collecting"  # a terminal is dispensing it
    collected  = "collected"
    cancelled  = "cancelled"

class PurchaseOrder(Base):
    """Buys a material once it costs no more than max_total. Lower IDs are first in line."""
    __tablename__ = "purchase_orders"

    id:             Mapped[int]             = mapped_column(primary_key=True)
    discord_id:     Mapped[str]             = mapped_column(String(32), nullable=False, index=True)
    mc_id:          Mapped[str]             = mapped_column(ForeignKey("materials.mc_id"), nullable=False)
    quantity:       Mapped[int]             = mapped_column(nullable=False)  # base units
    max_total:      Mapped[Decimal]         = mapped_column(Numeric(18, 2), nullable=False)
    status:         Mapped[OrderStatus]     = mapped_column(Enum(OrderStatus), default=OrderStatus.open, nullable=False, index=True)
    cost:           Mapped[Decimal | None]  = mapped_column(Numeric(18, 2), nullable=True)  # what it filled at
    uncollected:    Mapped[int]             = mapped_column(default=0, nullable=False)  # set aside in the vault, base units
    short_notified: Mapped[bool]            = mapped_column(Boolean, default=False, nullable=False)  # told they can't afford it
    created_at:     Mapped[DateTime]        = mapped_column(DateTime, server_default=func.now())
    closed_at:      Mapped[DateTime | None] = mapped_column(DateTime, nullable=True)
