"""Plain MIME helpers: thread ids, text extraction, quote trimming and reply headers."""

import email.policy
import hashlib
import html
import re
from dataclasses import dataclass
from email.message import EmailMessage, Message
from email.utils import formatdate, make_msgid, parsedate_to_datetime
from enum import Enum

import html2text
from markdown_it import MarkdownIt

_MSG_ID = re.compile(r"<[^<>\s]+>")


def message_ids(value: str | None) -> list[str]:
    return _MSG_ID.findall(str(value or ""))


def own_message_id(msg: Message, raw: bytes) -> str:
    ids = message_ids(msg.get("Message-ID"))
    if ids:
        return ids[0]
    # Without a Message-ID the content hash is the only stable identity.
    return f"<{hashlib.sha256(raw).hexdigest()}@missing-message-id>"


def thread_root(msg: Message, message_id: str) -> str:
    """First Message-ID in References, else In-Reply-To, else the message's own id."""
    references = message_ids(msg.get("References"))
    if references:
        return references[0]
    in_reply_to = message_ids(msg.get("In-Reply-To"))
    if in_reply_to:
        return in_reply_to[0]
    return message_id


def context_id(root_message_id: str) -> str:
    return hashlib.sha256(f"thread:{root_message_id}".encode()).hexdigest()


def a2a_message_id(message_id: str) -> str:
    return hashlib.sha256(f"message:{message_id}".encode()).hexdigest()


def extract_text(entity: bytes) -> str:
    """Text of a MIME entity: text/plain preferred, else HTML converted to text."""
    msg = email.message_from_bytes(entity, policy=email.policy.default)
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    text = body.get_content()
    if body.get_content_subtype() == "html":
        converter = html2text.HTML2Text()
        converter.body_width = 0
        text = converter.handle(text)
    return text.strip()


class QuoteTrim(Enum):
    """How much of the trailing quoted history to keep."""

    FULL = "full"  # drop it: the agent wrote the quoted mail and it is the latest in the thread
    ONE_LEVEL = "one_level"  # keep the attribution and the directly quoted mail only


_QUOTE_PREFIX = re.compile(r"[ \t]*((?:>[ \t]*)*)")


def quote_level(line: str) -> int:
    """Number of leading '>' markers, spaces between them allowed ('> > x' is level 2)."""
    return _QUOTE_PREFIX.match(line).group(1).count(">")


def _is_empty(line: str) -> bool:
    """Blank, or only quote markers."""
    return not line.replace(">", "").strip()


def trim_quotes(text: str, mode: QuoteTrim) -> str:
    """Trim the trailing quote block of a reply, independent of the client's language.

    The block is the maximal run of quoted (or blank) lines at the end, plus the unquoted line
    directly above it when it ends with ':' (the attribution, e.g. "On ... wrote:"), plus the
    blank lines above. Quotes followed by new text (interleaved answers) are never touched, and a
    text that is nothing but the block is returned unchanged.
    """
    lines = text.splitlines()
    end = len(lines)
    while end and not lines[end - 1].strip():
        end -= 1
    if not end or quote_level(lines[end - 1]) == 0:
        return text
    start = end - 1  # first quoted line of the block
    while start and (not lines[start - 1].strip() or quote_level(lines[start - 1])):
        start -= 1
    while not lines[start].strip():
        start += 1
    cut = above = start
    while above and not lines[above - 1].strip():
        above -= 1
    if above and lines[above - 1].rstrip().endswith(":"):
        cut = above - 1
    while cut and not lines[cut - 1].strip():
        cut -= 1
    if cut == 0:
        return text
    if mode is QuoteTrim.FULL:
        return "\n".join(lines[:cut])
    return "\n".join(lines[:start] + _first_level(lines[start:end]))


def _first_level(quoted: list[str]) -> list[str]:
    """The level-1 lines of a quote block, without nested quotes and their attribution."""
    levels = [quote_level(line) for line in quoted]
    nested_attribution = [False] * len(quoted)
    following = 0  # level of the next non-empty line
    for i in reversed(range(len(quoted))):
        nested_attribution[i] = (levels[i] == 1 and following >= 2
                                 and quoted[i].rstrip().endswith(":"))
        if not _is_empty(quoted[i]):
            following = levels[i]
    kept: list[str] = []
    for line, level, attribution in zip(quoted, levels, nested_attribution):
        if level >= 2 or attribution:
            continue
        if _is_empty(line) and (not kept or _is_empty(kept[-1])):
            continue  # collapse the gaps left by dropped lines
        kept.append(line)
    while kept and _is_empty(kept[-1]):
        kept.pop()
    return kept


def reply_message_id(agent_address: str) -> str:
    return make_msgid(domain=agent_address.rsplit("@", 1)[-1])


# Agent text is untrusted: raw HTML is escaped and links keep markdown-it's safe schemes.
_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])

_HTML_PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>
body {{ font-family: -apple-system, system-ui, sans-serif; line-height: 1.45; }}
pre, code {{ font-family: ui-monospace, Menlo, monospace; background: #f4f4f4; }}
pre {{ padding: 8px; overflow-x: auto; }}
table {{ border-collapse: collapse; }}
th, td {{ border: 1px solid #ccc; padding: 4px 8px; }}
blockquote {{ margin-left: 0; padding-left: 10px; border-left: 3px solid #ccc; color: #555; }}
</style></head>
<body>
{body}</body></html>
"""


@dataclass(frozen=True)
class Quote:
    """The author's mail, quoted below the agent's answer."""

    author: str
    date: str | None  # Date header of the quoted mail
    text: str

    def attribution(self) -> str:
        try:
            when = parsedate_to_datetime(self.date) if self.date else None
        except (TypeError, ValueError):
            when = None
        if when is None:
            return f"{self.author} wrote:"
        return f"On {when:%a, %d %b %Y at %H:%M}, {self.author} wrote:"

    def plain(self) -> str:
        lines = [f"> {line}".rstrip() for line in self.text.splitlines()]
        return f"{self.attribution()}\n\n" + "\n".join(lines)

    def html(self) -> str:
        body = html.escape(self.text).replace("\n", "<br>\n")
        return (f"<p>{html.escape(self.attribution())}</p>\n"
                f'<blockquote type="cite">{body}</blockquote>\n')


def text_entity(text: str, quote: Quote | None = None) -> bytes:
    """A multipart/alternative MIME entity (headers + body) ready to be signed.

    ``text`` is the agent's Markdown: sent as written in text/plain and rendered in text/html.
    ``quote`` is appended below it in both parts.
    """
    plain, body = text, _MARKDOWN.render(text)
    if quote is not None:
        plain = f"{text}\n\n{quote.plain()}\n"
        body = f"{body}<br>\n{quote.html()}"
    part = EmailMessage()
    part.set_content(plain, charset="utf-8", cte="quoted-printable")
    part.add_alternative(_HTML_PAGE.format(body=body), subtype="html", charset="utf-8",
                         cte="quoted-printable")
    del part["MIME-Version"]
    return part.as_bytes(policy=email.policy.SMTP)


def reply_subject(subject: str) -> str:
    subject = subject.strip()
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def compose_reply(
    sealed: bytes,
    *,
    agent_address: str,
    author: str,
    subject: str,
    message_id: str,
    parent_message_id: str,
    parent_references: str,
    urgent: bool,
) -> bytes:
    """Prefix the sealed MIME entity with the RFC 5322 reply headers."""
    h = EmailMessage(policy=email.policy.SMTP)
    h["From"] = agent_address
    h["To"] = author
    h["Subject"] = reply_subject(subject)
    h["Date"] = formatdate(usegmt=True)
    h["Message-ID"] = message_id
    h["In-Reply-To"] = parent_message_id
    h["References"] = " ".join([*message_ids(parent_references), parent_message_id])
    h["Auto-Submitted"] = "auto-replied"
    if urgent:
        h["X-Priority"] = "2 (High)"
        h["Importance"] = "high"
    else:
        h["X-Priority"] = "4 (Low)"
        h["Importance"] = "low"
    head = b"".join(h.policy.fold_binary(name, value) for name, value in h.items())
    return re.sub(rb"\r?\n", b"\r\n", head + sealed)


def compose_notification(
    sealed: bytes, *, agent_address: str, recipient: str, subject: str, message_id: str
) -> bytes:
    """Prefix a sealed MIME entity with standalone mail headers, not reply headers."""
    message = EmailMessage(policy=email.policy.SMTP)
    message["From"] = agent_address
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = message_id
    message["Auto-Submitted"] = "auto-generated"
    head = b"".join(message.policy.fold_binary(name, value) for name, value in message.items())
    return head + re.sub(rb"\r?\n", b"\r\n", sealed)
