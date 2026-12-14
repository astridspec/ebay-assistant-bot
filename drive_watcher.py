import asyncio
import json
import logging
import os
import re
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials


PARENT_ID = "1ucFz12klpV4vOKr3z3nag63g9G6qV3ov"
MIN_SKU = 1114
SCOPE = "https://www.googleapis.com/auth/drive.metadata.readonly"
FILES_API = "https://www.googleapis.com/drive/v3/files"
FOLDER_TYPE = "application/vnd.google-apps.folder"
CONFIG = Path(__file__).with_name("drive_watcher.json")
logger = logging.getLogger("discord.listings")


def folder_id(link):
    parsed = urlparse(str(link).strip())
    if parsed.hostname not in {"drive.google.com", "docs.google.com"}:
        return None
    match = re.search(r"/folders/([a-zA-Z0-9_-]+)", parsed.path)
    return match.group(1) if match else parse_qs(parsed.query).get("id", [None])[0]


def listing_index(sheet):
    skus, folders = set(), set()
    for row in sheet.get("A2:B"):
        if not row:
            continue
        skus.add(str(row[0]).strip())
        if len(row) > 1:
            identity = folder_id(row[1])
            if identity:
                folders.add(identity)
    return skus, folders


def candidates(session, denim):
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", denim):
        raise ValueError("Missing calibrated Denim color")
    params = {
        "q": f"'{PARENT_ID}' in parents and trashed = false and mimeType = '{FOLDER_TYPE}'",
        "fields": "nextPageToken,incompleteSearch,files(id,name,folderColorRgb)",
        "pageSize": 1000, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
    }
    matches = {}
    while True:
        response = session.get(FILES_API, params=params, timeout=20)
        response.raise_for_status()
        page = response.json()
        if page.get("incompleteSearch"):
            raise RuntimeError("Incomplete Drive search")
        for folder in page.get("files", []):
            name = folder["name"].strip()
            if not re.fullmatch(r"[1-9][0-9]{3,29}", name) or int(name) < MIN_SKU:
                continue
            if folder.get("folderColorRgb", "").lower() == denim.lower():
                matches[folder["id"]] = int(name)
        if not page.get("nextPageToken"):
            break
        params["pageToken"] = page["nextPageToken"]
    counts = Counter(matches.values())
    for sku, count in counts.items():
        if count > 1:
            logger.warning("Multiple Denim folders for SKU %s; skipping", sku)
    return sorted((sku, identity) for identity, sku in matches.items() if counts[sku] == 1)


def connect():
    config = json.loads(os.getenv("DRIVE_WATCHER_JSON") or CONFIG.read_text(encoding="utf-8"))
    credentials = Credentials.from_authorized_user_info(config["credentials"], scopes=[SCOPE])
    return AuthorizedSession(credentials), config["denim"]


async def watch(bot, sheet, publish):
    try:
        session, denim = connect()
    except Exception as error:
        logger.error("Drive watcher disabled: check authorization and calibration (%s)", type(error).__name__)
        return
    try:
        while not bot.is_closed():
            await bot.wait_until_ready()
            try:
                pending = await asyncio.to_thread(candidates, session, denim)
                if pending:
                    skus, folders = await asyncio.to_thread(listing_index, sheet)
                    for sku, identity in pending:
                        if str(sku) in skus or identity in folders:
                            continue
                        try:
                            await publish(sku, f"https://drive.google.com/drive/folders/{identity}")
                        except Exception as error:
                            logger.error("Automatic listing failed for SKU %s (%s); check board and sheet",
                                         sku, type(error).__name__)
                            continue
            except Exception as error:
                logger.warning("Drive watcher scan failed (%s); retrying next minute", type(error).__name__)
            await asyncio.sleep(60)
    finally:
        session.close()


def authorize():
    from google_auth_oauthlib.flow import InstalledAppFlow

    identity = folder_id(input("Paste a sample Drive folder URL (not currently Denim): "))
    if not identity:
        raise ValueError("Expected a Google Drive folder URL")
    flow = InstalledAppFlow.from_client_secrets_file(
        str(CONFIG.with_name("drive_client.json")), scopes=[SCOPE]
    )
    credentials = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    if not credentials.refresh_token:
        raise RuntimeError("Offline access was not granted")
    with AuthorizedSession(credentials) as session:
        parent = session.get(f"{FILES_API}/{PARENT_ID}", timeout=20, params={
            "fields": "capabilities(canListChildren)", "supportsAllDrives": "true",
        })
        parent.raise_for_status()
        if not parent.json().get("capabilities", {}).get("canListChildren"):
            raise PermissionError("This account cannot list the monitored folder")

        def read_color():
            response = session.get(f"{FILES_API}/{identity}", timeout=20, params={
                "fields": "mimeType,folderColorRgb", "supportsAllDrives": "true",
            })
            response.raise_for_status()
            metadata = response.json()
            if metadata["mimeType"] != FOLDER_TYPE:
                raise ValueError("Sample must be a folder")
            return metadata.get("folderColorRgb", "").lower()

        before = read_color()
        input("Change the sample folder to Denim in Drive, then press Enter: ")
        denim = read_color()
        if not denim or denim == before:
            raise RuntimeError("No color change detected. Check the signed-in account and try again.")
        preview = candidates(session, denim)
        print("Matching SKUs before duplicate checks:", [sku for sku, _ in preview])
        if input("Save this calibration locally? Type YES: ") != "YES":
            return
        config = {"denim": denim, "credentials": json.loads(credentials.to_json(strip=["token"]))}
        CONFIG.write_text(json.dumps(config), encoding="utf-8")
        print("Saved drive_watcher.json. Keep it private. No listings posted.")


if __name__ == "__main__":
    authorize()
