from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from app.database import SessionLocal
from app.models.terminal import Terminal
from app.ws.manager import manager
from bot.main import client
from bot.cogs.ui.terminal_views import DepositConfirmView
from app.services.terminals import AlreadySettled, complete_deposit, confirm_withdrawal
from app.services.materials import _get_copper, _integrated_value, get_material
from decimal import Decimal, ROUND_HALF_UP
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

    await manager.connect(terminal_id, websocket)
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

    elif msg_type in ("dispense_confirm", "dispense_failed"):
        await handle_dispense_report(terminal_id, payload)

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
                copper    = _get_copper(session)
                breakdown = []
                total     = Decimal("0")

                for item in items:
                    mc_id    = item["mc_id"]
                    quantity = int(item["quantity"])
                    if quantity <= 0:
                        continue

                    if mc_id == "create:copper_nugget":
                        value = Decimal("0.01") * quantity
                        name  = "Copper Nugget"
                    else:
                        material = get_material(session, mc_id)
                        value    = _integrated_value(material, copper, quantity, withdrawing=False)
                        value    = value.quantize(Decimal("0.01"), ROUND_HALF_UP)
                        name     = material.name

                    total += value
                    breakdown.append({
                        "material": name,
                        "quantity": quantity,
                        "value":    value,
                    })

                total = total.quantize(Decimal("0.01"), ROUND_HALF_UP)

            except Exception as e:
                await manager.send(terminal_id, {
                    "type": "deposit_rejected",
                    "payload": {"reason": str(e)}
                })
                logger.warning(f"Deposit preview failed for {discord_id}: {e}")
                return

        lines = [
            f"**{b['material']}** x{b['quantity']:,} — **${b['value']:,.2f}**"
            for b in breakdown
        ]
        embed = discord_lib.Embed(
            title="💰 Deposit Confirmation",
            description="\n".join(lines),
            color=discord_lib.Color.green(),
        )
        embed.add_field(name="Total", value=f"**${total:,.2f}**", inline=False)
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


async def handle_dispense_report(terminal_id: int, payload: dict):
    """The terminal finished dispensing. It repeats this report until it's acknowledged."""
    withdrawal_id = payload.get("withdrawal_id")
    reason        = payload.get("reason") or "the terminal couldn't dispense everything"
    discord_id, refund = None, Decimal("0")

    try:
        with SessionLocal() as session:
            discord_id, refund = confirm_withdrawal(
                session, terminal_id, withdrawal_id, _item_list(payload)
            )
        logger.info(f"Withdrawal {withdrawal_id} settled by terminal {terminal_id}, refunded ${refund}")
    except AlreadySettled as e:
        logger.warning(f"Dispense report for withdrawal {withdrawal_id} ignored: {e}. Payload: {payload}")
    except Exception:
        logger.exception(f"Could not settle withdrawal {withdrawal_id}, the terminal will retry")
        return

    await manager.send(terminal_id, {"type": "ack", "payload": {"key": payload.get("key")}})
    await manager.finish_transaction(terminal_id)

    if refund:
        await notify(
            discord_id,
            f"Part or all of withdrawal **#{withdrawal_id}** wasn't dispensed: {reason}. "
            f"**${refund:,.2f}** has been refunded.",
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
        lines = [f"**{b['material']}** x{b['quantity']:,}: **${b['value']:,.2f}**" for b in result["breakdown"]]
        embed = discord_lib.Embed(
            title="✅ Deposit Confirmed",
            description="\n".join(lines) + f"\n\n**${result['total']:,.2f}** has been credited to your account.",
            color=discord_lib.Color.green(),
        )
    else:
        embed = discord_lib.Embed(
            title="❌ Nothing Deposited",
            description="The terminal didn't collect any items, so nothing was credited.",
            color=discord_lib.Color.red(),
        )

    message = manager.deposit_messages.pop(deposit_id, None)
    if message:
        try:
            await message.edit(embed=embed, view=None)
            return
        except discord_lib.HTTPException as e:
            logger.warning(f"Could not update the message for deposit {deposit_id}: {e}")
    await notify(result["discord_id"], embed=embed)


def _item_list(payload: dict) -> list[dict]:
    # An empty Lua table arrives as {} rather than []
    items = payload.get("items")
    return items if isinstance(items, list) else []


async def notify(discord_id: str, text: str | None = None, embed: discord_lib.Embed | None = None):
    """DMs a player. Never raises, since money has already moved by the time this is called."""
    try:
        user = await client.fetch_user(int(discord_id))
        await user.send(text, embed=embed)
    except Exception as e:
        logger.warning(f"Could not DM {discord_id}: {e}")
