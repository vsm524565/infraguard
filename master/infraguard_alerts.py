#!/usr/bin/env python3
"""infraguard-alerts: InfraGuard Master alerting (Master 0.4.0).

    infraguard-alerts run      one alerting run (the systemd timer, every
                               30 s, as the infraguard-master user)
    infraguard-alerts setup    set up Telegram alerts interactively (root)
    infraguard-alerts test     send one test message with the saved
                               settings (root)
    infraguard-alerts status   list open problems (root or infraguard-master)

Design: docs/architecture/alerting.md.
"""

import getpass
import http.client
import json
import os
import ssl
import sys
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import alert_config  # noqa: E402
import alert_telegram  # noqa: E402
import tls_config  # noqa: E402

SERVICE_USER = "infraguard-master"


def fail(message, code=1):
    print(f"ERROR: {message}", file=sys.stderr)
    return code


def health_host(bind_address):
    return {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind_address, bind_address)


def health_url(bind_address, port):
    """URL of the legacy HTTP receiver's health endpoint."""
    host = health_host(bind_address)
    if ":" in host:
        host = f"[{host}]"

    return f"http://{host}:{port}/api/v1/health"


def tls_health(bind_address, port, cert_file):
    """Probe the local listener, authenticating its configured leaf."""
    try:
        pem = Path(cert_file).read_text(encoding="ascii")
        leaf = ssl.PEM_cert_to_DER_cert(
            pem[pem.index("-----BEGIN CERTIFICATE-----"):
                pem.index("-----END CERTIFICATE-----") + len("-----END CERTIFICATE-----")])
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        # The local socket need not share the certificate's public DNS name.
        # Trust only the configured leaf.
        context.check_hostname = False
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        partial_chain = getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", None)
        if partial_chain is not None:
            context.verify_flags |= partial_chain
            context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(leaf))
        else:
            # Older Python cannot use an issued leaf as a trust anchor.
            # Check local validity here and exact peer identity before HTTP.
            tls_config.certificate_summary(cert_file)
            context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection(
            health_host(bind_address), port, timeout=5, context=context)
        try:
            connection.connect()
            if connection.sock.getpeercert(binary_form=True) != leaf:
                return False
            connection.request("GET", "/api/v1/health")
            with connection.getresponse() as response:
                return response.status == 200
        finally:
            connection.close()
    except (OSError, ValueError, http.client.HTTPException):
        return False


def receiver_health_options(bind_address, http_port, tls):
    if any(tls[key] for key in tls_config.TLS_KEYS if key != "MASTER_PLAIN_HTTP"):
        try:
            port = int(tls["MASTER_TLS_PORT"] or tls_config.DEFAULT_TLS_PORT)
            if not 1 <= port <= 65535 or not tls["MASTER_TLS_KEY_FILE"]:
                raise ValueError("Invalid receiver TLS configuration")
        except ValueError:
            return {"health_check": lambda: False}
        return {"health_check": partial(tls_health, bind_address, port, tls["MASTER_TLS_CERT_FILE"])}
    return {"health_url": health_url(bind_address, http_port)}


# ----------------------------------------------------------------------
# run
# ----------------------------------------------------------------------

def command_run():
    if os.geteuid() == 0:
        # Files created by root would later block the service account.
        return fail(f"run as the service user: sudo -u {SERVICE_USER} infraguard-alerts run", 2)

    import receiver  # noqa: E402  (Master settings: state directory, address, port)
    import alert_engine  # noqa: E402

    try:
        settings = alert_config.load()
    except (alert_config.ConfigError, OSError) as error:
        # The run still records incidents, so nothing is missed once the
        # settings are fixed; it only cannot send.
        print(f"[ERROR] alerting.conf: {error} Notifications are not sent until it is fixed "
              "(sudo infraguard-alerts setup).", flush=True)
        settings = alert_config.AlertSettings(dict(alert_config.DEFAULTS))

    engine = alert_engine.AlertEngine(
        receiver.MASTER_STATE_DIR,
        settings,
        **receiver_health_options(receiver.MASTER_BIND_ADDRESS, receiver.MASTER_PORT,
                                  tls_config.settings(receiver.MASTER_CONFIG)),
    )
    return engine.run()


# ----------------------------------------------------------------------
# setup
# ----------------------------------------------------------------------

def ask(prompt, default=""):
    answer = input(prompt).strip()
    return answer or default


def yes(prompt):
    return ask(prompt).lower() in ("y", "yes")


def read_token():
    for _ in range(3):
        token = getpass.getpass("Bot token from @BotFather (input hidden): ").strip()

        if alert_config.TOKEN_PATTERN.fullmatch(token):
            return token

        print("That does not look like a bot token (digits, a colon, then about 35 characters).")

    return None


def choose_chat(token, bot_username):
    print()
    print(f"In the Telegram group that should receive alerts, send this message:")
    print(f"    /start@{bot_username}")
    input("Then press Enter here. ")

    for attempt in range(3):
        chats = alert_telegram.recent_chats(token)

        if chats:
            print()
            print("Chats the bot can see:")
            for number, (chat_id, chat_type, title) in enumerate(chats, start=1):
                print(f"  {number}) {title or '(no title)'}  [{chat_type}, ID {chat_id}]")

            choice = ask("Number of the alert chat (or type a chat ID): ")

            if choice.isdigit() and 1 <= int(choice) <= len(chats):
                return chats[int(choice) - 1][0], chats[int(choice) - 1][2]

            if alert_config.CHAT_ID_PATTERN.fullmatch(choice):
                return choice, choice

            print("Not a number from the list or a chat ID.")
            continue

        if attempt < 2:
            print("No chat seen yet. Check that the bot is a member of the group, send the")
            input(f"message /start@{bot_username} again, then press Enter. ")

    return None, None


def save_telegram_settings(token, chat_id, name, seen, path=None):
    """The final change of `setup`, under the lock the panel's helper takes.
    `seen` is (revision, token, chat ID) as setup read them before it asked
    anything: if the file differs now (the panel, another setup or a hand edit
    changed it while this one waited for an answer) nothing is written.
    Returns ("saved", new revision), ("stale", None) or ("busy", None).
    A credential change always adds 1 to ALERT_CREDENTIAL_REVISION, so a test
    queued for the old credentials is never sent with the new ones."""
    try:
        with alert_config.locked(path):
            values = alert_config.read_values(path)
            current = (values["ALERT_CREDENTIAL_REVISION"], values["ALERT_TELEGRAM_TOKEN"],
                       values["ALERT_TELEGRAM_CHAT_ID"])

            if current != seen:
                return "stale", None

            revision = alert_config.AlertSettings(values).credential_revision + 1
            values.update({
                "ALERT_CHANNELS": "telegram",
                "ALERT_TELEGRAM_TOKEN": token,
                "ALERT_TELEGRAM_CHAT_ID": chat_id,
                "ALERT_MASTER_NAME": name,
                "ALERT_CREDENTIAL_REVISION": str(revision),
            })
            alert_config.save(values, path)
            return "saved", revision
    except TimeoutError:
        return "busy", None


def command_setup():
    if os.geteuid() != 0:
        return fail("run as root: sudo infraguard-alerts setup", 2)

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return fail("setup is interactive; run it on a terminal.", 2)

    values = alert_config.read_values()
    seen = (values["ALERT_CREDENTIAL_REVISION"], values["ALERT_TELEGRAM_TOKEN"],
            values["ALERT_TELEGRAM_CHAT_ID"])

    print("InfraGuard alerts: Telegram setup")
    print("Nothing is saved until a test message has arrived.")

    if values.get("ALERT_TELEGRAM_TOKEN") and "telegram" in values.get("ALERT_CHANNELS", ""):
        print(f"Telegram is already set up for chat {values.get('ALERT_TELEGRAM_CHAT_ID')} "
              f"(token ending ...{values['ALERT_TELEGRAM_TOKEN'][-4:]}).")
        if not yes("Replace these settings? [y/N] "):
            print("Nothing changed.")
            return 0

    print()
    print("You need a bot (create it with @BotFather in Telegram) that has been added")
    print("to the group that should receive the alerts.")

    token = read_token()

    if token is None:
        return fail("no valid token entered; nothing saved.")

    try:
        bot = alert_telegram.get_me(token)
    except alert_telegram.TelegramError as error:
        return fail(f"{error.description}. Nothing saved.")

    bot_username = (bot or {}).get("username", "")
    print(f"Token accepted: bot @{bot_username}")

    try:
        chat_id, title = choose_chat(token, bot_username)
    except alert_telegram.TelegramError as error:
        return fail(f"{error.description}. Nothing saved.")

    if chat_id is None:
        return fail("no chat chosen; nothing saved. Run setup again when the bot is in the group.")

    current_name = values.get("ALERT_MASTER_NAME") or alert_config.AlertSettings(
        dict(alert_config.DEFAULTS)).master_name

    while True:
        name = ask(f"Name of this Master, shown at the start of every alert [{current_name}]: ",
                   current_name)
        if alert_config.valid_master_name(name):
            break
        print("Use 1-64 printable characters without quotes.")

    try:
        alert_telegram.send_message(
            token, chat_id,
            f"{name} InfraGuard test message: alerts from this Master will arrive in this chat.",
        )
    except alert_telegram.TelegramError as error:
        return fail(f"test message not sent: {error.description}. Nothing saved.")

    if not yes(f'Did the test message arrive in "{title}"? [y/N] '):
        print("Nothing saved. Check the chat and run setup again.")
        return 1

    try:
        outcome, revision = save_telegram_settings(token, chat_id, name, seen)
    except (alert_config.ConfigError, OSError) as error:
        return fail(f"settings not saved: {error}")

    if outcome == "stale":
        return fail("the alerting settings were changed while you were confirming (the panel, another "
                    "setup or a hand edit). Nothing was saved. Run setup again.")

    if outcome == "busy":
        return fail("the alerting settings are being changed right now. Nothing was saved. Run setup again.")

    print(f"Saved in {alert_config.CONFIG_FILE} (settings revision {revision}). Alerts start within 30 seconds.")
    return 0


# ----------------------------------------------------------------------
# test, status
# ----------------------------------------------------------------------

def command_test():
    if os.geteuid() != 0:
        return fail("run as root: sudo infraguard-alerts test", 2)

    try:
        settings = alert_config.load()
    except (alert_config.ConfigError, OSError) as error:
        return fail(f"alerting.conf: {error}")

    if not settings.channels:
        return fail("no channel set up yet: sudo infraguard-alerts setup")

    try:
        alert_telegram.send_message(
            settings.telegram_token, settings.telegram_chat_id,
            f"{settings.master_name} InfraGuard test message.",
        )
    except alert_telegram.TelegramError as error:
        return fail(error.description)

    print(f"Test message sent to Telegram chat {settings.telegram_chat_id}.")
    return 0


def command_status():
    import receiver  # noqa: E402

    open_dir = Path(receiver.MASTER_STATE_DIR) / "alerts" / "incidents" / "open"
    rows = []

    for path in sorted(open_dir.glob("*.json")):
        try:
            incident = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue

        if incident.get("state") == "open":
            rows.append(incident)

    if not rows:
        print("No open problems.")
        return 0

    import alert_engine  # noqa: E402

    for incident in sorted(rows, key=lambda item: item["opened_at"]):
        sent = "notified" if incident.get("notified") else "not sent yet"
        print(f"{incident['severity']:8} {incident['key']}  {incident['text']}  "
              f"since {alert_engine.iso(incident['opened_at'])}  ({sent})")

    return 0


COMMANDS = {
    "run": command_run,
    "setup": command_setup,
    "test": command_test,
    "status": command_status,
}


def main(argv):
    if len(argv) != 2 or argv[1] not in COMMANDS:
        print(__doc__.strip(), file=sys.stderr)
        return 2

    try:
        return COMMANDS[argv[1]]()
    except KeyboardInterrupt:
        print()
        print("Cancelled; nothing saved.")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
