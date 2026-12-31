from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import Boolean, DateTime, ForeignKey, Numeric
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base

DEFAULT_SALARY = Decimal("5.00")

def payday_hour(now: datetime | None = None) -> datetime:
    """The start of the hour, in UTC."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0, tzinfo=None)

class GuildPayroll(Base):
    """What a guild pays each member every hour. Separate from guilds because create_all can add a
    table to the live database, but not a column."""
    __tablename__ = "guild_payroll"

    guild_id:        Mapped[int]      = mapped_column(ForeignKey("guilds.id"), primary_key=True)
    hourly_salary:   Mapped[Decimal]  = mapped_column(Numeric(18, 2), nullable=False)
    last_payday:     Mapped[datetime] = mapped_column(DateTime, nullable=False)  # the hour last handled, in UTC
    missed_notified: Mapped[bool]     = mapped_column(Boolean, default=False, nullable=False)  # told that paydays are being missed
