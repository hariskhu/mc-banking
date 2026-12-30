"""Discord commands that show prices or amounts, run with a fake interaction."""
from types import SimpleNamespace

import pytest

from app.routes import ws
from app.ws.manager import manager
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
