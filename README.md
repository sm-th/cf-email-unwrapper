# cf-email-unwrapper

A small Python service that runs next to one A2A agent and lets trusted people talk to it by
S/MIME email. It is the second half of an email ↔ A2A bridge; the first half is
`cf-email-gateway`, a Cloudflare Worker that receives mail, keeps it in one mailbox Durable Object
per agent address and sends the replies this service produces. This service connects to its
mailbox over a WebSocket.

```
author ──S/MIME──▶ Email Routing ─▶ gateway ─▶ mailbox Durable Object (per address)
                                                    ▲ │
                                     send / ack     │ │ mail
                                                    │ ▼  (WebSocket)
                          agent ◀──A2A SendMessage── unwrapper (this repo)
                            │                         ▲
                            └──push notification──────┘
author ◀── send_email ◀── gateway ◀── signed (+ encrypted) reply
```

The gateway holds no secret and checks no mail; it only holds the public CA certificate to
authenticate the mailbox connection. This service holds the bot keys and performs every S/MIME
check. The agent only speaks plain A2A.

## What it does

1. Connects to `<GATEWAY_URL>/mailbox/<AGENT_ADDRESS>` (see [Gateway protocol](#gateway-protocol)),
   proving it owns the address with a signature by the bot signing key, and keeps the connection
   open, reconnecting with backoff (1 s doubling to 60 s). On every connection the gateway sends
   all stored mail, oldest first, then new mail as it arrives.
2. Handles each mail in its own task, so a slow agent never blocks receiving.
3. Opens the message with the OpenSSL CLI:
   - decrypts `application/pkcs7-mime` enveloped data with the bot encryption certificate and key
     (RSA key transport, PKCS#1 v1.5 or OAEP, or EC key agreement; signed-but-unencrypted mail is
     accepted too);
   - requires an S/MIME signature (`multipart/signed` or opaque signed-data) that verifies against
     `CA_CERT_FILE` with purpose `smimesign`; unsigned mail is rejected;
   - requires the signer certificate's email (SAN rfc822Name or subject emailAddress) to equal the
     `From` address, and that address to be in `ALLOWED_SENDERS`;
   - requires a CMS `signingTime` no older than `MAX_SIGNATURE_AGE` (and not more than five
     minutes in the future); a missing signingTime is rejected;
   - picks the author's reply encryption certificate from the certificates carried in the
     signature: issued for the author's address, an RSA key with keyUsage `keyEncipherment` or an
     EC key with keyUsage `keyAgreement`, chains to `CA_CERT_FILE` (`openssl verify`). The most recently
     issued match wins.
4. Rejected mail is logged and acknowledged, which deletes it from the mailbox. Unauthenticated
   senders never get a reply.
5. Authenticated mail is sent to the agent with A2A `SendMessage` (non-blocking,
   `returnImmediately: true`) with a push notification config pointing to this service's push URL
   and the configured `PUSH_TOKEN`. The message text is the email's `text/plain` body, or its HTML
   body converted to text, with redundant quoted history trimmed (see
   [Quoted history](#quoted-history)); the message carries no email metadata. When the mail
   answers a known mail, the message sets `referenceTaskIds` to that mail's task. The email
   context needed for the reply (author, subject, Message-ID, References, reply certificate,
   `contextId`) is stored in the local state file under the task id.

   Once the agent has accepted the task, the mail is acknowledged. If the agent cannot be reached,
   the mail is not acknowledged and delivery is retried every 30 s until it succeeds; if the
   process stops meanwhile, the gateway sends the mail again on the next connection. A mail whose
   Message-ID the agent already accepted is acknowledged without a second `SendMessage`.
6. When the agent sends a push notification, the service checks the `X-A2A-Notification-Token`
   header, fetches the task with `GetTask` and replies only for the states `completed`,
   `input-required`, `failed`, `rejected` and `canceled`, using the email context from the state
   file. The reply text is the text of the task's artifacts plus its status message.
7. The reply is signed (detached, SHA-256) with the bot signing certificate; the signature also
   carries the bot encryption certificate, so the author's client can encrypt to the bot. It is
   then encrypted with AES-256 for the author's reply certificate when one was found (OpenSSL
   defaults: RSA PKCS#1 v1.5 key transport, or for EC the ECDH KDF
   `dhSinglePass-stdDH-sha1kdf-scheme`, which iOS Mail requires). Without a reply certificate the
   reply is signed only. Replies larger than 20 MB are replaced by a short notice.
8. The finished reply is stored in the local outbox in the same transaction that records the
   (task, state) answer; the push endpoint then returns 200 (502 if the task could not be fetched
   or the reply not stored, so the agent may retry). A sender sends due outbox entries over the
   WebSocket whenever it is connected (right after each connection and whenever a reply is
   stored) and deletes an entry once the gateway reports it `sent`. On an `error` or no answer
   within 60 s the entry is retried after 30 s, doubling up to 1 h; an entry still failing after
   24 h is dropped with an error log.

Each (task, state) pair is answered at most once, also across restarts. On startup the service
fetches every task that has not reached a final reply (`completed`, `failed`, `rejected`,
`canceled`) with `GetTask` and answers those that finished while it was down, so a notification
lost during downtime does not lose the reply.

### Quoted history

Replies quote the mail they answer: below the agent text an attribution line
(`On <date>, <author> wrote:`) and the author's new text, without its own quoted history, as `> `
lines in text/plain and a `<blockquote type="cite">` in text/html. The decrypted text is kept in
the state file only until the task gets its final reply.

The agent already has the conversation in its A2A context, so the quoted history a mail client
appends is trimmed before the text is sent. The parent of a mail is the first Message-ID in its
`In-Reply-To`: one of our replies (whose Message-IDs are stored with their task), a mail of the
author we handed to the agent, or unknown. Its task, when known, goes into `referenceTaskIds`.

Only the trailing quote block is touched: from the end, the run of quoted (`>`, `> >`, `>>` …) or
blank lines, plus the unquoted line directly above it when it ends with `:` (the attribution, in
any language, e.g. `On … wrote:` or `Am 30.10.2026 um 15:46 schrieb …:`). Quotes followed by new
text (interleaved answers) and mails that are nothing but a quote are sent unchanged.

- Parent is the most recent reply we sent in the thread: the block is removed.
- Otherwise (an older reply of ours, the author's own mail, unknown): the attribution and the
  first quote level stay, so the agent sees which mail is answered; deeper levels and their
  attribution lines are removed.

HTML-only mail is converted with html2text first, which renders `<blockquote>` as `>` lines.

### State

One SQLite file per instance (`STATE_PATH`) holds the email context of every mail handed to the
agent, the replies made (with their Message-ID, task and `contextId`) and the outbox of replies
not yet confirmed by the gateway. Keep it on persistent storage; losing it loses the replies for
tasks still running, unsent replies, the protection against answering twice and the quote
trimming for replies to earlier mails. Mail and reply rows are not pruned; outbox rows are
deleted once sent or dropped.

### Delivery guarantees

The gateway delivers mail at least once: a mail stays in the mailbox until this service
acknowledges it and is sent again on the next connection otherwise. Duplicates are recognised by
Message-ID, so each email reaches the agent once. Replies are at least once as well: a reply whose
`sent` confirmation was lost (connection drop, timeout) is sent again.

### Threads and ids

- `contextId`: a mail whose `In-Reply-To` names a mail this guardian knows (one of its replies,
  by generated or delivered Message-ID, or an author mail it delivered) joins that mail's context,
  because clients may cut `References` down to the last message. Otherwise it is the SHA-256 hex of
  `thread:<root Message-ID>`, where the root is the first Message-ID in `References`, else
  `In-Reply-To`, else the message's own `Message-ID`.
- `messageId` = SHA-256 hex of `message:<Message-ID>`, so a redelivered email keeps its A2A id.
- Reply headers: `From` = agent address, `To` = author, `Subject: Re: <subject>` (RFC 2047 encoded
  when needed, no repeated `Re:`), `In-Reply-To: <parent Message-ID>`,
  `References: <parent References> <parent Message-ID>`, a new `Message-ID`, `Date`,
  `Auto-Submitted: auto-replied`.
- Priority: agent answers (`completed`, `input-required`) get `X-Priority: 4 (Low)` and
  `Importance: low`; failures (`failed`, `rejected`, `canceled`) get `X-Priority: 2 (High)` and
  `Importance: high`.

### Limitations (v1)

- Text only: attachments are ignored inbound, and replies are `multipart/alternative`: the agent's Markdown as `text/plain` and rendered to `text/html` (markdown-it-py, CommonMark with tables and strikethrough; raw HTML is escaped).
- Every email starts a new A2A task in the thread's context; replies to an `input-required`
  question are not attached to the waiting task.
- No revocation: neither inbound signatures nor the mailbox signature are checked against a CRL
  or OCSP.

## Proactive email

An MCP client can call `notify(recipient, subject, summary)` without an incoming email.
Pass a configured recipient alias, not an email address. Send the short update you want
the human to see, not the task transcript. `queued` means the signed, encrypted message
was saved to the SQLite outbox; it does not mean the gateway has accepted it. An email
reply does not resume the calling task. The subject and addressing headers are not encrypted.

To enable the endpoint, set `MCP_RECIPIENTS_FILE` to a JSON file like this:

```json
{
  "operator": {"address": "operator@example.org", "certificate": "operator-encryption.pem"},
  "teammate": {"address": "teammate@example.org", "certificate": "teammate-encryption.pem"}
}
```

Certificate paths can be relative to that file. Use each recipient's public S/MIME
encryption certificate; the address must match the certificate and be verified as a
destination in the Cloudflare account. Include only recipients this caller is allowed
to contact. This endpoint has one caller profile; all clients sharing its token share
that profile's aliases.

Set `MCP_TOKEN` using `openssl rand -hex 32` and give it only to the authorized MCP
client. Connect with Streamable HTTP at `http://127.0.0.1:8090/mcp` (or the configured
`PUSH_PORT`) and `Authorization: Bearer <MCP_TOKEN>`. This is a loopback endpoint;
it does not publish a tool or grant access in Agent Mesh.

## Gateway protocol

`GET /mailbox/<percent-encoded address>` with the header `X-Mailbox-Signature`, upgraded to a
WebSocket. The header is the base64 of a DER CMS SignedData made with the bot signing key and
certificate, detached over the UTF-8 challenge (the address lowercased and trimmed):

```
cf-email-gateway mailbox v1\n<address>\n
```

A fresh signature is made on every connection attempt, equivalent to:

```sh
printf 'cf-email-gateway mailbox v1\n%s\n' hermes@example.org > challenge
openssl cms -sign -binary -md sha256 -outform DER -in challenge \
  -signer "$BOT_SIGNING_CERT_FILE" -inkey "$BOT_SIGNING_KEY_FILE" -out sig.der
base64 < sig.der | tr -d '\n'
```

The gateway accepts the connection only if the signature has exactly one signer and verifies over
the challenge; the embedded signer certificate chains to the gateway's `CA_CERT`, is currently
valid, has keyUsage `digitalSignature` and extendedKeyUsage `emailProtection`, and carries the
address (SAN rfc822Name or subject emailAddress); and the signingTime is within five minutes of
the gateway's clock. Otherwise it answers 401 and the unwrapper retries with backoff. There is no
revocation check (the CA publishes no CRL): replacing a compromised bot signing key requires
replacing the CA or waiting for the certificate to expire.

Binary frames are a UTF-8 JSON header, a newline (`\n`) and raw bytes.

| Direction | Frame | Meaning |
| --- | --- | --- |
| gateway → unwrapper | binary `{"type":"mail","id","from","to","receivedAt","size"}` + raw `.eml` | A stored mail |
| unwrapper → gateway | text `{"type":"ack","id"}` | Mail handled; the gateway deletes it |
| unwrapper → gateway | binary `{"type":"send","id","to"}` + raw `.eml` | Send mail from the agent address |
| gateway → unwrapper | text `{"type":"sent","id"}` or `{"type":"error","id","message"}` | Result of a `send` |

The gateway keeps one connection per mailbox; a new connection replaces the old one (close code
4000). The unwrapper sends WebSocket pings every 20 s.

## Configuration

Environment variables only.

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `GATEWAY_URL` | yes | | Gateway Worker URL, e.g. `https://cf-email-gateway.example.workers.dev` (`http`/`https`/`ws`/`wss`); the mailbox connection is authenticated with the bot signing key (see [Gateway protocol](#gateway-protocol)) |
| `AGENT_ADDRESS` | yes | | The agent's email address; selects the mailbox |
| `BOT_SIGNING_KEY_FILE` | yes | | Path to the bot signing private key (unencrypted PEM) |
| `BOT_SIGNING_CERT_FILE` | yes | | Path to the bot signing certificate (PEM); also opens the gateway mailbox, so it must be issued for `AGENT_ADDRESS` by the gateway's CA |
| `BOT_ENCRYPTION_KEY_FILE` | yes | | Path to the bot encryption private key (unencrypted PEM) |
| `BOT_ENCRYPTION_CERT_FILE` | yes | | Path to the bot encryption certificate (PEM); inbound mail is encrypted to it |
| `CA_CERT_FILE` | yes | | Path to the trusted CA certificate(s) (PEM) |
| `ALLOWED_SENDERS` | yes | | Comma or whitespace separated author addresses |
| `A2A_URL` | no | | Agent JSON-RPC endpoint (e.g. `http://127.0.0.1:8000/`); unset = demo mode (echo replies) |
| `A2A_TOKEN` | with `A2A_URL` | | Bearer token for the agent |
| `A2A_SEND_TIMEOUT` | no | `15m` | How long `SendMessage` may stay open. Agents that ignore `returnImmediately` (Hermes) answer it only when done: set this above the agent's reply timeout (`A2A_REPLY_TIMEOUT` for Hermes). A timeout is retried and may make the agent run the mail again |
| `PUSH_HOST` | no | `127.0.0.1` | Bind address of the push endpoint |
| `PUSH_PORT` | no | `8090` | Port of the push endpoint |
| `PUSH_URL` | no | `http://<PUSH_HOST>:<PUSH_PORT>/a2a/push` (`127.0.0.1` when bound to a wildcard) | URL the agent posts notifications to |
| `PUSH_TOKEN` | with `A2A_URL` | | Shared secret the agent echoes in `X-A2A-Notification-Token`; generate once (e.g. `openssl rand -hex 32`) and keep it across restarts |
| `MCP_RECIPIENTS_FILE` | no | | Enable proactive email over MCP with this recipient alias map; requires `PUSH_HOST=127.0.0.1` |
| `MCP_TOKEN` | with `MCP_RECIPIENTS_FILE` | | Dedicated 64-character hexadecimal bearer secret for `/mcp` |
| `MAX_SIGNATURE_AGE` | no | `1h` | Maximum signingTime age; seconds or `s`/`m`/`h` suffix |
| `OPENSSL` | no | `openssl` | Path to an OpenSSL 3 binary (LibreSSL is not supported) |
| `STATE_PATH` | no | `$XDG_STATE_HOME/cf-email-unwrapper/<AGENT_ADDRESS>.sqlite3` (`~/.local/state` without `XDG_STATE_HOME`) | SQLite state file; parent directories are created |

## Running

With Nix (the package brings Python, all dependencies and OpenSSL 3; `OPENSSL` defaults to it):

```sh
nix run github:sm-th/cf-email-unwrapper            # the only *.env in ~/.config/cf-email-unwrapper/
nix run github:sm-th/cf-email-unwrapper -- hermes  # ~/.config/cf-email-unwrapper/hermes.env
nix run github:sm-th/cf-email-unwrapper -- ./x.env # any file
```

The configuration is read from an env file (`NAME=value` lines, `#` comments, values in quotes
may span lines; `$XDG_CONFIG_HOME` replaces `~/.config`). Variables set in the environment win
over the file. Without an argument and with `AGENT_ADDRESS` already in the environment (Docker,
systemd `EnvironmentFile=`), no file is read.

**Demo mode**: leave `A2A_URL` unset to test a guardian before connecting the agent. It then
prints the text of every authenticated mail and replies `Echo: <text>` itself; `A2A_TOKEN` and
`PUSH_TOKEN` are not needed and no push endpoint is started. Mail answered in demo mode is not
handed to the agent later.

From a checkout:

```sh
uv sync
uv run python -m cf_email_unwrapper
```

or with Docker (the image contains Debian's OpenSSL 3 and binds the push endpoint to `0.0.0.0`):

```sh
docker build -t cf-email-unwrapper .
docker run --env-file unwrapper.env -p 8090:8090 \
  -v "$PWD/keys:/keys:ro" -v unwrapper-state:/state -e STATE_PATH=/state/state.sqlite3 \
  cf-email-unwrapper   # with BOT_*_FILE and CA_CERT_FILE pointing into /keys
```

## Development

```sh
nix develop          # python 3.13, uv, OpenSSL 3; exports OPENSSL
uv run pytest
```

The tests create a throwaway EC P-256 PKI (CA, author signing and encryption certificates, bot
certificates, a second untrusted CA) with the configured OpenSSL, seal test mail with
`openssl cms -sign | openssl cms -encrypt`, and run the whole loop against a local WebSocket server
implementing the gateway mailbox protocol (including the `X-Mailbox-Signature` check, done with
`openssl cms -verify`) and a fake A2A agent.

## Implementation notes

- All cryptography runs in the OpenSSL CLI (`openssl cms`, `openssl verify`). Keys and messages
  are written to a private temporary directory (0700, files 0600) per call. `asn1crypto` only reads
  certificate fields and CMS signed attributes.
- The A2A client is the official `a2a-sdk` (1.3) `JsonRpcTransport`, which speaks the A2A v1.0
  JSON-RPC method names (`SendMessage`, `GetTask`) and enum values (`ROLE_USER`,
  `TASK_STATE_COMPLETED`). The agent URL is configured directly, so no agent card is fetched.
- Push notifications follow the a2a-sdk sender: a POST of a `StreamResponse` JSON object with the
  config token in `X-A2A-Notification-Token`. The task is always re-read with `GetTask`.
- The gateway connection uses the `websockets` library without a message size limit.
