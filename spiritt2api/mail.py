from __future__ import annotations

import asyncio
import email.policy
import imaplib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup


@dataclass(repr=False)
class Mailbox:
    address: str
    password: str = field(repr=False)
    client_id: str = field(repr=False)
    refresh_token: str = field(repr=False)


def load_mailboxes(path: Path) -> list[Mailbox]:
    result = []
    seen = set()
    for line_no, raw in enumerate(path.read_text("utf-8-sig").splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in raw.split("----", 3)]
        if len(parts) != 4 or not all(parts) or "@" not in parts[0]:
            raise ValueError(f"Invalid mailbox format on line {line_no}; expected four ---- separated fields")
        if parts[0].lower() not in seen:
            result.append(Mailbox(*parts))
            seen.add(parts[0].lower())
    if not result:
        raise ValueError("Mailbox file is empty")
    return result


def verification(raw: bytes, address: str, since: float):
    msg = BytesParser(policy=email.policy.default).parsebytes(raw)
    recipients = " ".join(str(msg.get(k, "")) for k in ("To", "Delivered-To", "X-Original-To"))
    if address.lower() not in recipients.lower():
        return None
    try:
        received = parsedate_to_datetime(str(msg["Date"]))
        if received.tzinfo is None:
            received = received.replace(tzinfo=timezone.utc)
        if received.timestamp() < since - 30:
            return None
    except (ValueError, TypeError):
        return None  # Do not consume unbounded stale mail.
    parts = []
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            parts.append(str(part.get_content()))
    body = "\n".join(parts)
    if not re.search(r"spiritt", str(msg.get("From", "")) + " " + str(msg.get("Subject", "")), re.I):
        return None
    soup = BeautifulSoup(body, "html.parser")
    for anchor in soup.find_all("a", href=True):
        url = anchor["href"]
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.hostname == "auth.spiritt.ai" and "/login-actions/" in parsed.path:
            return {"type": "link", "value": url}
    text = soup.get_text(" ")
    found = re.search(r"\b([0-9]{6})\b", text)
    return {"type": "code", "value": found[1]} if found else None


class Outlook:
    def __init__(self, mailbox: Mailbox):
        self.mailbox = mailbox
        self.token = None
        self.expires = 0

    async def access_token(self):
        if self.token and time.time() < self.expires:
            return self.token
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post("https://login.microsoftonline.com/consumers/oauth2/v2.0/token", data={
                "client_id": self.mailbox.client_id, "grant_type": "refresh_token",
                "refresh_token": self.mailbox.refresh_token})
        if response.status_code != 200:
            raise RuntimeError(f"Outlook token refresh HTTP {response.status_code}")
        data = response.json()
        self.token = data["access_token"]
        self.expires = time.time() + int(data.get("expires_in", 3600)) - 60
        self.mailbox.refresh_token = data.get("refresh_token", self.mailbox.refresh_token)
        return self.token

    async def poll(self, since: float, timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            token = await self.access_token()
            result = await asyncio.to_thread(self._fetch, token, since)
            if result:
                return result
            await asyncio.sleep(5)
        raise TimeoutError("No fresh Spiritt verification mail received")

    def _fetch(self, token, since):
        with imaplib.IMAP4_SSL("outlook.office365.com", timeout=30) as client:
            auth = f"user={self.mailbox.address}\x01auth=Bearer {token}\x01\x01".encode()
            client.authenticate("XOAUTH2", lambda _: auth)
            for folder in ("INBOX", "Junk"):
                status, _ = client.select(folder, readonly=True)
                if status != "OK":
                    continue
                day = datetime.fromtimestamp(since - 86400, timezone.utc).strftime("%d-%b-%Y")
                status, ids = client.uid("search", None, "SINCE", day)
                if status != "OK" or not ids:
                    continue
                for uid in reversed(ids[0].split()[-30:]):
                    status, records = client.uid("fetch", uid, "(BODY.PEEK[])")
                    if status != "OK":
                        continue
                    for record in records:
                        if isinstance(record, tuple):
                            result = verification(record[1], self.mailbox.address, since)
                            if result:
                                return result
        return None
