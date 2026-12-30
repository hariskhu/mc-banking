import enum
from decimal import Decimal
from sqlalchemy import String, ForeignKey, DateTime, Enum, func, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base

class WithdrawalStatus(enum.Enum):
    pending   = "pending"
    confirmed = "confirmed"
    failed    = "failed"

class PendingWithdrawal(Base):
    __tablename__ = "pending_withdrawals"

    id:           Mapped[int]              = mapped_column(primary_key=True)
    discord_id:   Mapped[str]              = mapped_column(String(32), nullable=False)
    terminal_id:  Mapped[int]              = mapped_column(ForeignKey("terminals.id"), nullable=False)
    order_id:     Mapped[int | None]       = mapped_column(ForeignKey("purchase_orders.id"), nullable=True)  # set when collecting an order
    items:        Mapped[str]              = mapped_column(Text, nullable=False)  # JSON list of {mc_id, quantity, cost}
    cost:         Mapped[Decimal]          = mapped_column(Numeric(18, 2), nullable=False)  # what the player paid
    status:       Mapped[WithdrawalStatus] = mapped_column(Enum(WithdrawalStatus), default=WithdrawalStatus.pending, nullable=False)
    created_at:   Mapped[DateTime]         = mapped_column(DateTime, server_default=func.now())
    confirmed_at: Mapped[DateTime | None]  = mapped_column(DateTime, nullable=True)