"""The notification tool sends only its supplied message to an authorized alias."""

import asyncio
import email
import email.policy
import json

import httpx
from conftest import BOT
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_end_to_end import FakeGateway, eventually

from cf_email_unwrapper.config import mailbox_url
from cf_email_unwrapper.gateway import Gateway
from cf_email_unwrapper.notifications import create_notification_app, load_recipients
from cf_email_unwrapper.outbox import Sender
from cf_email_unwrapper.state import State

TOKEN = "a" * 64


async def test_notify_without_incoming_mail(pki, tmp_path):
    manifest = tmp_path / "recipients.json"
    manifest.write_text(json.dumps({
        "teammate": {"address": "stranger@example.com", "certificate": str(pki.stranger_enc.cert)},
    }))
    state = State(tmp_path / "mail.sqlite3")
    sender = Sender(state)
    smime = pki.smime()
    app = create_notification_app(recipients=load_recipients(manifest), token=TOKEN,
                                  agent_address=BOT, smime=smime, state=state, sender=sender)

    async def unexpected_inbound(*_):
        raise AssertionError("notification must not require inbound mail")

    async with FakeGateway(pki.ca.cert) as mailbox:
        gateway = Gateway(mailbox_url(mailbox.url, BOT), lambda: smime.sign_mailbox_challenge(BOT),
                          on_mail=unexpected_inbound, on_connect=sender.wake)
        jobs = [asyncio.create_task(gateway.run()), asyncio.create_task(sender.run(gateway))]
        try:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app)
            ) as untrusted, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), headers={"Authorization": f"Bearer {TOKEN}"}
            ) as client, streamable_http_client(
                "http://127.0.0.1:8090/mcp", http_client=client
            ) as (read, write, _), ClientSession(read, write) as mcp:
                await mcp.initialize()
                response = await untrusted.post("http://127.0.0.1:8090/mcp", json={})
                assert response.status_code == 401
                args = {"subject": "Decision needed tomorrow", "summary": "The archive is ready."}
                denied = await mcp.call_tool("notify", {**args, "recipient": "author@example.com"})
                assert denied.isError
                accepted = await mcp.call_tool("notify", {**args, "recipient": "teammate"})
                assert not accepted.isError
                assert accepted.structuredContent["status"] == "queued"
                await eventually(lambda: len(mailbox.sent) == 1)
            assert len(mailbox.sends) == 1
            recipient, raw = mailbox.sent[0]
            message = email.message_from_bytes(raw, policy=email.policy.default)
            assert recipient == message["To"] == "stranger@example.com"
            assert message["Subject"] == args["subject"]
            assert message["In-Reply-To"] is None
            assert args["summary"].encode() not in raw
            inner = email.message_from_bytes(pki.open_reply(raw, pki.stranger_enc),
                                             policy=email.policy.default)
            assert inner.get_body(preferencelist=("plain",)).get_content().strip() == args["summary"]
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            state.close()
