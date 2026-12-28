"""Mail from the server: codes and warnings. The password comes from the environment only."""

from __future__ import annotations

import os
import smtplib
import socket
import ssl
import sys
import threading
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Callable

from agentloom_runtime.teamserver.config import TeamConfig

PASSWORD_ENV = "EMAIL_APP_PASSWORD"
Send = Callable[[str, str, str], None]


class MailError(RuntimeError):
    """The message was not accepted by the mail server."""


def send(config: TeamConfig, to: str, subject: str, body: str) -> None:
    mail = config.mail
    sender = mail.sender or mail.account
    if not sender:
        raise MailError("[mail] account is not set in team.toml")
    password = os.environ.get(PASSWORD_ENV, "")
    if not password and mail.security != "none":
        raise MailError(f"{PASSWORD_ENV} is not set; run: agentloom-team-server set-secret {PASSWORD_ENV}")
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, to, subject
    message["Date"], message["Message-ID"] = formatdate(localtime=True), make_msgid(domain=sender.rpartition("@")[2])
    message.set_content(body)
    context = ssl.create_default_context()
    try:
        smtp = (smtplib.SMTP_SSL(mail.server, mail.port, timeout=30, context=context) if mail.security == "tls"
                else smtplib.SMTP(mail.server, mail.port, timeout=30))
        with smtp:
            if mail.security == "starttls":
                smtp.starttls(context=context)
            if password and mail.security != "none":  # a relay on this machine takes no login, and none is sent in the clear
                smtp.login(mail.account, password)
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        why = type(exc).__name__
        if isinstance(exc, smtplib.SMTPAuthenticationError):
            why += f" {exc.smtp_code}. The account or its password was refused; Google wants an app password"
        elif isinstance(exc, smtplib.SMTPException):  # the server's reply can quote the login: only its code
            why += f" {getattr(exc, 'smtp_code', '')}"
        else:
            why += f" ({exc.strerror or exc})"
            # a server has several addresses, and the last one to fail is reported: often IPv6, which the machine has not
            if not isinstance(exc, (ssl.SSLError, socket.gaierror)):
                why += (". Nothing answers there. Many providers of machines block outgoing mail: ask yours to open the port, "
                        "or use a mail service that offers another one")
        raise MailError(f"{mail.server}:{mail.port} did not take the message: {why}") from None


def in_background(send_one: Send) -> Send:
    """Send without making the caller wait: how long a request takes must not tell whether an address is known."""
    def run(to: str, subject: str, body: str) -> None:
        try:
            send_one(to, subject, body)
        except Exception as exc:  # noqa: BLE001 - logged for the administrator, never shown to the caller
            print(f"[team-server] mail failed: {exc}", file=sys.stderr, flush=True)

    def start(to: str, subject: str, body: str) -> None:
        threading.Thread(target=run, args=(to, subject, body), daemon=True).start()

    return start
