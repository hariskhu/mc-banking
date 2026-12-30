import logging
import discord
from decimal import Decimal
from app.database import SessionLocal
from app.services.terminals import cancel_deposit, start_deposit
from app.ws.manager import manager

logger = logging.getLogger(__name__)


class DepositConfirmView(discord.ui.View):
    def __init__(self, discord_id: str, terminal_id: int, items: list, total: Decimal, timeout: float = 60):
        super().__init__(timeout=timeout)
        self.discord_id  = discord_id
        self.terminal_id = terminal_id
        self.items       = items
        self.total       = total
        self.responded   = False
        self.message     = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.discord_id:
            await interaction.response.send_message(
                "Only the player who claimed this terminal can confirm.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Confirm Deposit", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.responded:
            return
        self.responded = True
        self.stop()

        await interaction.response.defer()

        # Nothing is credited here. The terminal collects the items first and reports what it got,
        # then handle_deposit_complete credits that and updates this message.
        deposit_id = None
        try:
            with SessionLocal() as session:
                deposit_id = start_deposit(session, self.discord_id, self.terminal_id)

            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="⏳ Collecting Items",
                    description="The terminal is moving your items to the vault. You'll be paid for what it collects.",
                    color=discord.Color.yellow(),
                ),
                view=None,
            )
            manager.deposit_messages[deposit_id] = interaction.message

            if conn := manager.connections.get(self.terminal_id):
                conn.in_transaction = True
            await manager.send(self.terminal_id, {
                "type": "deposit_accepted",
                "payload": {"deposit_id": deposit_id, "discord_id": self.discord_id},
            })
        except Exception as e:
            logger.exception(f"Deposit by {self.discord_id} at terminal {self.terminal_id} could not start")
            manager.deposit_messages.pop(deposit_id, None)
            if deposit_id is not None:
                with SessionLocal() as session:
                    cancel_deposit(session, deposit_id)
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="❌ Deposit Failed",
                    description=f"{e}\n\nYour items are still in the barrel.",
                    color=discord.Color.red(),
                ),
                view=None,
            )
        finally:
            manager.release_claim(self.terminal_id, self.discord_id)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.responded:
            return
        self.responded = True
        self.stop()

        await manager.send(self.terminal_id, {
            "type": "deposit_rejected",
            "payload": {"reason": "Player cancelled the deposit."},
        })
        manager.release_claim(self.terminal_id, self.discord_id)

        await interaction.response.edit_message(
            embed=discord.Embed(
                title="Deposit Cancelled",
                description="Your items have not been deposited. You may collect them from the barrel.",
                color=discord.Color.dark_gray(),
            ),
            view=None,
        )

    async def on_timeout(self):
        if self.responded:
            return
        self.responded = True

        await manager.send(self.terminal_id, {
            "type": "deposit_rejected",
            "payload": {"reason": "Deposit confirmation timed out."},
        })
        manager.release_claim(self.terminal_id, self.discord_id)

        if self.message:
            await self.message.edit(
                embed=discord.Embed(
                    title="⏰ Deposit Timed Out",
                    description="You did not confirm in time. Your items have not been deposited. You may collect them from the barrel.",
                    color=discord.Color.orange(),
                ),
                view=None,
            )


class WithdrawalConfirmView(discord.ui.View):
    def __init__(self, discord_id: str, terminal_id: int, items: list, total_cost: Decimal, timeout: float = 60):
        super().__init__(timeout=timeout)
        self.discord_id  = discord_id
        self.terminal_id = terminal_id
        self.items       = items
        self.total_cost  = total_cost
        self.responded   = False
        self.message     = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.discord_id:
            await interaction.response.send_message(
                "This is not your withdrawal confirmation.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Confirm Withdrawal", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.responded:
            return
        self.responded = True
        self.stop()

        await interaction.response.defer()

        if not manager.is_connected(self.terminal_id):
            await interaction.edit_original_response(
                embed=discord.Embed(
                    title="❌ Terminal Offline",
                    description="The terminal went offline before your withdrawal could be processed.",
                    color=discord.Color.red(),
                ),
                view=None,
            )
            return

        with SessionLocal() as session:
            try:
                from app.services.terminals import request_withdrawal
                await request_withdrawal(session, self.discord_id, self.terminal_id, self.items)
                # Release claim after dispense is sent to terminal
                manager.release_claim(self.terminal_id, self.discord_id)
                await manager.send(self.terminal_id, {"type": "claim_released", "payload": {}})
                await interaction.edit_original_response(
                    embed=discord.Embed(
                        title="✅ Withdrawal Confirmed",
                        description=f"**${self.total_cost:,.2f}** has been deducted. Collect your items from the terminal barrel.",
                        color=discord.Color.green(),
                    ),
                    view=None,
                )
            except Exception as e:
                manager.release_claim(self.terminal_id, self.discord_id)
                await manager.send(self.terminal_id, {"type": "claim_released", "payload": {}})
                await interaction.edit_original_response(
                    embed=discord.Embed(
                        title="❌ Withdrawal Failed",
                        description=str(e),
                        color=discord.Color.red(),
                    ),
                    view=None,
                )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.responded:
            return
        self.responded = True
        self.stop()

        manager.release_claim(self.terminal_id, self.discord_id)
        await manager.send(self.terminal_id, {"type": "claim_released", "payload": {}})
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="Withdrawal Cancelled",
                description="Your withdrawal has been cancelled. No funds were deducted.",
                color=discord.Color.dark_gray(),
            ),
            view=None,
        )

    async def on_timeout(self):
        if self.responded:
            return
        self.responded = True

        manager.release_claim(self.terminal_id, self.discord_id)
        await manager.send(self.terminal_id, {"type": "claim_released", "payload": {}})
        if self.message:
            await self.message.edit(
                embed=discord.Embed(
                    title="⏰ Withdrawal Timed Out",
                    description="You did not confirm in time. No funds were deducted.",
                    color=discord.Color.orange(),
                ),
                view=None,
            )