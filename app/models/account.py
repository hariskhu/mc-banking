from sqlalchemy import CheckConstraint, Numeric, ForeignKey, DateTime, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from decimal import Decimal

class Account(Base):
    """Belongs to exactly one player or one guild."""
    __tablename__ = "accounts"

    __table_args__ = (
        CheckConstraint("(player_id IS NULL) <> (guild_id IS NULL)", name="ck_account_one_owner"),
    )

    id:          Mapped[int]         = mapped_column(primary_key=True)
    player_id:   Mapped[int | None]  = mapped_column(ForeignKey("players.id"), unique=True, nullable=True)
    guild_id:    Mapped[int | None]  = mapped_column(ForeignKey("guilds.id"), unique=True, nullable=True)
    balance:     Mapped[Decimal]     = mapped_column(Numeric(18, 2), default=0, nullable=False)
    created_at:  Mapped[DateTime]    = mapped_column(DateTime, server_default=func.now())
