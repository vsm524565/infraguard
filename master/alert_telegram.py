"""Telegram Bot API client for alerting (Master 0.4.0).

Python standard library only. Every call is one HTTPS POST to
https://api.telegram.org/bot<token>/<method> with a JSON body. The token
is part of that URL, so no URL and no exception text that could contain
it is ever logged: errors are reduced to a TelegramError whose text has
the token removed.
"""

import json
import os
import ssl
import urllib.error
import urllib.request

# Overridden only by the tests, which run a local stand-in for the API.
API_URL = os.environ.get("INFRAGUARD_TELEGRAM_API_URL", "https://api.telegram.org")

MAX_MESSAGE_LENGTH = 4096
MAX_RESPONSE_BYTES = 1048576


class TelegramError(Exception):
    """A failed call.

    retryable: worth trying again later (network, timeout, HTTP 429 or
        5xx); False means the settings are wrong (bad token, wrong chat,
        bot removed from the group) and retrying will not help.
    retry_after: seconds Telegram asked to wait (HTTP 429), or None.
    migrate_to: the new chat ID when a group became a supergroup.
    """

    def __init__(self, description, status=0, retryable=True,
                 retry_after=None, migrate_to=None):
        super().__init__(description)
        self.description = description
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.migrate_to = migrate_to


def _without(text, secret):
    return text.replace(secret, "<token>") if secret else text


def call(token, method, params, timeout=10):
    """Call one Bot API method; return its "result" or raise TelegramError."""
    request = urllib.request.Request(
        f"{API_URL}/bot{token}/{method}",
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    context = ssl.create_default_context()

    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            status = response.status
            body = response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as error:
        status = error.code

        try:
            body = error.read(MAX_RESPONSE_BYTES)
        except OSError:
            body = b""
    except (urllib.error.URLError, OSError, ValueError) as error:
        reason = getattr(error, "reason", error)
        raise TelegramError(
            _without(f"Cannot reach Telegram: {reason}", token), retryable=True,
        ) from None

    try:
        reply = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        reply = {}

    if not isinstance(reply, dict):
        reply = {}

    if status == 200 and reply.get("ok") is True:
        return reply.get("result")

    description = str(reply.get("description") or f"HTTP {status}")
    parameters = reply.get("parameters") if isinstance(reply.get("parameters"), dict) else {}
    retry_after = parameters.get("retry_after")
    migrate_to = parameters.get("migrate_to_chat_id")

    raise TelegramError(
        _without(f"Telegram refused {method}: {description} (HTTP {status})", token),
        status=status,
        retryable=status == 429 or status >= 500 or status == 0,
        retry_after=retry_after if isinstance(retry_after, int) else None,
        migrate_to=str(migrate_to) if migrate_to is not None else None,
    )


def get_me(token):
    """The bot's own account; proves the token works."""
    return call(token, "getMe", {})


def recent_chats(token):
    """Chats that sent the bot something recently (getUpdates), newest
    last, without duplicates: [(chat_id, type, title)]."""
    updates = call(token, "getUpdates", {"timeout": 0}) or []
    chats = {}

    for update in updates:
        if not isinstance(update, dict):
            continue

        for value in update.values():
            chat = value.get("chat") if isinstance(value, dict) else None

            if isinstance(chat, dict) and "id" in chat:
                title = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
                chats[str(chat["id"])] = (str(chat["id"]), str(chat.get("type", "")), str(title))

    return list(chats.values())


def send_message(token, chat_id, text, timeout=10):
    """Send plain text (no Markdown or HTML, so a hostname or metric can
    never break the formatting), cut to Telegram's length limit."""
    if len(text) > MAX_MESSAGE_LENGTH:
        text = text[:MAX_MESSAGE_LENGTH - 1] + "…"

    return call(
        token,
        "sendMessage",
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        timeout=timeout,
    )
