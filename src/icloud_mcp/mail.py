"""iCloud Mail en Gmail via IMAP/SMTP (standaardbibliotheek, geen extra afhankelijkheden)."""
import email
import imaplib
import re
import smtplib
import ssl
from contextlib import contextmanager
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from .config import Config

MAX_BODY_CHARS = 20_000
NETWORK_TIMEOUT = 30


class MailClient:
    def __init__(self, config: Config, account: str = "icloud"):
        self.config = config
        self.account = config.mail_account(account)

    @contextmanager
    def _imap(self):
        conn = imaplib.IMAP4_SSL(self.account.imap_host, self.account.imap_port,
                                ssl_context=ssl.create_default_context(), timeout=NETWORK_TIMEOUT)
        try:
            conn.login(self.account.login, self.account.password)
            yield conn
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    @staticmethod
    def _validate_uid(uid: str) -> None:
        # A tool operates on exactly one UID, never an IMAP sequence-set.
        if not isinstance(uid, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", uid) or int(uid) > 0xFFFFFFFF:
            raise ValueError("Ongeldige UID: geef precies één IMAP-bericht-ID")

    @staticmethod
    def _validate_imap_text(value: str) -> None:
        if any(c in value for c in ("\r", "\n", "\x00")):
            raise ValueError("Ongeldige IMAP-tekst: CR, LF en NUL zijn niet toegestaan")

    @staticmethod
    def _quote(folder: str) -> str:
        MailClient._validate_imap_text(folder)
        return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'

    @staticmethod
    def _decode(value: str | None) -> str:
        if not value:
            return ""
        return str(make_header(decode_header(value)))

    def list_folders(self) -> list[str]:
        with self._imap() as conn:
            status, data = conn.list()
            if status != "OK":
                raise RuntimeError("Mappen ophalen mislukt")
            folders = []
            for raw in data:
                line = raw.decode("utf-8", "replace")
                folders.append(line.rsplit(' "/" ', 1)[-1].strip().strip('"'))
            return folders

    def search(self, folder: str = "INBOX", query: str = "ALL", limit: int = 20) -> list[dict]:
        """`query` is een IMAP-zoekopdracht, bv. 'UNSEEN', 'FROM "jan"' of 'SUBJECT "factuur"'."""
        limit = max(1, min(limit, 100))
        self._validate_imap_text(folder)
        self._validate_imap_text(query)
        with self._imap() as conn:
            status, _ = conn.select(self._quote(folder), readonly=True)
            if status != "OK":
                raise RuntimeError(f"Map niet gevonden: {folder}")
            if self.account.gmail and query.lower().startswith("gmail:"):
                # Gmail-zoeksyntax, bv. `gmail:has:attachment filename:pdf from:school newer_than:30d`.
                status, data = conn.uid("SEARCH", None, "X-GM-RAW", self._quote(query[6:].strip()))
            else:
                status, data = conn.uid("SEARCH", None, query)
            if status != "OK":
                raise RuntimeError("Ongeldige zoekopdracht")
            uids = data[0].split()[-limit:][::-1]
            results = []
            for uid in uids:
                status, msg_data = conn.uid(
                    "FETCH", uid, "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])"
                )
                if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                meta, header_bytes = msg_data[0]
                headers = email.message_from_bytes(header_bytes)
                results.append(
                    {
                        "uid": uid.decode(),
                        "from": self._decode(headers["From"]),
                        "to": self._decode(headers["To"]),
                        "subject": self._decode(headers["Subject"]),
                        "date": headers["Date"] or "",
                        "unread": b"\\Seen" not in meta,
                    }
                )
            return results

    def read(self, uid: str, folder: str = "INBOX") -> dict:
        self._validate_uid(uid)
        self._validate_imap_text(folder)
        with self._imap() as conn:
            status, _ = conn.select(self._quote(folder), readonly=True)
            if status != "OK":
                raise RuntimeError(f"Map niet gevonden: {folder}")
            status, msg_data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                raise RuntimeError(f"Bericht {uid} niet gevonden in {folder}")
            msg = email.message_from_bytes(msg_data[0][1])
            body, _ = self._extract(msg)
            attachments = [
                {"index": i, "name": name, "type": part.get_content_type(), "size": len(part.get_payload(decode=True) or b"")}
                for i, (name, part) in enumerate(self._attachment_parts(msg))
            ]
            return {
                "uid": uid,
                "from": self._decode(msg["From"]),
                "to": self._decode(msg["To"]),
                "cc": self._decode(msg["Cc"]),
                "subject": self._decode(msg["Subject"]),
                "date": msg["Date"] or "",
                "message_id": msg["Message-ID"] or "",
                "body": body[:MAX_BODY_CHARS],
                "truncated": len(body) > MAX_BODY_CHARS,
                "attachments": attachments,
            }

    @staticmethod
    def _attachment_parts(msg: email.message.Message) -> list[tuple[str, email.message.Message]]:
        """Bijlagen in vaste volgorde als (naam, onderdeel); de positie is het `index` voor get_attachment."""
        found = []
        for part in msg.walk():
            if part.is_multipart():
                continue
            filename = part.get_filename()
            if filename or part.get_content_disposition() == "attachment":
                found.append((MailClient._decode(filename) or "naamloos", part))
        return found

    def get_attachment(self, uid: str, index: int, folder: str = "INBOX") -> tuple[str, str, bytes]:
        """Geef (naam, mime-type, bytes) van bijlage `index`. Haalt de mail op zonder die als gelezen te markeren."""
        self._validate_uid(uid)
        self._validate_imap_text(folder)
        with self._imap() as conn:
            status, _ = conn.select(self._quote(folder), readonly=True)
            if status != "OK":
                raise RuntimeError(f"Map niet gevonden: {folder}")
            status, msg_data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                raise RuntimeError(f"Bericht {uid} niet gevonden in {folder}")
            parts = self._attachment_parts(email.message_from_bytes(msg_data[0][1]))
            if not 0 <= index < len(parts):
                raise RuntimeError(f"Bijlage {index} bestaat niet (deze mail heeft {len(parts)} bijlage(n))")
            name, part = parts[index]
            return name, part.get_content_type(), part.get_payload(decode=True) or b""

    @staticmethod
    def _extract(msg: email.message.Message) -> tuple[str, list[str]]:
        plain, html, attachments = [], [], []
        for part in msg.walk():
            if part.is_multipart():
                continue
            filename = part.get_filename()
            if filename or part.get_content_disposition() == "attachment":
                attachments.append(MailClient._decode(filename) or "naamloos")
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
            if part.get_content_type() == "text/plain":
                plain.append(text)
            elif part.get_content_type() == "text/html":
                html.append(text)
        return "\n".join(plain) or "\n".join(html), attachments

    def set_flag(self, uid: str, folder: str, flag: str, value: bool) -> None:
        self._validate_uid(uid)
        self._validate_imap_text(folder)
        self._validate_imap_text(flag)
        with self._imap() as conn:
            status, _ = conn.select(self._quote(folder))
            if status != "OK":
                raise RuntimeError(f"Map niet gevonden: {folder}")
            op = "+FLAGS" if value else "-FLAGS"
            status, _ = conn.uid("STORE", uid, op, f"({flag})")
            if status != "OK":
                raise RuntimeError("Vlag wijzigen mislukt")

    @staticmethod
    def _special_folder(conn, flag: str) -> str | None:
        """Zoek een map via haar IMAP-kenmerk (bv. \\Trash of \\All); namen zijn per taal anders."""
        status, data = conn.list()
        if status != "OK":
            return None
        for raw in data:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            if flag.lower() in line.split(")", 1)[0].lstrip("(").lower().split():
                return line.rsplit(' "/" ', 1)[-1].strip().strip('"')
        return None

    def _move_selected(self, conn, uid: str, folder: str, target: str) -> None:
        self._validate_uid(uid)
        if folder == target or (folder.upper() == target.upper() == "INBOX"):
            raise ValueError("Bron- en doelmap zijn hetzelfde")
        all_mail = self._special_folder(conn, "\\All") if self.account.gmail else None
        if self.account.gmail and not all_mail:
            raise RuntimeError("Gmail-map Alle e-mail niet herkenbaar; niets gewijzigd")
        status, _ = conn.select(self._quote(folder))
        if status != "OK":
            raise RuntimeError(f"Map niet gevonden: {folder}")

        # Gmail All Mail is a virtual view: copying adds the target label.
        # Marking deleted/expunging that view can permanently remove the mail.
        if self.account.gmail and folder == all_mail:
            status, _ = conn.uid("COPY", uid, self._quote(target))
            if status != "OK":
                raise RuntimeError(f"Kopiëren naar {target} mislukt")
            return

        status, data = conn.capability()
        if status != "OK":
            raise RuntimeError("IMAP-capaciteiten niet beschikbaar; niets gewijzigd")
        capabilities = {cap.upper() for line in data if line for cap in line.split()}
        # imaplib CAPABILITY returns bytes. Avoid ordinary EXPUNGE entirely.
        if b"MOVE" in capabilities:
            status, _ = conn.uid("MOVE", uid, self._quote(target))
            if status != "OK":
                raise RuntimeError(f"Verplaatsen naar {target} mislukt; controleer de map")
            return
        if self.account.gmail or b"UIDPLUS" not in capabilities:
            raise RuntimeError("Deze server ondersteunt geen veilige verplaatsing; niets gewijzigd")
        status, _ = conn.uid("COPY", uid, self._quote(target))
        if status != "OK":
            raise RuntimeError(f"Kopiëren naar {target} mislukt")
        status, _ = conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
        if status != "OK":
            raise RuntimeError("Kopie gemaakt, bron niet verwijderd; controleer beide mappen vóór herhalen")
        status, _ = conn.uid("EXPUNGE", uid)
        if status != "OK":
            raise RuntimeError("Kopie gemaakt, verwijderen niet bevestigd; controleer beide mappen vóór herhalen")

    def move_to_trash(self, uid: str, folder: str = "INBOX", trash: str = "") -> None:
        self._validate_uid(uid)
        self._validate_imap_text(folder)
        self._validate_imap_text(trash)
        with self._imap() as conn:
            if not trash:
                # Gmail gebruikt een gelokaliseerde speciale map.
                trash = self._special_folder(conn, "\\Trash") if self.account.gmail else self.account.trash
                if not trash:
                    raise RuntimeError("Gmail-prullenbak niet herkenbaar; niets gewijzigd")
            self._move_selected(conn, uid, folder, trash)

    def move(self, uid: str, folder: str, target: str) -> None:
        """Verplaats één mail; in Gmail Alle e-mail wordt alleen het doellabel toegevoegd."""
        self._validate_uid(uid)
        self._validate_imap_text(folder)
        self._validate_imap_text(target)
        with self._imap() as conn:
            self._move_selected(conn, uid, folder, target)

    def mark_spam(self, uid: str, folder: str = "INBOX", spam: bool = True) -> None:
        """Spam: naar de spam-map (via het \\Junk-kenmerk, anders "Junk"). Geen spam: terug naar INBOX."""
        self._validate_uid(uid)
        self._validate_imap_text(folder)
        if not spam:
            return self.move(uid, folder, "INBOX")
        with self._imap() as conn:
            junk = self._special_folder(conn, "\\Junk") or "Junk"
        self.move(uid, folder, junk)

    def build_message(self, to: str, subject: str, body: str, cc: str = "", reply_to_uid: str = "", folder: str = "INBOX") -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = self.account.address
        msg["To"] = to
        if cc:
            msg["Cc"] = cc
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=self.account.address.split("@")[-1])
        if reply_to_uid:
            original = self.read(reply_to_uid, folder)
            if original["message_id"]:
                msg["In-Reply-To"] = original["message_id"]
                msg["References"] = original["message_id"]
        msg.set_content(body)
        return msg

    def send(self, msg: EmailMessage) -> str | None:
        recipients = [addr for _, addr in getaddresses([str(msg["To"] or ""), str(msg["Cc"] or "")]) if addr]
        if not recipients:
            raise ValueError("Geen geldige ontvanger")
        attempted, accepted = False, False
        refused = {}
        try:
            with smtplib.SMTP(self.account.smtp_host, self.account.smtp_port, timeout=NETWORK_TIMEOUT) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(self.account.login, self.account.password)
                attempted = True
                try:
                    refused = smtp.send_message(msg, to_addrs=recipients)
                except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
                    # Explicit SMTP rejection: unlike a disconnect there is a known negative response.
                    raise RuntimeError("Mail door de SMTP-server geweigerd; niet aanvaard") from exc
                accepted = True
        except (smtplib.SMTPException, OSError) as exc:
            if accepted:
                partial = f" {len(refused)} ontvanger(s) geweigerd." if refused else ""
                return f"Verstuurd naar de aanvaarde ontvangers.{partial} Afsluiten SMTP-verbinding mislukt. Niet opnieuw versturen zonder controle."
            if attempted:
                raise RuntimeError("Verzending niet bevestigd; controleer Verzonden vóór opnieuw versturen") from exc
            raise RuntimeError("SMTP-verbinding mislukt vóór verzending") from exc
        if refused:
            return f"Verstuurd naar de aanvaarde ontvangers; {len(refused)} ontvanger(s) geweigerd. Niet opnieuw versturen zonder controle."
        return None
