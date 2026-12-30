"""Reports from bank terminals, through the same handler the WebSocket uses."""
import pytest

from app.routes import ws
from app.services.terminals import start_deposit
from app.ws.manager import manager
from bot.cogs.ui.terminal_views import DepositConfirmView
from scenarios import COPPER, as_items


@pytest.fixture
def dms(monkeypatch):
    sent = []

    async def notify(discord_id, text=None, embed=None):
        sent.append((discord_id, text or embed.title))

    monkeypatch.setattr(ws, "notify", notify)
    return sent


async def test_deposit_report_is_acknowledged_every_time_but_paid_once(bank, dms):
    alice, spawn = bank.player("alice"), bank.terminal(online=False)
    socket = bank.connect(spawn)
    deposit = bank.run(start_deposit, alice, spawn)
    report = {"type": "deposit_complete", "payload": {
        "key": "deposit:1", "deposit_id": deposit, "items": as_items([(COPPER, 300)]),
    }}
    await ws.handle_terminal_message(spawn, report)
    await ws.handle_terminal_message(spawn, report)

    assert bank.balance(alice) == 3
    assert [m["type"] for m in socket.sent] == ["ack", "ack"]
    assert socket.sent[0]["payload"] == {"key": "deposit:1", "total": "3.00"}
    assert dms == [(alice, "✅ Deposit Confirmed")]


async def test_deposit_that_cannot_be_credited_is_not_acknowledged(bank, dms):
    alice, spawn = bank.player("alice"), bank.terminal(online=False)
    socket = bank.connect(spawn)
    deposit = bank.run(start_deposit, alice, spawn)
    await ws.handle_terminal_message(spawn, {"type": "deposit_complete", "payload": {
        "key": "deposit:1", "deposit_id": deposit, "items": as_items([("minecraft:dirt", 1)]),
    }})
    assert (socket.sent, dms) == ([], [])


async def test_failed_dispense_refunds_and_tells_the_player(bank, dms):
    alice, spawn = bank.player("alice", 10), bank.terminal()
    bank.deposit(alice, (COPPER, 1000))
    withdrawal = await bank.request(alice, spawn, (COPPER, 500))
    # An empty Lua table is sent as {}
    await ws.handle_terminal_message(spawn, {"type": "dispense_confirm", "payload": {
        "key": "withdrawal:1", "withdrawal_id": withdrawal, "items": {}, "reason": "the barrel is too full",
    }})
    assert (bank.balance(alice), bank.pending()) == (20, [])
    [(player, text)] = dms
    assert player == alice and "too full" in text and "$5.00" in text
    assert manager.connections[spawn].in_transaction is False


async def test_old_connection_closing_keeps_the_new_one(bank):
    spawn = bank.terminal(online=False)
    old, new = bank.connect(spawn), bank.connect(spawn)
    manager.disconnect(spawn, old)
    assert manager.is_connected(spawn)
    manager.disconnect(spawn, new)
    assert not manager.is_connected(spawn)


# ── The Confirm Deposit button ───────────────────────────────────────────────

class FakeMessage:
    def __init__(self):
        self.title = None

    async def edit(self, embed, view):
        self.title = embed.title


class FakeInteraction:
    def __init__(self):
        self.message = FakeMessage()
        self.response = self

    async def defer(self):
        pass

    async def edit_original_response(self, embed, view):
        self.message.title = embed.title


async def press_confirm(discord_id, terminal_id):
    view = DepositConfirmView(discord_id, terminal_id, as_items([(COPPER, 9999)]), total=99)
    interaction = FakeInteraction()
    await view.confirm.callback(interaction)
    return interaction.message


async def test_confirming_pays_only_once_the_items_are_collected(bank, dms):
    alice, spawn = bank.player("alice"), bank.terminal(online=False)
    socket = bank.connect(spawn)
    manager.claim(spawn, alice, 1)

    message = await press_confirm(alice, spawn)
    [accepted] = socket.sent
    assert (accepted["type"], message.title) == ("deposit_accepted", "⏳ Collecting Items")
    assert bank.balance(alice) == 0

    await ws.handle_terminal_message(spawn, {"type": "deposit_complete", "payload": {
        "key": "k", "deposit_id": accepted["payload"]["deposit_id"], "items": as_items([(COPPER, 100)]),
    }})
    assert (bank.balance(alice), message.title, dms) == (1, "✅ Deposit Confirmed", [])
    assert manager.get_claimant(spawn) is None


async def test_confirming_at_a_dead_terminal_fails_cleanly(bank, dms):
    alice, spawn = bank.player("alice"), bank.terminal(online=False)
    bank.connect(spawn, broken=True)
    message = await press_confirm(alice, spawn)
    assert (message.title, bank.balance(alice)) == ("❌ Deposit Failed", 0)
    assert manager.deposit_messages == {}
