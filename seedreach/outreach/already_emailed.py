"""Whether you already wrote to a company, read from your own mailbox.

The database only knows the drafts seedreach made itself. Sent and Drafts also hold the emails you wrote by hand and
the drafts another tool saved for you, so the pipeline asks Gmail as well before it drafts anything.

Needs Gmail's read-only scope. Reads the Date, To, Cc and Bcc headers only, never the text of an email.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Protocol

from seedreach.outreach.gmail_client import header_date

HEADERS = ["Date", "To", "Cc", "Bcc"]
# Mail apps send these for you (one-click unsubscribe, say): nobody was written to.
_ADDRESS = re.compile(r"[^\s<>\"'(),;:]+@[^\s<>\"'(),;:]+")  # email.utils gives nothing at all for a malformed header
_AUTOMATED = re.compile(r"(unsub|bounce|no-?reply|do-?not-?reply|list-)", re.IGNORECASE)


class Mailbox(Protocol):
    def message_headers(self, query: str, names: list[str], limit: int = 5) -> list[dict[str, str]]: ...


@dataclass(frozen=True)
class AlreadyEmailed:
    sent: bool  # False: only a draft, not sent yet
    when: Optional[datetime]  # the latest one, UTC; None if its Date header can't be read

    def reason(self) -> str:
        """Why the company is skipped. Never names the address: it ends up in logs and digests."""
        on = f" on {self.when:%Y-%m-%d}" if self.when else ""
        return f"already emailed{on} (in your Gmail Sent)" if self.sent else "already has a draft in your Gmail"


def _wrote_to(headers: dict[str, str], domain: str, address: str) -> bool:
    """Whether a person at the company is among the recipients. Gmail's search also matches names and longer domains."""
    for to in _ADDRESS.findall(" ".join(headers.get(h, "") for h in ("to", "cc", "bcc")).lower()):
        local, _, host = to.rpartition("@")
        if to == address:
            return True
        if (host == domain or host.endswith("." + domain)) and not _AUTOMATED.match(local):
            return True
    return False


def already_emailed(mailbox: Mailbox, domain: str, address: str = "") -> Optional[AlreadyEmailed]:
    """The latest email in Sent, or else the latest draft, to anyone at `domain` or to `address` (which may be on
    another domain). None when there is neither. Raises GmailError when Gmail can't be read."""
    domain, address = domain.lower(), address.lower()
    targets = [domain] + ([address] if address and not address.endswith("@" + domain) else [])
    recipients = " ".join(f"{field}:{t}" for t in targets for field in ("to", "cc", "bcc"))
    for sent in (True, False):
        found = mailbox.message_headers(f"in:{'sent' if sent else 'drafts'} {{{recipients}}}", HEADERS, limit=20)
        for headers in found:  # newest first
            if _wrote_to(headers, domain, address):
                return AlreadyEmailed(sent, header_date(headers.get("date", "")))
    return None
