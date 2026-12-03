"""Help & Support reports from Jonah Browser, e-mailed to the owner through SMTP (2026-12-03).

  POST /support/report        (no API key: Jonah holds no secret; protection is validation + rate limits below)
  Body (JSON, sent by Jonah's helper jonah-support-report.cjs):
    {"version": 1, "id": "<12 hex>", "sentAt": "<ISO>", "app": "Jonah",
     "email": "...", "category": "bug", "categoryLabel": "Bug or crash", "subject": "...", "description": "...",
     "system": {...} | null, "files": [{"name": "a.png", "type": "image/png", "size": 1234, "data": "<base64>"}]}
  Answers: 200 {"ok": true, "id": "..."} | 400 bad report | 429 too many | 413 too large (middleware) | 503 not set up | 502 mail failed

The mail login lives ONLY in this server's environment (Render > Environment), never in the Jonah app or in this repository.
With Gmail, the two FEEDBACK_* settings the feedback route already uses are enough; the SUPPORT_* ones override them:
  SUPPORT_SMTP_USERNAME   the mailbox login, e.g. sender@gmail.com            (else FEEDBACK_SMTP_USER)
  SUPPORT_SMTP_PASSWORD   its password; Gmail: an App password, spaces ignored  (else FEEDBACK_SMTP_PASSWORD)   (secret)
  SUPPORT_TO_EMAIL        where reports arrive                                  (else FEEDBACK_TO_EMAIL, else cogniaistudios@gmail.com)
  SUPPORT_SMTP_HOST       default smtp.gmail.com
  SUPPORT_SMTP_PORT       587 (STARTTLS, default) or 465 (SSL)
  SUPPORT_SMTP_SECURITY   starttls (default for 587) | ssl (default for 465)
  SUPPORT_FROM_EMAIL      sender address the SMTP server allows (default: the login)
Attachments can make a report up to ~11 MB of JSON: set MAX_REQUEST_BODY_MB=12 (the default 8 refuses the largest ones with 413).
  SUPPORT_REPORTS_PER_HOUR_PER_IP   default 5
  SUPPORT_REPORTS_PER_DAY           default 300 (all senders together)
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import os
import re
import secrets
import smtplib
import ssl
import time
from collections import deque
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.api.deps import client_ip
from app.logging_config import log_event

log = logging.getLogger("jonah.support")
router = APIRouter(tags=["support"])

CATEGORIES = {"bug": "Bug or crash", "downloads": "Downloads", "account": "Jonah Account / sign-in", "noah": "Noah (AI chat and agents)",
              "trust": "Trust Score", "privacy": "Privacy and security", "performance": "Speed and memory", "feature": "Feature request",
              "other": "Something else"}
FILE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "txt": "text/plain",
              "log": "text/plain", "json": "application/json", "pdf": "application/pdf"}
MAX_FILES, MAX_FILE, MAX_TOTAL = 3, 4 * 1024 * 1024, 8 * 1024 * 1024
EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‪-‮⁦-⁩]")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


DEFAULT_TO = "cogniaistudios@gmail.com"  # the same default as routes_feedback_mail.py


def _config() -> dict | None:
    try:
        port = int(_env("SUPPORT_SMTP_PORT", "587") or 587)
    except ValueError:
        return None
    cfg = {"host": _env("SUPPORT_SMTP_HOST") or "smtp.gmail.com", "port": port,
           "security": (_env("SUPPORT_SMTP_SECURITY") or ("ssl" if port == 465 else "starttls")).lower(),
           "user": _env("SUPPORT_SMTP_USERNAME") or _env("FEEDBACK_SMTP_USER"),
           "password": "".join((os.environ.get("SUPPORT_SMTP_PASSWORD") or os.environ.get("FEEDBACK_SMTP_PASSWORD") or "").split()),
           "to": _env("SUPPORT_TO_EMAIL") or _env("FEEDBACK_TO_EMAIL") or DEFAULT_TO}
    cfg["from"] = _env("SUPPORT_FROM_EMAIL") or cfg["user"]
    if (cfg["security"] not in ("ssl", "starttls") or not cfg["user"] or not cfg["password"]
            or not EMAIL.match(cfg["to"]) or not EMAIL.match(cfg["from"])):
        return None
    return cfg


def _clean(value, limit: int) -> str:
    text = str(value if value is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    return CONTROL.sub("", text).strip()[:limit]


def _bad(message: str, status: int = 400, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status, headers=headers)


# ---------------------------------------------------------------- rate limits (in memory, per worker)
_per_ip: dict[str, deque] = {}
_all: deque = deque()


def _rate(ip: str) -> int:
    """0 = allowed, else seconds to wait."""
    now = time.monotonic()
    hour, day = int(_env("SUPPORT_REPORTS_PER_HOUR_PER_IP", "5") or 5), int(_env("SUPPORT_REPORTS_PER_DAY", "300") or 300)
    while _all and _all[0] <= now - 86400:
        _all.popleft()
    if len(_all) >= day:
        return int(86400 - (now - _all[0])) + 1
    q = _per_ip.setdefault(ip, deque())
    while q and q[0] <= now - 3600:
        q.popleft()
    if len(q) >= hour:
        return int(3600 - (now - q[0])) + 1
    if len(_per_ip) > 10000:  # forget quiet senders
        for k in [k for k, v in _per_ip.items() if not v]:
            del _per_ip[k]
    q.append(now)
    _all.append(now)
    return 0


# ---------------------------------------------------------------- the report
def _validate(body) -> tuple[dict | None, str]:
    if not isinstance(body, dict):
        return None, "The report is empty."
    email = str(body.get("email") or "").strip()
    if len(email) > 254 or not EMAIL.match(email):
        return None, "Invalid e-mail address."
    category = str(body.get("category") or "")
    if category not in CATEGORIES:
        return None, "Invalid category."
    description = _clean(body.get("description"), 5000)
    if len(description) < 20:
        return None, "The description is too short."
    subject = _clean(body.get("subject"), 120).replace("\n", " ")
    rid = str(body.get("id") or "")
    if not re.fullmatch(r"[0-9a-f]{12}", rid):
        rid = secrets.token_hex(6)
    files, total = [], 0
    raw_files = body.get("files") or []
    if not isinstance(raw_files, list) or len(raw_files) > MAX_FILES:
        return None, f"At most {MAX_FILES} attachments."
    for f in raw_files:
        if not isinstance(f, dict):
            return None, "Invalid attachment."
        name = re.sub(r'[\\/:*?"<>|\n]', "_", _clean(f.get("name"), 120)) or "file"
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in FILE_TYPES:
            return None, f"Attachment type not allowed: {name}"
        try:
            data = base64.b64decode(str(f.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            return None, f"Attachment is not valid base64: {name}"
        if not data or len(data) > MAX_FILE:
            return None, f"Attachment is empty or larger than 4 MB: {name}"
        total += len(data)
        if total > MAX_TOTAL:
            return None, "Attachments are larger than 8 MB together."
        files.append((name, FILE_TYPES[ext], data))
    system = body.get("system")
    system = {_clean(k, 40): _clean(v, 200) for k, v in list(system.items())[:12]} if isinstance(system, dict) else None
    return {"id": rid, "email": email, "category": category, "subject": subject, "description": description, "system": system,
            "files": files}, ""


def _message(cfg: dict, r: dict, ip: str) -> EmailMessage:
    label = CATEGORIES[r["category"]]
    msg = EmailMessage()
    msg["From"] = f"Jonah Help & Support <{cfg['from']}>"
    msg["To"] = cfg["to"]
    msg["Reply-To"] = r["email"]
    msg["Subject"] = f"[Jonah support {r['id']}] {label}" + (f": {r['subject']}" if r["subject"] else "")
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=cfg["from"].split("@", 1)[1])
    lines = [f"Report {r['id']}", f"From: {r['email']}", f"About: {label}"]
    if r["subject"]:
        lines.append(f"Subject: {r['subject']}")
    lines += ["", r["description"], ""]
    if r["system"]:
        lines.append("System details (sent with the person's permission):")
        lines += [f"  {k}: {v}" for k, v in r["system"].items()]
    else:
        lines.append("No system details were included.")
    if r["files"]:
        lines.append("\nAttachments: " + ", ".join(f"{n} ({len(d) // 1024 + 1} KB)" for n, _, d in r["files"]))
    lines.append(f"\nSender IP (as seen by the server): {ip}")
    msg.set_content("\n".join(lines))
    for name, ctype, data in r["files"]:
        main, sub = ctype.split("/", 1)
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return msg


def _send(cfg: dict, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()  # the mail server's certificate is checked
    if cfg["security"] == "ssl":
        with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=ctx, timeout=30) as s:
            if cfg["user"]:
                s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
    else:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=30) as s:
            s.ehlo()
            s.starttls(context=ctx)
            s.ehlo()
            if cfg["user"]:
                s.login(cfg["user"], cfg["password"])
            s.send_message(msg)


@router.post("/support/report", summary="Jonah Help & Support report (e-mailed to the owner)")
async def support_report(request: Request) -> JSONResponse:
    settings = request.app.state.settings
    ip = client_ip(request, settings.trust_proxy_headers, settings.trusted_proxy_hops)
    cfg = _config()
    if cfg is None:
        log_event(log, "support_not_configured", level=logging.ERROR)
        return _bad("Support reports are not set up on this server.", 503)
    wait = _rate(ip)
    if wait:
        return _bad("Too many reports. Please try again later.", 429, {"Retry-After": str(wait)})
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - any unreadable body is simply a bad request
        return _bad("The report is not valid JSON.")
    report, error = _validate(body)
    if report is None:
        return _bad(error)
    try:
        await asyncio.to_thread(_send, cfg, _message(cfg, report, ip))
    except Exception as exc:  # noqa: BLE001 - never show mail-server details to the sender
        log_event(log, "support_mail_failed", level=logging.ERROR, error=type(exc).__name__, report=report["id"])
        return _bad("The report could not be delivered. Please try again later.", 502)
    log_event(log, "support_report", report=report["id"], category=report["category"], files=len(report["files"]))
    return JSONResponse({"ok": True, "id": report["id"]})
