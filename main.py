import asyncio
import json
import logging
import os
from datetime import datetime
from functools import wraps
from logging.handlers import RotatingFileHandler

import discord
import gspread
from discord.ext import commands
from discord.ui import Button, View
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

import drive_watcher
from payroll import EMPLOYEES, Payroll, PayrollError, has_role, manager, summary
from recovery import restore_listings


access_role = "Verified"
LISTING_STAFF_ROLE = "Listing Staff"
MODERATOR_ROLE = "Moderator"
WORKSPACE_COMMAND_CHANNEL_ID = 1488247610346045520
PROMOTED_ROLE_ID = 1581921400636182642
WORKSPACE_CATEGORY_ID = 1488245643502686439
LISTING_BOARD_CHANNEL_ID = 1552286157218521169
REVIEW_CHANNEL_ID = 1552287487119073322
PAYMENT_CHANNEL_ID = 1552286961266335744
MAX_ACTIVE_CLAIMS = 1

load_dotenv()
token = os.getenv("DISCORD_TOKEN")

handler = RotatingFileHandler(
    'discord.log', maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8', delay=True
)
handler.setLevel(logging.INFO)
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix='!', intents=intents)

# ==============================
# GOOGLE SHEETS CONFIG
# ==============================

GOOGLE_CREDENTIALS_FILE = "google_credentials.json"
GOOGLE_SHEET_ID = "1_EKLhJhmbGvmPYbhPHsd9b6HjMendAV8w5pVVrurr_E"
GOOGLE_WORKSHEET_NAME = os.getenv("GOOGLE_WORKSHEET_NAME", "2026")

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

EXPECTED_HEADERS = [
    "SKU",
    "Drive Link",
    "Employee",
    "Claimed At",
    "Submitted At",
    "Reviewed By",
    "Status",
    "Paid",
]
SHEET_COLUMNS = {
    "link": "B", "employee": "C", "claimed_at": "D", "submitted_at": "E",
    "reviewed_by": "F", "status": "G", "paid": "H", "board_id": "I",
    "claimer": "J", "workspace_channel": "K", "workspace_message": "L",
    "review_message": "M", "payment_message": "N",
    "claim_currency": "O", "claim_rate": "P",
}

# Use Railway's secure environment variable when deployed.
# When running locally, fall back to google_credentials.json.
google_credentials_json = os.getenv("GOOGLE_CREDENTIALS_JSON")

if google_credentials_json:
    try:
        google_credentials_info = json.loads(google_credentials_json)
        google_credentials = Credentials.from_service_account_info(
            google_credentials_info,
            scopes=GOOGLE_SCOPES,
        )
        print("✅ Google credentials loaded from GOOGLE_CREDENTIALS_JSON.")
    except json.JSONDecodeError as e:
        raise RuntimeError(
            "GOOGLE_CREDENTIALS_JSON is not valid JSON. "
            "Check the Railway variable and make sure the complete "
            "google_credentials.json contents were pasted."
        ) from e
else:
    google_credentials = Credentials.from_service_account_file(
        GOOGLE_CREDENTIALS_FILE,
        scopes=GOOGLE_SCOPES,
    )
    print("✅ Google credentials loaded from local google_credentials.json.")

google_client = gspread.authorize(google_credentials)
spreadsheet = google_client.open_by_key(GOOGLE_SHEET_ID)
worksheet = spreadsheet.worksheet(GOOGLE_WORKSHEET_NAME)


listing_lock = asyncio.Lock()
recovery_lock = asyncio.Lock()
listings_ready = asyncio.Event()
pending_messages = set()
unconfirmed_skus = set()
unconfirmed_claimers = set()
listing_storage = {}
user_claims = {}
sku_counter = None
watcher_task = None
payroll = Payroll(bot, spreadsheet, worksheet, listing_lock, PAYMENT_CHANNEL_ID) if os.getenv("PAYROLL_ENABLED", "").lower() == "true" else None

logger = logging.getLogger("discord.listings")
console = logging.StreamHandler()
console.setLevel(logging.WARNING)
console.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
logger.addHandler(console)


class ListingError(Exception):
    pass


class UnconfirmedWrite(ListingError):
    pass


def sheet_record(sku):
    cell = worksheet.find(str(sku), in_column=1)
    if cell is None:
        return None, {}
    values = worksheet.row_values(cell.row, value_render_option="FORMULA")
    if not values or str(values[0]) != str(sku):
        raise ListingError("The sheet changed. Please retry.")
    values = [str(value) for value in values] + [""] * 17
    return cell.row, {key: values[ord(column) - ord("A")]
                      for key, column in SHEET_COLUMNS.items()}


def write_listing(sku, expected, changes, payment_id=None):
    try:
        number, before = sheet_record(sku)
    except Exception as error:
        raise ListingError("Could not read Google Sheets. Please retry.") from error
    if payment_id is not None:
        if before.get("payment_message") != str(payment_id):
            raise ListingError("This payment message is no longer active.")
        if before.get("paid") == "Paid" or before.get("status") == "Paid":
            raise ListingError("This listing has already been marked as paid.")
    if before.get("status") != expected or before.get("paid") == "Paid":
        raise ListingError("Listing status changed. Check Google Sheets before retrying.")
    values = {key: str(value) for key, value in changes.items()}
    try:
        if expected is None:
            worksheet.append_row(
                [str(sku), values["link"], "", "", "", "", "Available", "", values["board_id"]],
                value_input_option="RAW",
            )
        else:
            worksheet.batch_update([
                {"range": f"{SHEET_COLUMNS[key]}{number}", "values": [[value]]}
                for key, value in values.items()
            ], raw=True)
    except Exception as error:
        logger.warning("Sheet write failed for SKU %s (%s); verifying result", sku, type(error).__name__)
        uncertain = f"SKU {sku}: save unconfirmed. Check the sheet and restart before retrying."
        try:
            _, after = sheet_record(sku)
        except Exception as read_error:
            raise UnconfirmedWrite(uncertain) from read_error
        if all(after.get(key) == value for key, value in values.items()):
            return
        if after != before:
            raise UnconfirmedWrite(uncertain) from error
        raise ListingError("Google Sheets did not save the change. Please retry.") from error


async def save_listing(sku, expected, staged=None, payment_id=None, **changes):
    try:
        if str(sku) in unconfirmed_skus:
            raise ListingError('Save pending verification. Check the sheet and restart the bot.')
        await asyncio.to_thread(write_listing, sku, expected, changes, payment_id)
    except UnconfirmedWrite as error:
        unconfirmed_skus.add(str(sku))
        if 'claimer' in changes:
            unconfirmed_claimers.add(changes['claimer'])
        logger.error("Unconfirmed sheet update for SKU %s (%s); check before restarting",
                     sku, type(error.__cause__).__name__)
        raise
    except ListingError as error:
        if error.__cause__:
            logger.error("Sheet update failed for SKU %s (%s): %s",
                         sku, type(error.__cause__).__name__, error)
        else:
            logger.info("Skipped update for SKU %s: %s", sku, error)
        if staged is not None:
            try:
                await staged.delete()
            except discord.HTTPException as cleanup_error:
                logger.warning("Could not remove provisional message %s (HTTP %s, code %s)",
                               staged.id, cleanup_error.status, cleanup_error.code)
        raise


def listing_action(callback):
    @wraps(callback)
    async def run(self, interaction, button):
        message_id = interaction.message.id
        if message_id in pending_messages:
            await interaction.response.send_message(
                "An action on this message is already in progress.", ephemeral=True
            )
            return
        pending_messages.add(message_id)
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            async with listing_lock:
                await callback(self, interaction, button)
        except ListingError as error:
            await interaction.followup.send(str(error), ephemeral=True)
        except discord.HTTPException as error:
            logger.error("Discord failure during %s on message %s (HTTP %s, code %s)",
                         callback.__name__, message_id, error.status, error.code)
            await interaction.followup.send(
                "Discord update failed. Check Google Sheets before retrying.", ephemeral=True
            )
        finally:
            pending_messages.discard(message_id)
    return run


async def delete_command(ctx):
    try:
        await ctx.message.delete()
    except discord.NotFound:
        logger.info("Command message %s already removed", ctx.message.id)
    except discord.HTTPException as error:
        logger.warning(
            "Could not delete command message %s in channel %s (HTTP %s, code %s)",
            ctx.message.id, ctx.channel.id, error.status, error.code,
        )


def server_role(guild, name):
    if guild is None:
        return None
    return discord.utils.get(guild.roles, name=name)


def require_moderator(interaction):
    if interaction.guild is None:
        raise ListingError("This action is only available in the server.")
    role = server_role(interaction.guild, MODERATOR_ROLE)
    if role is None:
        raise ListingError(f"The {MODERATOR_ROLE} role is missing. Contact a server administrator.")
    if role not in getattr(interaction.user, "roles", ()):
        raise ListingError(f"Only members with the {MODERATOR_ROLE} role can do this.")


@bot.event
async def on_ready():
    global sku_counter, watcher_task
    async with recovery_lock:
        if listings_ready.is_set():
            return
        print("Discord connected. Starting listing recovery.", flush=True)
        storage, claims, sku_counter = await restore_listings(
            worksheet, EXPECTED_HEADERS, bot, LISTING_BOARD_CHANNEL_ID,
            REVIEW_CHANNEL_ID, PAYMENT_CHANNEL_ID, CompleteListingView,
            ApproveListingView, PaymentStatusView,
        )
        listing_storage.update(storage)
        user_claims.update(claims)
        if payroll:
            print("Listing recovery finished. Starting payroll.", flush=True)
            await payroll.start()
            print("Payroll initialized.", flush=True)
        listings_ready.set()
        if os.getenv("DRIVE_WATCHER_ENABLED", "").lower() == "true":
            watcher_task = asyncio.create_task(drive_watcher.watch(bot, worksheet, publish_listing))
        print(f"Ready: restored {len(storage)} listings and {sum(claims.values())} claims.")


@bot.event
async def on_member_join(member):
    print(f"{member} joined the server")  # debug check

    channel_id = 1488217897628340405  # replace this
    channel = bot.get_channel(channel_id)

    if channel is None:
        logger.warning("Welcome channel %s not found", channel_id)
        return

    embed = discord.Embed(
        title="📦 Welcome to Ebay Warehouse",
        description=f"Welcome to Ebay Warehouse Team, {member.mention}!\n\nYou are now part of the operations team.",
        color=discord.Color.blue()
    )

    if member.avatar:
        embed.set_thumbnail(url=member.avatar.url)

    embed.set_image(url="https://media.giphy.com/media/v1.Y2lkPTc5MGI3NjExdW1jd3piNXNxa3UwaWdhNGs4NzNpYzQxZDBtNTlyMGdtbWV6cWk3OSZlcD12MV9naWZzX3NlYXJjaCZjdD1n/3orieQHmkjxSiLGC08/giphy.gif")

    try:
        await channel.send(embed=embed)
    except discord.HTTPException as error:
        logger.warning("Welcome message failed in channel %s (HTTP %s, code %s)",
                       channel_id, error.status, error.code)


@bot.event
async def on_message(message):
    if message.author == bot.user:
        return

    await bot.process_commands(message)


def private_workspace(ctx):
    channel = ctx.channel
    return (
        ctx.guild and ctx.guild.chunked and has_role(ctx.author, EMPLOYEES)
        and getattr(channel, "category_id", None) == WORKSPACE_CATEGORY_ID
        and getattr(channel, "topic", None) == f"workspace_owner:{ctx.author.id}"
        and not channel.permissions_for(ctx.guild.default_role).view_channel
        and all(member.id in (ctx.author.id, ctx.guild.owner_id, bot.user.id) or manager(member)
                for member in channel.members)
    )


@bot.command()
@commands.cooldown(1, 10, commands.BucketType.user)
async def salary(ctx):
    if not private_workspace(ctx):
        await ctx.send("Use !salary only in your own private employee workspace.", delete_after=15)
        return
    if not payroll or not listings_ready.is_set():
        await ctx.send("Salary lookup isn't available yet.", delete_after=15)
        return
    try:
        async with listing_lock:
            items = await asyncio.to_thread(payroll.ledger.outstanding, ctx.author.id)
        balance = summary(items) if items else "No approved unpaid folders."
    except Exception as error:
        logger.warning("Salary lookup failed (%s)", type(error).__name__)
        await ctx.send("Could not check your salary. Please try again later.", delete_after=15)
        return
    if not private_workspace(ctx):
        return
    embed = discord.Embed(title="Available salary", description=balance, color=discord.Color.green())
    embed.add_field(name="Approved unpaid folders", value=str(len(items)))
    embed.set_footer(text="Unpriced folders are excluded from totals. Contact management for missing rates.")
    await ctx.send(embed=embed, delete_after=60)


@bot.command()
async def hello(ctx):
    await ctx.send(f"Hello {ctx.author.mention}, I am your Warehouse Assistant!")


@bot.command()
async def verify(ctx):
    role = server_role(ctx.guild, access_role)

    if role:
        # check if user already has the role
        if role in getattr(ctx.author, "roles", ()):
            await ctx.send(f"{ctx.author.mention} You are already verified.")
            return

        await ctx.author.add_roles(role)

        # send confirmation
        msg = await ctx.send(f"{ctx.author.mention} You are now verified")

        # delete user's command message
        await delete_command(ctx)

        # optional: auto-delete bot message after 5 seconds
        await msg.delete(delay=1)

    else:
        await ctx.send("Role doesn't exist!")


@bot.command()
@commands.has_permissions(administrator=True)
async def post(ctx, channel: discord.TextChannel, *, content):

    parts = [part.strip() for part in content.split("|")]

    # REQUIRED
    if len(parts) < 2:
        await ctx.send("Use this format:\n`!post #channel title | message`\n(Optional: add `| image_link` or attach an image)")
        return

    title = parts[0]
    message = parts[1]

    # OPTIONAL image
    image_url = parts[2] if len(parts) >= 3 else None

    embed = discord.Embed(
        title=title,
        description=message,
        color=discord.Color.blue()
    )

    embed.set_footer(text="Ebay Warehouse")

    # 🔥 1. Check attachment first
    if ctx.message.attachments:
        attachment = ctx.message.attachments[0]
        if attachment.content_type and attachment.content_type.startswith("image/"):
            embed.set_image(url=attachment.url)

    # 🔥 2. Check link (optional)
    elif image_url:
        if image_url.startswith("http"):
            embed.set_image(url=image_url)

    await channel.send(embed=embed)

    await delete_command(ctx)


@bot.command()
async def workspace(ctx):

    # 🔥 Only allow command in workspace channel
    if ctx.channel.id != WORKSPACE_COMMAND_CHANNEL_ID:

        msg = await ctx.send(
            "You can only use this command in the workspace creation channel."
        )

        await msg.delete(delay=3)

        await delete_command(ctx)

        return

    # 🔥 Role check
    allowed_role = server_role(ctx.guild, LISTING_STAFF_ROLE)

    if allowed_role is None:

        msg = await ctx.send(
            f"The {LISTING_STAFF_ROLE} role is missing. Contact a server administrator."
        )

        await msg.delete(delay=3)

        await delete_command(ctx)

        return

    # 🔥 User doesn't have role
    if allowed_role not in getattr(ctx.author, "roles", ()):

        msg = await ctx.send(
            "You cannot use this command. This is only for Listing Staff."
        )

        await msg.delete(delay=3)

        await delete_command(ctx)

        return

    guild = ctx.guild
    user = ctx.author

    # 🔥 Get category
    category = guild.get_channel(
        WORKSPACE_CATEGORY_ID
    )

    if category is None or not isinstance(
        category,
        discord.CategoryChannel
    ):

        msg = await ctx.send(
            "Workspace category not found."
        )

        await msg.delete(delay=3)

        await delete_command(ctx)

        return

    # 🔥 Prevent duplicate workspace
    for ch in category.text_channels:

        if ch.topic == f"workspace_owner:{user.id}":

            msg = await ctx.send(
                f"You already have a workspace: {ch.mention}"
            )

            await msg.delete(delay=3)

            await delete_command(ctx)

            return

    # 🔥 Safe channel name
    safe_name = "".join(
        c.lower()
        for c in user.display_name
        if c.isalnum() or c == " "
    ).replace(" ", "-")

    if not safe_name:
        safe_name = f"user-{user.id}"

    # 🔥 Channel permissions
    overwrites = {

        guild.default_role:
            discord.PermissionOverwrite(
                view_channel=False
            ),

        user:
            discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True
            ),

        guild.owner:
            discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True
            ),

        guild.me:
            discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True
            )
    }

    # 🔥 Create workspace
    channel = await guild.create_text_channel(

        name=f"ws-{safe_name}",

        category=category,

        overwrites=overwrites,

        topic=f"workspace_owner:{user.id}",

        reason=f"Workspace created for {user}"
    )

    # 🔥 Welcome message inside workspace
    await channel.send(
        f"Welcome {user.mention}!\n"
        "This is your private workspace.\n"
        "Only you, the owner, and the bot can access this channel."
    )

    # 🔥 Success message
    msg = await ctx.send(
        f"✅ Your workspace has been created: {channel.mention}"
    )

    # 🔥 Delete BOTH messages
    await delete_command(ctx)

    await msg.delete(delay=1)


def get_remaining_listings():
    return sum(
        1 for listing in listing_storage.values()
        if not listing["claimed"] and not listing.get("approved", False)
    )

# 🔥 PAYMENT STATUS BUTTON
class PaymentStatusView(View):

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Paid",
        custom_id="warehouse:paid",
        style=discord.ButtonStyle.green,
        emoji="💸"
    )
    @listing_action
    async def paid_button(
        self,
        interaction: discord.Interaction,
        button: Button
    ):
        require_moderator(interaction)

        embed = interaction.message.embeds[0]

        updated_embed = discord.Embed(
            title=embed.title,
            color=discord.Color.green()
        )

        # 🔥 Keep existing fields
        for field in embed.fields:

            if field.name == "Status":

                updated_embed.add_field(
                    name="Status",
                    value="💸 Paid",
                    inline=False
                )

            else:

                updated_embed.add_field(
                    name=field.name,
                    value=field.value,
                    inline=False
                )

        updated_embed.set_footer(
            text="Ebay Warehouse Payment System"
        )

        # 🔥 Update Google Sheets payment status
        sku = None
        for field in embed.fields:
            if field.name == "SKU":
                sku = field.value
                break

        if not sku:
            raise ListingError("Missing payment SKU. No changes made.")
        if payroll:
            try:
                await payroll.individual(sku, interaction)
            except PayrollError as error:
                raise ListingError(str(error)) from error
            except Exception as error:
                logger.error("Individual payment unconfirmed for SKU %s (%s)", sku, type(error).__name__)
                raise ListingError("Check the payment history before retrying.") from error
            await interaction.followup.send("Payment recorded. Syncing message.", ephemeral=True)
            return
        await save_listing(
            sku, "Approved", payment_id=interaction.message.id, paid="Paid", status="Paid"
        )

        # 🔥 Remove button after payment
        await interaction.message.edit(
            embed=updated_embed,
            view=None
        )

        await interaction.followup.send(
            "✅ Payment marked as paid.",
            ephemeral=True
        )

# 🔥 APPROVE / REJECT REVIEW
async def approve_listing(listing_data, reviewer):
    expected = "Waiting Review"
    submission = {}
    if reviewer is None:
        expected = "Rejected" if listing_data["rejected"] else "Claimed"
        submitted_at = datetime.now()
        submission = {"submitted_at": submitted_at.strftime("%Y-%m-%d %H:%M:%S"), "review_message": ""}

    payment_channel = bot.get_channel(
        PAYMENT_CHANNEL_ID
    )

    if payment_channel is None:
        raise ListingError("Payment channel unavailable. Approval not saved.")
    payment_embed = discord.Embed(
        title="📦 Listing Payment Status",
        color=discord.Color.orange()
    )

    payment_embed.add_field(
        name="SKU",
        value=str(listing_data["sku"]),
        inline=False
    )

    payment_embed.add_field(
        name="Claimed By",
        value=f"<@{listing_data['claimer']}>",
        inline=False
    )

    payment_embed.add_field(
        name="Status",
        value="⏳ Unpaid",
        inline=False
    )

    payment_embed.set_footer(
        text="Ebay Warehouse Payment System"
    )

    payment_view = PaymentStatusView()

    payment_msg = await payment_channel.send(
        embed=payment_embed,
        view=payment_view
    )

    await save_listing(
        expected=expected,
        staged=payment_msg,
        payment_message=payment_msg.id,
        sku=listing_data["sku"],
        reviewed_by=reviewer.display_name if reviewer else "Auto-approved (Promoted)",
        status="Approved",
        **submission,
    )

    if payroll:
        payroll.changed.set()

    listing_data["approved"] = True
    listing_data["submitted"] = False
    listing_data["rejected"] = False
    listing_data["completed"] = True
    listing_data["reviewed_by"] = reviewer.id if reviewer else "Auto-approved (Promoted)"
    if reviewer is None:
        listing_data.update(submitted_at=submitted_at, review_message=None)
    listing_data["claimed"] = False

    claimer = listing_data["claimer"]

    if claimer in user_claims:
        user_claims[claimer] = max(
            0,
            user_claims[claimer] - 1
        )


class ApproveListingView(View):

    def __init__(self, listing_message_id):
        super().__init__(timeout=None)
        self.listing_message_id = listing_message_id

    @discord.ui.button(
        label="Approve",
        custom_id="warehouse:approve",
        style=discord.ButtonStyle.green,
        emoji="✅"
    )
    @listing_action
    async def approve_button(
        self,
        interaction: discord.Interaction,
        button: Button
    ):
        require_moderator(interaction)

        listing_data = listing_storage.get(self.listing_message_id)

        if listing_data is None:
            await interaction.followup.send(
                "Listing not found.",
                ephemeral=True
            )
            return

        if listing_data["approved"]:
            await interaction.followup.send(
                "This listing has already been approved.",
                ephemeral=True
            )
            return

        if not listing_data["submitted"] or listing_data["review_message"] != interaction.message.id:
            raise ListingError("This review is no longer pending.")

        await approve_listing(listing_data, interaction.user)

        # 🔥 Update review message
        embed = discord.Embed(
            title="✅ Listing Approved",
            color=discord.Color.green()
        )

        embed.add_field(
            name="SKU",
            value=str(listing_data["sku"]),
            inline=False
        )

        embed.add_field(
            name="Approved By",
            value=interaction.user.mention,
            inline=False
        )

        embed.add_field(
            name="Status",
            value="✅ Approved",
            inline=False
        )

        await interaction.message.edit(
            embed=embed,
            view=None
        )

        # 🔥 Update employee workspace
        workspace_channel = bot.get_channel(
            listing_data["workspace_channel"]
        )

        if workspace_channel:

            try:
                workspace_message = await workspace_channel.fetch_message(
                    listing_data["workspace_message"]
                )

                approved_embed = discord.Embed(
                    title="✅ Listing Approved",
                    description=(
                        f"SKU: {listing_data['sku']}\n\n"
                        "Your listing has been approved.\n"
                        "You may now claim another listing."
                    ),
                    color=discord.Color.green()
                )

                approved_embed.set_footer(
                    text="Ebay Warehouse Listing System"
                )

                await workspace_message.edit(
                    embed=approved_embed,
                    view=None
                )

            except discord.HTTPException as error:
                logger.warning(
                    "Workspace approval update failed for SKU %s in channel %s (HTTP %s, code %s)",
                    listing_data["sku"], workspace_channel.id, error.status, error.code,
                )
        else:
            logger.warning("Workspace channel %s missing for SKU %s during approval",
                           listing_data["workspace_channel"], listing_data["sku"])

        # 🔥 Notify employee
        claimer = interaction.guild.get_member(
            listing_data["claimer"]
        )

        if claimer:
            try:
                await claimer.send(
                    f"✅ Your listing (SKU {listing_data['sku']}) has been approved.\n"
                    "You may now claim another listing."
                )
            except discord.HTTPException as error:
                logger.warning("Employee approval DM failed for SKU %s (HTTP %s, code %s)",
                               listing_data["sku"], error.status, error.code)
        else:
            logger.warning("Employee unavailable for approval DM on SKU %s", listing_data["sku"])

        await interaction.followup.send(
            "✅ Listing approved.",
            ephemeral=True
        )

    @discord.ui.button(
        label="Reject",
        custom_id="warehouse:reject",
        style=discord.ButtonStyle.red,
        emoji="❌"
    )
    @listing_action
    async def reject_button(
        self,
        interaction: discord.Interaction,
        button: Button
    ):
        require_moderator(interaction)

        listing_data = listing_storage.get(
            self.listing_message_id
        )

        if listing_data is None:
            await interaction.followup.send(
                "Listing not found.",
                ephemeral=True
            )
            return

        if not listing_data["submitted"] or listing_data["review_message"] != interaction.message.id:
            raise ListingError("This review is no longer pending.")

        # 🔥 UPDATE GOOGLE SHEETS
        await save_listing(
            expected="Waiting Review",
            sku=listing_data["sku"],
            reviewed_by=interaction.user.display_name,
            status="Rejected",
        )

        listing_data["submitted"] = False
        listing_data["approved"] = False
        listing_data["rejected"] = True
        listing_data["reviewed_by"] = interaction.user.id

        embed = discord.Embed(
            title="❌ Listing Rejected",
            color=discord.Color.red()
        )

        embed.add_field(
            name="SKU",
            value=str(listing_data["sku"]),
            inline=False
        )

        embed.add_field(
            name="Rejected By",
            value=interaction.user.mention,
            inline=False
        )

        embed.add_field(
            name="Status",
            value="🔴 Rejected",
            inline=False
        )

        await interaction.message.edit(
            embed=embed,
            view=None
        )

        # 🔥 Update employee workspace
        workspace_channel = bot.get_channel(
            listing_data["workspace_channel"]
        )

        if workspace_channel:

            try:
                workspace_message = await workspace_channel.fetch_message(
                    listing_data["workspace_message"]
                )

                rejected_embed = discord.Embed(
                    title="❌ Listing Rejected",
                    description=(
                        f"SKU: {listing_data['sku']}\n\n"
                        "Your work needs corrections.\n"
                        "After fixing it, click **Done** again."
                    ),
                    color=discord.Color.red()
                )

                rejected_embed.set_footer(
                    text="Ebay Warehouse Listing System"
                )

                await workspace_message.edit(
                    embed=rejected_embed,
                    view=CompleteListingView(self.listing_message_id)
                )

            except discord.HTTPException as error:
                logger.warning(
                    "Workspace rejection update failed for SKU %s in channel %s (HTTP %s, code %s)",
                    listing_data["sku"], workspace_channel.id, error.status, error.code,
                )
        else:
            logger.warning("Workspace channel %s missing for SKU %s during rejection",
                           listing_data["workspace_channel"], listing_data["sku"])

        # 🔥 Notify employee
        claimer = interaction.guild.get_member(
            listing_data["claimer"]
        )

        if claimer:
            try:
                await claimer.send(
                    f"❌ Your listing (SKU {listing_data['sku']}) was rejected.\n"
                    "Please fix the issues and press **Done** again when finished."
                )
            except discord.HTTPException as error:
                logger.warning("Employee rejection DM failed for SKU %s (HTTP %s, code %s)",
                               listing_data["sku"], error.status, error.code)
        else:
            logger.warning("Employee unavailable for rejection DM on SKU %s", listing_data["sku"])

        await interaction.followup.send(
            "❌ Listing rejected.\nThe employee must fix the listing and submit it again.",
            ephemeral=True
        )

# 🔥 NEW LISTING COMMAND
@bot.command()
@commands.has_permissions(administrator=True)
async def newlisting(ctx, link):

    if not listings_ready.is_set():
        await ctx.send("Listing recovery is not complete. Please try again later.")
        return
    try:
        await publish_listing(None, link)
    except ListingError as error:
        await ctx.send(str(error))
        return
    await delete_command(ctx)


async def publish_listing(requested_sku, link):
    global sku_counter
    async with listing_lock:
        channel = bot.get_channel(LISTING_BOARD_CHANNEL_ID)
        if channel is None:
            raise ListingError("Listing board channel not found.")
        role = server_role(channel.guild, LISTING_STAFF_ROLE)
        if role is None:
            raise ListingError("Listing Staff role not found.")
        try:
            skus, folders = await asyncio.to_thread(drive_watcher.listing_index, worksheet)
        except Exception as error:
            raise ListingError("Could not check Google Sheets for duplicates. Please retry.") from error
        if drive_watcher.folder_id(link) in folders:
            raise ListingError("This Drive folder already has a listing.")
        sku = requested_sku if requested_sku is not None else sku_counter
        if str(sku) in skus or str(sku) in unconfirmed_skus:
            raise ListingError(f"SKU {sku} is already listed or awaiting verification.")
        await post_listing(channel, role, sku, link)
        sku_counter = max(sku_counter, sku + 1)


async def post_listing(channel, role, sku, link):
    remaining = get_remaining_listings() + 1

    embed = discord.Embed(
        title="📦 New Listing Available",
        description=(
            "React with ✅ to claim this listing.\n\n"
            f"📊 Remaining Listings: {remaining}"
        ),
        color=discord.Color.blue()
    )

    embed.add_field(
        name="SKU",
        value=str(sku),
        inline=False
    )

    embed.set_footer(
        text="Ebay Warehouse Listing System"
    )

    message = await channel.send(
        content=role.mention,
        embed=embed
    )

    await save_listing(sku, None, staged=message, link=link, board_id=message.id, status="Available")

    # 🔥 STORE LISTING
    listing_storage[message.id] = {
        "sku": sku,
        "link": link,

        "claimed": False,
        "completed": False,

        "claimer": None,
        "claimed_at": None,
        "submitted_at": None,

        "submitted": False,
        "approved": False,
        "rejected": False,

        "review_message": None,
        "workspace_message": None,
        "workspace_channel": None,

        "reject_reason": None,
        "reviewed_by": None
    }

    try:
        await message.add_reaction("✅")
    except discord.HTTPException as error:
        logger.warning("Listing %s saved but checkmark failed on message %s (HTTP %s)",
                       sku, message.id, error.status)


# 🔥 COMPLETE BUTTON
class CompleteListingView(View):

    def __init__(self, listing_message_id):
        super().__init__(timeout=None)
        self.listing_message_id = listing_message_id

    @discord.ui.button(
        label="Done",
        custom_id="warehouse:done",
        style=discord.ButtonStyle.green,
        emoji="✅"
    )
    @listing_action
    async def complete_button(
        self,
        interaction: discord.Interaction,
        button: Button
    ):

        listing_data = listing_storage.get(
            self.listing_message_id
        )

        if listing_data is None:
            await interaction.followup.send(
                "Listing not found.",
                ephemeral=True
            )
            return

        # 🔒 Only claimer can complete
        if listing_data["claimer"] != interaction.user.id:
            await interaction.followup.send(
                "You cannot complete this listing.",
                ephemeral=True
            )
            return

        if not listing_data["claimed"] or listing_data["workspace_message"] != interaction.message.id:
            raise ListingError("This workspace listing is no longer active.")

        # 🔒 Already waiting for review
        if listing_data.get("submitted") and not listing_data.get("rejected"):
            await interaction.followup.send(
                "This listing is already waiting for moderator review.",
                ephemeral=True
            )
            return

        if has_role(interaction.user, PROMOTED_ROLE_ID):
            await approve_listing(listing_data, reviewer=None)
            approved = discord.Embed(
                title="✅ Listing Approved",
                description=f"SKU: {listing_data['sku']}\nAuto-approved (Promoted). You may claim another folder.",
                color=discord.Color.green(),
            )
            try:
                await interaction.message.edit(embed=approved, view=None)
            except discord.HTTPException as error:
                logger.warning("Workspace update failed after auto-approval for SKU %s (HTTP %s)",
                               listing_data["sku"], error.status)
            await interaction.followup.send("Auto-approved. You may claim another folder.", ephemeral=True)
            return

        # 🔥 Send to review channel
        review_channel = bot.get_channel(REVIEW_CHANNEL_ID)

        if review_channel is None:
            raise ListingError("Review channel unavailable. Submission not saved.")
        embed = discord.Embed(
            title="📦 Listing Waiting For Review",
            color=discord.Color.orange()
        )

        embed.add_field(
            name="SKU",
            value=str(listing_data["sku"]),
            inline=False
        )

        embed.add_field(
            name="Employee",
            value=interaction.user.mention,
            inline=False
        )

        embed.add_field(
            name="Drive Folder",
            value=listing_data["link"],
            inline=False
        )

        embed.add_field(
            name="Status",
            value="🟡 Waiting Review",
            inline=False
        )

        review_msg = await review_channel.send(
            embed=embed,
            view=ApproveListingView(self.listing_message_id)
        )

        submitted_at = datetime.now()
        await save_listing(
            listing_data["sku"], "Rejected" if listing_data["rejected"] else "Claimed",
            staged=review_msg, review_message=review_msg.id, status="Waiting Review",
            submitted_at=submitted_at.strftime("%Y-%m-%d %H:%M:%S"), reviewed_by="",
        )
        listing_data.update(submitted=True, rejected=False, submitted_at=submitted_at,
                            review_message=review_msg.id, reviewed_by=None)

        # 🔥 Update workspace message
        submitted_embed = discord.Embed(
            title="🟡 Listing Submitted",
            description=(
                f"SKU: {listing_data['sku']}\n\n"
                "Your work has been submitted.\n"
                "Please wait for moderator approval."
            ),
            color=discord.Color.orange()
        )

        submitted_embed.set_footer(
            text="Ebay Warehouse Listing System"
        )

        await interaction.message.edit(
            embed=submitted_embed,
            view=None
        )

        await interaction.followup.send(
            "✅ Your listing has been submitted for review.\n\n"
            "You cannot claim another listing until it has been approved.",
            ephemeral=True
        )

# 🔥 CLAIM SYSTEM
@bot.event
async def on_raw_reaction_add(payload):
    user = payload.member
    if (payload.channel_id != LISTING_BOARD_CHANNEL_ID or not user
            or user.bot or str(payload.emoji) != "✅"):
        return
    await listings_ready.wait()
    if payload.message_id not in listing_storage:
        return
    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        return
    try:
        message = await channel.fetch_message(payload.message_id)
    except discord.HTTPException as error:
        logger.warning("Cannot fetch listing message %s (HTTP %s, code %s)",
                       payload.message_id, error.status, error.code)
        return

    try:
        async with listing_lock:
            await claim_listing(message, user)
    except ListingError as error:
        await channel.send(f"{user.mention} {error} Remove your reaction and react again after resolving it.")


async def claim_listing(message, user):
    listing_data = listing_storage[message.id]

    if user.id in unconfirmed_claimers or str(listing_data['sku']) in unconfirmed_skus:
        raise ListingError('A claim needs verification. Ask a moderator to check the sheet and restart the bot.')

    # 🔒 Ignore listings already waiting for review or already approved
    if (
            listing_data.get("submitted")
            and not listing_data.get("rejected")
    ) or listing_data.get("approved"):
        return

    if listing_data["claimed"]:
        return

    guild = message.guild

    role = server_role(guild, LISTING_STAFF_ROLE)

    if role is None:
        logger.warning("Cannot process claims: missing %s role", LISTING_STAFF_ROLE)
        return
    if role not in getattr(user, "roles", ()):
        return

    # 🔥 CLAIM LIMIT
    current_claims = user_claims.get(
        user.id,
        0
    )

    if current_claims >= MAX_ACTIVE_CLAIMS:

        await message.channel.send(
            f"{user.mention} You already have the maximum of {MAX_ACTIVE_CLAIMS} active listings."
        )

        return

    # 🔥 FIND WORKSPACE
    workspace_channel = None

    for channel in guild.text_channels:

        if channel.topic == f"workspace_owner:{user.id}":
            workspace_channel = channel
            break

    if workspace_channel is None:

        await message.channel.send(
            f"{user.mention} You do not have a workspace."
        )

        return

    # 🔥 WORKSPACE EMBED
    workspace_embed = discord.Embed(
        title="📦 New Claimed Listing",
        color=discord.Color.blue()
    )

    workspace_embed.add_field(
        name="SKU",
        value=str(listing_data["sku"]),
        inline=False
    )

    workspace_embed.add_field(
        name="Drive Folder",
        value=listing_data["link"],
        inline=False
    )

    workspace_embed.add_field(
        name="Status",
        value="🔵 Claimed",
        inline=False
    )

    workspace_embed.set_footer(
        text="Ebay Warehouse Listing System"
    )

    snapshot = {}
    if payroll:
        try:
            snapshot = await asyncio.to_thread(payroll.ledger.snapshot, user.id)
        except Exception as error:
            raise ListingError("Cannot verify the claim rate. Ask management to check Employees.") from error
    workspace_msg = await workspace_channel.send(
        embed=workspace_embed,
        view=CompleteListingView(message.id)
    )

    claimed_at = datetime.now()
    await save_listing(
        listing_data["sku"], "Available", staged=workspace_msg,
        employee=user.display_name, claimer=user.id, status="Claimed",
        workspace_channel=workspace_channel.id, workspace_message=workspace_msg.id,
        claimed_at=claimed_at.strftime("%Y-%m-%d %H:%M:%S"),
        **snapshot,
    )
    user_claims[user.id] = current_claims + 1
    listing_data.update(claimed=True, claimer=user.id, claimed_at=claimed_at)
    listing_data["workspace_message"] = workspace_msg.id
    listing_data["workspace_channel"] = workspace_channel.id

    # 🔥 REMAINING COUNTER
    remaining = get_remaining_listings()

    claimed_embed = discord.Embed(
        title="📦 Listing Claimed",
        description=(
            f"Claimed by {user.mention}\n\n"
            f"📊 Remaining Listings: {remaining}"
        ),
        color=discord.Color.green()
    )

    claimed_embed.add_field(
        name="SKU",
        value=str(listing_data["sku"]),
        inline=False
    )

    claimed_embed.set_footer(
        text="Ebay Warehouse Listing System"
    )

    await message.edit(
        embed=claimed_embed
    )

    try:
        await message.clear_reactions()
    except discord.HTTPException as error:
        logger.warning("Reaction cleanup failed for SKU %s on message %s (HTTP %s, code %s)",
                       listing_data["sku"], message.id, error.status, error.code)


bot.run(token, log_handler=handler, log_level=logging.INFO)

