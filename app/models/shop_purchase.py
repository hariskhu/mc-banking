import enum
from decimal import Decimal
from sqlalchemy import String, ForeignKey, DateTime, Enum, Numeric, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base

class PurchaseStatus(enum.Enum):
    pending   = "pending"    # the buyer's money is held
    completed = "completed"  # the guild was paid for at least part of it
    refunded  = "refunded"

class ShopPurchase(Base):
    """Copies what was bought, so changing or removing a listing can't affect a sale in progress."""
    __tablename__ = "shop_purchases"

    id:          Mapped[int]             = mapped_column(primary_key=True)
    discord_id:  Mapped[str]             = mapped_column(String(32), nullable=False)
    terminal_id: Mapped[int]             = mapped_column(ForeignKey("terminals.id"), nullable=False)
    item_name:   Mapped[str]             = mapped_column(String(128), nullable=False)
    quantity:    Mapped[int]             = mapped_column(nullable=False)
    price:       Mapped[Decimal]         = mapped_column(Numeric(18, 2), nullable=False)  # for all of it
    status:      Mapped[PurchaseStatus]  = mapped_column(Enum(PurchaseStatus), default=PurchaseStatus.pending, nullable=False)
    created_at:  Mapped[DateTime]        = mapped_column(DateTime, server_default=func.now())
