from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from app.database import SessionLocal
from app.models.terminal import Terminal, TerminalType
from app.ws.manager import manager
from bot.main import client, fill_orders, notify
from bot.cogs.ui.terminal_views import DepositConfirmView
from app.services.terminals import AlreadySettled, complete_deposit, confirm_withdrawal, record_free_slots
from app.services.shops import record_stock, send_listings, settle_purchase
from app.services.guild import find_guild
from app.services.materials import format_amount, get_material, is_full, quote_deposit
from decimal import Decimal
import json
import logging
import discord as discord_lib

logger = logging.getLogger(__name__)
router = APIRouter()


@router.websocket("/ws/terminal/{terminal_id}")
async def terminal_websocket(
    terminal_id: int,
    websocket: WebSocket,
    token: str = Query(...),
):
    with SessionLocal() as session:
        terminal = session.get(Terminal, terminal_id)
        if not terminal or terminal.token != token or not terminal.active:
            await websocket.close(code=4001)
            return
        terminal_type = terminal.type

    await manager.connect(terminal_id, websocket, terminal_type)
    logger.info(f"Terminal {terminal_id} connected")

    try:
        while True:
            raw = await websocket.receive_text()
            data = json.loads(raw)
            await handle_terminal_message(terminal_id, data)
    except WebSocketDisconnect:
        logger.info(f"Terminal {terminal_id} disconnected")
        manager.disconnect(terminal_id, websocket)
    except Exception as e:
        logger.error(f"Terminal {terminal_id} error: {e}", exc_info=True)
        manager.disconnect(terminal_id, websocket)


async def handle_terminal_message(terminal_id: int, data: dict):
    msg_type = data.get("type")
    payload  = data.get("payload", {})
    conn     = manager.connections.get(terminal_id)

    if not conn:
        return

    if msg_type == "ping":
        await manager.send(terminal_id, {"type": "pong"})

    # Guilds control their own shops' computers. Accepting bank messages from one would let it
    # report deposits that never happened.
    elif conn.type == TerminalType.shop:
        await handle_shop_message(terminal_id, msg_type, payload)

    elif conn.type != TerminalType.bank:
        logger.warning(f"Terminal {terminal_id} is a {conn.type.value} and can't send {msg_type}")

    elif msg_type in ("dispense_confirm", "dispense_failed"):
        await handle_dispense_report(terminal_id, payload)

    elif msg_type == "barrel":
        record_free_slots(terminal_id, payload.get("free_slots", 0))

    elif msg_type == "deposit_complete":
        await handle_deposit_complete(terminal_id, payload)

    elif msg_type == "deposit_ready":
        discord_id = payload.get("discord_id")
        items      = payload.get("items", [])

        claimant = manager.get_claimant(terminal_id)
        if claimant != discord_id:
            await manager.send(terminal_id, {
                "type": "deposit_rejected",
                "payload": {"reason": "Terminal not claimed by this player or claim expired."}
            })
            return

        # Restart the claim timer, so nobody else can claim the terminal while this is confirmed
        manager.claim(terminal_id, discord_id, conn.claim_channel_id)
        await manager.send(terminal_id, {"type": "deposit_ready_ack", "payload": {}})

        channel = client.get_channel(conn.claim_channel_id)
        if not channel:
            await manager.send(terminal_id, {
                "type": "deposit_rejected",
                "payload": {"reason": "Could not find Discord channel. Please try again."}
            })
            return

        with SessionLocal() as session:
            try:
                breakdown = []
                for item in items:
                    quantity = int(item["quantity"])
                    if quantity <= 0:
                        continue
                    material = get_material(session, item["mc_id"])
                    breakdown.append({
                        "material": material.name,
                        "amount":   format_amount(quantity, material.units_per_ingot),
                        "value":    quote_deposit(session, item["mc_id"], quantity),
                        "full":     is_full(material),
                    })
                guild = find_guild(session, discord_id)
                guild_name = guild.name if guild else None
                total = sum((b["value"] for b in breakdown), Decimal("0"))

            except Exception as e:
                await manager.send(terminal_id, {
                    "type": "deposit_rejected",
                    "payload": {"reason": str(e)}
                })
                logger.warning(f"Deposit preview failed for {discord_id}: {e}")
                return

        lines = [
            f"**{b['material']}** ({b['amount']}): **${b['value']:,.2f}**"
            + (" ⚠️ The vault is full of this, so it pays nothing." if b["full"] else "")
            for b in breakdown
        ]
        embed = discord_lib.Embed(
            title="💰 Deposit Confirmation",
            description="\n".join(lines),
            color=discord_lib.Color.green(),
        )
        embed.add_field(name="Total", value=f"**${total:,.2f}**", inline=False)
        embed.add_field(
            name="Paid to",
            value=f"🏛️ **{guild_name}**'s treasury" if guild_name else "Your account",
            inline=False,
        )
        embed.set_footer(text="You have 60 seconds to confirm. You are paid for what is in the barrel when you do.")

        view = DepositConfirmView(
            discord_id=discord_id,
            terminal_id=terminal_id,
            items=items,
            total=total,
        )
        msg = await channel.send(f"<@{discord_id}>", embed=embed, view=view)
        view.message = msg

    else:
        logger.warning(f"Terminal {terminal_id} sent unknown message type: {msg_type}")


# Shops send a code rather than text, so guilds can't write messages the bot sends
SHOP_FAILURES = {
    "out_of_stock": "the shop ran out of stock",
    "output_full":  "the output barrel was too full",
}


async def handle_shop_message(terminal_id: int, msg_type: str, payload: dict):
    if msg_type == "shop_ready":
        with SessionLocal() as session:
            await send_listings(session, terminal_id)

    elif msg_type == "stock":
        record_stock(terminal_id, _item_list(payload), payload.get("free_slots"))

    elif msg_type == "purchase_complete":
        await handle_purchase_complete(terminal_id, payload)

    else:
        logger.warning(f"Shop {terminal_id} sent unknown message type: {msg_type}")


async def handle_purchase_complete(terminal_id: int, payload: dict):
    """The shop finished dispensing. It repeats this report until it's acknowledged."""
    purchase_id = payload.get("purchase_id")
    result      = None

    try:
        with SessionLocal() as session:
            result = settle_purchase(session, terminal_id, purchase_id, int(payload.get("dispensed", 0)))
        logger.info(f"Purchase {purchase_id} settled by shop {terminal_id}, refunded ${result['refund']}")
    except AlreadySettled as e:
        logger.warning(f"Report for purchase {purchase_id} ignored: {e}. Payload: {payload}")
    except Exception:
        logger.exception(f"Could not settle purchase {purchase_id}, the shop will retry")
        return

    await manager.send(terminal_id, {"type": "ack", "payload": {"key": payload.get("key")}})
    await manager.finish_transaction(terminal_id)

    if not result:
        return
    if result["refund"]:
        reason = SHOP_FAILURES.get(str(payload.get("reason")), "the shop couldn't dispense everything")
        await notify(
            result["discord_id"],
            f"Part or all of purchase **#{purchase_id}** wasn't dispensed: {reason}. "
            f"**${result['refund']:,.2f}** has been refunded.",
        )
    await fill_orders()


async def handle_dispense_report(terminal_id: int, payload: dict):
    """The terminal finished dispensing. It repeats this report until it's acknowledged."""
    withdrawal_id = payload.get("withdrawal_id")
    reason        = payload.get("reason") or "the terminal couldn't dispense everything"
    result        = None

    try:
        with SessionLocal() as session:
            result = confirm_withdrawal(
                session, terminal_id, withdrawal_id, _item_list(payload)
            )
        logger.info(f"Withdrawal {withdrawal_id} settled by terminal {terminal_id}, refunded ${result['refund']}")
    except AlreadySettled as e:
        logger.warning(f"Dispense report for withdrawal {withdrawal_id} ignored: {e}. Payload: {payload}")
    except Exception:
        logger.exception(f"Could not settle withdrawal {withdrawal_id}, the terminal will retry")
        return

    await manager.send(terminal_id, {"type": "ack", "payload": {"key": payload.get("key")}})
    await manager.finish_transaction(terminal_id)

    if not result:
        return
    if result["refund"]:
        await notify(
            result["discord_id"],
            f"Part or all of withdrawal **#{withdrawal_id}** wasn't dispensed: {reason}. "
            f"**${result['refund']:,.2f}** has been refunded.",
        )
        await fill_orders()  # the items went back into supply
    if result["order_to_collect"]:
        await notify(
            result["discord_id"],
            f"Part or all of order **#{result['order_to_collect']}** wasn't dispensed: {reason}. "
            f"The rest is still yours. Use `/collect` to try again.",
        )


async def handle_deposit_complete(terminal_id: int, payload: dict):
    """The terminal moved the items into the vault. It repeats this report until it's acknowledged."""
    deposit_id = payload.get("deposit_id")
    result     = None

    try:
        with SessionLocal() as session:
            result = complete_deposit(session, terminal_id, deposit_id, _item_list(payload))
        logger.info(f"Deposit {deposit_id} at terminal {terminal_id} credited ${result['total']}")
    except AlreadySettled as e:
        logger.warning(f"Deposit report {deposit_id} ignored: {e}. Payload: {payload}")
    except Exception:
        logger.exception(f"Could not credit deposit {deposit_id}, the terminal will retry")
        return

    ack = {"key": payload.get("key")}
    if result:
        ack["total"] = str(result["total"])
    await manager.send(terminal_id, {"type": "ack", "payload": ack})
    await manager.finish_transaction(terminal_id)

    if not result:
        return

    if result["breakdown"]:
        lines = [
            f"**{b['material']}** ({format_amount(b['quantity'], b['units_per_ingot'])}): **${b['value']:,.2f}**"
            for b in result["breakdown"]
        ]
        paid_to = f"**{result['guild']}**'s treasury" if result["guild"] else "your account"
        embed = discord_lib.Embed(
            title="✅ Deposit Confirmed",
            description="\n".join(lines) + f"\n\n**${result['total']:,.2f}** has been credited to {paid_to}.",
            color=discord_lib.Color.green(),
        )
    else:
        embed = discord_lib.Embed(
            title="❌ Nothing Deposited",
            description="The terminal didn't collect any items, so nothing was credited.",
            color=discord_lib.Color.red(),
        )

    await _show_deposit_result(deposit_id, result["discord_id"], embed)
    await fill_orders()


async def _show_deposit_result(deposit_id: int, discord_id: str, embed: discord_lib.Embed):
    message = manager.deposit_messages.pop(deposit_id, None)
    if message:
        try:
            await message.edit(embed=embed, view=None)
            return
        except discord_lib.HTTPException as e:
            logger.warning(f"Could not update the message for deposit {deposit_id}: {e}")
    await notify(discord_id, embed=embed)


def _item_list(payload: dict) -> list[dict]:
    # An empty Lua table arrives as {} rather than []
    items = payload.get("items")
    return items if isinstance(items, list) else []
