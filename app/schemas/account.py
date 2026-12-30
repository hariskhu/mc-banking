from pydantic import BaseModel, ConfigDict
from decimal import Decimal
from datetime import datetime

class AccountResponse(BaseModel):
    id: int
    player_id: int | None
    guild_id: int | None
    balance: Decimal
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)