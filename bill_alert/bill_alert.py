"""Email an alert when TallyPrime generates an e-way bill or an e-invoice (IRN).

Standalone, standard library only. READ ONLY toward TallyPrime: it only sends Export requests.

    python bill_alert.py            # run forever, polling every ALERT_POLL_SECONDS
    python bill_alert.py --once     # one cycle, then exit
    python bill_alert.py --dump     # print the raw XML Tally returns (to check field names)
    python bill_alert.py --test-email

Settings come from environment variables or an `alert.env` file next to this script
(see alert.env.example). TALLY_HOST/TALLY_PORT/TALLY_COMPANY fall back to the project's own .env.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import smtplib
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
log = logging.getLogger("bill_alert")


# ---------------------------------------------------------------- configuration

def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


@dataclass
class Config:
    hosts: list[str]
    port: int
    companies: list[str]          # [""] = whichever company is open in TallyPrime
    poll_seconds: int
    lookback_days: int
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    mail_from: str
    mail_to: list[str]
    timeout: float
    state_db: Path


def load_config() -> Config:
    project = _read_env_file(HERE.parent / ".env")
    own = _read_env_file(HERE / "alert.env")

    def get(key: str, default: str = "", *, from_project: bool = False) -> str:
        if key in os.environ:
            return os.environ[key].strip()
        if key in own:
            return own[key]
        if from_project and key in project:
            return project[key]
        return default

    def split(value: str) -> list[str]:
        return [p.strip() for p in value.split(",") if p.strip()]

    hosts = split(get("TALLY_HOSTS")) or split(get("TALLY_HOST", from_project=True))
    if not hosts:
        sys.exit("Set TALLY_HOST (or TALLY_HOSTS, comma separated) in alert.env.")
    user = get("SMTP_USER")
    return Config(
        hosts=hosts,
        port=int(get("TALLY_PORT", "9000", from_project=True) or 9000),
        companies=split(get("TALLY_COMPANY", from_project=True)) or [""],
        poll_seconds=max(30, int(get("ALERT_POLL_SECONDS", "120"))),
        lookback_days=max(1, int(get("ALERT_LOOKBACK_DAYS", "7"))),
        smtp_host=get("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=int(get("SMTP_PORT", "587")),
        smtp_user=user,
        smtp_password=get("SMTP_PASSWORD"),
        mail_from=get("ALERT_FROM") or user,
        mail_to=split(get("ALERT_TO")) or ([user] if user else []),   # default: send to yourself
        timeout=float(get("TALLY_TIMEOUT_SECONDS", "60")),
        state_db=Path(get("ALERT_STATE_DB") or HERE / "state.sqlite3"),
    )


# ---------------------------------------------------------------- TallyPrime (read only)

METHODS = ("Date", "VoucherNumber", "VoucherTypeName", "PartyLedgerName", "GUID", "MasterID",
           "IsCancelled", "IRN", "IRNAckNo", "IRNAckDate", "EWayBillDetails", "AllLedgerEntries")


def build_request(company: str, start: date, end: date) -> str:
    methods = "".join(f"<NATIVEMETHOD>{m}</NATIVEMETHOD>" for m in METHODS)
    company_xml = f"<SVCURRENTCOMPANY>{escape(company)}</SVCURRENTCOMPANY>" if company else ""
    body = (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE>"
        "<ID>BillAlertVouchers</ID></HEADER><BODY><DESC><STATICVARIABLES>"
        "<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
        f"{company_xml}"
        f'<SVFROMDATE TYPE="Date">{start:%Y%m%d}</SVFROMDATE><SVTODATE TYPE="Date">{end:%Y%m%d}</SVTODATE>'
        '</STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME="BillAlertVouchers" ISINITIALIZE="Yes">'
        f"<TYPE>Voucher</TYPE>{methods}</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )
    # Hard guard: this script must never be able to write to Tally.
    if body.count("<TALLYREQUEST>") != 1 or "<TALLYREQUEST>Export</TALLYREQUEST>" not in body:
        raise RuntimeError("only Export requests may be sent to TallyPrime")
    return body


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never go through a proxy


def tally_post(host: str, port: int, body: str, timeout: float) -> str:
    bracketed = f"[{host}]" if ":" in host else host
    request = urllib.request.Request(
        f"http://{bracketed}:{port}/", data=body.encode("utf-8"), method="POST",
        headers={"Content-Type": "text/xml; charset=utf-8"},
    )
    with _OPENER.open(request, timeout=timeout) as response:
        raw = response.read()
    return decode(raw)


def decode(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8", errors="replace")


_BAD_ENTITY = re.compile(r"&#(?:x[0-9a-fA-F]+|\d+);")
_BAD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_xml(text: str) -> str:
    """TallyPrime sometimes emits control characters (e.g. &#4;) that XML parsers reject."""
    def drop_control(match: re.Match[str]) -> str:
        token = match.group(0)[2:-1]
        code = int(token[1:], 16) if token[0] in "xX" else int(token)
        return "" if code < 32 and code not in (9, 10, 13) else match.group(0)
    return _BAD_CHARS.sub("", _BAD_ENTITY.sub(drop_control, text))


@dataclass
class Bill:
    kind: str            # "E-Way Bill" or "E-Invoice"
    number: str          # e-way bill number or IRN
    voucher_number: str
    voucher_type: str
    voucher_date: str
    party: str
    amount: Decimal | None
    guid: str
    irn: str
    ewb: str


def _first(v: ET.Element, wanted: set[str]) -> str:
    for el in v.iter():
        if el.tag.upper() in wanted:
            value = (el.text or "").strip()
            if value:
                return value
    return ""


def _amount(v: ET.Element, party: str) -> Decimal | None:
    entries: list[tuple[str, Decimal]] = []
    for e in v.iter():
        if e.tag.upper() not in ("ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST"):
            continue
        name = (e.findtext("LEDGERNAME") or "").strip()
        try:
            entries.append((name, Decimal((e.findtext("AMOUNT") or "").strip())))
        except InvalidOperation:
            continue
    for name, amount in entries:
        if party and name.lower() == party.lower():
            return abs(amount)
    return max((abs(a) for _, a in entries), default=None)


def parse_bills(xml_text: str) -> list[Bill]:
    root = ET.fromstring(clean_xml(xml_text))
    bills: list[Bill] = []
    for v in root.iter("VOUCHER"):
        guid = (v.findtext("GUID") or "").strip()
        if not guid:
            continue                                  # empty placeholder Tally sends when nothing matches
        if _first(v, {"ISCANCELLED"}).lower() == "yes":
            continue
        irn = _first(v, {"IRN"})
        # TallyPrime stores the e-way bill number as BILLNUMBER inside EWAYBILLDETAILS.LIST (empty list = none).
        ewb = ""
        for details in v.iter("EWAYBILLDETAILS.LIST"):
            ewb = (details.findtext("BILLNUMBER") or "").strip()
            if ewb:
                break
        party = (v.findtext("PARTYLEDGERNAME") or "").strip()
        base = dict(
            voucher_number=(v.findtext("VOUCHERNUMBER") or "").strip(),
            voucher_type=(v.findtext("VOUCHERTYPENAME") or v.get("VCHTYPE") or "").strip(),
            voucher_date=(v.findtext("DATE") or "").strip(), party=party,
            amount=_amount(v, party), guid=guid, irn=irn, ewb=ewb,
        )
        if ewb:
            bills.append(Bill(kind="E-Way Bill", number=ewb, **base))
        if irn:
            bills.append(Bill(kind="E-Invoice", number=irn, **base))
    return bills


# ---------------------------------------------------------------- state (what was already mailed)

def open_state(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS sent (kind TEXT, number TEXT, host TEXT, company TEXT, guid TEXT,"
               " sent_at TEXT, baseline INTEGER DEFAULT 0, PRIMARY KEY (kind, number))")
    db.execute("CREATE TABLE IF NOT EXISTS baseline (host TEXT, company TEXT, at TEXT, PRIMARY KEY (host, company))")
    db.commit()
    return db


# ---------------------------------------------------------------- email

def format_inr(amount: Decimal | None) -> str:
    if amount is None:
        return "amount not found"
    whole, _, frac = f"{amount:.2f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return f"₹{whole}.{frac}"


def format_date(raw: str) -> str:
    try:
        return datetime.strptime(raw, "%Y%m%d").strftime("%d-%b-%Y")
    except ValueError:
        return raw


def build_email(cfg: Config, bill: Bill, host: str, company: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = cfg.mail_from
    msg["To"] = ", ".join(cfg.mail_to)
    msg["Subject"] = f"{bill.kind} generated – {format_inr(bill.amount)} – {bill.party or bill.voucher_number}"
    lines = [
        f"{bill.kind} generated in TallyPrime",
        "",
        f"Amount:         {format_inr(bill.amount)}",
        f"Party:          {bill.party or '-'}",
        f"Voucher:        {bill.voucher_type or '-'} no. {bill.voucher_number or '-'}",
        f"Date:           {format_date(bill.voucher_date)}",
        f"E-way bill no.: {bill.ewb or '-'}",
        f"IRN:            {bill.irn or '-'}",
        f"Company:        {company or '(open company)'}",
        f"Tally host:     {host}",
        f"Detected at:    {datetime.now():%d-%b-%Y %H:%M:%S}",
    ]
    msg.set_content("\n".join(lines))
    return msg


def send_email(cfg: Config, msg: EmailMessage) -> None:
    if not (cfg.smtp_user and cfg.smtp_password and cfg.mail_to and cfg.mail_from):
        raise RuntimeError("Set SMTP_USER, SMTP_PASSWORD and ALERT_TO in alert.env.")
    with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(cfg.smtp_user, cfg.smtp_password)
        smtp.send_message(msg)


# ---------------------------------------------------------------- one polling cycle

def run_cycle(cfg: Config, db: sqlite3.Connection, *, send=send_email) -> int:
    """Check every host/company once. Returns the number of alerts mailed."""
    mailed = 0
    end = date.today()
    start = end - timedelta(days=cfg.lookback_days)
    for host in cfg.hosts:
        for company in cfg.companies:
            label = f"{host}:{cfg.port} / {company or 'open company'}"
            try:
                bills = parse_bills(tally_post(host, cfg.port, build_request(company, start, end), cfg.timeout))
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                log.warning("TallyPrime not reachable at %s (%s); will retry next cycle", label, exc)
                continue
            except ET.ParseError as exc:
                log.error("TallyPrime answer at %s could not be read (%s)", label, exc)
                continue
            seen_before = db.execute("SELECT 1 FROM baseline WHERE host=? AND company=?", (host, company)).fetchone()
            now = datetime.now().isoformat(timespec="seconds")
            if not seen_before:
                # First successful read: remember what exists, mail nothing, so old bills do not flood you.
                for b in bills:
                    db.execute("INSERT OR IGNORE INTO sent VALUES (?,?,?,?,?,?,1)",
                               (b.kind, b.number, host, company, b.guid, now))
                db.execute("INSERT INTO baseline VALUES (?,?,?)", (host, company, now))
                db.commit()
                log.info("%s: first run, recorded %d existing bill(s) without mailing", label, len(bills))
                continue
            for b in bills:
                if db.execute("SELECT 1 FROM sent WHERE kind=? AND number=?", (b.kind, b.number)).fetchone():
                    continue
                try:
                    send(cfg, build_email(cfg, b, host, company))
                except Exception as exc:                       # noqa: BLE001 - keep watching; retry next cycle
                    log.error("email for %s %s failed (%s); will retry next cycle", b.kind, b.number, exc)
                    continue
                db.execute("INSERT INTO sent VALUES (?,?,?,?,?,?,0)", (b.kind, b.number, host, company, b.guid, now))
                db.commit()
                mailed += 1
                log.info("alert mailed: %s %s %s", b.kind, b.number, format_inr(b.amount))
    return mailed


# ---------------------------------------------------------------- one copy only

def acquire_single_instance_lock(path: Path):
    """Return an open, locked file, or None when another copy is already running (two copies could mail twice)."""
    handle = open(path, "a+")
    try:
        handle.seek(0)
        if not handle.read(1):
            handle.write("x")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


# ---------------------------------------------------------------- commands

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dump", action="store_true", help="print the raw XML TallyPrime returns, then exit")
    parser.add_argument("--test-email", action="store_true", help="send a sample alert email, then exit")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):          # Windows consoles default to cp1252 and cannot show ₹
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(HERE / "bill_alert.log", encoding="utf-8")])
    cfg = load_config()

    if args.dump:
        end = date.today()
        text = tally_post(cfg.hosts[0], cfg.port, build_request(cfg.companies[0], end - timedelta(days=cfg.lookback_days), end),
                          cfg.timeout)
        print(text)
        return
    if args.test_email:
        sample = Bill("E-Way Bill", "000000000000", "TEST/001", "Sales", date.today().strftime("%Y%m%d"),
                      "Sample Party", Decimal("123456.78"), "test", "", "000000000000")
        send_email(cfg, build_email(cfg, sample, cfg.hosts[0], cfg.companies[0]))
        print("Test email sent to", ", ".join(cfg.mail_to))
        return

    lock = acquire_single_instance_lock(HERE / "bill_alert.lock")
    if lock is None:
        log.error("another bill_alert is already running; this copy exits")
        sys.exit(1)
    db = open_state(cfg.state_db)
    log.info("watching %s every %d s (lookback %d days)", ", ".join(cfg.hosts), cfg.poll_seconds, cfg.lookback_days)
    try:
        while True:
            run_cycle(cfg, db)
            if args.once:
                break
            time.sleep(cfg.poll_seconds)
    except KeyboardInterrupt:
        log.info("stopped")


if __name__ == "__main__":
    main()
