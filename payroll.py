import asyncio
import io
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import discord


SALARY_CHANNEL = 1581930600393351249
EMPLOYEES = 1488225916092944535
OWNER = 1488225519013986436
MANAGER = 1018479308760678496
TITLE = "Warehouse ? Outstanding salaries"
logger = logging.getLogger("discord.listings")
HEADERS = {
    "Employees": ["Discord ID", "Employee", "Currency", "Rate"],
    "Salary History": ["UTC", "Discord ID", "Old currency", "Old rate", "Currency", "Rate", "Changed by"],
    "Payment History": ["UTC", "Discord ID", "SKU", "Currency", "Rate", "Confirmed by", "Batch ID", "Message ID"],
}
EXTRA = ["Claim currency", "Claim rate", "Payment sync"]


class PayrollError(Exception):
    pass


def has_role(member, role_id):
    return any(role.id == role_id for role in getattr(member, "roles", ()))


def manager(member):
    return member.id == MANAGER or has_role(member, OWNER)


def rate(currency, amount):
    currency = currency.strip().upper()
    amount = amount.strip()
    if not re.fullmatch("[A-Z]{3}", currency):
        raise PayrollError("Enter a three-letter currency code, such as PHP or USD.")
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,4})?", amount) or Decimal(amount) <= 0:
        raise PayrollError("Enter a positive amount with up to four decimal places.")
    return currency, Decimal(amount)


def cells(sheet, values, row=None, column=0):
    data = {"rows": [{"values": [{"userEnteredValue": {"stringValue": str(value)}}
                                 for value in values]}], "fields": "userEnteredValue"}
    if row is None:
        data["sheetId"] = sheet.id
        return {"appendCells": data}
    data["start"] = {"sheetId": sheet.id, "rowIndex": row - 1, "columnIndex": column}
    return {"updateCells": data}


@dataclass(frozen=True)
class Item:
    sku: str
    employee: str
    message: str
    currency: str
    amount: str
    row: int

    def price(self):
        return rate(self.currency, self.amount)


def summary(items):
    totals = defaultdict(Decimal)
    missing = 0
    for item in items:
        try:
            currency, amount = item.price()
            totals[currency] += amount
        except PayrollError:
            missing += 1
    parts = [f"{code} {value:,f}" for code, value in sorted(totals.items())]
    if missing:
        parts.append(f"{missing} unpriced")
    return " | ".join(parts) or "None"


class Ledger:
    def __init__(self, book, listings):
        self.book = book
        self.listings = listings
        self.tabs = {}

    def setup(self):
        existing = {sheet.title: sheet for sheet in self.book.worksheets()}
        for title, headers in HEADERS.items():
            sheet = existing.get(title)
            if sheet is None:
                sheet = self.book.add_worksheet(title, rows=100, cols=len(headers))
                sheet.append_row(headers, value_input_option="RAW")
            elif sheet.row_values(1) != headers:
                raise PayrollError(f"Unexpected headers on {title}; setup stopped.")
            self.tabs[title] = sheet
        if self.listings.col_count < 17:
            self.listings.add_cols(17 - self.listings.col_count)
        extra = self.listings.get("O1:Q", value_render_option="FORMULA")
        if not any(any(row) for row in extra):
            self.book.batch_update({"requests": [cells(self.listings, EXTRA, 1, 14)]})
        elif extra[0] != EXTRA:
            raise PayrollError("Listings O:Q already in use; setup stopped.")

    def rates(self):
        records = {}
        for number, row in enumerate(self.tabs["Employees"].get("A2:D"), 2):
            if not row:
                continue
            if len(row) != 4 or row[0] in records:
                raise PayrollError("Check the Employees tab for duplicate or incomplete rates.")
            records[row[0]] = (number, *rate(row[2], row[3]))
        return records

    def snapshot(self, employee):
        _, code, amount = self.rates().get(str(employee), (None, "", ""))
        return {"claim_currency": code, "claim_rate": str(amount)}

    def set_rate(self, employee, code, amount, actor):
        identity = str(employee.id)
        number, old_code, old_amount = self.rates().get(identity, (None, "", ""))
        self.book.batch_update({"requests": [
            cells(self.tabs["Employees"], [identity, employee.display_name, code, amount], number),
            cells(self.tabs["Salary History"], [datetime.now(timezone.utc).isoformat(), identity,
                  old_code, old_amount, code, amount, actor]),
        ]})

    def items(self):
        unpaid, pending, seen = [], [], set()
        for number, values in enumerate(self.listings.get("A2:Q"), 2):
            if not values or not values[0]:
                continue
            row = list(values) + [""] * 17
            if row[0] in seen:
                raise PayrollError("Duplicate listing SKU. Resolve duplicates before paying.")
            seen.add(row[0])
            item = Item(row[0], row[9], row[13], row[14], row[15], number)
            if row[6] == "Approved" and row[7] in ("", "Unpaid"):
                unpaid.append(item)
            elif row[6] == "Paid" and row[16] == "Pending":
                pending.append(item)
        return unpaid, pending

    def outstanding(self, employee):
        return [item for item in self.items()[0] if item.employee == str(employee)]

    def pay(self, selected, actor, batch, bulk=True):
        if not selected:
            raise PayrollError("No approved unpaid folders.")
        current = self.items()[0]
        if bulk:
            current = [item for item in current if item.employee == selected[0].employee]
        else:
            current = [item for item in current if item.sku == selected[0].sku]
        if current != selected:
            raise PayrollError("The unpaid list changed. Review it again before confirming.")
        requests = []
        stamp = datetime.now(timezone.utc).isoformat()
        for item in selected:
            if bulk:
                item.price()
            if not item.message.isdecimal():
                raise PayrollError(f"Missing payment message for SKU {item.sku}.")
            requests.extend([
                cells(self.listings, ["Paid", "Paid"], item.row, 6),
                cells(self.listings, ["Pending"], item.row, 16),
                cells(self.tabs["Payment History"], [stamp, item.employee, item.sku,
                      item.currency, item.amount, actor, batch, item.message]),
            ])
        self.book.batch_update({"requests": requests})

    def synced(self, done):
        if done:
            self.listings.batch_update([{"range": f"Q{item.row}", "values": [["Synced"]]}
                                        for item in done], raw=True)


async def reply(interaction, text):
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(text, ephemeral=True)


async def report(interaction, error):
    if isinstance(error, PayrollError):
        await reply(interaction, str(error))
    else:
        logger.error("Salary action failed (%s)", type(error).__name__)
        await reply(interaction, "Could not verify the change. Refresh and check the tracker before retrying.")


def employee_member(guild, identity):
    member = guild.get_member(identity)
    if not has_role(member, EMPLOYEES):
        raise PayrollError("Select a current member of the Employees role.")
    return member


class PrivateView(discord.ui.View):
    def __init__(self, service, actor=None, restricted=True):
        super().__init__(timeout=120 if actor else None)
        self.service = service
        self.actor = actor
        self.restricted = restricted

    async def interaction_check(self, interaction):
        if (interaction.channel_id != SALARY_CHANNEL or not interaction.guild
                or (self.actor and self.actor != interaction.user.id)
                or (self.restricted and not manager(interaction.user))
                or (has_role(interaction.user, EMPLOYEES) and not manager(interaction.user))):
            await reply(interaction, "You do not have permission for this salary action.")
            return False
        return True

    async def on_error(self, interaction, error, item):
        await report(interaction, error)


class RateModal(discord.ui.Modal):
    currency = discord.ui.TextInput(label="Currency code", placeholder="PHP, USD, EUR…", max_length=3)
    amount = discord.ui.TextInput(label="New rate per future claim", max_length=15)

    def __init__(self, service, employee, actor):
        super().__init__(title=f"Set rate • {employee.display_name}"[:45], timeout=180)
        self.service, self.employee, self.actor = service, employee.id, actor

    async def on_submit(self, interaction):
        if (interaction.channel_id != SALARY_CHANNEL or interaction.user.id != self.actor
                or not manager(interaction.user)):
            raise PayrollError("Only the designated manager and Owner role can change rates.")
        employee = employee_member(interaction.guild, self.employee)
        code, amount = rate(self.currency.value, self.amount.value)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.service.lock:
            await asyncio.to_thread(self.service.ledger.set_rate, employee, code, amount, self.actor)
        self.service.changed.set()
        await reply(interaction, f"{employee.mention}: {code} {amount:f} per future claim. Earlier claims unchanged.")

    async def on_error(self, interaction, error):
        await report(interaction, error)


class Confirmation(PrivateView):
    def __init__(self, service, actor, selected):
        super().__init__(service, actor)
        self.selected = selected
        self.used = False

    @discord.ui.button(label="Confirm payment", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.used:
            raise PayrollError("This confirmation was already handled.")
        self.used = True
        await interaction.response.defer()
        async with self.service.lock:
            employee_member(interaction.guild, int(self.selected[0].employee))
            await asyncio.to_thread(self.service.ledger.pay, self.selected, self.actor, interaction.id)
        self.service.changed.set()
        self.stop()
        await interaction.edit_original_response(
            content=f"Recorded {len(self.selected)} paid folders for <@{self.selected[0].employee}>: "
                    f"{summary(self.selected)}. Payment messages are syncing. No funds transferred.",
            view=None, attachments=[])

    @discord.ui.button(label="Cancel")
    async def cancel(self, interaction, button):
        if self.used:
            raise PayrollError("This confirmation was already handled.")
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing marked paid.", view=None, attachments=[])


class Picker(PrivateView):
    def __init__(self, service, actor, action):
        super().__init__(service, actor, restricted=action != "details")
        self.action = action

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Select an employee")
    async def select(self, interaction, select):
        employee = employee_member(interaction.guild, select.values[0].id)
        if self.action == "rate":
            await interaction.response.send_modal(RateModal(self.service, employee, self.actor))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.service.lock:
            selected = await asyncio.to_thread(self.service.ledger.outstanding, employee.id)
        if not selected:
            raise PayrollError("No approved unpaid folders for this employee.")
        lines = [f"SKU {item.sku}: {summary([item])}" for item in selected]
        text = f"{employee.mention} • {len(selected)} approved unpaid folders\n{summary(selected)}"
        view = None
        if self.action == "pay":
            for item in selected:
                try:
                    item.price()
                except PayrollError:
                    raise PayrollError(f"SKU {item.sku} has no valid claim rate. Verify its historical rate first.")
                if not item.message.isdecimal():
                    raise PayrollError(f"SKU {item.sku} has no payment message ID.")
            text += "\nConfirm only after paying the employee. This marks all attached SKUs paid; it sends no money."
            view = Confirmation(self.service, self.actor, selected)
        attachment = discord.File(io.BytesIO("\n".join(lines).encode()), filename="unpaid-folders.txt")
        options = {"view": view} if view is not None else {}
        await interaction.followup.send(text, file=attachment, ephemeral=True, **options)


class Dashboard(PrivateView):
    def __init__(self, service):
        super().__init__(service, restricted=False)

    async def choose(self, interaction, action):
        if action != "details" and not manager(interaction.user):
            raise PayrollError("Only the designated manager and Owner role can use this action.")
        await interaction.response.send_message("Choose an employee.", ephemeral=True,
                                                view=Picker(self.service, interaction.user.id, action))

    @discord.ui.button(label="Manage Salary", custom_id="salary:rate", style=discord.ButtonStyle.primary)
    async def manage(self, interaction, button):
        await self.choose(interaction, "rate")

    @discord.ui.button(label="Pay All", custom_id="salary:pay", style=discord.ButtonStyle.success)
    async def pay(self, interaction, button):
        await self.choose(interaction, "pay")

    @discord.ui.button(label="Details", custom_id="salary:details")
    async def details(self, interaction, button):
        await self.choose(interaction, "details")

    @discord.ui.button(label="Refresh", custom_id="salary:refresh")
    async def refresh(self, interaction, button):
        self.service.changed.set()
        await reply(interaction, "Dashboard refresh requested.")


class Payroll:
    def __init__(self, bot, book, listings, lock, payment_channel):
        self.bot, self.lock = bot, lock
        self.ledger = Ledger(book, listings)
        self.payment_channel = payment_channel
        self.changed = asyncio.Event()
        self.dashboard = None
        self.last = None
        self.task = None

    def private_channel(self):
        channel = self.bot.get_channel(SALARY_CHANNEL)
        if not channel:
            raise PayrollError("Salary channel missing")
        guild = channel.guild
        employees = guild.get_role(EMPLOYEES)
        if (not employees or not guild.chunked or channel.permissions_for(guild.default_role).view_channel
                or channel.permissions_for(employees).view_channel
                or any(not manager(member) and channel.permissions_for(member).view_channel
                       for member in employees.members)):
            raise PayrollError("Check salary channel privacy, employee role and member cache")
        return channel

    async def start(self):
        channel = self.private_channel()
        await asyncio.to_thread(self.ledger.setup)
        async for message in channel.history(limit=None):
            if message.author.id == self.bot.user.id and message.embeds and message.embeds[0].title == TITLE:
                self.dashboard = message
                break
        self.task = asyncio.create_task(self.run())

    async def individual(self, sku, interaction):
        unpaid, _ = await asyncio.to_thread(self.ledger.items)
        selected = [item for item in unpaid if item.sku == sku and item.message == str(interaction.message.id)]
        if not selected:
            self.changed.set()
            raise PayrollError("This payment is already recorded or the message is out of date.")
        await asyncio.to_thread(self.ledger.pay, selected, interaction.user.id, interaction.id, False)
        self.changed.set()

    async def sync(self, pending):
        channel = self.bot.get_channel(self.payment_channel)
        done = []
        if not channel:
            return len(pending)
        for item in pending:
            try:
                message = await channel.fetch_message(int(item.message))
                if message.author.id != self.bot.user.id or not message.embeds:
                    continue
                embed = message.embeds[0].copy()
                if not any(field.name == "SKU" and field.value == item.sku for field in embed.fields):
                    continue
                for index, field in enumerate(embed.fields):
                    if field.name == "Status":
                        embed.set_field_at(index, name="Status", value="💸 Paid", inline=False)
                        embed.color = discord.Color.green()
                        await message.edit(embed=embed, view=None)
                        done.append(item)
                        break
            except (discord.HTTPException, ValueError):
                logger.warning("Payment message sync pending for SKU %s", item.sku)
        if done:
            async with self.lock:
                await asyncio.to_thread(self.ledger.synced, done)
        return len(pending) - len(done)

    async def refresh(self):
        async with self.lock:
            unpaid, pending = await asyncio.to_thread(self.ledger.items)
            rates = await asyncio.to_thread(self.ledger.rates)
        remaining = await self.sync(pending)
        channel = self.private_channel()
        people = {str(member.id) for member in channel.guild.get_role(EMPLOYEES).members}
        groups = defaultdict(list)
        for item in unpaid:
            groups[item.employee].append(item)
        lines = []
        for identity in sorted(people | set(groups)):
            current = rates.get(identity)
            price = f"{current[1]} {current[2]:f}" if current else "Not configured"
            label = f"<@{identity}>" if identity.isdecimal() else "Missing employee ID"
            items = groups[identity]
            lines.append(f"**{label}** • {price}/folder\n{len(items)} approved unpaid • {summary(items)}")
        total = f"**Outstanding:** {summary(unpaid)}\nPayment messages awaiting sync: {remaining}"
        listing = "\n\n".join(lines) or "No employees found."
        if self.dashboard and self.last == (total, listing):
            return
        files = []
        if len(listing) > 3500:
            files.append(discord.File(io.BytesIO(listing.encode()), filename="salary-roster.txt"))
            body = "Full roster attached."
        else:
            body = listing
        embed = discord.Embed(title=TITLE, description=f"{total}\n\n{body}", color=0x287568)
        embed.set_footer(text="Rates apply at claim • Only approved work counts • Details by SKU")
        options = dict(embed=embed, view=Dashboard(self), allowed_mentions=discord.AllowedMentions.none())
        if self.dashboard:
            try:
                await self.dashboard.edit(**options, attachments=files)
            except discord.NotFound:
                self.dashboard = None
                self.changed.set()
                return
        else:
            self.dashboard = await channel.send(**options, files=files)
        self.last = total, listing

    async def run(self):
        while not self.bot.is_closed():
            self.changed.clear()
            try:
                await self.refresh()
            except Exception as error:
                logger.error("Payroll refresh failed (%s); retrying", type(error).__name__)
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
