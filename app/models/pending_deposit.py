from sqlalchemy import String, ForeignKey, DateTime, Enum, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
import enum

class DepositStatus(enum.Enum):
    pending   = "pending"    # terminal told to collect the items, nothing credited yet
    completed = "completed"
    failed    = "failed"     # nothing was collected

class PendingDeposit(Base):
    """A deposit the player confirmed. Credited once, when the terminal reports what it collected."""
    __tablename__ = "pending_deposits"

    id:           Mapped[int]             = mapped_column(primary_key=True)
    discord_id:   Mapped[str]             = mapped_column(String(32), nullable=False)
    terminal_id:  Mapped[int]             = mapped_column(ForeignKey("terminals.id"), nullable=False)
    status:       Mapped[DepositStatus]   = mapped_column(Enum(DepositStatus), default=DepositStatus.pending, nullable=False)
    created_at:   Mapped[DateTime]        = mapped_column(DateTime, server_default=func.now())
