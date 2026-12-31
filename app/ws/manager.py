from fastapi import WebSocket
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from app.models.terminal import TerminalType

@dataclass
class TerminalConnection:
    terminal_id: int
    websocket: WebSocket
    type: TerminalType
    pending_disconnect: bool = False
    in_transaction: bool = False
    claimed_by: str | None = None      # discord_id
    claimed_at: datetime | None = None  # for timeout checking
    claim_channel_id: int | None = None  # where to post deposit confirmation
    stock: dict[int, int] = field(default_factory=dict)  # shops only: items in storage by listing ID
    stack_sizes: dict[int, int] = field(default_factory=dict)  # shops only: how many fit in a slot, by listing ID
    free_slots: int | None = None  # in the output barrel. None until reported, and older programs never do

class TerminalConnectionManager:
    def __init__(self):
        self.connections: dict[int, TerminalConnection] = {}
        # Discord messages to update once a deposit completes. Lost on restart, which is fine:
        # the player gets a DM instead.
        self.deposit_messages: dict[int, object] = {}

    async def connect(self, terminal_id: int, websocket: WebSocket, type: TerminalType):
        await websocket.accept()
        self.connections[terminal_id] = TerminalConnection(
            terminal_id=terminal_id,
            websocket=websocket,
            type=type,
        )

    def disconnect(self, terminal_id: int, websocket: WebSocket | None = None):
        """Pass websocket to leave a newer connection from the same terminal alone."""
        conn = self.connections.get(terminal_id)
        if conn and (websocket is None or conn.websocket is websocket):
            del self.connections[terminal_id]

    def is_connected(self, terminal_id: int) -> bool:
        return terminal_id in self.connections

    async def send(self, terminal_id: int, data: dict):
        conn = self.connections.get(terminal_id)
        if not conn:
            raise RuntimeError(f"Terminal {terminal_id} is not connected")
        await conn.websocket.send_json(data)

    async def disconnect_after_transaction(self, terminal_id: int):
        conn = self.connections.get(terminal_id)
        if not conn:
            return
        if conn.in_transaction:
            conn.pending_disconnect = True
        else:
            await conn.websocket.send_json({
                "type": "disconnect",
                "reason": "token_regenerated"
            })
            await conn.websocket.close()
            self.disconnect(terminal_id)

    async def finish_transaction(self, terminal_id: int):
        """If the token was regenerated while the transaction was in flight, disconnects now."""
        conn = self.connections.get(terminal_id)
        if not conn:
            return
        conn.in_transaction = False
        if conn.pending_disconnect:
            await self.disconnect_after_transaction(terminal_id)

    def claim(self, terminal_id: int, discord_id: str, channel_id: int) -> bool:
        conn = self.connections.get(terminal_id)
        if not conn:
            return False
        if conn.claimed_by and conn.claimed_at:
            if datetime.now(timezone.utc) - conn.claimed_at < timedelta(minutes=2):
                if conn.claimed_by != discord_id:
                    return False
        conn.claimed_by      = discord_id
        conn.claimed_at      = datetime.now(timezone.utc)
        conn.claim_channel_id = channel_id
        return True

    def release_claim(self, terminal_id: int, discord_id: str | None = None):
        """Pass discord_id to only release if the claimant matches. Pass None to force release."""
        conn = self.connections.get(terminal_id)
        if not conn:
            return
        if discord_id is None or conn.claimed_by == discord_id:
            conn.claimed_by       = None
            conn.claimed_at       = None
            conn.claim_channel_id = None

    def get_claimant(self, terminal_id: int) -> str | None:
        conn = self.connections.get(terminal_id)
        if not conn:
            return None
        if conn.claimed_by and conn.claimed_at:
            if datetime.now(timezone.utc) - conn.claimed_at < timedelta(minutes=2):
                return conn.claimed_by
        return None

manager = TerminalConnectionManager()