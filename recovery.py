import asyncio
import logging
import re
from collections import Counter, defaultdict

import discord


ID_HEADERS = [
    "Board Message ID", "Employee Discord ID", "Workspace Channel ID",
    "Workspace Message ID", "Review Message ID", "Payment Message ID",
]
ACTIVE = {"Claimed", "Rejected", "Waiting Review"}
logger = logging.getLogger("discord.listings")


def read_rows(sheet, headers):
    rows = sheet.get_all_values(range_name="A:N", value_render_option="FORMULA")
    if not rows or [" ".join(title.split()) for title in rows[0][:8]] != headers:
        raise ValueError("Expected Listings headers in A:H. Recovery stopped.")
    if rows[0][8:14] != ID_HEADERS:
        if any(any(row[8:14]) for row in rows):
            raise ValueError("Listings I:N already contains other data. Recovery stopped.")
        if sheet.col_count < 14:
            sheet.add_cols(14 - sheet.col_count)
        sheet.batch_update([{"range": "I1:N1", "values": [ID_HEADERS]}], raw=True)
    records = {}
    for number, row in enumerate(rows[1:], 2):
        if not row or not str(row[0]).strip():
            continue
        values = [str(value).strip() for value in row] + [""] * (14 - len(row))
        sku = values[0]
        if sku in records:
            raise ValueError(f"Duplicate SKU {sku} in Listings row {number}")
        records[sku] = values
    return records


def message_sku(embed):
    for field in embed.fields:
        if field.name == "SKU":
            return field.value.strip()
    match = re.match(r"SKU: ([^\s]+)", embed.description or "")
    return match.group(1) if match else None


async def collect(channel, author_id, wanted, titles, index):
    if not wanted or channel is None:
        return
    try:
        async for message in channel.history(limit=None):
            if message.author.id != author_id or not message.embeds:
                continue
            embed = message.embeds[0]
            if embed.title not in titles:
                continue
            sku = message_sku(embed)
            if sku in wanted:
                index[sku].append(message)
    except discord.HTTPException:
        logger.exception("Could not read listing history in channel %s", channel.id)
        raise


async def legacy_messages(bot, records, board, review, payment):
    boards, workspaces, reviews, payments = [defaultdict(list) for _ in range(4)]
    need_board, need_workspace, need_review, need_payment = set(), set(), set(), set()
    for sku, row in records.items():
        status = row[6]
        if row[7] == "Paid":
            continue
        if status in ACTIVE | {"Available"} and not row[8]:
            need_board.add(sku)
        if status in ACTIVE and not all(row[9:12]):
            need_workspace.add(sku)
        if status == "Waiting Review" and not row[12]:
            need_review.add(sku)
        if status == "Approved" and not row[13]:
            need_payment.add(sku)
    await collect(board, bot.user.id, need_board,
                  {"📦 New Listing Available", "📦 Listing Claimed"}, boards)
    if need_workspace:
        for channel in board.guild.text_channels:
            if re.fullmatch(r"workspace_owner:\d+", channel.topic or ""):
                await collect(channel, bot.user.id, need_workspace,
                              {"📦 New Claimed Listing", "❌ Listing Rejected",
                               "🟡 Listing Submitted"}, workspaces)
    await collect(review, bot.user.id, need_review, {"📦 Listing Waiting For Review"}, reviews)
    await collect(payment, bot.user.id, need_payment, {"📦 Listing Payment Status"}, payments)
    return boards, workspaces, reviews, payments


def unique(messages, sku):
    matches = messages.get(sku, [])
    if len(matches) != 1:
        raise ValueError(f"expected one matching Discord message, found {len(matches)}")
    return matches[0]


def save_ids(sheet, sku, ids):
    cell = sheet.find(sku, in_column=1)
    if not cell:
        raise ValueError("sheet row disappeared during migration")
    sheet.batch_update([{
        "range": f"I{cell.row}:N{cell.row}",
        "values": [[str(value) if value else "" for value in ids]],
    }], raw=True)


async def restore_listings(sheet, headers, bot, board_id, review_id, payment_id,
                           done_view, review_view, payment_view):
    records = await asyncio.to_thread(read_rows, sheet, headers)
    print(f"Read {len(records)} tracker records. Checking Discord messages.", flush=True)
    board = bot.get_channel(board_id)
    if board is None:
        raise RuntimeError("Listing board unavailable; cannot recover listings.")
    boards, workspaces, reviews, payments = await legacy_messages(
        bot, records, board, bot.get_channel(review_id), bot.get_channel(payment_id)
    )
    storage, claims, bindings = {}, Counter(), []
    for sku, row in records.items():
        status = row[6]
        if status == "Paid" or row[7] == "Paid":
            continue
        try:
            ids = [int(value) if value else None for value in row[8:14]]
            original = ids.copy()
            legacy_button = None
            view = None
            if status == "Approved":
                if not ids[5]:
                    legacy_button = unique(payments, sku)
                    ids[5] = legacy_button.id
                view, target = payment_view(), ids[5]
            elif status in ACTIVE | {"Available"}:
                if status in ACTIVE:
                    if not all(ids[1:4]):
                        workspace = unique(workspaces, sku)
                        owner = int(workspace.channel.topic.split(":")[1])
                        recovered = [owner, workspace.channel.id, workspace.id]
                        if any(saved and saved != found for saved, found in zip(ids[1:4], recovered)):
                            raise ValueError("workspace identity mismatch")
                        ids[1:4] = recovered
                        if status != "Waiting Review":
                            legacy_button = workspace
                    claims[ids[1]] += 1
                if not ids[0]:
                    board_message = unique(boards, sku)
                    if status == "Available" and board_message.embeds[0].title != "📦 New Listing Available":
                        raise ValueError("board and sheet disagree about availability")
                    ids[0] = board_message.id
                if ids[0] in storage:
                    raise RuntimeError(f"Duplicate board message ID for SKU {sku}")
                if status == "Waiting Review":
                    if not ids[4]:
                        legacy_button = unique(reviews, sku)
                        ids[4] = legacy_button.id
                    view, target = review_view(ids[0]), ids[4]
                elif status in {"Claimed", "Rejected"}:
                    view, target = done_view(ids[0]), ids[3]
                storage[ids[0]] = {
                    "sku": sku, "link": row[1], "claimed": status in ACTIVE,
                    "claimer": ids[1], "claimed_at": row[3], "submitted_at": row[4],
                    "submitted": status == "Waiting Review", "rejected": status == "Rejected",
                    "approved": False, "completed": False, "reviewed_by": row[5],
                    "workspace_channel": ids[2], "workspace_message": ids[3],
                    "review_message": ids[4], "reject_reason": None,
                }
            else:
                raise ValueError(f"unknown status {status!r}")
            if legacy_button:
                await legacy_button.edit(view=view)
            if ids != original:
                await asyncio.to_thread(save_ids, sheet, sku, ids)
            if view and not legacy_button:
                bindings.append((view, target))
        except (ValueError, discord.HTTPException) as error:
            logger.warning("Could not fully restore SKU %s: %s", sku, error)
    for view, target in bindings:
        bot.add_view(view, message_id=target)
    next_sku = max((int(sku) for sku in records if sku.isdecimal()), default=999) + 1
    return storage, dict(claims), next_sku
