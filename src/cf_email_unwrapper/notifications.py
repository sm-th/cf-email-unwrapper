"""Proactive encrypted email for a single authorized caller profile."""

import asyncio
import json
import logging
import re
import secrets
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.headerregistry import Address
from pathlib import Path

from asn1crypto import pem, x509
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.routing import BaseRoute, Mount
from starlette.types import Receive, Scope, Send

from .mail import compose_notification, reply_message_id, text_entity
from .outbox import Sender
from .smime import Smime, cert_emails
from .state import State

log = logging.getLogger(__name__)
_ALIAS = re.compile(r"[a-z][a-z0-9-]{0,63}")


@dataclass(frozen=True)
class Recipient:
    address: str
    certificate: str


def load_recipients(path: Path) -> dict[str, Recipient]:
    """Read a nonempty alias map whose certificates are pinned by the operator."""
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or not data:
        raise ValueError("expected a nonempty recipient alias map")
    recipients = {}
    for alias, item in data.items():
        if not _ALIAS.fullmatch(alias) or not isinstance(item, dict) or set(item) != {"address", "certificate"}:
            raise ValueError("each alias needs exactly an address and a certificate path")
        if not all(isinstance(value, str) and value for value in item.values()):
            raise ValueError(f"{alias}: address and certificate must be nonempty strings")
        address = Address(addr_spec=item["address"])
        if not address.domain or address.addr_spec != item["address"]:
            raise ValueError(f"{alias}: expected one bare email address")
        certificate = (path.parent / item["certificate"]).read_text()
        kind, _, der = pem.unarmor(certificate.encode())
        if kind != "CERTIFICATE" or address.addr_spec.lower() not in cert_emails(x509.Certificate.load(der)):
            raise ValueError(f"{alias}: encryption certificate does not match the recipient")
        recipients[alias] = Recipient(address.addr_spec, certificate)
    return recipients


def create_notification_app(
    *, recipients: dict[str, Recipient], token: str, agent_address: str, smime: Smime,
    state: State, sender: Sender, routes: Sequence[BaseRoute] = (),
) -> Starlette:
    """Expose an authenticated local MCP endpoint alongside the optional push route."""
    mcp = FastMCP("email-notifications", stateless_http=True, json_response=True)

    @mcp.tool()
    async def notify(recipient: str, subject: str, summary: str) -> dict[str, str]:
        """Queue the short message you chose to send to an approved recipient alias.

        This does not pause your task or ask for a reply. Do not include logs or transcripts.
        """
        target = recipients.get(recipient)
        if target is None:
            raise ToolError("Recipient is not allowed by this notification profile.")
        subject, summary = subject.strip(), summary.strip()
        if not 0 < len(subject) <= 120 or not subject.isprintable():
            raise ToolError("Subject must be one line of 1 to 120 printable characters.")
        if not 0 < len(summary) <= 1200:
            raise ToolError("Summary must contain 1 to 1200 characters.")
        message_id = reply_message_id(agent_address)
        try:
            entity = await asyncio.to_thread(smime.seal, text_entity(summary), target.certificate)
            raw = compose_notification(entity, agent_address=agent_address, recipient=target.address,
                                       subject=subject, message_id=message_id)
            state.queue_notification(recipient=target.address, message_id=message_id, raw=raw)
        except Exception as exc:
            log.error("could not queue notification: %s", type(exc).__name__)
            raise ToolError("Could not queue the notification.") from None
        sender.wake()
        return {"status": "queued", "message_id": message_id}

    backend = mcp.streamable_http_app()
    expected = b"Bearer " + token.encode("ascii")

    async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope).getlist("authorization")
            if len(headers) != 1 or not secrets.compare_digest(headers[0].encode("latin-1"), expected):
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
        await backend(scope, receive, send)

    @asynccontextmanager
    async def lifespan(_app):
        async with mcp.session_manager.run():
            yield

    return Starlette(routes=[*routes, Mount("/", app=authenticated)], lifespan=lifespan)
