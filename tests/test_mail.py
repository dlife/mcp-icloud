from email.message import EmailMessage
import ssl

import pytest

from icloud_mcp import mail as mail_module
from icloud_mcp.config import Config
from icloud_mcp.mail import MailClient

RAW = EmailMessage()
RAW["From"] = "=?utf-8?q?J=C3=A9r=C3=B4me?= <j@x.be>"
RAW["To"] = "a@icloud.com"
RAW["Subject"] = "Factuur"
RAW["Date"] = "Mon, 26 Oct 2026 10:00:00 +0100"
RAW["Message-ID"] = "<abc@x.be>"
RAW.set_content("Hallo wereld")
RAW.add_attachment(b"data", maintype="application", subtype="pdf", filename="f.pdf")


class FakeIMAP:
    def __init__(self, *a):
        self.calls = []

    def login(self, *a):
        pass

    def logout(self):
        pass

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Sent Messages"']

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder))
        return ("OK", [b"1"]) if "Nope" not in folder else ("NO", [])

    def uid(self, cmd, *args):
        self.calls.append((cmd, args))
        if cmd == "SEARCH":
            return "OK", [b"1 2 3"]
        if cmd == "FETCH" and "HEADER" in args[1]:
            header = (b"Subject: Onderwerp\r\nFrom: j@x.be\r\nTo: a@icloud.com\r\nDate: today\r\n\r\n")
            return "OK", [(b"1 (FLAGS (\\Seen))", header), b")"]
        if cmd == "FETCH":
            return "OK", [(b"1 (BODY[])", RAW.as_bytes()), b")"]
        return "OK", [b""]

    def capability(self):
        return "OK", [b"IMAP4rev1 UIDPLUS"]

    def expunge(self):
        raise AssertionError("Global EXPUNGE is never safe")


@pytest.fixture
def client(monkeypatch):
    fake = FakeIMAP()
    monkeypatch.setattr(mail_module.imaplib, "IMAP4_SSL", lambda *a, **kw: fake)
    c = MailClient(Config("a@icloud.com", "pw", "https://icloud.example.com", "een-lang-wachtwoord"))
    c.fake = fake
    return c


def test_list_folders(client):
    assert client.list_folders() == ["INBOX", "Sent Messages"]


def test_search_newest_first_with_limit(client):
    results = client.search(limit=2)
    assert [r["uid"] for r in results] == ["3", "2"]
    assert results[0]["unread"] is False


def test_read_decodes_and_lists_attachments(client):
    msg = client.read("1")
    assert msg["body"].strip() == "Hallo wereld"
    assert msg["attachments"] == [{"index": 0, "name": "f.pdf", "type": "application/pdf", "size": 4}]
    assert "Jérôme" in msg["from"]


def test_get_attachment_returns_bytes_and_checks_index(client):
    assert client.get_attachment("1", 0) == ("f.pdf", "application/pdf", b"data")
    with pytest.raises(RuntimeError, match="1 bijlage"):
        client.get_attachment("1", 5)


def test_unknown_folder_raises(client):
    with pytest.raises(RuntimeError):
        client.read("1", "Nope")


def test_reply_sets_threading_headers(client):
    msg = client.build_message("j@x.be", "Re: Factuur", "ok", reply_to_uid="1")
    assert msg["In-Reply-To"] == "<abc@x.be>"


def test_trash_copies_then_expunges(client):
    client.move_to_trash("1")
    kinds = [c[0] for c in client.fake.calls]
    assert kinds.index("COPY") < kinds.index("STORE") < kinds.index("EXPUNGE")
    assert ("EXPUNGE", ("1",)) in client.fake.calls


def test_login_uses_mail_address_not_apple_id(monkeypatch):
    logins = []

    class Recorder(FakeIMAP):
        def login(self, user, password):
            logins.append(user)

    monkeypatch.setattr(mail_module.imaplib, "IMAP4_SSL", lambda *a, **kw: Recorder())
    config = Config("dieter@gmail.com", "pw", "https://x.example", "een-lang-wachtwoord", mail_address="dieter@icloud.com")
    client = MailClient(config)
    client.list_folders()
    assert logins == ["dieter@icloud.com"]
    assert client.build_message("a@b.be", "s", "b")["From"] == "dieter@icloud.com"


@pytest.fixture
def gmail(monkeypatch):
    fake = FakeIMAP()
    hosts = []
    monkeypatch.setattr(mail_module.imaplib, "IMAP4_SSL", lambda *a, **kw: hosts.append(a) or fake)
    config = Config("a@icloud.com", "pw", "https://x.example", "een-lang-wachtwoord", gmail_address="me@gmail.com", gmail_app_password="abcd")
    c = MailClient(config, "gmail")
    c.fake, c.hosts = fake, hosts
    return c


def test_gmail_account_uses_gmail_host_and_address(gmail):
    gmail.list_folders()
    assert gmail.hosts == [("imap.gmail.com", 993)]
    assert gmail.build_message("a@b.be", "s", "b")["From"] == "me@gmail.com"


def test_gmail_search_syntax_uses_x_gm_raw(gmail):
    gmail.search("[Gmail]/All Mail", "gmail:has:attachment filename:pdf")
    search = next(c for c in gmail.fake.calls if c[0] == "SEARCH")
    assert search[1] == (None, "X-GM-RAW", '"has:attachment filename:pdf"')


def test_gmail_trash_uses_localized_special_folders(gmail):
    gmail.fake.list = lambda: ("OK", [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\All) "/" "[Gmail]/Alle e-mail"',
        b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Prullenbak"',
    ])
    gmail.move_to_trash("1", "[Gmail]/Alle e-mail")
    kinds = [c[0] for c in gmail.fake.calls]
    assert "COPY" in kinds and "expunge" not in kinds
    assert next(c for c in gmail.fake.calls if c[0] == "COPY")[1][1] == '"[Gmail]/Prullenbak"'
    gmail.fake.calls.clear()
    gmail.fake.capability = lambda: ("OK", [b"IMAP4rev1 MOVE UIDPLUS"])
    gmail.move_to_trash("2", "INBOX")
    assert ("MOVE", ("2", '"[Gmail]/Prullenbak"')) in gmail.fake.calls


def test_gmail_not_configured_raises():
    with pytest.raises(RuntimeError, match="Gmail is niet ingesteld"):
        MailClient(Config("a@icloud.com", "pw", "https://x.example", "een-lang-wachtwoord"), "gmail")


def test_gmail_app_password_spaces_are_stripped(monkeypatch):
    for k, v in {"MCP_OWNER_PASSWORD": "een-lang-wachtwoord", "ICLOUD_APPLE_ID": "a@b.be", "ICLOUD_APP_PASSWORD": "x", "MCP_PUBLIC_URL": "https://x.example", "GMAIL_ADDRESS": "me@gmail.com", "GMAIL_APP_PASSWORD": "abcd efgh ijkl mnop"}.items():
        monkeypatch.setenv(k, v)
    assert Config.from_env().gmail_app_password == "abcdefghijklmnop"


def test_move_copies_then_deletes(client):
    client.move("7", "INBOX", "Archief")
    assert ("COPY", ("7", '"Archief"')) in client.fake.calls
    assert ("STORE", ("7", "+FLAGS", "(\\Deleted)")) in client.fake.calls
    assert ("EXPUNGE", ("7",)) in client.fake.calls


def test_mark_spam_uses_junk_folder_and_not_spam_goes_to_inbox(client):
    client.mark_spam("7", "INBOX")
    assert ("COPY", ("7", '"Junk"')) in client.fake.calls
    client.mark_spam("7", "Junk", spam=False)
    assert ("COPY", ("7", '"INBOX"')) in client.fake.calls

@pytest.mark.parametrize("uid", ["1:*", "1,2", "*", "0", "4294967296", "01", " 1", "１", ""])
def test_single_uid_rejected_before_connection(client, uid):
    for action in [
        lambda: client.read(uid),
        lambda: client.get_attachment(uid, 0),
        lambda: client.set_flag(uid, "INBOX", "\\Seen", True),
        lambda: client.move(uid, "INBOX", "Archief"),
        lambda: client.move_to_trash(uid),
        lambda: client.mark_spam(uid),
    ]:
        with pytest.raises(ValueError, match="UID"):
            action()
    assert client.fake.calls == []


def test_move_extension_is_preferred(client):
    client.fake.capability = lambda: ("OK", [b"IMAP4rev1 MOVE UIDPLUS"])
    client.move("8", "INBOX", "Archief")
    assert ("MOVE", ("8", '"Archief"')) in client.fake.calls
    assert not any(c[0] in ("COPY", "STORE", "EXPUNGE") for c in client.fake.calls)


def test_move_without_targeted_deletion_fails_before_copy(client):
    client.fake.capability = lambda: ("OK", [b"IMAP4rev1"])
    with pytest.raises(RuntimeError, match="geen veilige verplaatsing"):
        client.move("7", "INBOX", "Archief")
    assert not any(c[0] in ("COPY", "STORE", "EXPUNGE", "MOVE") for c in client.fake.calls)


@pytest.mark.parametrize("failing", ["COPY", "STORE", "EXPUNGE"])
def test_move_failure_does_not_continue(client, failing):
    original = client.fake.uid
    def failed(cmd, *args):
        r = original(cmd, *args)
        return ("NO", []) if cmd == failing else r
    client.fake.uid = failed
    with pytest.raises(RuntimeError):
        client.move("7", "INBOX", "Archief")
    kinds = [c[0] for c in client.fake.calls]
    assert kinds[-1] == failing


def test_same_folder_fails_no_write(client):
    with pytest.raises(ValueError, match="hetzelfde"):
        client.move("7", "INBOX", "inbox")
    assert client.fake.calls == []


def test_gmail_unknown_all_mail_fails_safe(gmail):
    with pytest.raises(RuntimeError, match="Alle e-mail"):
        gmail.move("7", "INBOX", "Archief")
    assert gmail.fake.calls == []


def test_gmail_without_move_fails_safe(gmail):
    gmail.fake.list = lambda: ("OK", [b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"'])
    with pytest.raises(RuntimeError, match="geen veilige verplaatsing"):
        gmail.move("7", "INBOX", "Archief")
    assert not any(c[0] in ("COPY", "STORE", "EXPUNGE", "MOVE") for c in gmail.fake.calls)


def test_tls_context_and_address_parsing(client, monkeypatch):
    imap_kwargs = {}
    smtp_kwargs = {}
    class Smtp:
        def __init__(self, *args, **kwargs):
            smtp_kwargs.update(kwargs)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def starttls(self, *, context):
            smtp_kwargs["context"] = context
        def login(self, *args):
            pass
        def send_message(self, msg, to_addrs):
            smtp_kwargs["addresses"] = to_addrs
            return {"refused@example.org": (550, b"rejected")}
    def imap_factory(*args, **kwargs):
        imap_kwargs.update(kwargs)
        return client.fake
    monkeypatch.setattr(mail_module.imaplib, "IMAP4_SSL", imap_factory)
    monkeypatch.setattr(mail_module.smtplib, "SMTP", Smtp)
    client.list_folders()
    msg = client.build_message('"Doe, John" <john@example.org>', "subject", "body", cc="jane@example.org")
    result = client.send(msg)
    for context in (imap_kwargs["ssl_context"], smtp_kwargs["context"]):
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert imap_kwargs["timeout"] == smtp_kwargs["timeout"] == 30
    assert smtp_kwargs["addresses"] == ["john@example.org", "jane@example.org"]
    assert "Niet opnieuw versturen" in result


@pytest.mark.parametrize("bad", ["x\rY", "x\nY", "x\x00Y"])
def test_imap_control_characters_rejected_before_connection(client, monkeypatch, bad):
    def never_connect(*args, **kwargs):
        raise AssertionError("Unexpected network connection")
    monkeypatch.setattr(mail_module.imaplib, "IMAP4_SSL", never_connect)
    actions = [
        lambda: client.search(folder=bad),
        lambda: client.search(query=bad),
        lambda: client.read("1", folder=bad),
        lambda: client.get_attachment("1", 0, folder=bad),
        lambda: client.set_flag("1", bad, "\\Seen", True),
        lambda: client.set_flag("1", "INBOX", bad, True),
        lambda: client.move("1", bad, "Archive"),
        lambda: client.move("1", "INBOX", bad),
        lambda: client.move_to_trash("1", trash=bad),
        lambda: client.mark_spam("1", folder=bad),
    ]
    for action in actions:
        with pytest.raises(ValueError, match="IMAP-tekst"):
            action()


@pytest.mark.parametrize("failure", ["quit", "disconnect", "reject", "before"])
def test_smtp_accepted_cleanup_and_unknown_delivery(client, monkeypatch, failure):
    import smtplib
    class Smtp:
        def __init__(self, *args, **kwargs):
            if failure == "before":
                raise OSError("fake")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            if failure == "quit":
                raise smtplib.SMTPResponseException(500, b"fake")
        def starttls(self, *, context):
            pass
        def login(self, *args):
            pass
        def send_message(self, msg, to_addrs):
            if failure == "disconnect":
                raise smtplib.SMTPServerDisconnected("fake")
            if failure == "reject":
                raise smtplib.SMTPDataError(554, b"fake")
            return {}
    monkeypatch.setattr(mail_module.smtplib, "SMTP", Smtp)
    msg = client.build_message("example@example.org", "subject", "body")
    if failure == "quit":
        assert "Verstuurd" in client.send(msg)
    elif failure == "disconnect":
        with pytest.raises(RuntimeError, match="controleer Verzonden"):
            client.send(msg)
    elif failure == "reject":
        with pytest.raises(RuntimeError, match="niet aanvaard"):
            client.send(msg)
    else:
        with pytest.raises(RuntimeError, match="vóór verzending"):
            client.send(msg)
