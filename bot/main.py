import os
import discord
import logging
import sys
from datetime import time
from discord import app_commands
from discord.ext import tasks
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from dotenv import load_dotenv
from app.database import SessionLocal
from app.ws.manager import manager
from app.models.terminal import TerminalType
from app.services.banking import (
    register_player,
    get_player,
    get_player_bal,
    get_guild_bal,
    player_transfer,
    guild_deposit,
    guild_withdraw,
    admin_change_player_bal,
    update_username,
)
from app.models.guild import GuildRole
from app.services.guild import (
    get_guild,
    get_member_role,
    create_guild,
    leave_guild,
    disband_guild,
    get_guild_by_name,
    get_guild_captain,
    is_in_guild,
    set_member_role,
    can_manage_members,
    can_withdraw,
    remove_member,
    get_all_guilds,
    get_guild_members,
)
from app.services.payroll import get_salary, run_payday, set_salary
from app.services.predictions import (
    get_active_prediction,
    create_prediction,
    place_bet,
    get_bets,
    get_prediction_totals,
    resolve_prediction,
    refund_prediction,
    PredictionSide,
)
from app.services.materials import (
    get_all_spot_prices,
    process_deposit,
    process_withdrawal,
    format_amount,
    get_material,
    quote_withdrawal,
)
from bot.cogs.ui.guild_views import (
    GuildJoinRequestView,
    TransferCaptaincyView,
    GuildWithdrawRequestView,
)
from app.services.terminals import (
    create_terminal,
    regenerate_token,
    set_terminal_active,
    get_all_terminals,
    get_terminals_by_guild,
    get_pending_withdrawals,
    refund_pending_withdrawal,
    check_barrel_space,
    check_no_open_orders,
    fail_stale_withdrawals,
)
from app.models.purchase_order import OrderStatus
from app.services.orders import (
    cancel_order,
    collect_order,
    fill_open_orders,
    get_order,
    get_reserved,
    place_order,
)
from app.services.shops import (
    add_listing,
    buy,
    create_shop,
    find_item,
    refund_stale_purchases,
    remove_listing,
    send_listings,
)
from app.services.maintenance import database_size_mb, delete_old_records
from app.models.pending_withdrawal import PendingWithdrawal, WithdrawalStatus
from bot.cogs.ui.terminal_views import DepositConfirmView, WithdrawalConfirmView

load_dotenv()

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format='[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    force=True,
)
logger = logging.getLogger(__name__)

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
GUILD_ID      = int(os.environ["GUILD_ID"])
MY_ID         = int(os.environ["MY_ID"])

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

client = discord.Client(intents=intents)
tree   = app_commands.CommandTree(client)
GUILD  = discord.Object(id=GUILD_ID)

# Players type amounts in ingots (or diamonds)
material_choices = [
    app_commands.Choice(name="Iron Ingot",   value="minecraft:iron_nugget"),
    app_commands.Choice(name="Copper Ingot", value="create:copper_nugget"),
    app_commands.Choice(name="Zinc Ingot",   value="create:zinc_nugget"),
    app_commands.Choice(name="Gold Ingot",   value="minecraft:gold_nugget"),
    app_commands.Choice(name="Diamond",      value="minecraft:diamond"),
]

# Intercept interactions to log commands
@client.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type == discord.InteractionType.application_command:
        # Safely grab choices/arguments
        options = interaction.data.get("options", [])
        args = ", ".join([f"{opt['name']}: {opt['value']}" for opt in options])
        arg_string = f" with args ({args})" if args else ""
        
        logger.info(
            f"Slash Command '/{interaction.data['name']}' "
            f"used by {interaction.user} (ID: {interaction.user.id}){arg_string}"
        )


async def notify(discord_id: str, text: str | None = None, embed: discord.Embed | None = None):
    """DMs a player. Never raises, since money has already moved by the time this is called."""
    try:
        user = await client.fetch_user(int(discord_id))
        await user.send(text, embed=embed)
    except Exception as e:
        logger.warning(f"Could not DM {discord_id}: {e}")


async def fill_orders():
    """Fills any purchase orders that can be, and tells their owners.

    Runs whenever supply or balances may have changed. Never raises, since it follows other work.
    """
    try:
        with SessionLocal() as session:
            events = fill_open_orders(session)
    except Exception:
        logger.exception("Could not fill purchase orders")
        return

    for e in events:
        if e.filled:
            await notify(
                e.discord_id,
                f"Order **#{e.order_id}** filled! **{e.description}** for **${e.cost:,.2f}**. "
                f"Claim a bank terminal and use `/collect` to pick it up.",
            )
        else:
            await notify(
                e.discord_id,
                f"Order **#{e.order_id}** is within your price, but you can't afford it yet. "
                f"**{e.description}** costs **${e.cost:,.2f}** right now. You're keeping your place in line.",
            )


async def pay_salaries():
    """Pays guild salaries for this hour, unless that's already happened. Never raises."""
    try:
        with SessionLocal() as session:
            missed = run_payday(session)
    except Exception:
        logger.exception("Payday failed")
        return

    for m in missed:
        for discord_id in m.discord_ids:
            await notify(
                discord_id,
                f"**{m.guild_name}** couldn't pay salaries this hour. It needs **${m.needed:,.2f}** to pay everyone "
                f"**${m.salary:,.2f}**, but the treasury has **${m.treasury:,.2f}**. Paydays will start again once "
                f"it can cover everyone. You won't be told about each one missed until then.",
            )
    await fill_orders()  # members may be able to afford an order now


@client.event
async def on_app_command_completion(interaction: discord.Interaction, command):
    # Any command may have changed a balance, and checking is one small query when nothing is open
    await fill_orders()


def is_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.id != MY_ID:
        raise app_commands.CheckFailure(
            "You are not authorized to use this command."
        )
    return True

@tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            str(error),
            ephemeral=True
        )


# -------- PLAYER/GUILD COMMANDS --------

@tree.command(name="info", description="Learn what CapitalTwo is and how to use it")
async def info(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🏦 Welcome to CapitalTwo",
        description=(
            "CapitalTwo is a bank for our Minecraft server. Trade materials for money at in-game terminals, "
            "then spend it, send it or save it from Discord.\n\n"
            "**New here?** Use `/register` to open an account, then `/balance` to see your money."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="💱 Trade materials",
        value=(
            "The bank buys and sells iron, copper, zinc, gold and diamonds. Diamonds are always **$40** each. "
            "Other prices rise when the bank is low on a material and fall as its vault fills up. "
            "See `/exchange_rates`."
        ),
        inline=False,
    )
    embed.add_field(
        name="📦 Use a bank terminal",
        value=(
            "Use `/claim_terminal` with the ID on its monitor. Put items in the barrel to deposit them, "
            "or use `/withdraw` to buy materials."
        ),
        inline=False,
    )
    embed.add_field(
        name="📝 Order ahead",
        value=(
            "`/order` buys a material for you once it's in stock at a price you'll accept. "
            "Pick it up at a bank terminal with `/collect`."
        ),
        inline=False,
    )
    embed.add_field(
        name="💸 Send money",
        value="`/transfer` sends money to another player instantly.",
        inline=False,
    )
    embed.add_field(
        name="🏛️ Guilds",
        value=(
            "Share a treasury with `/create_guild` or `/join_guild`, and compete on the `/guild_leaderboard`. "
            "While you're in a guild, your terminal deposits go to its treasury, and every member is paid the "
            "same salary each hour. The captain sets it with `/guild_salary`."
        ),
        inline=False,
    )
    embed.add_field(
        name="🛒 Guild shops",
        value=(
            "Search every shop with `/find_item`, then go there, claim it and `/buy`. "
            "Guild officers and captains can open one with `/shop_create`."
        ),
        inline=False,
    )
    embed.add_field(
        name="🎲 Predictions",
        value="See the current question with `/prediction` and bet on it with `/prediction_bet`.",
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="register", description="Register for a bank account")
async def register(interaction: discord.Interaction):
    '''Creates a user and gives them a bank account.'''
    await interaction.response.defer()
    with SessionLocal() as session:
        try:
            register_player(session, str(interaction.user.id))
            await interaction.followup.send(f"<@{interaction.user.id}> has registered with CapitalTwo! 🥳")
        except ValueError as e:
            await interaction.followup.send(str(e))


@tree.command(name="balance", description="View current balance")
async def balance(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        with SessionLocal() as session:
            player = get_player(session, str(interaction.user.id))
            balance = get_player_bal(session, str(interaction.user.id))
            
            # Use Minecraft username if available, otherwise Discord name
            display_name = player.mc_username if player.mc_username else interaction.user.display_name
            
        embed = discord.Embed(
            title=f"{display_name}'s Balance",
            description=f"# ${balance:,.2f}",
            color=discord.Color.green()
        )
        
        # Thumbnail
        if player.mc_username:
            skin_url = f"https://mineskin.eu/helm/{player.mc_username}"
            embed.set_thumbnail(url=skin_url)

            # Footer
            embed.set_footer(
                text=interaction.user.display_name, 
                icon_url=interaction.user.display_avatar.url  # usually better to use Discord avatar
            )
        else:
            embed.set_thumbnail(url=interaction.user.display_avatar.url)
        
        await interaction.followup.send(embed=embed)
        
    except ValueError as e:
        msg = str(e)
        if "No player account" in msg:
            await interaction.followup.send("You do not have an account! Use `/register` !")
        else:
            await interaction.followup.send(msg)

@tree.command(name="set_minecraft_name", description="Link your Minecraft username to your bank account")
@app_commands.describe(username="Your Minecraft username")
async def set_minecraft_name_cmd(interaction: discord.Interaction, username: str):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            update_username(session, str(interaction.user.id), username.strip())
            await interaction.followup.send(
                f"Minecraft username set to **{username.strip()}**! "
                f"It will now appear on your profile."
            )
        except ValueError as e:
            msg = str(e)
        if "not registered" in msg:
            await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
        else:
            await interaction.followup.send(msg)

@tree.command(name="profile", description="View a player's profile")
@app_commands.describe(player="Player you want details about")
async def details(interaction: discord.Interaction, player: discord.Member):
    """Returns a player's name, minecraft name, balance, guild, and guild role."""
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            discord_id = str(player.id)

            p = get_player(session, discord_id)
            balance = get_player_bal(session, discord_id)

            try:
                role = get_member_role(session, discord_id)
                guild = get_guild(session, discord_id)
                guild_name = guild.name
                guild_role = role.value
            except ValueError:
                guild_name = None
                guild_role = None

        except ValueError:
            await interaction.followup.send(
                "That player has not registered for an account yet. They can use `/register` to sign up!"
            )
            return

    # Build title
    name = p.mc_username if p.mc_username else player.display_name 
    if guild_role and guild_role != "member":
        name = guild_role.capitalize() + " " + name

    # Build embed
    
    if guild_name:
        profile = f"### {guild_name}\n"
        profile +=f"## ${balance:,.2f}"
    else:
        profile = f"## ${balance:,.2f}"

    embed = discord.Embed(
        title=name,
        description=profile,
        color=discord.Color.blue(),
    )

    if p.mc_username:
        skin_url = f"https://mineskin.eu/helm/{p.mc_username}"
        embed.set_thumbnail(url=skin_url)
        embed.set_footer(text=player.display_name, icon_url=player.display_avatar.url)
    else:
        embed.set_thumbnail(url=player.display_avatar.url)

    await interaction.followup.send(embed=embed)


@tree.command(name="transfer", description="Transfer money to another player")
@app_commands.describe(amount="Amount of money to transfer", receiver="Transfer receiver")
async def transfer(interaction: discord.Interaction, amount: str, receiver: discord.Member):
    await interaction.response.defer()

    # Validate amount
    try:
        decimal_amount = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        await interaction.followup.send("Invalid transfer amount.")
        return

    if decimal_amount < Decimal("0.01"):
        await interaction.followup.send("Transfer amount must be $0.01 or more when rounded.")
        return

    if receiver.id == interaction.user.id:
        await interaction.followup.send("You can't transfer money to yourself.")
        return

    with SessionLocal() as session:
        try:
            player_transfer(
                session,
                from_discord_id=str(interaction.user.id),
                to_discord_id=str(receiver.id),
                amount=decimal_amount,
            )
            await interaction.followup.send(
                f"Successfully transferred ${decimal_amount:,.2f} to <@{receiver.id}>! 🤑"
            )
        except ValueError as e:
            msg = str(e)
            if "Insufficient" in msg:
                await interaction.followup.send(f"Insufficient balance to transfer ${decimal_amount:,.2f}.")
            elif "not registered" in msg:
                await interaction.followup.send(f"Transfer failed, make sure you both have a bank account (`/register`).")
            else:
                await interaction.followup.send(msg)


@tree.command(name="create_guild", description="Create a new guild")
@app_commands.describe(name="Guild name")
async def create_guild_cmd(interaction: discord.Interaction, name: str):
    await interaction.response.defer()

    stripped = name.strip()
    if not 0 < len(stripped) <= 30:
        await interaction.followup.send("Guild name must be 30 characters or less.")
        return

    with SessionLocal() as session:
        try:
            create_guild(session, name=stripped, captain_discord_id=str(interaction.user.id))
            salary = get_salary(session, str(interaction.user.id))
            await interaction.followup.send(
                f"Successfully created your guild: **{stripped}**! 🏛️\n"
                f"Members' terminal deposits now go to its treasury, which pays everyone **${salary:,.2f}** "
                f"each hour. Change that with `/guild_salary`."
            )
        except ValueError as e:
            msg = str(e)
            if "already exists" in msg:
                await interaction.followup.send(f"A guild named **{stripped}** already exists.")
            elif "already in a guild" in msg:
                await interaction.followup.send("You're already in a guild.")
            elif "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            else:
                await interaction.followup.send(msg)


@tree.command(name="join_guild", description="Request to join a guild")
@app_commands.describe(guild_name="Name of the guild you want to join")
async def join_guild_cmd(interaction: discord.Interaction, guild_name: str):
    await interaction.response.defer()
    with SessionLocal() as session:
        try:
            discord_id = str(interaction.user.id)
            get_player(session, discord_id)

            if is_in_guild(session, discord_id):
                await interaction.followup.send("You're already in a guild.")
                return

            guild = get_guild_by_name(session, guild_name)
            captain_player = get_guild_captain(session, guild.id)
            captain_discord = await interaction.guild.fetch_member(int(captain_player.discord_id))

        except ValueError as e:
            msg = str(e)
            if "not registered" in msg:
                await interaction.followup.send("You do not have an account! Use `/register` !")
            else:
                await interaction.followup.send(msg)
            return

    # Build the request embed
    embed = discord.Embed(
        title="Guild Join Request",
        description=(
            f"<@{interaction.user.id}> wants to join **{guild_name}**.\n\n"
            f"<@{captain_discord.id}>, do you want to accept them?\n\n"
            f"Members' terminal deposits go to the guild treasury, and everyone is paid the same hourly salary from it."
        ),
        color=discord.Color.blue(),
    )
    embed.set_thumbnail(url=interaction.user.display_avatar.url)
    embed.set_footer(text="This request expires in 5 minutes.")

    view = GuildJoinRequestView(
        applicant=interaction.user,
        captain=captain_discord,
        timeout=300,
    )
    msg = await interaction.followup.send(embed=embed, view=view)
    view.message = msg


@tree.command(name="leave_guild", description="Leave the guild you're currently in")
async def leave_guild_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            discord_id = str(interaction.user.id)
            guild = get_guild(session, discord_id)
            guild_name = guild.name
            leave_guild(session, discord_id)
            await interaction.followup.send(f"<@{interaction.user.id}> has left **{guild_name}**.")
        except ValueError as e:
            msg = str(e)
            if "transfer captaincy" in msg:
                await interaction.followup.send(
                    "You're the captain — transfer captaincy or disband the guild before leaving."
                )
            elif "not in a guild" in msg:
                await interaction.followup.send("You're not in a guild.")
            elif "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            else:
                await interaction.followup.send(msg)


@tree.command(name="disband_guild", description="Disband your guild (captain only)")
async def disband_guild_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            guild = get_guild(session, str(interaction.user.id))
            shop_ids = [t.id for t in get_terminals_by_guild(session, guild.id)]
            guild_name = disband_guild(session, str(interaction.user.id))
            await interaction.followup.send(f"**{guild_name}** has been disbanded.")
            for shop_id in shop_ids:
                await manager.disconnect_after_transaction(shop_id)
        except PermissionError:
            await interaction.followup.send("Only the captain can disband the guild.")
        except ValueError as e:
            msg = str(e)
            if "Drain the guild account" in msg:
                await interaction.followup.send(
                    "Your guild account must be empty before disbanding. Withdraw all funds first."
                )
            elif "not in a guild" in msg:
                await interaction.followup.send("You're not in a guild.")
            elif "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            else:
                await interaction.followup.send(msg)
        except Exception as e:
            logger.error(f"disband_guild unexpected error: {e}", exc_info=True)
            await interaction.followup.send("Something went wrong, please try again.")


@tree.command(name="set_role", description="Change a guild member's role (captain only)")
@app_commands.describe(
    member="Member to update",
    role="New role to assign"
)
@app_commands.choices(role=[
    app_commands.Choice(name="Officer", value="officer"),
    app_commands.Choice(name="Member", value="member"),
])
async def set_role_cmd(interaction: discord.Interaction, member: discord.Member, role: app_commands.Choice[str]):
    await interaction.response.defer()

    if member.id == interaction.user.id:
        await interaction.followup.send("You cannot change your own role.")
        return

    with SessionLocal() as session:
        try:
            set_member_role(
                session,
                captain_discord_id=str(interaction.user.id),
                target_discord_id=str(member.id),
                new_role=GuildRole[role.value],
            )
            await interaction.followup.send(
                f"<@{member.id}> is now a guild **{role.name}**."
            )
        except PermissionError:
            await interaction.followup.send("Only the captain can change member roles.")
        except ValueError as e:
            msg = str(e)
            if "not in your guild" in msg:
                await interaction.followup.send(f"<@{member.id}> is not in your guild.")
            elif "transfer_captaincy" in msg:
                await interaction.followup.send("Use `/transfer_captaincy` to transfer leadership.")
            elif "not registered" in msg:
                await interaction.followup.send("One of you has not registered, use `/register` first.")
            else:
                await interaction.followup.send(msg)


@tree.command(name="transfer_captaincy", description="Transfer guild leadership to another member (captain only)")
@app_commands.describe(member="Member to transfer captaincy to")
async def transfer_captaincy_cmd(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer()

    if member.id == interaction.user.id:
        await interaction.followup.send("You cannot transfer captaincy to yourself.")
        return

    with SessionLocal() as session:
        try:
            discord_id = str(interaction.user.id)
            if not can_manage_members(session, discord_id):
                await interaction.followup.send("Only the captain can transfer captaincy.")
                return

            if not is_in_guild(session, str(member.id)):
                await interaction.followup.send(f"<@{member.id}> is not in your guild.")
                return

            guild = get_guild(session, discord_id)
            guild_name = guild.name

        except ValueError as e:
            msg = str(e)
            if "not registered" in msg:
                await interaction.followup.send("One of you has not registered, use `/register` first.")
            else:
                await interaction.followup.send(msg)

    embed = discord.Embed(
        title="⚠️ Transfer Captaincy",
        description=(
            f"Are you sure you want to transfer captaincy of **{guild_name}** to <@{member.id}>?\n\n"
            f"You will be demoted to officer. This cannot be undone without their cooperation."
        ),
        color=discord.Color.orange(),
    )
    embed.set_footer(text="This confirmation expires in 2 minutes.")

    view = TransferCaptaincyView(captain=interaction.user, new_captain=member, timeout=120)
    msg = await interaction.followup.send(embed=embed, view=view)
    view.message = msg


@tree.command(name="guild_deposit", description="Deposit money into your guild account")
@app_commands.describe(amount="Amount to deposit")
async def guild_deposit_cmd(interaction: discord.Interaction, amount: str):
    await interaction.response.defer()

    try:
        decimal_amount = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        await interaction.followup.send("Invalid amount.")
        return

    if decimal_amount < Decimal("0.01"):
        await interaction.followup.send("Amount must be $0.01 or more.")
        return

    with SessionLocal() as session:
        try:
            discord_id = str(interaction.user.id)

            if not is_in_guild(session, discord_id):
                await interaction.followup.send("You are not in a guild.")
                return

            guild = get_guild(session, discord_id)
            guild_deposit(session, discord_id, decimal_amount)

            await interaction.followup.send(
                f"Successfully deposited **${decimal_amount:,.2f}** into **{guild.name}**."
            )

        except ValueError as e:
            msg = str(e)
            if "Insufficient" in msg:
                await interaction.followup.send(f"Insufficient funds to deposit **${decimal_amount:,.2f}**.")
            elif "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            elif "already registered" in msg:
                await interaction.followup.send("You already registered!")
            else:
                await interaction.followup.send(msg)


@tree.command(name="guild_withdraw", description="Withdraw money from your guild account")
@app_commands.describe(amount="Amount to withdraw")
async def guild_withdraw_cmd(interaction: discord.Interaction, amount: str):
    await interaction.response.defer()

    try:
        decimal_amount = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        await interaction.followup.send("Invalid amount.")
        return

    if decimal_amount < Decimal("0.01"):
        await interaction.followup.send("Amount must be $0.01 or more.")
        return

    with SessionLocal() as session:
        try:
            discord_id = str(interaction.user.id)
            get_player(session, discord_id)

            if not is_in_guild(session, discord_id):
                await interaction.followup.send("You are not in a guild.")
                return

            guild = get_guild(session, discord_id)
            guild_name = guild.name

            # Officers and captains go through immediately
            if can_withdraw(session, discord_id):
                guild_withdraw(session, discord_id, decimal_amount)
                await interaction.followup.send(
                    f"Successfully withdrew **${decimal_amount:,.2f}** from **{guild_name}**."
                )
                return

            # Members need approval, check guild funds before creating the request
            guild_bal = get_guild_bal(session, discord_id)
            if guild_bal < decimal_amount:
                await interaction.followup.send(
                    f"Insufficient guild funds. The guild balance is **${guild_bal:,.2f}**."
                )
                return

        except ValueError as e:
            msg = str(e)
            if "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            else:
                await interaction.followup.send(msg)
            return

    embed = discord.Embed(
        title="Guild Withdrawal Request",
        description=(
            f"<@{interaction.user.id}> is requesting a withdrawal of **${decimal_amount:,.2f}** "
            f"from **{guild_name}**.\n\n"
            f"An officer or captain must approve this request."
        ),
        color=discord.Color.blue(),
    )
    embed.set_footer(text="This request expires in 5 minutes.")

    view = GuildWithdrawRequestView(
        applicant=interaction.user,
        guild_name=guild_name,
        amount=decimal_amount,
        timeout=300,
    )
    msg = await interaction.followup.send(embed=embed, view=view)
    view.message = msg

@tree.command(name="guild_salary", description="Set what every guild member is paid each hour (captain only)")
@app_commands.describe(amount="Hourly pay per member, or 0 to turn salaries off")
async def guild_salary_cmd(interaction: discord.Interaction, amount: str):
    await interaction.response.defer()

    try:
        salary = Decimal(amount.strip().lstrip("$").replace(",", "")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        salary = None
    if salary is None or not salary.is_finite():
        await interaction.followup.send("Invalid amount.")
        return

    with SessionLocal() as session:
        try:
            discord_id = str(interaction.user.id)
            set_salary(session, discord_id, salary)
            members = len(get_guild_members(session, discord_id))
        except PermissionError:
            await interaction.followup.send("Only the captain can change the salary.")
            return
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    if not salary:
        await interaction.followup.send("Salaries are now turned off.")
        return
    await interaction.followup.send(
        f"Every member will now be paid **${salary:,.2f}** each hour. "
        f"With {members} member{'s' if members != 1 else ''}, that costs the treasury **${salary * members:,.2f}** an hour."
    )


@tree.command(name="guild_info", description="View your guild's details")
async def guild_info_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            discord_id = str(interaction.user.id)

            if not is_in_guild(session, discord_id):
                await interaction.followup.send("You are not in a guild.")
                return

            guild = get_guild(session, discord_id)
            guild_bal = get_guild_bal(session, discord_id)
            members = get_guild_members(session, discord_id)
            salary = get_salary(session, discord_id)

        except ValueError as e:
            msg = str(e)
            if "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            else:
                await interaction.followup.send(msg)
            return

    role_order = {GuildRole.captain: 0, GuildRole.officer: 1, GuildRole.member: 2}
    role_emoji = {GuildRole.captain: "👑", GuildRole.officer: "⚔️", GuildRole.member: "🛡️"}

    member_lines = [
        f"{role_emoji[m.role]} <@{p.discord_id}>"
        + (f" ({p.mc_username})" if p.mc_username else "")
        + f" — {m.role.value.capitalize()}"
        for p, m in sorted(members, key=lambda x: role_order[x[1].role])
    ]

    embed = discord.Embed(
        title=f"🏛️ {guild.name}",
        description="\n".join(member_lines),
        color=discord.Color.blue(),
    )
    embed.add_field(name="Treasury", value=f"${guild_bal:.2f}", inline=True)
    embed.add_field(name="Members", value=str(len(members)), inline=True)
    if salary:
        cost     = salary * len(members)
        paydays  = int(guild_bal // cost)
        embed.add_field(
            name="Hourly Salary",
            value=(
                f"${salary:,.2f} each, ${cost:,.2f} in total\n"
                + (f"The treasury covers {paydays:,} payday{'s' if paydays != 1 else ''}" if paydays
                   else "⚠️ The treasury can't cover the next payday")
            ),
            inline=False,
        )
    else:
        embed.add_field(name="Hourly Salary", value="Off", inline=False)
    await interaction.followup.send(embed=embed)


@tree.command(name="guild_leaderboard", description="View the guild leaderboard")
async def guild_leaderboard_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            guilds = get_all_guilds(session)
        except ValueError as e:
            msg = str(e)
            if "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            else:
                await interaction.followup.send(msg)
            return

    if not guilds:
        await interaction.followup.send("No guilds exist yet.")
        return

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [
        f"{medals.get(i + 1, f'`#{i + 1}`')} **{guild.name}** — ${balance:,.2f}"
        for i, (guild, balance) in enumerate(guilds)
    ]

    embed = discord.Embed(
        title="🏆 Guild Leaderboard",
        description="\n".join(lines),
        color=discord.Color.gold(),
    )
    embed.set_footer(text=f"{len(guilds)} guild{'s' if len(guilds) != 1 else ''} total")
    await interaction.followup.send(embed=embed)


@tree.command(name="kick_member", description="Kick a member from your guild (captain only)")
@app_commands.describe(member="Member to kick")
async def kick_member_cmd(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer()

    if member.id == interaction.user.id:
        await interaction.followup.send("You cannot kick yourself. Use `/leave_guild` instead.")
        return

    with SessionLocal() as session:
        try:
            remove_member(session, str(interaction.user.id), str(member.id))
            await interaction.followup.send(
                f"<@{member.id}> has been kicked from the guild."
            )
            try:
                await member.send("You have been kicked from your guild.")
            except discord.Forbidden:
                pass
        except PermissionError:
            await interaction.followup.send("Only captains can kick members.")
        except ValueError as e:
            msg = str(e)
            if "not in your guild" in msg:
                await interaction.followup.send(f"<@{member.id}> is not in your guild.")
            elif "leave_guild" in msg:
                await interaction.followup.send("You cannot kick yourself.")
            elif "not registered" in msg:
                await interaction.followup.send(f"One of you does not have a bank account. Use `/register`.")
            else:
                await interaction.followup.send(msg)


# Admin commands (zz_ prefix)

@tree.command(name="zz_change_player_bal", description="[ADMIN] Change's a user's account balance by a given quantity")
@app_commands.describe(amount="Amount of money", member="Player's account you want to adjust")
@app_commands.check(is_admin)
async def zz_change_player_bal(interaction: discord.Interaction, member: discord.Member, amount: str):
    await interaction.response.defer()
    try:
        decimal_amount = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        await interaction.followup.send("Invalid amount.")
        return

    try:
        with SessionLocal() as session:
            new_bal = admin_change_player_bal(session, str(member.id), decimal_amount)
            await interaction.followup.send(f"<@{member.id}>'s balance has been changed by ${decimal_amount:,.2f} to ${new_bal:,.2f}.")
    except ValueError as e:
        msg = str(e)
        if "not registered" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
        else:
            await interaction.followup.send(msg)


# -------- PREDICTION MARKET COMMANDS --------

@tree.command(name="prediction_bet", description="Place a bet on the active prediction")
@app_commands.describe(side="Side to bet on", amount="Amount to bet")
@app_commands.choices(side=[
    app_commands.Choice(name="Yes", value="yes"),
    app_commands.Choice(name="No", value="no"),
])
async def bet_cmd(interaction: discord.Interaction, side: app_commands.Choice[str], amount: str):
    await interaction.response.defer()

    try:
        decimal_amount = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        await interaction.followup.send("Invalid amount.")
        return

    if decimal_amount < Decimal("0.01"):
        await interaction.followup.send("Bet must be at least $0.01.")
        return

    with SessionLocal() as session:
        try:
            place_bet(session, str(interaction.user.id), decimal_amount, PredictionSide[side.value])
            await interaction.followup.send(
                f"<@{interaction.user.id}> placed a **${decimal_amount:,.2f}** bet on **{side.name}**! 🎲"
            )
        except ValueError as e:
            msg = str(e)
            if "No player account" in msg:
                await interaction.followup.send("You don't have a bank account yet. Use `/register` first!")
            else:
                await interaction.followup.send(msg)


@tree.command(name="prediction", description="View the active prediction and all bets")
async def prediction_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        prediction = get_active_prediction(session)
        if not prediction:
            await interaction.followup.send("There is no active prediction right now.")
            return

        bets = get_bets(session, prediction.id)
        totals = get_prediction_totals(session, prediction.id)

    total_pot = totals[PredictionSide.yes] + totals[PredictionSide.no]

    yes_bets = [b for b in bets if b.side == PredictionSide.yes]
    no_bets  = [b for b in bets if b.side == PredictionSide.no]

    def bet_lines(bet_list):
        if not bet_list:
            return "*No bets yet*"
        return "\n".join(
            f"<@{b.discord_id}> — **${b.amount:,.2f}**"
            for b in bet_list
        )

    embed = discord.Embed(
        title=f"🎲 {prediction.question}",
        color=discord.Color.blue(),
    )
    embed.add_field(
        name=f"✅ Yes — ${totals[PredictionSide.yes]:,.2f}",
        value=bet_lines(yes_bets),
        inline=True,
    )
    embed.add_field(
        name=f"❌ No — ${totals[PredictionSide.no]:,.2f}",
        value=bet_lines(no_bets),
        inline=True,
    )
    embed.set_footer(text=f"Total pot: ${total_pot:,.2f}")
    await interaction.followup.send(embed=embed)


# Admin commands (zz_ prefix)

@tree.command(name="zz_create_prediction", description="[ADMIN] Create a new prediction market")
@app_commands.describe(question="The prediction question")
@app_commands.check(is_admin)
async def zz_create_prediction(interaction: discord.Interaction, question: str):
    await interaction.response.defer()
    with SessionLocal() as session:
        try:
            prediction = create_prediction(session, question.strip(), str(interaction.user.id))
            embed = discord.Embed(
                title="Prediction created! 🎲",
                description=f"# **{prediction.question}**",
                color=discord.Color.pink(),
            )
            embed.set_footer(text="Use /prediction_bet to place a bet!")

            await interaction.followup.send(embed=embed)
        except ValueError as e:
            await interaction.followup.send(str(e))


@tree.command(name="zz_resolve_prediction", description="[ADMIN] Resolve the active prediction")
@app_commands.choices(outcome=[
    app_commands.Choice(name="Yes", value="yes"),
    app_commands.Choice(name="No", value="no"),
])
@app_commands.check(is_admin)
async def zz_resolve_prediction(interaction: discord.Interaction, outcome: app_commands.Choice[str]):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            prediction = get_active_prediction(session)
            if not prediction:
                await interaction.followup.send("There is no active prediction to resolve.")
                return

            totals = get_prediction_totals(session, prediction.id)
            total_pot = totals[PredictionSide.yes] + totals[PredictionSide.no]
            question = prediction.question

            results = resolve_prediction(session, prediction.id, PredictionSide[outcome.value])

        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    color = discord.Color.red() if outcome.name == "No" else discord.Color.green()
    embed = discord.Embed(
                title="Prediction resolved! 🎲",
                description=(
                    f"**{question}** resolved as **{outcome.name}**!\n\n"
                    f"Total pot of **${total_pot:,.2f}** distributed to winners. 🏆"
                ),
                color=color,
    )

    await interaction.followup.send(embed=embed)

    # DM each participant
    for discord_id, result in results.items():
        try:
            user = await interaction.client.fetch_user(int(discord_id))
            if user is None:
                logger.info(f"User {discord_id} not found, skipping")
                continue

            winning_bet = result["winning_bet"]
            losing_bet  = result["losing_bet"]
            payout      = result["payout"]
            won         = result["won"]
            net         = payout - (winning_bet + losing_bet)

            if won is None:
                dm_embed = discord.Embed(
                    title="Prediction Resolved",
                    description=question,
                    color=discord.Color.gold()
                )
                dm_embed.add_field(
                    name="Result",
                    value=(
                        "Nobody bet on the winning side.\n"
                        f"Your total bet of **${result['refund']:,.2f}** has been refunded."
                    ),
                    inline=False
                )
            elif won:
                dm_embed = discord.Embed(
                    title="Prediction Resolved ✅",
                    description=f"{question}",
                    color=discord.Color.green()
                )
                dm_embed.add_field(name="Outcome", value=f"**{outcome.name}**", inline=False)
                if winning_bet > 0:
                    dm_embed.add_field(
                        name="Winning Bet",
                        value=f"**${winning_bet:,.2f}** → **${payout:,.2f}**",
                        inline=True
                    )
                if losing_bet > 0:
                    dm_embed.add_field(
                        name="Losing Bet",
                        value=f"**${losing_bet:,.2f}** → **$0.00**",
                        inline=True
                    )
                dm_embed.add_field(
                    name="Net Result",
                    value=f"**{'+' if net >= 0 else ''}${net:,.2f}** 🎉",
                    inline=False
                )
            else:
                total_bet = winning_bet + losing_bet
                dm_embed = discord.Embed(
                    title="Prediction Resolved ❌",
                    description=f"{question}",
                    color=discord.Color.red()
                )
                dm_embed.add_field(name="Outcome", value=f"**{outcome.name}** — You lost", inline=False)
                dm_embed.add_field(
                    name="Bet Summary",
                    value=(
                        f"Total Bet: **${total_bet:,.2f}**\n"
                        f"Payout: **$0.00**\n"
                        f"Loss: **-${total_bet:,.2f}** 😔"
                    ),
                    inline=False
                )

            await user.send(embed=dm_embed)
            logger.info(f"DM sent to {discord_id}")

        except discord.Forbidden:
            logger.info(f"Forbidden — {discord_id} has DMs closed")
        except discord.NotFound:
            logger.info(f"NotFound — {discord_id} doesn't exist")
        except Exception as e:
            logger.info(f"Unexpected error DMing {discord_id}: {e}")


@tree.command(name="zz_refund_prediction", description="[ADMIN] Refund all bets on the active prediction")
@app_commands.check(is_admin)
async def zz_refund_prediction(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            prediction = get_active_prediction(session)
            if not prediction:
                await interaction.followup.send("There is no active prediction to refund.")
                return

            question = prediction.question
            bets = refund_prediction(session, prediction.id)

        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    embed = discord.Embed(
        title=f"Prediction for **{question}** cancelled",
        description=f"All **{len(bets)}** bet{'s' if len(bets) != 1 else ''} have been refunded. 💸",
        color=discord.Color.yellow()
    )
    await interaction.followup.send(embed=embed)

    for bet in bets:
        try:
            user = await interaction.client.fetch_user(int(bet.discord_id))
            dm_embed = discord.Embed(
                title=f"Prediction cancelled: **{question}**",
                description=f"Your bets have been refunded. 💸",
                color=discord.Color.yellow()
            )
            await user.send(embed=dm_embed)
        except (discord.Forbidden, discord.NotFound):
            pass


# -------- MATERIALS MARKET/BANK TERMINAL COMMANDS --------
# Regular commands
@tree.command(name="exchange_rates", description="View current material exchange rates")
async def exchange_rates_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            rates = get_all_spot_prices(session)
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    lines = []
    for r in sorted(rates, key=lambda r: r["spot_price"], reverse=True):
        unit   = "per ingot" if r["units_per_ingot"] > 1 else "each"
        price  = f"${r['spot_price']:,.2f} {unit}"
        supply = f"{r['current_supply'] // r['units_per_ingot']:,}"
        fixed  = " *(fixed)*" if r["fixed_price"] else ""
        lines.append(f"**{r['name']}**: {price}{fixed} | Supply: {supply}")

    embed = discord.Embed(
        title="📊 Exchange Rates",
        description="\n".join(lines),
        color=discord.Color.gold(),
    )
    await interaction.followup.send(embed=embed)


# Admin commands

@tree.command(name="zz_sim_deposit", description="[ADMIN] Simulate a material deposit")
@app_commands.describe(member="Player to deposit for", material="Material to deposit", quantity="Ingots (or diamonds) to deposit")
@app_commands.choices(material=material_choices)
@app_commands.check(is_admin)
async def zz_sim_deposit(interaction: discord.Interaction, member: discord.Member, material: app_commands.Choice[str], quantity: int):
    await interaction.response.defer()

    if quantity <= 0:
        await interaction.followup.send("Quantity must be positive.")
        return

    with SessionLocal() as session:
        try:
            units = get_material(session, material.value).units_per_ingot
            result = process_deposit(
                session,
                str(member.id),
                [{"mc_id": material.value, "quantity": quantity * units}]
            )
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    b = result["breakdown"][0]
    embed = discord.Embed(
        title="🧪 Simulated Deposit",
        description=f"Deposited on behalf of <@{member.id}>",
        color=discord.Color.green(),
    )
    embed.add_field(name="Material", value=b["material"], inline=True)
    embed.add_field(name="Quantity", value=format_amount(b["quantity"], b["units_per_ingot"]), inline=True)
    embed.add_field(name="Value", value=f"**${b['value']:,.2f}**", inline=True)
    embed.add_field(name="New Supply", value=format_amount(b["new_supply"], b["units_per_ingot"]), inline=True)
    embed.add_field(name="New Spot Price", value=f"${b['spot_price']:,.2f}", inline=True)
    embed.add_field(name="Total Credited", value=f"**${result['total']:,.2f}**", inline=False)
    embed.add_field(name="Paid to", value=result["guild"] or "Their account", inline=False)
    await interaction.followup.send(embed=embed)


@tree.command(name="zz_sim_withdrawal", description="[ADMIN] Simulate a material withdrawal")
@app_commands.describe(member="Player to withdraw for", material="Material to withdraw", quantity="Ingots (or diamonds) to withdraw")
@app_commands.choices(material=material_choices)
@app_commands.check(is_admin)
async def zz_sim_withdrawal(interaction: discord.Interaction, member: discord.Member, material: app_commands.Choice[str], quantity: int):
    await interaction.response.defer()

    if quantity <= 0:
        await interaction.followup.send("Quantity must be positive.")
        return

    with SessionLocal() as session:
        try:
            units = get_material(session, material.value).units_per_ingot
            result = process_withdrawal(
                session,
                str(member.id),
                [{"mc_id": material.value, "quantity": quantity * units}]
            )
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    b = result["breakdown"][0]
    embed = discord.Embed(
        title="🧪 Simulated Withdrawal",
        description=f"Withdrawn on behalf of <@{member.id}>",
        color=discord.Color.red(),
    )
    embed.add_field(name="Material", value=b["material"], inline=True)
    embed.add_field(name="Quantity", value=format_amount(b["quantity"], b["units_per_ingot"]), inline=True)
    embed.add_field(name="Cost", value=f"**${b['cost']:,.2f}**", inline=True)
    embed.add_field(name="New Supply", value=format_amount(b["new_supply"], b["units_per_ingot"]), inline=True)
    embed.add_field(name="New Spot Price", value=f"${b['spot_price']:,.2f}", inline=True)
    embed.add_field(name="Total Debited", value=f"**${result['total_cost']:,.2f}**", inline=False)
    await interaction.followup.send(embed=embed)


@tree.command(name="zz_bank_supply", description="[ADMIN] View current vault supply for all materials")
@app_commands.describe(ephemeral="Send as ephemeral message (default: DM)")
@app_commands.check(is_admin)
async def zz_bank_supply(interaction: discord.Interaction, ephemeral: bool = False):
    await interaction.response.defer(ephemeral=ephemeral)

    with SessionLocal() as session:
        try:
            rates    = get_all_spot_prices(session)
            reserved = get_reserved(session)
            size_mb  = database_size_mb(session)
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=ephemeral)
            return

    embed = discord.Embed(
        title="🏦 Vault Supply",
        color=discord.Color.blue(),
    )

    for r in rates:
        supply_pct = (r["current_supply"] / r["ideal_supply"] * 100) if r["ideal_supply"] > 0 else 0
        bar_filled = min(int(supply_pct / 10), 10)
        oversupply = supply_pct > 100
        bar = "█" * bar_filled + ("░" * (10 - bar_filled) if not oversupply else "")
        supply_str = f"{r['current_supply'] // r['units_per_ingot']:,} / {r['ideal_supply'] // r['units_per_ingot']:,}"

        held = reserved.get(r["mc_id"], 0)
        held_str = f"+ {format_amount(held, r['units_per_ingot'])} held for orders\n" if held else ""

        embed.add_field(
            name=r["name"],
            value=(
                f"`{bar}` {supply_pct:.1f}%{'  ⚠️ OVERSUPPLIED' if oversupply else ''}\n"
                f"{supply_str}\n"
                f"{held_str}"
                f"Spot: **${r['spot_price']:,.2f}**"
            ),
            inline=True,
        )

    embed.set_footer(text=f"Database size: {size_mb:.1f} MB")

    if ephemeral:
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.followup.send("Check your DMs!", ephemeral=True)
        await interaction.user.send(embed=embed)

@tree.command(name="claim_terminal", description="Claim a bank terminal or guild shop so you can use it")
@app_commands.describe(terminal_id="ID shown on the monitor")
async def claim_terminal_cmd(interaction: discord.Interaction, terminal_id: int):
    await interaction.response.defer()

    discord_id = str(interaction.user.id)

    with SessionLocal() as session:
        from app.services.terminals import _get_terminal
        from app.models.terminal import TerminalType
        try:
            terminal = _get_terminal(session, terminal_id)
            if terminal.type not in (TerminalType.bank, TerminalType.shop):
                await interaction.followup.send("That is not a bank terminal or shop.")
                return
            is_shop = terminal.type == TerminalType.shop
            if not terminal.active:
                await interaction.followup.send("That terminal is currently inactive.")
                return
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    if not manager.is_connected(terminal_id):
        await interaction.followup.send("That terminal is not currently online.")
        return

    claimed = manager.claim(terminal_id, discord_id, interaction.channel_id)
    if not claimed:
        claimant = manager.get_claimant(terminal_id)
        await interaction.followup.send(
            f"This terminal is currently claimed by <@{claimant}>. Try again in a moment."
        )
        return

    # Send claim_active to terminal with display name and discord_id
    p = interaction.user
    display = p.nick if hasattr(p, 'nick') and p.nick else p.display_name
    with SessionLocal() as session:
        from app.services.banking import get_player
        try:
            player = get_player(session, discord_id)
            mc_name = player.mc_username
        except ValueError:
            mc_name = None

    await manager.send(terminal_id, {
        "type": "claim_active",
        "payload": {
            "discord_id":   discord_id,
            "display_name": mc_name or display,
        }
    })

    embed = discord.Embed(
        title="🛒 Shop Claimed" if is_shop else "🏦 Terminal Claimed",
        description=(
            f"You have claimed **Terminal #{terminal_id}**.\n\n"
            + (
                "Use `/buy` with a listing number from the monitor.\n" if is_shop
                else "Place your items in the barrel, then wait for the confirmation prompt.\n"
            ) +
            f"Your claim expires in **2 minutes**."
        ),
        color=discord.Color.blue(),
    )
    embed.set_footer(text="Use /release_claim if you change your mind.")
    await interaction.followup.send(embed=embed)


@tree.command(name="release_claim", description="Release your claim on a terminal or shop")
@app_commands.describe(terminal_id="ID of the terminal")
async def release_claim_cmd(interaction: discord.Interaction, terminal_id: int):
    await interaction.response.defer()

    discord_id = str(interaction.user.id)
    claimant   = manager.get_claimant(terminal_id)

    if claimant != discord_id:
        await interaction.followup.send("You don't have an active claim on this terminal.")
        return

    manager.release_claim(terminal_id, discord_id)
    await manager.send(terminal_id, {"type": "claim_released", "payload": {}})
    await interaction.followup.send("Your claim has been released.")


@tree.command(name="withdraw", description="Withdraw materials from the bank terminal")
@app_commands.describe(terminal_id="ID of the bank terminal to withdraw from", quantity="Ingots (or diamonds) to withdraw")
@app_commands.choices(material=material_choices)
async def withdraw_cmd(
    interaction: discord.Interaction,
    terminal_id: int,
    material: app_commands.Choice[str],
    quantity: int,
):
    await interaction.response.defer()

    if quantity <= 0:
        await interaction.followup.send("Quantity must be positive.")
        return

    discord_id = str(interaction.user.id)

    if not manager.is_connected(terminal_id):
        await interaction.followup.send("That terminal is not currently online.")
        return
    
    claimant = manager.get_claimant(terminal_id)
    if claimant != discord_id:
        await interaction.followup.send(
            "You must claim this terminal first with `/claim_terminal` before withdrawing."
        )
        return

    with SessionLocal() as session:
        try:
            check_no_open_orders(session, discord_id)
            mat   = get_material(session, material.value)
            units = quantity * mat.units_per_ingot
            mat_name = mat.name
            amount_text = format_amount(units, mat.units_per_ingot)
            check_barrel_space(terminal_id, [{"mc_id": material.value, "quantity": units}])
            cost  = quote_withdrawal(session, material.value, units)

            bal = get_player_bal(session, discord_id)
            if bal < cost:
                await interaction.followup.send(
                    f"Insufficient funds. Withdrawal costs **${cost:,.2f}**, "
                    f"your balance is **${bal:,.2f}**."
                )
                return

        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    embed = discord.Embed(
        title="💸 Withdrawal Confirmation",
        color=discord.Color.orange(),
    )
    embed.add_field(name="Material", value=mat_name,           inline=True)
    embed.add_field(name="Quantity", value=amount_text,         inline=True)
    embed.add_field(name="Cost",     value=f"**${cost:,.2f}**", inline=True)
    embed.add_field(name="Terminal", value=f"#{terminal_id}",   inline=True)
    embed.set_footer(text="You have 60 seconds to confirm. Collect items from the terminal barrel.")

    view = WithdrawalConfirmView(
        discord_id=discord_id,
        terminal_id=terminal_id,
        items=[{"mc_id": material.value, "quantity": units}],
        total_cost=cost,
        timeout=60,
    )
    msg = await interaction.followup.send(embed=embed, view=view)
    view.message = msg


# Admin commands
# -------- PURCHASE ORDERS --------

@tree.command(name="order", description="Buy a material automatically once it's cheap enough")
@app_commands.describe(
    quantity="Ingots (or diamonds) to buy",
    max_total="The most you'll pay for the whole order",
)
@app_commands.choices(material=material_choices)
async def order_cmd(
    interaction: discord.Interaction,
    material: app_commands.Choice[str],
    quantity: int,
    max_total: str,
):
    await interaction.response.defer()
    discord_id = str(interaction.user.id)

    try:
        maximum = Decimal(max_total.replace("$", "").replace(",", "")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if not maximum.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        await interaction.followup.send("Invalid maximum price.")
        return

    with SessionLocal() as session:
        try:
            units    = quantity * get_material(session, material.value).units_per_ingot
            order_id = place_order(session, discord_id, material.value, units, maximum)
            order    = get_order(session, discord_id)
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    embed = discord.Embed(
        title=f"📝 Order #{order_id} Placed",
        description=(
            f"**{order['description']}** for at most **${maximum:,.2f}**.\n\n"
            f"You'll be charged when it fills, and sent a DM. Until then you can still spend and transfer "
            f"money, but you can't use `/withdraw` unless you cancel the order."
        ),
        color=discord.Color.blue(),
    )
    embed.set_footer(text=f"Orders ahead of you for this material: {order['ahead']}")
    await interaction.followup.send(embed=embed)
    # on_app_command_completion fills it right away if it already can be


@tree.command(name="orders", description="View your purchase order")
async def orders_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        order = get_order(session, str(interaction.user.id))

    if not order:
        await interaction.followup.send("You have no purchase order.")
        return

    if order["status"] == OrderStatus.open:
        state = (
            f"Up to **${order['max_total']:,.2f}**\n"
            f"Waiting for {order['waiting_for']}\n"
            f"Orders ahead of you: {order['ahead']}"
        )
    elif order["status"] == OrderStatus.ready:
        state = "✅ Filled. Claim a bank terminal and use `/collect`."
    else:
        state = "Being dispensed"

    await interaction.followup.send(embed=discord.Embed(
        title=f"📝 Order #{order['id']}",
        description=f"**{order['description']}**\n{state}",
        color=discord.Color.blue(),
    ))


@tree.command(name="cancel_order", description="Cancel your open purchase order")
async def cancel_order_cmd(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            order_id = cancel_order(session, str(interaction.user.id))
        except ValueError as e:
            await interaction.followup.send(str(e))
            return
    await interaction.followup.send(f"Order **#{order_id}** cancelled.")


@tree.command(name="collect", description="Collect your filled purchase order from a bank terminal")
@app_commands.describe(terminal_id="ID of the bank terminal you've claimed")
async def collect_cmd(interaction: discord.Interaction, terminal_id: int):
    await interaction.response.defer()
    discord_id = str(interaction.user.id)

    if manager.get_claimant(terminal_id) != discord_id:
        await interaction.followup.send(
            "You must claim this terminal first with `/claim_terminal` before collecting."
        )
        return

    with SessionLocal() as session:
        try:
            description = await collect_order(session, discord_id, terminal_id)
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    manager.release_claim(terminal_id, discord_id)
    await interaction.followup.send(f"Dispensing **{description}**. Collect it from the terminal barrel.")


# -------- GUILD SHOPS --------

@tree.command(name="shop_create", description="Set up a shop for your guild (officers and captains)")
@app_commands.describe(name="Shop name", location="Where to find it, such as coordinates")
async def shop_create_cmd(interaction: discord.Interaction, name: str, location: str):
    await interaction.response.defer(ephemeral=True)

    with SessionLocal() as session:
        try:
            shop = create_shop(session, str(interaction.user.id), name, location)
            shop_name, shop_id, token = shop.name, shop.id, shop.token
        except (ValueError, PermissionError) as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return

    details = (
        f"**Shop created:** {shop_name}\n"
        f"**Terminal ID:** {shop_id}\n"
        f"**Token:** `{token}`\n"
        f"Put both at the top of `shop_terminal.lua` on the shop's computer. "
        f"Keep the token secret, since anyone who has it can control your shop."
    )
    try:
        await interaction.user.send(details)
    except discord.HTTPException:
        # Only they can see this reply, and the token isn't shown anywhere else
        await interaction.followup.send(f"I couldn't DM you, so save this now.\n\n{details}", ephemeral=True)
        return
    await interaction.followup.send(
        f"**{shop_name}** created with ID **{shop_id}**. Its token was sent to you by DM. "
        f"Add things to sell with `/shop_add`.",
        ephemeral=True,
    )


@tree.command(name="shop_add", description="Add a listing to your guild's shop (officers and captains)")
@app_commands.describe(
    terminal_id="ID of the shop",
    item_id="Minecraft item ID, such as minecraft:oak_log",
    quantity="How many items the buyer gets",
    price="Price for that many items together",
)
async def shop_add_cmd(interaction: discord.Interaction, terminal_id: int, item_id: str, quantity: int, price: str):
    await interaction.response.defer()

    try:
        decimal_price = Decimal(price.replace("$", "").replace(",", "")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if not decimal_price.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        await interaction.followup.send("Invalid price.")
        return

    with SessionLocal() as session:
        try:
            listing = add_listing(session, str(interaction.user.id), terminal_id, item_id, quantity, decimal_price)
            text = f"Listing **#{listing.id}** added: {quantity:,}x `{listing.item_name}` for **${decimal_price:,.2f}**."
        except (ValueError, PermissionError) as e:
            await interaction.followup.send(str(e))
            return
        await send_listings(session, terminal_id)
    await interaction.followup.send(text)


@tree.command(name="shop_remove", description="Remove a listing from your guild's shop (officers and captains)")
@app_commands.describe(listing_id="Listing number shown on the shop's monitor")
async def shop_remove_cmd(interaction: discord.Interaction, listing_id: int):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            terminal_id = remove_listing(session, str(interaction.user.id), listing_id)
        except (ValueError, PermissionError) as e:
            await interaction.followup.send(str(e))
            return
        await send_listings(session, terminal_id)
    await interaction.followup.send(f"Listing **#{listing_id}** removed.")


@tree.command(name="buy", description="Buy from a guild shop you've claimed")
@app_commands.describe(
    listing_id="Listing number shown on the shop's monitor",
    times="How many times to buy the listing (default 1)",
)
async def buy_cmd(interaction: discord.Interaction, listing_id: int, times: int = 1):
    await interaction.response.defer()
    discord_id = str(interaction.user.id)

    with SessionLocal() as session:
        try:
            purchase = await buy(session, discord_id, listing_id, times)
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    manager.release_claim(purchase["terminal_id"], discord_id)
    await interaction.followup.send(
        f"Buying {purchase['quantity']:,}x `{purchase['item_name']}` for **${purchase['price']:,.2f}** "
        f"(purchase **#{purchase['id']}**). Collect it from the shop's output barrel. "
        f"Anything that isn't dispensed will be refunded."
    )


@tree.command(name="find_item", description="Find guild shops selling an item")
@app_commands.describe(item="Item to search for, such as oak log")
async def find_item_cmd(interaction: discord.Interaction, item: str):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            results = find_item(session, item)
        except ValueError as e:
            await interaction.followup.send(str(e))
            return

    if not results:
        await interaction.followup.send("No shops are selling that.")
        return

    lines = []
    for r in results:
        stock = "Stock unknown (offline)" if r["stock"] is None else f"Stock: {r['stock']:,}"
        lines.append(
            f"**#{r['listing_id']}** {r['quantity']:,}x `{r['item_name']}` for **${r['price']:,.2f}** | {stock}\n"
            f"{r['shop']} (terminal {r['terminal_id']}) at {r['location']}"
        )
    embed = discord.Embed(title="🛒 Shop Listings", description="\n".join(lines), color=discord.Color.blue())
    embed.set_footer(text="At the shop, use /claim_terminal and then /buy.")
    await interaction.followup.send(embed=embed)


@tree.command(name="zz_refund_stale_purchases", description="[ADMIN] Refund shop purchases pending over 10 minutes")
@app_commands.check(is_admin)
async def zz_refund_stale_purchases(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        refunded = refund_stale_purchases(session)

    await interaction.followup.send(f"Stale shop purchases refunded: **{len(refunded)}**.")
    for p in refunded:
        await notify(
            p["discord_id"],
            f"The shop never finished purchase **#{p['id']}**. **${p['refund']:,.2f}** has been refunded.",
        )


@tree.command(name="zz_pending_withdrawals", description="[ADMIN] View all pending withdrawals")
@app_commands.check(is_admin)
async def zz_pending_withdrawals(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    with SessionLocal() as session:
        withdrawals = get_pending_withdrawals(session)

    if not withdrawals:
        await interaction.followup.send("No pending withdrawals.", ephemeral=True)
        return

    lines = [
        f"**#{w.id}** — <@{w.discord_id}> — Terminal {w.terminal_id} — "
        f"{w.items} — {w.created_at.strftime('%H:%M:%S UTC')}"
        for w in withdrawals
    ]

    embed = discord.Embed(
        title="⏳ Pending Withdrawals",
        description="\n".join(lines),
        color=discord.Color.orange(),
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


def _refund_result(withdrawal: PendingWithdrawal) -> str:
    if withdrawal.order_id:
        return f"Order #{withdrawal.order_id} is ready to `/collect` again."
    return f"${withdrawal.cost:,.2f} was refunded."


@tree.command(name="zz_refund_withdrawal", description="[ADMIN] Refund a specific pending withdrawal")
@app_commands.describe(withdrawal_id="ID of the pending withdrawal to refund")
@app_commands.check(is_admin)
async def zz_refund_withdrawal(interaction: discord.Interaction, withdrawal_id: int):
    await interaction.response.defer()

    with SessionLocal() as session:
        try:
            withdrawal = refund_pending_withdrawal(session, withdrawal_id)
            await interaction.followup.send(
                f"Withdrawal **#{withdrawal_id}** by <@{withdrawal.discord_id}> undone. {_refund_result(withdrawal)}"
            )
            try:
                user = await interaction.client.fetch_user(int(withdrawal.discord_id))
                if user:
                    await user.send(
                        f"Your withdrawal request **#{withdrawal_id}** could not be completed. "
                        f"{_refund_result(withdrawal)}"
                    )
            except discord.Forbidden:
                pass
        except ValueError as e:
            await interaction.followup.send(str(e))


@tree.command(name="zz_refund_stale_withdrawals", description="[ADMIN] Refund all withdrawals pending over 10 minutes")
@app_commands.check(is_admin)
async def zz_refund_stale_withdrawals(interaction: discord.Interaction):
    await interaction.response.defer()

    with SessionLocal() as session:
        refunded = [
            (w.discord_id, f"Your withdrawal request **#{w.id}** timed out. {_refund_result(w)}")
            for w in fail_stale_withdrawals(session)
        ]

    if not refunded:
        await interaction.followup.send("No stale withdrawals to refund.")
        return

    await interaction.followup.send(
        f"Refunded **{len(refunded)}** stale withdrawal{'s' if len(refunded) != 1 else ''}."
    )
    for discord_id, text in refunded:
        await notify(discord_id, text)


@tree.command(name="zz_create_terminal", description="[ADMIN] Create a new terminal")
@app_commands.describe(
    name="Terminal name",
    type="Terminal type",
    location="Optional location description",
)
@app_commands.choices(type=[
    app_commands.Choice(name="Bank",    value="bank"),
    app_commands.Choice(name="Shop",    value="shop"),
    app_commands.Choice(name="Buyback", value="buyback"),
    app_commands.Choice(name="Service", value="service"),
])
@app_commands.check(is_admin)
async def zz_create_terminal(
    interaction: discord.Interaction,
    name: str,
    type: app_commands.Choice[str],
    location: str = None,
):
    await interaction.response.defer(ephemeral=True)

    with SessionLocal() as session:
        try:
            terminal = create_terminal(
                session,
                name=name.strip(),
                type=TerminalType[type.value],
                location=location,
            )
            await interaction.followup.send(
                f"Terminal **{terminal.name}** created with ID **{terminal.id}**.\n"
                f"Token will be DMed to you.",
                ephemeral=True,
            )
            await interaction.user.send(
                f"**Terminal created:** {terminal.name} (ID: {terminal.id})\n"
                f"**Type:** {terminal.type.value}\n"
                f"**Token:** `{terminal.token}`\n"
                f"Keep this token secret — it authenticates the CC computer."
            )
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=True)


@tree.command(name="zz_regenerate_token", description="[ADMIN] Regenerate a terminal's token")
@app_commands.describe(terminal_id="ID of the terminal")
@app_commands.check(is_admin)
async def zz_regenerate_token(interaction: discord.Interaction, terminal_id: int):
    await interaction.response.defer(ephemeral=True)

    with SessionLocal() as session:
        try:
            terminal = regenerate_token(session, terminal_id)
            # Disconnect live connection after current transaction
            await manager.disconnect_after_transaction(terminal_id)
            await interaction.followup.send(
                f"Token regenerated for **{terminal.name}**. New token DMed to you.",
                ephemeral=True,
            )
            await interaction.user.send(
                f"**Token regenerated for:** {terminal.name} (ID: {terminal_id})\n"
                f"**New token:** `{terminal.token}`\n"
                f"Update the CC script with this token before reconnecting."
            )
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=True)


@tree.command(name="zz_toggle_terminal", description="[ADMIN] Enable or disable a terminal")
@app_commands.describe(terminal_id="ID of the terminal", active="True to enable, False to disable")
@app_commands.check(is_admin)
async def zz_toggle_terminal(interaction: discord.Interaction, terminal_id: int, active: bool):
    await interaction.response.defer(ephemeral=True)

    with SessionLocal() as session:
        try:
            terminal = set_terminal_active(session, terminal_id, active)
            status = "enabled" if active else "disabled"
            await interaction.followup.send(
                f"Terminal **{terminal.name}** has been {status}.",
                ephemeral=True,
            )
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=True)


@tree.command(name="zz_terminals", description="[ADMIN] View all terminals and their status")
@app_commands.check(is_admin)
async def zz_terminals(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    with SessionLocal() as session:
        terminals = get_all_terminals(session)

    if not terminals:
        await interaction.followup.send("No terminals exist yet.", ephemeral=True)
        return

    status_emoji = {True: "🟢", False: "🔴"}
    connected_emoji = {True: "📡", False: "⚫"}

    lines = [
        f"{status_emoji[t.active]} {connected_emoji[manager.is_connected(t.id)]} "
        f"**{t.name}** (ID: {t.id}) — {t.type.value}"
        + (f" — {t.location}" if t.location else "")
        for t in terminals
    ]

    embed = discord.Embed(
        title="🖥️ Terminals",
        description="\n".join(lines),
        color=discord.Color.blue(),
    )
    embed.set_footer(text="🟢 active  🔴 inactive  📡 connected  ⚫ offline")
    await interaction.followup.send(embed=embed, ephemeral=True)

# READY
@client.event
async def on_ready():
    tree.copy_global_to(guild=GUILD)
    await tree.sync(guild=GUILD)
    logger.info(f"Logged in as {client.user}")
    if not daily_cleanup.is_running():
        daily_cleanup.start()
    if not hourly_payday.is_running():
        hourly_payday.start()
    await pay_salaries()  # in case the bot was restarting when the hour changed; also fills orders

# Once an hour rather than polling, so the database can go idle in between. Just after the hour, since
# a timer that fired early would find the hour already paid.
@tasks.loop(time=[time(hour=h, second=5) for h in range(24)])
async def hourly_payday():
    await pay_salaries()

@tasks.loop(hours=24)
async def daily_cleanup():
    try:
        with SessionLocal() as session:
            deleted = delete_old_records(session)
        logger.info(f"Daily cleanup deleted {deleted} old records")
    except Exception:
        logger.exception("Daily cleanup failed")

async def start():
    await client.start(DISCORD_TOKEN)