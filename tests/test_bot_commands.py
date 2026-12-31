"""Discord commands that show prices or amounts, run with a fake interaction."""
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
import pytest

from app.routes import ws
from app.ws.manager import manager
from app.services.materials import FULL_SUPPLY
from app.services.terminals import start_deposit
from bot import main as bot
from scenarios import DIAMOND, GOLD, IRON, D, as_items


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


async def test_info_only_mentions_real_commands():
    interaction = FakeInteraction()
    interaction.send_message = interaction.send
    await bot.info.callback(interaction)
    embed = interaction.sent[0].embed
    text = " ".join([embed.description, *fields(embed).values()])
    mentioned = set(re.findall(r"`/(\w+)`", text))
    assert "register" in mentioned
    assert mentioned <= {c.name for c in bot.tree.get_commands()}


async def test_exchange_rates(alice):
    interaction = FakeInteraction(alice)
    await bot.exchange_rates_cmd.callback(interaction)
    lines = interaction.sent[0].embed.description.splitlines()
    assert lines[0] == "**Diamond**: $40.00 each *(fixed)* | Supply: 400"
    assert "**Gold**: $2.00 per ingot | Supply: 2,000" in lines
    assert "**Iron**: $0.50 per ingot | Supply: 1,000" in lines


async def test_withdraw_takes_ingots(bank, alice):
    spawn = bank.terminal()
    manager.claim(spawn, alice, 1)
    interaction = FakeInteraction(alice)
    await bot.withdraw_cmd.callback(interaction, spawn, material(IRON), 40)
    [sent] = interaction.sent
    assert (fields(sent.embed)["Quantity"], fields(sent.embed)["Cost"]) == ("40 ingots", "**$20.00**")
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


async def test_withdraw_is_refused_before_confirming_when_the_barrel_is_full(bank, alice):
    spawn = bank.terminal()
    manager.claim(spawn, alice, 1)
    await ws.handle_terminal_message(spawn, {"type": "barrel", "payload": {"free_slots": 0}})
    interaction = FakeInteraction(alice)
    await bot.withdraw_cmd.callback(interaction, spawn, material(IRON), 1)
    [sent] = interaction.sent
    assert "only has 0" in sent.text and sent.view is None


async def test_admin_simulations_and_supply(bank, alice):
    member, interaction = SimpleNamespace(id=int(alice)), FakeInteraction(alice)
    await bot.zz_sim_deposit.callback(interaction, member, material(IRON), 10)
    await bot.zz_sim_withdrawal.callback(interaction, member, material(IRON), 5)
    assert bank.balance(alice) == D("1002.50")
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
    assert sent.embed.description == "**Iron** (10 ingots, 5 nuggets): **$5.27**"
    assert fields(sent.embed)["Paid to"] == "Your account"
    sent.view.stop()


async def test_deposit_preview_names_the_guild_and_warns_when_full(bank, alice, monkeypatch):
    bank.guild("Miners", alice)
    bank.deposit(bank.player("farmer"), (IRON, FULL_SUPPLY[IRON]))
    channel, spawn = FakeInteraction(), bank.terminal()
    monkeypatch.setattr(ws, "client", SimpleNamespace(get_channel=lambda _: channel))
    manager.claim(spawn, alice, 1)
    await ws.handle_terminal_message(spawn, {"type": "deposit_ready", "payload": {
        "discord_id": alice, "items": as_items([(IRON, 9), (DIAMOND, 1)]),
    }})
    [sent] = channel.sent
    iron, diamond = sent.embed.description.splitlines()
    assert "$0.00" in iron and "full" in iron and "full" not in diamond
    assert "Miners" in fields(sent.embed)["Paid to"]
    sent.view.stop()


async def test_deposit_result_names_the_guild(bank, alice, monkeypatch):
    shown = []

    async def notify(discord_id, text=None, embed=None):
        shown.append(embed.description)

    monkeypatch.setattr(ws, "notify", notify)
    bank.guild("Miners", alice)
    spawn = bank.terminal()
    await ws.handle_terminal_message(spawn, {"type": "deposit_complete", "payload": {
        "key": "k", "deposit_id": bank.run(start_deposit, alice, spawn), "items": as_items([(DIAMOND, 1)]),
    }})
    assert "**$40.00** has been credited to **Miners**'s treasury" in shown[0]
    assert (bank.balance(alice), bank.treasury(alice)) == (1000, 40)


# ── Salaries ─────────────────────────────────────────────────────────────────

async def test_salary_commands(bank, alice):
    member = bank.player("member")
    bank.guild("Miners", alice, members=[member], treasury=100)
    captain, other = FakeInteraction(alice), FakeInteraction(member)

    for bad in ("lots", "NaN", "Infinity", "1e99"):
        await bot.guild_salary_cmd.callback(captain, bad)
        assert "Invalid" in captain.sent[-1].text or "must be" in captain.sent[-1].text
    await bot.guild_salary_cmd.callback(other, "50")
    assert "Only the captain" in other.sent[-1].text
    await bot.guild_salary_cmd.callback(FakeInteraction(bank.player("loner")), "50")

    await bot.guild_info_cmd.callback(other)
    assert fields(other.sent[-1].embed)["Hourly Salary"] == "$5.00 each, $10.00 in total\nThe treasury covers 10 paydays"
    await bot.guild_salary_cmd.callback(captain, "$50.01")
    assert "**$100.02** an hour" in captain.sent[-1].text
    await bot.guild_info_cmd.callback(other)
    assert "can't cover" in fields(other.sent[-1].embed)["Hourly Salary"]
    await bot.guild_salary_cmd.callback(captain, "0")
    await bot.guild_info_cmd.callback(other)
    assert fields(other.sent[-1].embed)["Hourly Salary"] == "Off"


async def test_payday_tells_members_once_and_fills_orders(bank, alice, dms, monkeypatch):
    member = bank.player("member", 39)
    bank.guild("Miners", alice, members=[member], treasury=10)
    await bot.order_cmd.callback(FakeInteraction(member), material(DIAMOND), 1, "40")
    original, hours = bot.run_payday, iter((1, 2, 3))
    monkeypatch.setattr(bot, "run_payday", lambda s: original(
        s, datetime.now(timezone.utc) + timedelta(hours=next(hours))
    ))
    await bot.pay_salaries()
    assert bank.balance(member) == 4  # 39 + 5 - 40
    assert [(who, "filled" in text) for who, text in dms] == [(member, True)]
    await bot.pay_salaries()
    await bot.pay_salaries()
    assert sorted(who for who, text in dms[1:] if "couldn't pay" in text) == sorted([alice, member])
    assert len(dms) == 3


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
    await bot.order_cmd.callback(interaction, material(IRON), 3000, "$1,500")
    assert "3,000 ingots" in interaction.sent[-1].embed.description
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
        "key": "k", "deposit_id": deposit, "items": as_items([(IRON, 18_900)]),
    }})
    assert bank.balance(alice) == D("549.99")  # 1,000 + 1,023.13 earned - 1,473.14 for the order
    assert dms[-1][0] == alice and "filled" in dms[-1][1]

    await bot.collect_cmd.callback(interaction, spawn)
    assert "3,000 ingots" in interaction.sent[-1].text
    [withdrawal] = bank.pending()
    await ws.handle_terminal_message(spawn, {"type": "dispense_failed", "payload": {
        "key": "k", "withdrawal_id": withdrawal, "items": {}, "reason": "the barrel is too full",
    }})
    assert "still yours" in dms[-1][1]
    await bot.zz_bank_supply.callback(interaction, ephemeral=True)
    assert "3,000 ingots held for orders" in fields(interaction.sent[-1].embed)["Iron"]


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
    await bot.order_cmd.callback(FakeInteraction(alice), material(DIAMOND), 1, "40")
    await bot.on_app_command_completion(None, None)
    assert "filled" in dms[0][1]


async def test_stale_refunds_tell_players(bank, alice, dms, monkeypatch):
    await bank.request(alice, bank.terminal(), (IRON, 9))
    original = bot.fail_stale_withdrawals
    monkeypatch.setattr(bot, "fail_stale_withdrawals", lambda s: original(s, older_than_minutes=-1))
    interaction = FakeInteraction(alice)
    await bot.zz_refund_stale_withdrawals.callback(interaction)
    assert dms == [(alice, "Your withdrawal request **#1** timed out. $0.50 was refunded.")]


# ── Guild shops ──────────────────────────────────────────────────────────────

async def test_shop_from_creating_to_buying(bank, alice, dms):
    captain = bank.player("captain")
    bank.guild("Miners", captain)
    owner, buyer = FakeInteraction(captain), FakeInteraction(alice)

    await bot.shop_create_cmd.callback(owner, "Logs R Us", "100 64 -20")
    dm, reply = owner.sent
    assert "Token:" in dm.text and "Token:" not in reply.text
    shop = 1
    socket = bank.connect(shop)

    await bot.shop_add_cmd.callback(owner, shop, "oak_log", 64, "$10")
    assert "#1" in owner.sent[-1].text
    assert socket.sent[-1]["payload"]["listings"][0]["price"] == "10.00"
    await ws.handle_terminal_message(shop, {"type": "stock", "payload": {"items": [{"listing_id": 1, "count": 64}]}})

    await bot.find_item_cmd.callback(buyer, "oak log")
    assert "**$10.00** | Stock: 64\nLogs R Us (terminal 1) at 100 64 -20" in buyer.sent[-1].embed.description
    buyer.channel_id, buyer.user.display_name = 1, "alice"
    await bot.claim_terminal_cmd.callback(buyer, shop)
    assert "/buy" in buyer.sent[-1].embed.description
    await bot.buy_cmd.callback(buyer, 1)
    assert "64x" in buyer.sent[-1].text
    assert (bank.balance(alice), manager.get_claimant(shop)) == (990, None)

    await bot.disband_guild_cmd.callback(owner)
    assert "unfinished purchase" in owner.sent[-1].text
    await ws.handle_terminal_message(shop, {"type": "purchase_complete", "payload": {
        "key": "k", "purchase_id": 1, "dispensed": 0, "reason": "output_full",
    }})
    assert "too full" in dms[-1][1] and bank.balance(alice) == 1000

    await bot.shop_remove_cmd.callback(owner, 1)
    assert socket.sent[-1]["payload"]["listings"] == []
    await bot.find_item_cmd.callback(buyer, "oak log")
    assert "No shops" in buyer.sent[-1].text
    await bot.disband_guild_cmd.callback(owner)
    assert "disbanded" in owner.sent[-1].text and not manager.is_connected(shop)


async def test_shop_token_is_shown_privately_when_dms_are_closed(bank):
    captain = bank.player("captain")
    bank.guild("Miners", captain)
    interaction = FakeInteraction(captain)

    async def closed(text):
        raise discord.Forbidden(SimpleNamespace(status=403, reason=""), "closed")

    interaction.user.send = closed
    await bot.shop_create_cmd.callback(interaction, "Shop", "here")
    assert "Token:" in interaction.sent[-1].text


@pytest.mark.parametrize("price", ["lots", "NaN", "Infinity"])
async def test_shop_add_bad_price(bank, price):
    interaction = FakeInteraction(bank.player("captain"))
    await bot.shop_add_cmd.callback(interaction, 1, "oak_log", 1, price)
    assert interaction.sent[-1].text == "Invalid price."
