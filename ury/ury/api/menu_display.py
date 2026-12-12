# Copyright (c) 2026, Tridz Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt
#
# VEYQON: AP-5 / AP-6 / AP-18 -- TV menu / promo board (spec 19 §3.3, chunk D).
#
# Guest surface (POST only, tokens only in the body): start_display_pairing,
# claim_display_pairing, get_display_board. The display token is the only credential;
# it is stored as sha256 on URY Menu Display.token_hash and never returned to staff.
# Pairing state lives in Redis only (raw keys built with frappe.cache.make_key, so they
# are site-scoped). The board is read with frappe.get_all / frappe.db.get_value, which do
# not apply user permissions, so no Administrator elevation is needed, and every read is
# keyed by the display the token resolved to, never by a client value.

import hashlib
import json
import re
import secrets
from datetime import datetime

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime

from ury.ury_pos.api import assert_user_branch, user_branches

DT = "URY Menu Display"
PAIR_TTL = 600
CODE_ATTEMPTS = 5
LAST_SEEN_EVERY = 300
BOARD_CACHE_SECONDS = 30
MAX_SECRET_LEN = 128
DEFAULT_TZ = "America/Toronto"
_GUEST = dict(allow_guest=True, methods=["POST"])
_CODE = re.compile(r"^\d{4}$")

# (limit, seconds) per §4. VEYQON: L3 -- sized for a venue of 10 TVs behind one public IP (NAT):
# each unpaired TV draws a code every 10 min and polls claim every 5 s; a paired TV polls the board
# every 30 s at the fastest. Per-IP limits trust frappe.local.request_ip: behind a proxy that does
# not set it per client, or with spoofed X-Forwarded-For, they protect nothing (AP-17 / B-7), so
# START_GLOBAL caps the codes held site-wide (a fifth of the 10,000) whatever the IPs.
START_PER_IP = (80, 3600)
START_GLOBAL = (2000, PAIR_TTL)
CLAIM_PER_IP = (1500, 600)
PAIR_PER_USER = (10, 600)
BOARD_PER_TOKEN = (240, 3600)
BOARD_PER_IP = (2000, 3600)


def _sha(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def _key(*parts):
    return frappe.cache.make_key("ury_menu_display:" + ":".join(parts))


def _text(raw):
    return raw.decode() if isinstance(raw, bytes) else raw


def _throttle(action, identity, limit_seconds):
    """Fixed-window limit (same pattern as self_ordering._throttle); identity is hashed.
    Only HTTP calls count."""
    if not getattr(frappe.local, "request", None):
        return
    limit, seconds = limit_seconds
    key = _key("rl", action, _sha(identity))
    count = frappe.cache.incrby(key, 1)
    if count == 1:
        frappe.cache.expire(key, seconds)
    if count > limit:
        frappe.throw(_("Too many requests. Please wait a moment and try again."), frappe.TooManyRequestsError)


def _ip():
    return getattr(frappe.local, "request_ip", None) or ""


def _secret(value, error):
    if not isinstance(value, str) or not value or len(value) > MAX_SECRET_LEN:
        frappe.throw(error, frappe.PermissionError)
    return value


def is_public_file(url):
    """AP-6: only a public File path on this site (no private files, no external URLs)."""
    return isinstance(url, str) and url.startswith("/files/") and ".." not in url and "\\" not in url


def _branch_now(tz):
    """Naive 'now' in the branch's timezone (slide windows are branch local time)."""
    try:
        from zoneinfo import ZoneInfo

        try:
            zone = ZoneInfo(tz or DEFAULT_TZ)
        except Exception:
            zone = ZoneInfo(DEFAULT_TZ)
        return datetime.now(zone).replace(tzinfo=None)
    except Exception:
        # shortcut: no tz database on this host, fall back to system time; install tzdata if it matters.
        return get_datetime(now_datetime()).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------

@frappe.whitelist(**_GUEST)
def start_display_pairing():
    """TV: draw a 4-digit code plus a claim secret that only this TV holds (OD-7)."""
    _throttle("start", _ip(), START_PER_IP)
    _throttle("start_global", "all", START_GLOBAL)  # VEYQON: L3 -- spoofed IPs can't hold every code
    claim_secret = frappe.generate_hash(length=40)
    claim_hash = _sha(claim_secret)
    entry = json.dumps({"claim_hash": claim_hash, "display": None, "token": None, "title": None})
    for _attempt in range(CODE_ATTEMPTS):
        code = f"{secrets.randbelow(10000):04d}"
        # nx: a code is reserved atomically, never shared by two pending TVs
        if frappe.cache.set(_key("code", code), entry, ex=PAIR_TTL, nx=True):
            break
    else:
        frappe.throw(_("Try again"))
    frappe.cache.set(_key("claimkey", claim_hash), code, ex=PAIR_TTL)
    return {"code": code, "claim_secret": claim_secret, "expires_in": PAIR_TTL}


def _staff_display(display):
    doc = frappe.get_doc(DT, display)
    doc.check_permission("write")
    assert_user_branch(doc.branch)
    return doc


@frappe.whitelist(methods=["POST"])
def pair_display(display, code):
    """Staff: bind a pending TV code to this display. The token is never returned here."""
    user = frappe.session.user
    _throttle("pair", user, PAIR_PER_USER)  # AP-5: counts every attempt
    doc = _staff_display(display)
    if not cint(doc.enabled):
        frappe.throw(_("Enable the display before pairing it."))
    not_found = _("Code not found or expired")
    if not isinstance(code, str) or not _CODE.match(code):
        frappe.throw(not_found)
    key = _key("code", code)
    raw_entry = _text(frappe.cache.get(key))
    ttl = frappe.cache.ttl(key)
    if not raw_entry or ttl is None or ttl <= 0:
        frappe.throw(not_found)
    entry = json.loads(raw_entry)
    if entry.get("token"):
        frappe.throw(not_found)  # already used: one code, one display

    raw = frappe.generate_hash(length=48)
    # replaces (revokes) any earlier token at once
    frappe.db.set_value(DT, doc.name, {
        "token_hash": _sha(raw),
        "paired_at": now_datetime(),
        "paired_by": user,
        "last_seen": None,
    })
    entry.update(display=doc.name, token=raw, title=doc.title)
    frappe.cache.set(key, json.dumps(entry), ex=ttl, xx=True)
    frappe.cache.delete(_key("seen", doc.name))
    return {"paired": True}


@frappe.whitelist(**_GUEST)
def claim_display_pairing(claim_secret):
    """TV: poll with its claim secret; the token is handed out exactly once."""
    _throttle("claim", _ip(), CLAIM_PER_IP)
    expired = _("Pairing expired")
    claim_hash = _sha(_secret(claim_secret, expired))
    claim_key = _key("claimkey", claim_hash)
    code = _text(frappe.cache.get(claim_key))
    raw_entry = _text(frappe.cache.get(_key("code", code))) if code else None
    if not raw_entry:
        frappe.throw(expired, frappe.PermissionError)
    entry = json.loads(raw_entry)
    if entry.get("claim_hash") != claim_hash:
        frappe.throw(expired, frappe.PermissionError)
    if not entry.get("token"):
        return {"pending": True}
    # delete is atomic: of two concurrent claims only one gets the token
    if frappe.cache.delete(_key("code", code)) != 1:
        frappe.throw(expired, frappe.PermissionError)
    frappe.cache.delete(claim_key)
    return {"token": entry["token"], "title": entry.get("title") or ""}


@frappe.whitelist(methods=["POST"])
def unpair_display(display):
    """Staff: revoke the display's token. The TV returns to pairing on its next poll."""
    doc = _staff_display(display)
    frappe.db.set_value(DT, doc.name, {"token_hash": None, "paired_at": None, "paired_by": None, "last_seen": None})
    return {"unpaired": True}


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------

def _layout(d):
    return {
        "columns": min(4, max(1, cint(d.columns) or 2)),
        "menu_page_seconds": max(5, cint(d.menu_page_seconds) or 12),
        "slide_seconds": max(5, cint(d.slide_seconds) or 8),
        "show_prices": bool(cint(d.show_prices)),
        "show_images": bool(cint(d.show_images)),
        "hide_sold_out": bool(cint(d.hide_sold_out)),
        "theme": "Light" if d.theme == "Light" else "Dark",
    }


def _courses(menu, layout):
    if not menu:
        return []
    rows = frappe.get_all(
        "URY Menu Item",
        filters={"parent": menu, "parenttype": "URY Menu"},
        fields=["item", "item_name", "rate", "special_dish", "disabled", "course"],
        order_by="item_name asc",
    )
    codes = list({r.item for r in rows if r.item})
    images = {}
    if layout["show_images"] and codes:
        images = {i.name: i.image for i in frappe.get_all("Item", filters={"name": ["in", codes]}, fields=["name", "image"])}

    def dto(r):
        out = {"item_name": r.item_name or r.item, "special_dish": bool(cint(r.special_dish)), "sold_out": bool(cint(r.disabled))}
        if layout["show_prices"]:
            out["rate"] = flt(r.rate)
        if layout["show_images"] and is_public_file(images.get(r.item)):
            out["image"] = images[r.item]
        return out

    visible = [r for r in rows if not (layout["hide_sold_out"] and cint(r.disabled))]
    known = frappe.get_all("URY Menu Course", fields=["name", "icon"])  # same order as getMenuCourses
    names = {c.name for c in known}
    sections = [(c.name, c.icon or "", [r for r in visible if r.course == c.name]) for c in known]
    sections.append(("Other", "", [r for r in visible if r.course not in names]))
    return [{"label": label, "icon": icon, "items": [dto(r) for r in items]} for label, icon, items in sections if items]


def _slides(d):
    tz = frappe.db.get_value("URY Branch Operating Schedule", {"branch": d.branch}, "timezone")
    now = _branch_now(tz)
    out = []
    for s in d.slides or []:
        if not cint(s.enabled) or not is_public_file(s.image):
            continue
        if s.active_from and get_datetime(s.active_from) > now:
            continue
        if s.active_to and get_datetime(s.active_to) <= now:
            continue
        out.append({"image": s.image, "title": s.title or "", "caption": s.caption or ""})
    return out


def _build_board(name):
    d = frappe.get_doc(DT, name)
    layout = _layout(d)
    # empty menu = the Dine In default resolve_restaurant_menu(branch) picks: the restaurant's active menu.
    # Read directly because resolve_restaurant_menu drops disabled rows, and sold-out items must show.
    menu = d.menu or frappe.db.get_value("URY Restaurant", {"branch": d.branch}, "active_menu")
    currency = frappe.db.get_value("POS Profile", {"branch": d.branch, "disabled": 0}, "currency")
    if not currency:
        company = frappe.db.get_value("URY Restaurant", {"branch": d.branch}, "company")
        currency = (company and frappe.db.get_value("Company", company, "default_currency")) or frappe.db.get_default("currency")
    payload = {
        "title": d.title or "",
        "currency": currency or "",
        "refresh_seconds": max(30, cint(d.refresh_seconds) or 60),
        "layout": layout,
        "courses": _courses(menu, layout),
        "slides": _slides(d),
    }
    payload["version"] = hashlib.sha1(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    return payload


@frappe.whitelist(**_GUEST)
def get_display_board(token, version=None):
    """TV: the board for the display this token belongs to (no PII, whitelisted keys only)."""
    _throttle("board_ip", _ip(), BOARD_PER_IP)
    not_paired = _("Display not paired")
    token = _secret(token, not_paired)
    _throttle("board_token", token, BOARD_PER_TOKEN)
    row = frappe.db.get_value(DT, {"token_hash": _sha(token), "enabled": 1}, ["name"], as_dict=True)
    if not row:
        frappe.throw(not_paired, frappe.PermissionError)
    name = row.name

    # AP-18 / AC-D11: at most one write per 5 minutes, no modified bump, no Version row
    if frappe.cache.set(_key("seen", name), 1, ex=LAST_SEEN_EVERY, nx=True):
        frappe.db.set_value(DT, name, "last_seen", now_datetime(), update_modified=False)

    board_key = _key("board", name)
    cached = _text(frappe.cache.get(board_key))
    payload = json.loads(cached) if cached else None
    if not payload:
        payload = _build_board(name)
        frappe.cache.set(board_key, json.dumps(payload, default=str), ex=BOARD_CACHE_SECONDS)

    if version and version == payload["version"]:
        return {"unchanged": True, "version": payload["version"], "refresh_seconds": payload["refresh_seconds"]}
    return dict(payload, server_time=str(now_datetime()))


# ---------------------------------------------------------------------------
# Permission hooks (C-2; wired in hooks.py by chunk S)
# ---------------------------------------------------------------------------

def _unrestricted(user):
    return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def query_conditions(user=None):
    user = user or frappe.session.user
    if _unrestricted(user):
        return ""
    branches = user_branches(user)
    if not branches:
        return "1=0"
    return "`tabURY Menu Display`.`branch` in ({})".format(", ".join(frappe.db.escape(b) for b in branches))


def has_permission(doc, ptype=None, user=None):
    user = user or frappe.session.user
    if _unrestricted(user):
        return True
    branch = doc.get("branch")
    return bool(branch) and branch in user_branches(user)
