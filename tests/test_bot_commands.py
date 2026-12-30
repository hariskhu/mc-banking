"""Discord commands that show prices or amounts, run with a fake interaction."""
from types import SimpleNamespace

import pytest

from app.routes import ws
from app.ws.manager import manager
from app.services.terminals import start_deposit
from bot import main as bot
from scenarios import DIAMOND, GOLD, IRON, as_items


class FakeInteraction:
    def __init__(self, discord_id="1"):
        self.user = SimpleNamespace(id=int(discord_id), send=self.send)
        self.response = self
        self.followup = self
        self.sent = []

    async def defer(self, **kwargs):
        pass

    async def send(self, text=None, embed=None, view=None, **kwargs):
        self.sent.append(SimpleNamespace(text=text, embed=embed, view=view))
        return self.sent[-1]


def fields(embed):
    return {f.name: f.value for f in embed.fields}


def material(mc_id):
    return SimpleNamespace(name="", value=mc_id)


@pytest.fixture
def alice(bank):
    bank.deposit(bank.player("supplier"), (IRON, 9000), (GOLD, 18_000), (DIAMOND, 400))
    return bank.player("alice", 1000)


async def test_exchange_rates(alice):
    interaction = FakeInteraction(alice)
    await bot.exchange_rates_cmd.callback(interaction)
    lines = interaction.sent[0].embed.description.splitlines()
    assert lines[0] == "**Diamond**: $20.00 each | Supply: 400"
    assert "**Gold**: $5.00 per ingot | Supply: 2,000" in lines
    assert "**Iron**: $1.00 per ingot *(fixed)* | Supply: 1,000" in lines


async def test_withdraw_takes_ingots(bank, alice):
    spawn = bank.terminal()
    manager.claim(spawn, alice, 1)
    interaction = FakeInteraction(alice)
    await bot.withdraw_cmd.callback(interaction, spawn, material(IRON), 40)
    [sent] = interaction.sent
    assert (fields(sent.embed)["Quantity"], fields(sent.embed)["Cost"]) == ("40 ingots", "**$40.00**")
    assert sent.view.items == [{"mc_id": IRON, "quantity": 360}]


@pytest.mark.parametrize("mc_id, amount, message", [
    (IRON, 1001, "need 1,001 ingots"), (DIAMOND, 390, "Insufficient funds"),
])
async def test_withdraw_refusals(bank, alice, mc_id, amount, message):
    spawn = bank.terminal()
    manager.claim(spawn, alice, 1)
    interaction = FakeInteraction(alice)
    await bot.withdraw_cmd.callback(interaction, spawn, material(mc_id), amount)
    assert message in interaction.sent[0].text


async def test_admin_simulations_and_supply(bank, alice):
    member, interaction = SimpleNamespace(id=int(alice)), FakeInteraction(alice)
    await bot.zz_sim_deposit.callback(interaction, member, material(IRON), 10)
    await bot.zz_sim_withdrawal.callback(interaction, member, material(IRON), 5)
    assert bank.balance(alice) == 1005
    assert [fields(s.embed)["Quantity"] for s in interaction.sent] == ["10 ingots", "5 ingots"]

    await bot.zz_bank_supply.callback(interaction, ephemeral=True)
    assert "1,005 / 16,000" in fields(interaction.sent[-1].embed)["Iron"]


async def test_deposit_preview(bank, alice, monkeypatch):
    channel, spawn = FakeInteraction(), bank.terminal()
    monkeypatch.setattr(ws, "client", SimpleNamespace(get_channel=lambda _: channel))
    manager.claim(spawn, alice, 1)
    await ws.handle_terminal_message(spawn, {"type": "deposit_ready", "payload": {
        "discord_id": alice, "items": as_items([(IRON, 95), (DIAMOND, 0)]),
    }})
    [sent] = channel.sent
    assert sent.embed.description == "**Iron** (10 ingots, 5 nuggets): **$10.55**"
    sent.view.stop()


# ── Purchase orders ──────────────────────────────────────────────────────────

@pytest.fixture
def dms(monkeypatch):
    sent = []

    async def notify(discord_id, text=None, embed=None):
        sent.append((discord_id, text))

    monkeypatch.setattr(bot, "notify", notify)
    monkeypatch.setattr(ws, "notify", notify)
    return sent


async def test_order_from_placing_to_collecting(bank, alice, dms):
    interaction = FakeInteraction(alice)
    await bot.order_cmd.callback(interaction, material(IRON), 1500, "$1,500")
    assert "1,500 ingots" in interaction.sent[-1].embed.description
    await bot.orders_cmd.callback(interaction)
    assert "Waiting for stock\nOrders ahead of you: 0" in interaction.sent[-1].embed.description

    # It's blocked from withdrawing until then
    spawn = bank.terminal()
    manager.claim(spawn, alice, 1)
    await bot.withdraw_cmd.callback(interaction, spawn, material(IRON), 1)
    assert "open purchase order" in interaction.sent[-1].text

    # A deposit at a terminal brings enough iron, and alice earns enough to pay
    deposit = bank.run(start_deposit, alice, spawn)
    await ws.handle_terminal_message(spawn, {"type": "deposit_complete", "payload": {
        "key": "k", "deposit_id": deposit, "items": as_items([(IRON, 4500)]),
    }})
    assert bank.balance(alice) == 0
    assert dms[-1][0] == alice and "filled" in dms[-1][1]

    await bot.collect_cmd.callback(interaction, spawn)
    assert "1,500 ingots" in interaction.sent[-1].text
    [withdrawal] = bank.pending()
    await ws.handle_terminal_message(spawn, {"type": "dispense_failed", "payload": {
        "key": "k", "withdrawal_id": withdrawal, "items": {}, "reason": "the barrel is too full",
    }})
    assert "still yours" in dms[-1][1]
    await bot.zz_bank_supply.callback(interaction, ephemeral=True)
    assert "1,500 ingots held for orders" in fields(interaction.sent[-1].embed)["Iron"]


async def test_order_bad_input_and_cancelling(bank, alice, dms):
    interaction = FakeInteraction(alice)
    for maximum in ("lots", "NaN", "Infinity"):
        await bot.order_cmd.callback(interaction, material(IRON), 1, maximum)
        assert "Invalid" in interaction.sent[-1].text
    await bot.order_cmd.callback(interaction, material(GOLD), 1, "1")
    await bot.cancel_order_cmd.callback(interaction)
    assert "cancelled" in interaction.sent[-1].text
    await bot.orders_cmd.callback(interaction)
    assert "no purchase order" in interaction.sent[-1].text


async def test_commands_trigger_filling(bank, alice, dms):
    await bot.order_cmd.callback(FakeInteraction(alice), material(DIAMOND), 1, "25")
    await bot.on_app_command_completion(None, None)
    assert "filled" in dms[0][1]


async def test_stale_refunds_tell_players(bank, alice, dms, monkeypatch):
    await bank.request(alice, bank.terminal(), (IRON, 9))
    original = bot.fail_stale_withdrawals
    monkeypatch.setattr(bot, "fail_stale_withdrawals", lambda s: original(s, older_than_minutes=-1))
    interaction = FakeInteraction(alice)
    await bot.zz_refund_stale_withdrawals.callback(interaction)
    assert dms == [(alice, "Your withdrawal request **#1** timed out. $1.00 was refunded.")]
