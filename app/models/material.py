from sqlalchemy import String, Numeric
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base
from decimal import Decimal

class Material(Base):
    """Supplies count base units: nuggets, or single diamonds. Prices are per ingot (or diamond),
    because a nugget of a $1 ingot can't be priced in cents."""
    __tablename__ = "materials"

    id:              Mapped[int]     = mapped_column(primary_key=True)
    name:            Mapped[str]     = mapped_column(String(64), unique=True, nullable=False)
    mc_id:           Mapped[str]     = mapped_column(String(128), unique=True, nullable=False)  # the base unit, e.g. "minecraft:iron_nugget"
    units_per_ingot: Mapped[int]     = mapped_column(nullable=False)  # 9, or 1 for diamonds
    base_price:      Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)  # dollars per ingot at ideal supply
    ideal_supply:    Mapped[int]     = mapped_column(nullable=False)
    current_supply:  Mapped[int]     = mapped_column(default=0, nullable=False)
    elasticity:      Mapped[Decimal] = mapped_column(Numeric(6, 4), nullable=False)  # 0 means the price never moves
