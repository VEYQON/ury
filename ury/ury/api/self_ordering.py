# Copyright (c) 2026, Tridz Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt
#
# Customer-safe ordering API (QR web / kiosk / table tablet).
#
# This module is the trust boundary between anonymous customers/devices and
# the existing staff-facing POS domain. Every whitelisted function here is
# `allow_guest=True` and must derive branch/table/profile/permission purely
# from a server-issued, verified token (`session` or a QR `token`) — never
# from client-supplied branch/table/profile values.
#
# Internally it reuses the Phase 1 domain extractions rather than
# reimplementing menu resolution, pricing, or invoice lookup:
#   - resolve_restaurant_menu()        (ury/ury_pos/api.py)
#   - price_items_for_invoice()        (ury/ury/doctype/ury_order/ury_order.py)
#   - _resolve_or_create_pos_invoice() (ury/ury/doctype/ury_order/ury_order.py)
#   - kot_execute()                    (ury/ury/api/ury_kot_generate.py)
#
# Privileged internal reads/writes (loading/saving a POS Invoice, creating a
# service request) run under a brief `frappe.set_user("Administrator")`
# elevation *after* the caller's session/table token has already been
# verified — the token check is the real authorization boundary, not the
# Frappe user session. Elevation is always narrow and wrapped in try/finally.

import base64
import hashlib
import hmac
import json
import re

import frappe
from frappe import _
from frappe.utils import add_to_date, flt, now_datetime
from frappe.utils.password import get_decrypted_password

from ury.ury_pos.api import resolve_restaurant_menu
from ury.ury.doctype.ury_order.ury_order import (
    _resolve_or_create_pos_invoice,
    _ensure_invoice_reservation_ref,
    menu_name_for_branch,  # VEYQON: spec 19 L5
    price_items_for_invoice,
)
from ury.ury.api.ury_kot_generate import kot_execute
from ury.ury.api.ury_order_reservation_service import reconcile_order_reservations
from ury.ury.api.ury_stock_policy import get_branch_stock_policy

SESSION_TOKEN_BYTES_HASH_LEN = 64  # frappe.generate_hash(length=..)
MAX_ITEMS_PER_REQUEST = 40  # VEYQON: review fix #14 -- never above MAX_LINES_PER_SESSION_HOUR
MAX_COMMENT_LEN = 200
# VEYQON: G-3 -- whole-number qty per line and a per-session line budget.
# shortcut: constants, not profile settings; move to URY Self Ordering Profile if a restaurant needs other values.
MAX_QTY_PER_LINE = 20
MAX_LINES_PER_SESSION_HOUR = 40
# VEYQON: review fix #2 -- (limit, seconds). Per-IP and per-device ceilings are abuse-only: a venue's
# guests and kiosks share one NAT address, so a busy service must never hit them. Real per-guest
# limits are per session (the _throttle_session calls). PIN attempts count failures only (#10).
CONTEXT_PER_IP_LIMIT = (600, 600)
CONTEXT_PER_DEVICE_LIMIT = (1200, 3600)
PIN_FAILURES_PER_DEVICE_LIMIT = (5, 900)
CONTEXT_ONLINE_PER_IP_LIMIT = (30, 600)  # VEYQON: spec 19 S4
_GUEST = dict(allow_guest=True, methods=["POST"])  # VEYQON: S9-23 / G-1 -- tokens only in the POST body


def _throttle(action, identity, limit, seconds, amount=1):
    """VEYQON: S9-24 -- fixed-window guest rate limit in Redis. The identity
    (session token, device id, IP) is hashed so no bearer token sits in a key.
    Only HTTP calls count, like frappe.rate_limiter (server-side callers are trusted)."""
    if not getattr(frappe.local, "request", None):
        return
    key = _throttle_key(action, identity)
    count = frappe.cache.incrby(key, amount)
    if count == amount:
        frappe.cache.expire(key, seconds)
    if count > limit:
        frappe.throw(_("Too many requests. Please wait a moment and try again."), frappe.TooManyRequestsError)


def _throttle_key(action, identity):
    return frappe.cache.make_key(f"ury_self_order:{action}:{hashlib.sha256(str(identity).encode()).hexdigest()}")


def _throttle_check(action, identity, limit, amount=0):
    """VEYQON: review fix #10 / #14 -- refuse when `amount` more would pass `limit`, without counting.
    shortcut: check-then-count is not atomic, concurrent requests can overrun by one batch; fine for abuse limits."""
    if not getattr(frappe.local, "request", None):
        return
    if int(frappe.cache.get(_throttle_key(action, identity)) or 0) + amount > limit:
        frappe.throw(_("Too many requests. Please wait a moment and try again."), frappe.TooManyRequestsError)


def _throttle_session(action, session_token, limit, seconds):
    _throttle(action, session_token or getattr(frappe.local, "request_ip", None), limit, seconds)


# ---------------------------------------------------------------------------
# Elevation helper
# ---------------------------------------------------------------------------

class _elevated:
    """Context manager: run a narrow block as Administrator, then restore
    the caller's original (Guest) user. Never widen what happens inside."""

    def __enter__(self):
        self._previous_user = frappe.session.user
        frappe.set_user("Administrator")
        return self

    def __exit__(self, exc_type, exc, tb):
        frappe.set_user(self._previous_user)
        return False


def _ensure_admin_branch_mapping(branch):
    """`getBranch()` (ury/ury_pos/api.py) — used deep inside the shared KOT
    pipeline (`create_kot_doc`) that `kot_execute()` calls — resolves branch
    from a `URY User` child-table row on `Branch` matching
    `frappe.session.user`. Under `_elevated()` that user is "Administrator",
    which has no such row by default, so KOT creation for a self-ordered
    item fails with "User is not Associated with any Branch" even though
    the invoice itself saves fine (kot_execute's caller already tolerates
    KOT failure without surfacing it to the customer, which is exactly why
    this was silent instead of loud — caught only by an actual end-to-end
    order placement, not by the mocked unit tests).

    Idempotently register Administrator against `branch` so `getBranch()`
    resolves during elevation, without touching the shared KOT/getBranch
    code itself. Administrator is used (not a new technical user) because
    kot_execute()/create_kot_doc() also perform frappe.has_permission()
    checks that a fresh no-role user would fail.
    """
    if not branch:
        return
    already_mapped = frappe.db.exists("URY User", {"parent": branch, "parenttype": "Branch", "user": "Administrator"})
    if already_mapped:
        return
    branch_doc = frappe.get_doc("Branch", branch)
    branch_doc.append("user", {"user": "Administrator"})
    branch_doc.save(ignore_permissions=True)


# ---------------------------------------------------------------------------
# Stateless QR token (table / pickup) — signed, not stored per-table
# ---------------------------------------------------------------------------

def _get_profile_secret(profile_name):
    # VEYQON: S9-16 -- Password field; the column holds only asterisks.
    secret = get_decrypted_password(
        "URY Self Ordering Profile", profile_name, "qr_signing_secret", raise_exception=False
    )
    if not secret:
        frappe.throw(_("Self ordering is not configured for this restaurant"), frappe.ValidationError)
    return secret


def _sign(payload, secret):
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


@frappe.whitelist()
def generate_qr_token(profile, table=None, kind=None):
    """Staff-only: mint an opaque QR token for a table (or a pickup token
    when table is None) belonging to `profile`. Called from the desk / a
    future QR-management UI — never called by customers."""

    if not frappe.has_permission("URY Self Ordering Profile", "write", frappe.get_doc("URY Self Ordering Profile", profile)):
        frappe.throw(_("Not permitted"), frappe.PermissionError)

    if table:
        if not frappe.db.exists("URY Table", table):
            frappe.throw(_("Invalid table"), frappe.ValidationError)
        table_branch = frappe.db.get_value("URY Table", table, "branch")
        profile_branch = frappe.db.get_value("URY Self Ordering Profile", profile, "branch")
        if table_branch != profile_branch:
            frappe.throw(_("Table does not belong to this restaurant"), frappe.ValidationError)

    # VEYQON: spec 19 S3.5 / OD-16 -- kind="ONLINE" signs profile|ONLINE (the public online-ordering link).
    if kind not in (None, "", "ONLINE"):
        frappe.throw(_("Invalid token kind"), frappe.ValidationError)
    if kind == "ONLINE" and table:
        frappe.throw(_("An online-ordering link has no table"), frappe.ValidationError)
    secret = _get_profile_secret(profile)
    payload = f"{profile}|{'ONLINE' if kind == 'ONLINE' else (table or 'PICKUP')}"
    signature = _sign(payload, secret)
    raw = f"{payload}|{signature}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


@frappe.whitelist(methods=["POST"])
def rotate_qr_signing_secret(profile):
    """VEYQON: S9-16 / S9-22 -- issue a new signing secret. Every QR code
    printed for this profile stops working; reprint them afterwards."""
    doc = frappe.get_doc("URY Self Ordering Profile", profile)
    doc.check_permission("write")
    doc.qr_signing_secret = frappe.generate_hash(length=48)
    doc.save()
    # VEYQON: review fix #12 -- QR sessions were minted from tokens signed with the old secret;
    # end them too (device sessions do not use the secret).
    frappe.db.set_value(
        "URY Ordering Session",
        {"ordering_profile": doc.name, "status": "Active", "source": ["in", ["QR Table", "QR Pickup", "Online"]]},  # VEYQON: AP-15
        "status",
        "Closed",
    )
    return {"rotated": True}


def _verify_qr_token(token):
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        profile, table, signature = raw.rsplit("|", 2)
    except Exception:
        frappe.throw(_("Invalid ordering link"), frappe.PermissionError)

    secret = _get_profile_secret(profile)
    expected = _sign(f"{profile}|{table}", secret)
    if not hmac.compare_digest(expected, signature):
        frappe.throw(_("Invalid ordering link"), frappe.PermissionError)

    profile_doc = frappe.get_doc("URY Self Ordering Profile", profile)
    if not profile_doc.enabled:
        frappe.throw(_("Ordering is currently unavailable for this restaurant"), frappe.ValidationError)

    # VEYQON: spec 19 S3.5 / AC-O1 -- the public online-ordering link.
    if table == "ONLINE":
        if not profile_doc.get("enable_online_ordering"):
            frappe.throw(_("Online ordering is not enabled"), frappe.ValidationError)
        return profile_doc, None, "Online"

    if table == "PICKUP":
        if not profile_doc.enable_qr_pickup_ordering:
            frappe.throw(_("Pickup ordering is not enabled"), frappe.ValidationError)
        return profile_doc, None, "QR Pickup"

    if not profile_doc.enable_qr_table_ordering:
        frappe.throw(_("Table ordering is not enabled"), frappe.ValidationError)
    if not frappe.db.exists("URY Table", table):
        frappe.throw(_("Invalid table"), frappe.ValidationError)
    # Same branch-membership check the device (kiosk/tablet) path enforces
    # in assign_device_table() -- a QR token must not be honored for a table
    # that doesn't belong to the token's own ordering profile's branch.
    table_branch = frappe.db.get_value("URY Table", table, "branch")
    if table_branch != profile_doc.branch:
        frappe.throw(_("Invalid table"), frappe.ValidationError)
    return profile_doc, table, "QR Table"


# ---------------------------------------------------------------------------
# Device authentication (kiosk / table tablet)
# ---------------------------------------------------------------------------

def _hash_credential(raw_credential):
    return hashlib.sha256(raw_credential.encode()).hexdigest()


@frappe.whitelist(methods=["POST"])  # VEYQON: S9-23 -- rotates a credential, so no CSRF-free GET
def enroll_device(device):
    """Staff-only: (re)issue a device credential for a provisioned
    URY Ordering Device. The raw credential is shown once and must be
    stored securely on the device; only its hash is persisted."""

    doc = frappe.get_doc("URY Ordering Device", device)
    if not frappe.has_permission("URY Ordering Device", "write", doc):
        frappe.throw(_("Not permitted"), frappe.PermissionError)

    raw_credential = frappe.generate_hash(length=40)
    with _elevated():
        frappe.db.set_value("URY Ordering Device", device, "credential_hash", _hash_credential(raw_credential))
    return {"device_id": doc.device_id, "credential": raw_credential}


def _resolve_device(device_id, credential):
    credential_hash = _hash_credential(credential)
    device_name = frappe.db.get_value(
        "URY Ordering Device",
        {"device_id": device_id, "credential_hash": credential_hash, "enabled": 1},
        "name",
    )
    if not device_name:
        frappe.throw(_("Device not recognized"), frappe.PermissionError)

    device = frappe.get_doc("URY Ordering Device", device_name)
    profile = frappe.get_doc("URY Self Ordering Profile", device.ordering_profile)
    if not profile.enabled or not profile.enable_kiosk_ordering:
        frappe.throw(_("Kiosk ordering is currently unavailable"), frappe.ValidationError)

    # VEYQON: S9-20 -- the device, its fixed table and its profile must share one branch.
    if device.branch and device.branch != profile.branch:
        frappe.throw(_("Device not recognized"), frappe.PermissionError)
    table = device.fixed_table if device.table_mode == "Fixed" else None
    if device.table_mode == "Fixed" and (
        not table or frappe.db.get_value("URY Table", table, "branch") != profile.branch
    ):
        frappe.throw(_("This device's table is not set up correctly. Please ask staff."), frappe.ValidationError)
    source = "Table Tablet" if device.device_type == "Table Tablet" else "Kiosk"

    with _elevated():
        frappe.db.set_value("URY Ordering Device", device.name, "last_seen", now_datetime())

    return profile, table, source, device.name, device.layout


# ---------------------------------------------------------------------------
# Ordering session lifecycle
# ---------------------------------------------------------------------------

def _open_session(profile, source, table, device=None):
    raw_session_token = frappe.generate_hash(length=SESSION_TOKEN_BYTES_HASH_LEN)
    token_hash = hashlib.sha256(raw_session_token.encode()).hexdigest()
    timeout_minutes = profile.session_idle_timeout_minutes or 30

    with _elevated():
        session = frappe.get_doc({
            "doctype": "URY Ordering Session",
            "ordering_profile": profile.name,
            "source": source,
            "device": device,
            "table": table,
            "token_hash": token_hash,
            "status": "Active",
            "opened_at": now_datetime(),
            "expires_at": add_to_date(now_datetime(), minutes=timeout_minutes),
            "last_activity": now_datetime(),
        })
        session.insert(ignore_permissions=True)
        # Explicit commit rather than relying on Frappe's implicit
        # end-of-request commit. Found live: a client that immediately
        # uses the returned session token in its very next request (the
        # real customer flow -- bootstrap then menu fetch, back-to-back
        # with no human-scale delay) could get "session expired or
        # invalid" because that next request's own transaction didn't yet
        # see this insert. Manual sequential curl calls (with real-world
        # latency between them) never showed this; an atomic
        # bootstrap-then-fetch promise chain in the browser reproduced it
        # reliably. This session is the customer's ONLY handle on their
        # ordering context — every subsequent call depends on it existing
        # the instant it's returned, so it must be durably committed
        # before the response is, not just eventually consistent.
        frappe.db.commit()

    return raw_session_token, session


def _resolve_session(session_token):
    if not session_token:
        frappe.throw(_("Missing ordering session"), frappe.PermissionError)

    token_hash = hashlib.sha256(session_token.encode()).hexdigest()
    session_name = frappe.db.get_value(
        "URY Ordering Session",
        {"token_hash": token_hash, "status": "Active"},
        "name",
    )
    if not session_name:
        frappe.throw(_("Ordering session expired or invalid. Please rescan the QR code."), frappe.PermissionError)

    with _elevated():
        session = frappe.get_doc("URY Ordering Session", session_name)
        if session.expires_at and session.expires_at < now_datetime():
            session.status = "Expired"
            session.save(ignore_permissions=True)
            frappe.throw(_("Ordering session expired. Please rescan the QR code."), frappe.PermissionError)

        session.last_activity = now_datetime()
        session.expires_at = add_to_date(
            now_datetime(),
            minutes=frappe.db.get_value(
                "URY Self Ordering Profile", session.ordering_profile, "session_idle_timeout_minutes"
            ) or 30,
        )
        session.save(ignore_permissions=True)

    return session


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

def _ordering_context_response(raw_session_token, source, profile, table, layout, device=None):
    """Shared response shape for every bootstrap-style entry point
    (get_ordering_context, assign_device_table) — never raw branch/table
    names the client didn't already have a right to see."""
    return {
        "session": raw_session_token,
        "source": source,
        "restaurant": profile.restaurant,
        # Company for the V3-44 availability display check (get_item_availability
        # requires branch+company; see self-order's lib/availability.ts). Derived
        # from profile.branch the same way _resolve_or_create_pos_invoice() already
        # does (see this file's invoice.company fallback), never guessed client-side.
        "company": frappe.db.get_value("Branch", profile.branch, "company"),
        "table": table,
        # "Mobile" for QR sessions (no device involved); otherwise the
        # provisioned URY Ordering Device's configured layout (Tablet /
        # Landscape Kiosk / Portrait Kiosk) — the frontend layout shell
        # selector uses this, never a client-guessed value.
        "layout": layout,
        "capabilities": {
            "product_detail_enabled": bool(profile.enable_product_detail_page),
            "show_item_images": bool(profile.show_item_images),
            "show_item_descriptions": bool(profile.show_item_descriptions),
            "item_notes_enabled": bool(profile.enable_item_notes),
            "request_bill_enabled": bool(profile.enable_request_bill) and bool(table),
            "customer_payment_enabled": bool(profile.enable_customer_payment),
            # VEYQON: S9-25 / G-13 -- what the guest app may offer; the endpoints re-check.
            "online_payment_enabled": online_payment_ready(profile),
            "terminal_payment_enabled": bool(profile.enable_customer_payment) and _terminal_ready(device),
            "payment_link_enabled": bool(profile.enable_payment_link),
            "pay_at_counter_enabled": bool(profile.enable_pay_at_counter),
            "add_to_running_table_enabled": bool(profile.allow_add_to_running_table),
        },
        # Surfaced so the frontend's idle-reset timer (Phase 3) reads the
        # real per-profile value instead of hardcoding one — same field
        # _open_session()/_resolve_session() already use server-side to
        # expire the session itself, so the two can't drift.
        "session_idle_timeout_minutes": profile.session_idle_timeout_minutes or 30,
    }


@frappe.whitelist(**_GUEST)
def get_ordering_context(token=None, device_id=None, device_credential=None):
    """Entry point for every customer-facing surface. Resolves a QR token
    or a device credential into a fresh ordering session and returns only
    customer-safe channel configuration — never raw branch/table names the
    client didn't already have a right to see."""
    _throttle("context_ip", getattr(frappe.local, "request_ip", None), *CONTEXT_PER_IP_LIMIT)
    if device_id:
        _throttle("context_device", device_id, *CONTEXT_PER_DEVICE_LIMIT)

    layout = "Mobile"
    if token:
        profile, table, source = _verify_qr_token(token)
        device_name = None
        if source == "Online":
            # VEYQON: spec 19 S4 -- home users are not behind a venue NAT: a tighter per-IP limit.
            _throttle("context_online_ip", getattr(frappe.local, "request_ip", None), *CONTEXT_ONLINE_PER_IP_LIMIT)
    elif device_id and device_credential:
        profile, table, source, device_name, layout = _resolve_device(device_id, device_credential)
    else:
        frappe.throw(_("Missing ordering token or device credentials"), frappe.PermissionError)

    raw_session_token, session = _open_session(profile, source, table, device_name)

    return _ordering_context_response(raw_session_token, source, profile, table, layout, device_name)


@frappe.whitelist(**_GUEST)
def assign_device_table(device_id, device_credential, staff_pin, table):
    """Bind a shared/portable tablet (`table_mode = "Selectable"`) to a
    table for the duration of a session. Used by `PortableTabletAssignment`
    when staff hand the tablet to a table — the tablet has no fixed table
    of its own, so a staff member authorizes the binding with a shared PIN
    rather than a full desk login on a customer-facing device.

    MVP note: `staff_pin` is one shared PIN per ordering profile (see
    `URY Self Ordering Profile.staff_pin`), not per-staff-member. A natural
    next iteration would link PINs to individual `Employee` records for
    per-staff attribution/audit — out of scope for this pass.
    """
    # VEYQON: review fix #10 -- the device credential first, so unauthenticated calls cannot burn
    # the device's PIN budget; then refuse once the failures used it up (S9-17 PIN guessing limit).
    profile, existing_table, source, device_name, layout = _resolve_device(device_id, device_credential)
    _throttle_check("assign_table", device_id, PIN_FAILURES_PER_DEVICE_LIMIT[0], amount=1)

    table_mode = frappe.db.get_value("URY Ordering Device", device_name, "table_mode")
    if table_mode != "Selectable":
        frappe.throw(_("This device is not configured for table selection"), frappe.ValidationError)

    # VEYQON: S9-17 -- Password field; never readable over REST.
    configured_pin = get_decrypted_password(
        "URY Self Ordering Profile", profile.name, "staff_pin", raise_exception=False
    )
    # Shared-secret equality check, not a password hash — acceptable for
    # this MVP (see class/module docstring conventions elsewhere in this
    # file for the same "don't over-engineer" bar). hmac.compare_digest
    # avoids trivial short-circuit timing leaks at negligible cost.
    if not configured_pin or not hmac.compare_digest(str(configured_pin), str(staff_pin or "")):
        _throttle("assign_table", device_id, *PIN_FAILURES_PER_DEVICE_LIMIT)  # VEYQON: only failures count
        frappe.throw(_("Incorrect staff PIN"), frappe.PermissionError)

    if not frappe.db.exists("URY Table", table):
        frappe.throw(_("Invalid table"), frappe.ValidationError)
    table_branch = frappe.db.get_value("URY Table", table, "branch")
    if table_branch != profile.branch:
        frappe.throw(_("Invalid table"), frappe.ValidationError)

    raw_session_token, session = _open_session(profile, source, table, device_name)

    return _ordering_context_response(raw_session_token, source, profile, table, layout, device_name)


# ---------------------------------------------------------------------------
# Menu / product (customer-safe DTOs)
# ---------------------------------------------------------------------------

@frappe.whitelist(**_GUEST)
def get_customer_menu(session):
    _throttle_session("read", session, 60, 60)
    session = _resolve_session(session)
    order_type = "Dine In" if session.table else "Take Away"

    with _elevated():
        menu = resolve_restaurant_menu(
            branch=frappe.db.get_value("URY Self Ordering Profile", session.ordering_profile, "branch"),
            room=None,
            order_type=order_type,
            cashier=False,
        )

    # resolve_restaurant_menu() already returns a sanitized item list
    # (item/item_name/rate/course/image) — no raw Item doc fields leak here.
    return menu


@frappe.whitelist(**_GUEST)
def get_customer_product(session, item_code):
    _throttle_session("read", session, 60, 60)
    session = _resolve_session(session)
    profile = frappe.get_doc("URY Self Ordering Profile", session.ordering_profile)

    with _elevated():
        # Resolve the same price list add_customer_items()/price_items_for_invoice()
        # would end up using for this session, so variant/add-on rates aren't
        # null: resolve_restaurant_menu() picks the active menu the same way
        # get_customer_menu() does, then "Price List" is looked up the same
        # way ury_order.py resolves invoice.selling_price_list (a Price List
        # doc linked to that menu via restaurant_menu). No client input
        # involved — same server-side resolution path, just done ahead of an
        # invoice existing yet.
        order_type = "Dine In" if session.table else "Take Away"
        branch = frappe.db.get_value("URY Self Ordering Profile", session.ordering_profile, "branch")
        menu = resolve_restaurant_menu(branch=branch, room=None, order_type=order_type, cashier=False)

        # U12: a guest session must only be able to fetch metadata for an
        # Item that's actually on its active menu -- not any arbitrary Item
        # in the system.
        menu_item_codes = {row.get("item") for row in (menu.get("items") or [])}
        if item_code not in menu_item_codes:
            frappe.throw(_("Item not found"), frappe.DoesNotExistError)

        item = frappe.db.get_value(
            "Item", item_code,
            ["item_code", "item_name", "description", "image"],
            as_dict=True,
        )
        if not item:
            frappe.throw(_("Item not found"), frappe.DoesNotExistError)

        price_list = frappe.db.get_value(
            "Price List", {"restaurant_menu": menu["name"], "enabled": 1}, "name"
        )

        # Both `POS Item Variants` and `Item Add On` are child-table doctypes
        # whose only field is a Link to another Item (the variant/add-on is
        # itself a priced Item) — see ury/ury/doctype/{pos_item_variants,
        # item_add_on}/*.json. Resolve each linked item's own price rather
        # than trusting any client-supplied amount.
        variants = _linked_item_options("POS Item Variants", item_code, invoice_price_list=price_list)
        addons = _linked_item_options("Item Add On", item_code, invoice_price_list=price_list)

    return {
        "item_code": item.item_code,
        "item_name": item.item_name,
        "description": item.description if profile.show_item_descriptions else None,
        "image": item.image if profile.show_item_images else None,
        "variants": variants,
        "addons": addons,
    }


def _linked_item_options(child_doctype, parent_item_code, invoice_price_list):
    if not frappe.db.exists("DocType", child_doctype):
        return []

    rows = frappe.get_all(
        child_doctype,
        filters={"parenttype": "Item", "parent": parent_item_code},
        fields=["item"],
    )

    options = []
    for row in rows:
        linked = frappe.db.get_value("Item", row.item, ["item_code", "item_name", "image"], as_dict=True)
        if not linked:
            continue
        price = None
        if invoice_price_list:
            price = frappe.db.get_value(
                "Item Price", {"item_code": linked.item_code, "price_list": invoice_price_list}, "price_list_rate"
            )
        options.append({
            "item_code": linked.item_code,
            "item_name": linked.item_name,
            "image": linked.image,
            "rate": price,
        })
    return options


# ---------------------------------------------------------------------------
# Current order / append-only mutation
# ---------------------------------------------------------------------------

def _sanitize_invoice_for_customer(invoice):
    return {
        "invoice": invoice.name,
        "table": invoice.restaurant_table,
        "order_type": invoice.order_type,
        # No table-specific bill to hand a pickup customer, so the invoice
        # name itself doubles as their pickup reference — reusing the
        # existing invoice identity rather than minting a new field/value.
        "pickup_code": invoice.name,
        "items": [
            {
                "item_code": row.item_code,
                "item_name": row.item_name,
                "qty": row.qty,
                "comment": row.comment,
                "rate": row.rate,
                "amount": row.amount,
            }
            for row in invoice.items
        ],
        "grand_total": invoice.grand_total,
        "billed": bool(invoice.invoice_printed),
    }


@frappe.whitelist(**_GUEST)
def get_customer_order(session):
    _throttle_session("read", session, 60, 60)
    session = _resolve_session(session)
    if not session.invoice:
        return {"invoice": None, "pickup_code": None, "items": [], "grand_total": 0, "billed": False}

    with _elevated():
        invoice = frappe.get_doc("POS Invoice", session.invoice)

    return _sanitize_invoice_for_customer(invoice)


@frappe.whitelist(**_GUEST)
def add_customer_items(session, items):
    """Append-only customer order mutation. `items` is a list of
    {"item": <item_code>, "qty": <number>, "comment": <optional str>} —
    same shape sync_order()/price_items_for_invoice() already expect.

    Never trusts client-supplied price/tax/discount/warehouse/cost-center —
    price_items_for_invoice() re-derives price server-side from Item Price,
    exactly as it does for staff orders.
    """
    _throttle_session("add_items", session, 10, 600)
    session_token = session
    session = _resolve_session(session)
    # VEYQON: AP-10 / AC-O2 -- online orders go through online_ordering.place_online_order only.
    if session.source == "Online":
        frappe.throw(_("Not permitted"), frappe.PermissionError)
    profile = frappe.get_doc("URY Self Ordering Profile", session.ordering_profile)

    if not profile.enabled:
        frappe.throw(_("Ordering is currently unavailable"), frappe.ValidationError)
    if session.invoice and not profile.allow_add_to_running_table:
        frappe.throw(_("Adding further items to this order is not allowed"), frappe.ValidationError)

    # session.invoice is only set after THIS session has placed an order —
    # it's None on a session's very first call even when the table already
    # has an open invoice from staff (POS/Captain) or an earlier customer
    # session. Without this check, allow_add_to_running_table=False could
    # be silently bypassed by a customer's first request attaching to (and
    # mutating pos_profile/order_source on) an order they didn't start.
    if session.table and not session.invoice and not profile.allow_add_to_running_table:
        with _elevated():
            existing_invoice = frappe.get_all(
                "POS Invoice",
                filters={"docstatus": 0, "invoice_printed": 0},
                or_filters={
                    "restaurant_table": session.table,
                    "custom_merged_tables": ["like", f"%{session.table}%"],
                },
                limit=1,
            )
        if existing_invoice:
            frappe.throw(
                _("This table already has an order in progress. Please ask staff for assistance."),
                frappe.ValidationError,
            )

    order_type = "Dine In" if session.table else "Take Away"
    clean_items = _clean_items(profile, items, order_type)

    # VEYQON: G-3 -- cap lines per session per hour, not just per request. Review fix #14: only
    # checked here; counted after the order is saved, so a rejected order does not use the budget.
    _throttle_check("lines", session_token, MAX_LINES_PER_SESSION_HOUR, amount=len(clean_items))

    invoice = _place_items(session, profile, clean_items, order_type, fire_kot=True, session_token=session_token)
    return _sanitize_invoice_for_customer(invoice)


def _clean_items(profile, items, order_type):
    """VEYQON: spec 19 S3.5 -- guest item validation shared by add_customer_items and online ordering:
    on the branch menu, whole qty 1..MAX_QTY_PER_LINE, comment cap, MAX_ITEMS_PER_REQUEST."""
    if isinstance(items, str):
        items = json.loads(items)
    if not items or not isinstance(items, list):
        frappe.throw(_("No items provided"), frappe.ValidationError)
    if len(items) > MAX_ITEMS_PER_REQUEST:
        frappe.throw(_("Too many items in a single request"), frappe.ValidationError)

    with _elevated():
        menu_names = {
            m.get("item")
            for m in resolve_restaurant_menu(
                branch=profile.branch,
                room=None,
                order_type=order_type,
                cashier=False,
            )["items"]
        }

    clean_items = []
    for raw in items:
        if not isinstance(raw, dict):
            frappe.throw(_("Invalid item"), frappe.ValidationError)
        item_code = raw.get("item")
        qty = raw.get("qty")
        comment = (raw.get("comment") or "")[:MAX_COMMENT_LEN]

        if not item_code or item_code not in menu_names:
            frappe.throw(_("Item {0} is not available on this menu").format(item_code), frappe.ValidationError)
        # VEYQON: G-3 -- whole numbers 1..MAX_QTY_PER_LINE only (was: any float > 0).
        try:
            qty = float(qty)
        except (TypeError, ValueError):
            qty = 0
        if not qty.is_integer() or not 1 <= qty <= MAX_QTY_PER_LINE:
            frappe.throw(_("Invalid quantity for item {0}").format(item_code), frappe.ValidationError)
        qty = int(qty)

        clean_items.append({"item": item_code, "item_name": item_code, "qty": qty, "comment": comment})

    return clean_items


def _place_items(session, profile, clean_items, order_type, fire_kot, before_save=None, session_token=None):
    """VEYQON: spec 19 S3.5 -- the order write shared by add_customer_items (fire_kot=True, unchanged
    behaviour) and online_ordering.place_online_order (fire_kot=False: staff accept fires the KOT).
    `before_save(invoice)` runs just before the save. Returns the saved POS Invoice."""
    with _elevated():
        _ensure_admin_branch_mapping(profile.branch)

        invoice, invoice_name = _resolve_or_create_pos_invoice(
            table=session.table, invoiceNo=session.invoice, order_type=order_type, is_payment=None,
            check_permission=False, override_branch=profile.branch,
        )

        # _resolve_or_create_pos_invoice() never sets restaurant_table on a
        # brand-new invoice — sync_order() does that itself after the call
        # (its own caller-side responsibility, same pattern here). Missing
        # this meant the SECOND add_customer_items() call for the same
        # table couldn't find the first call's invoice by name at all:
        # _resolve_or_create_pos_invoice's table-path query AND-combines an
        # exact `name` match with an OR-group requiring restaurant_table (or
        # custom_merged_tables) to equal the table — with restaurant_table
        # still null, that OR-group is false and the whole query returns
        # nothing, so a second invoice got created instead of the running
        # order being updated. Confirmed live: two separate invoices for
        # the same table/session instead of one.
        if session.table and not invoice.restaurant_table:
            invoice.restaurant_table = session.table

        # Same gap for order_type on the pickup (no-table) path:
        # _resolve_or_create_pos_invoice() only derives order_type from the
        # table's is_take_away flag in the table branch — the non-table
        # branch leaves it untouched, expecting the caller to set it
        # (sync_order() does `if order_type: invoice.order_type =
        # order_type` itself). Confirmed live: a pickup order's invoice had
        # an empty order_type instead of "Take Away" before this.
        if not session.table:
            invoice.order_type = order_type

        if not invoice.customer:
            if not profile.default_customer:
                frappe.throw(_("Self ordering profile has no default customer configured"), frappe.ValidationError)
            invoice.customer = profile.default_customer

        invoice.pos_profile = profile.pos_profile
        invoice.custom_order_source = session.source
        invoice.custom_ordering_session = session.name
        if session.device:
            invoice.custom_ordering_device = session.device

        # Aggregated by item_code, same as current_items_for_kot below (built
        # after the append). This symmetry matters: add_customer_items()
        # always appends a NEW row rather than merging into an existing
        # same-item_code row (simpler, safer for concurrent requests), so a
        # table's invoice routinely ends up with multiple separate rows for
        # the same item_code after a few rounds of ordering. kot_execute's
        # compare_two_array() does an exact-match-then-delta comparison
        # assuming ONE row per item_code on each side — if `previous_items`
        # were left as raw per-row entries while `current_items` was
        # aggregated (as an earlier version of this function had it), a
        # repeat item_code's several qty=1 previous rows would never
        # exact-match the aggregated current total, and
        # compare_two_array's delta loop overwrites (not accumulates)
        # across multiple matching previous rows -- producing a bogus
        # cancellation KOT for an item nobody cancelled. Confirmed live via
        # a real second-order-on-a-multi-round-invoice test.
        past_qty_by_item = {}
        past_name_by_item = {}
        for row in invoice.items:
            past_qty_by_item[row.item_code] = past_qty_by_item.get(row.item_code, 0) + row.qty
            past_name_by_item[row.item_code] = row.item_name
        past_item = [
            {"item_code": code, "item_name": past_name_by_item[code], "qty": past_qty_by_item[code], "comments": ""}
            for code in past_qty_by_item
        ]

        # Mirror sync_order()'s reservation gate (ury_order.py ~L1644) so a
        # self-order cannot silently save/KOT an item whose production
        # config is PLAN_EXHAUSTED / FG_OUT_OF_STOCK / NOT_PRODUCED /
        # DEPARTMENT_DISABLED. `clean_items` already carries the same
        # {"item": ..., "qty": ...} shape sync_order() passes as
        # accepted_items, and `past_item` the same {"item_code": ...}
        # shape it passes as previous_items, so this call reuses the exact
        # same reconciliation/pre-flight path staff POS orders go through.
        # reconcile_order_reservations() raises a clean frappe.throw(...,
        # frappe.ValidationError) naming the item and reason on rejection
        # (see _check_line_availability / the rejections block in
        # ury_order_reservation_service.py) -- no raw traceback reaches the
        # customer, consistent with this module's other ValidationError
        # throws.
        _self_order_company = invoice.company or frappe.db.get_value("Branch", invoice.branch, "company")
        if get_branch_stock_policy(branch=invoice.branch, company=_self_order_company).reservation_control_enabled:
            reconcile_order_reservations(
                order_ref=_ensure_invoice_reservation_ref(invoice),
                previous_items=past_item,
                accepted_items=clean_items,
                branch=invoice.branch,
                company=_self_order_company,
                actor=frappe.session.user,
            )

        menu = menu_name_for_branch(order_type, invoice.branch)  # VEYQON: spec 19 L5 -- the order type's own menu
        priced_items = price_items_for_invoice(
            clean_items, invoice.selling_price_list, profile.pos_profile, invoice.branch, menu,
        )
        for item_dict in priced_items:
            invoice.append("items", item_dict)

        if invoice.invoice_created == 0:
            posprofile = frappe.get_doc("POS Profile", profile.pos_profile)
            default_mode = posprofile.payments[0].mode_of_payment if posprofile.payments else None
            if not default_mode:
                frappe.throw(_("POS Profile has no mode of payment configured"), frappe.ValidationError)
            invoice.append("payments", dict(mode_of_payment=default_mode, amount=invoice.grand_total))
            invoice.invoice_created = 1

        if before_save:
            before_save(invoice)

        try:
            invoice.save(ignore_permissions=True)
        except Exception as e:
            frappe.throw(_("Error while placing order: {0}").format(e))
        if session_token:
            _throttle("lines", session_token, MAX_LINES_PER_SESSION_HOUR, 3600, amount=len(clean_items))  # VEYQON: #14

        if not session.invoice:
            session.invoice = invoice.name
            session.save(ignore_permissions=True)

        if invoice.invoice_printed == 0 and invoice.restaurant_table:
            frappe.db.set_value(
                "URY Table", invoice.restaurant_table,
                {"occupied": 1, "latest_invoice_time": invoice.creation},
            )

        if fire_kot:
            try:
                # kot_execute()'s diff (compare_two_array) expects `current_items`
                # to be the COMPLETE desired per-item-code quantity state, one
                # row per item_code — not just the newly-added rows. Passing
                # clean_items alone here made every pre-existing item look
                # "removed" (present in previous_items, absent from current),
                # generating spurious cancellation KOTs for food nobody
                # cancelled. Aggregate invoice.items (which now includes both
                # the untouched old rows and the just-appended new ones) by
                # item_code to build the correct current-state view.
                qty_by_item = {}
                name_by_item = {}
                for row in invoice.items:
                    qty_by_item[row.item_code] = qty_by_item.get(row.item_code, 0) + row.qty
                    name_by_item[row.item_code] = row.item_name
                current_items_for_kot = [
                    {"item_code": code, "item_name": name_by_item[code], "qty": qty_by_item[code], "comments": ""}
                    for code in qty_by_item
                ]
                kot_execute(invoice.name, invoice.customer, invoice.restaurant_table, current_items_for_kot, past_item, None)
            except Exception as e:
                # Same class of bug as sa-post-373-review-fixes Blocker 2 in
                # sync_order(): swallowing this exception let a QR self-order be
                # fully accepted (invoice saved, customer sees confirmation)
                # while the kitchen silently never received one or more items.
                # Log for diagnostics, then re-raise so the whole confirm
                # request -- including the invoice.save() above -- rolls back.
                frappe.log_error(f"Self-order KOT creation failed: {e}", "KOT Error")
                frappe.throw(_("Failed to create kitchen order ticket(s) for this order: {0}").format(str(e)))

    return invoice


# ---------------------------------------------------------------------------
# Request bill
# ---------------------------------------------------------------------------

@frappe.whitelist(**_GUEST)
def request_bill(session):
    _throttle_session("request_bill", session, 5, 600)
    session = _resolve_session(session)
    profile = frappe.get_doc("URY Self Ordering Profile", session.ordering_profile)

    if not profile.enable_request_bill:
        frappe.throw(_("Requesting the bill is not enabled"), frappe.ValidationError)
    if not session.table or not session.invoice:
        frappe.throw(_("No active order for this table"), frappe.ValidationError)

    with _elevated():
        existing = frappe.db.exists(
            "URY Service Request",
            {"table": session.table, "invoice": session.invoice, "request_type": "Bill", "status": ["!=", "Resolved"]},
        )
        if existing:
            return {"status": "Already Requested", "request": existing}

        req = frappe.get_doc({
            "doctype": "URY Service Request",
            "request_type": "Bill",
            "table": session.table,
            "invoice": session.invoice,
            "session": session.name,
            "status": "Open",
            "requested_at": now_datetime(),
        })
        req.insert(ignore_permissions=True)

    return {"status": "Requested", "request": req.name}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

@frappe.whitelist(**_GUEST)
def get_order_status(session):
    _throttle_session("read", session, 60, 60)
    session = _resolve_session(session)
    result = {"session_status": session.status, "invoice": session.invoice}

    if session.invoice:
        with _elevated():
            invoice_fields = frappe.db.get_value(
                "POS Invoice", session.invoice, ["docstatus", "invoice_printed"], as_dict=True,
            )
            open_requests = frappe.get_all(
                "URY Service Request",
                filters={"invoice": session.invoice, "status": ["!=", "Resolved"]},
                fields=["name", "request_type", "status"],
            )
        result["billed"] = bool(invoice_fields and invoice_fields.invoice_printed)
        result["submitted"] = bool(invoice_fields and invoice_fields.docstatus == 1)
        result["open_requests"] = open_requests
        if session.source == "Online":
            # VEYQON: spec 19 S3.5 -- the online status timeline.
            from ury.ury.api.online_ordering import online_status_fields

            with _elevated():
                result.update(online_status_fields(session.invoice))

    return result


# ---------------------------------------------------------------------------
# Payment (Phase 6)
#
# Reuses ERPNext's own Payment Request doctype/flow rather than building a
# parallel payments implementation — "POS Invoice" is already in its
# ALLOWED_DOCTYPES_FOR_PAYMENT_REQUEST list. A gateway-redirect checkout and
# a shareable/QR "payment link" are the SAME Payment Request underneath;
# they only differ in how the frontend presents payment_url (auto-redirect
# vs. copyable/QR link) — no need for two backend code paths.
#
# VEYQON: S9-25 -- settlement is defined below ("Settlement"): a verified
# provider confirmation marks the Payment Request Paid; staff submit the invoice.
# ---------------------------------------------------------------------------

def _paid_request(invoice_name):
    """VEYQON: S9-25 -- the invoice's Paid Payment Request, if any (a second one would charge twice)."""
    return frappe.db.get_value(
        "Payment Request",
        {"reference_doctype": "POS Invoice", "reference_name": invoice_name, "docstatus": 1, "status": "Paid"},
        "name",
    )


TERMINAL_TXN = "URY Payment Terminal Transaction"


def _open_payment_request(invoice_name, channel="online"):
    """Run elevated. The invoice's open Payment Request, made by ERPNext from the server-side invoice
    (the client never supplies an amount or currency). Shared by online and terminal payment (G-13).
    VEYQON: H2 -- `channel` "online" | "terminal": the two never share a request and never run at once."""
    from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request

    frappe.db.get_value("POS Invoice", invoice_name, "name", for_update=True)  # VEYQON: H3 -- invoice, then request
    invoice = frappe.get_doc("POS Invoice", invoice_name)
    if invoice.docstatus != 0:
        frappe.throw(_("This order is already settled"), frappe.ValidationError)
    # VEYQON: spec 19 AC-O11 -- a rejected / expired online order cannot be paid.
    if getattr(invoice, "custom_online_status", None) in ("Rejected", "Expired"):
        frappe.throw(_("This order was not accepted, so it cannot be paid"), frappe.ValidationError)
    # VEYQON: spec 19 M3 -- an online order is paid only once staff accepted it (nothing to refund on expiry).
    if getattr(invoice, "custom_order_source", None) == "Online" and getattr(invoice, "custom_online_status", None) not in (
        "Accepted", "Ready", "Out for Delivery",
    ):
        frappe.throw(_("You can pay once the restaurant accepts your order"), frappe.ValidationError)
    # VEYQON: S9-25 -- already paid online / by card: the rest is paid at the counter.
    if _paid_request(invoice.name):
        frappe.throw(_("This order is already paid. Please see staff for anything added since."), frappe.ValidationError)
    open_prs = frappe.get_all(
        "Payment Request",
        filters={"reference_doctype": "POS Invoice", "reference_name": invoice.name, "docstatus": 1, "status": ["in", list(_PAYABLE)]},
        pluck="name",
    )
    by_terminal = set(frappe.get_all(TERMINAL_TXN, filters={"invoice": invoice.name}, pluck="payment_request")) if open_prs else set()
    if channel == "terminal" and any(name not in by_terminal for name in open_prs):
        frappe.throw(_("An online payment is open for this order. Finish it, or pay at the counter."), frappe.ValidationError)
    if channel == "online" and frappe.db.exists(TERMINAL_TXN, {"invoice": invoice.name, "status": "Pending"}):
        frappe.throw(_("A card payment is in progress on the terminal. Finish it first."), frappe.ValidationError)
    mine = [name for name in open_prs if (name in by_terminal) == (channel == "terminal")]

    # make_payment_request() derives its own amount from the reference
    # doc server-side (get_amount()) — the client never supplies one.
    #
    # ERPNext quirk (found via live testing, not documented anywhere
    # obvious): for dt="POS Invoice" specifically, get_amount() does
    # NOT fall back to outstanding_amount the way it does for Sales/
    # Purchase Invoice — it only sums payments rows with
    # type="Phone" matching the configured gateway account, and
    # throws "Payment Entry is already created" if none exist (reads
    # as if the invoice were already paid, even on a fresh unpaid
    # draft — a confusing message for what's really "no online
    # payment method configured"). This requires the branch's POS
    # Profile to have a Mode of Payment with Payment Type "Phone"
    # linked to a real Payment Gateway Account. Surface it as a clear,
    # honest "not configured yet" rather than ERPNext's confusing
    # raw message.
    # VEYQON: S9-24 -- reuse an open request made since the order last changed
    # instead of submitting a new Payment Request on every call.
    open_pr = frappe.db.get_value(
        "Payment Request",
        {
            "reference_doctype": "POS Invoice",
            "reference_name": invoice.name,
            "docstatus": 1,
            "status": ["in", list(_PAYABLE)],
            "creation": [">=", invoice.modified],
            "name": ["in", mine or [""]],
        },
        "name",
        order_by="creation desc",
    )
    if open_pr:
        return frappe.get_doc("Payment Request", open_pr)
    try:
        pr = make_payment_request(
            dt="POS Invoice",
            dn=invoice.name,
            submit_doc=1,
            mute_email=1,
            order_type="Shopping Cart",
            return_doc=1,
        )
    except Exception as e:
        frappe.log_error(f"create_payment_request failed: {e}", "Self-Order Payment")
        # ERPNext queues its own raw msgprint before we catch it; clear it so only
        # the customer-appropriate message reaches _server_messages.
        frappe.clear_messages()
        frappe.throw(
            _("Online payment isn't set up for this restaurant yet. Please pay at the counter."),
            frappe.ValidationError,
        )
    # VEYQON: H2 -- older unpaid requests (stale amount, or the other channel's) can no longer be paid.
    for name in open_prs:
        if name != pr.name:
            frappe.db.set_value("Payment Request", name, "status", "Cancelled")
    return pr


def _terminal_ready(device):
    from ury.ury.api.payment_terminal import terminal_payment_available

    return terminal_payment_available(device)


def online_payment_ready(profile):
    """VEYQON: S9-25 -- online payment is offered only where the verified settlement webhook is configured."""
    return bool(profile.enable_customer_payment or profile.enable_payment_link) and bool(
        frappe.conf.get(PAYMENT_WEBHOOK_SECRET_KEY)
    )


@frappe.whitelist(**_GUEST)
def create_payment_request(session):
    _throttle_session("payment_request", session, 3, 3600)
    session = _resolve_session(session)
    profile = frappe.get_doc("URY Self Ordering Profile", session.ordering_profile)

    if not online_payment_ready(profile):
        frappe.throw(_("Online payment is not enabled"), frappe.ValidationError)
    if not session.invoice:
        frappe.throw(_("No active order for this session"), frappe.ValidationError)

    with _elevated():
        pr = _open_payment_request(session.invoice, "online")
        payment_url = None
        try:
            payment_url = pr.get_payment_url()
        except Exception as e:
            # The Payment Request is real; only the gateway link is unavailable. Never fabricate one.
            frappe.log_error(f"Payment Request created but no payment URL available: {e}", "Self-Order Payment")

    return {
        "payment_request": pr.name,
        "amount": pr.grand_total,
        "currency": pr.currency,
        "payment_url": payment_url,
        "status": pr.status,
    }


@frappe.whitelist(**_GUEST)
def get_payment_status(session):
    _throttle_session("payment_status", session, 30, 60)
    session = _resolve_session(session)
    if not session.invoice:
        return {"status": None}

    with _elevated():
        pr = frappe.db.get_value(
            "Payment Request",
            {"reference_doctype": "POS Invoice", "reference_name": session.invoice, "docstatus": 1},
            ["name", "status", "grand_total"],
            as_dict=True,
            order_by="creation desc",
        )

    if not pr:
        return {"status": None}
    return {"payment_request": pr.name, "status": pr.status, "amount": pr.grand_total}


MAX_PAID_ONLINE_INVOICES = 50


@frappe.whitelist(methods=["POST"])
def get_paid_online(invoices):
    """VEYQON: H1 -- staff POS: what guests paid online / by card on these bills, as
    {invoice: {amount, currency, mode}}. Each invoice is read- and branch-checked, so cashiers need
    no Payment Request read (that would list every company's requests)."""
    from ury.ury_pos.api import assert_user_branch

    names = frappe.parse_json(invoices) if isinstance(invoices, str) else invoices
    if not isinstance(names, list) or len(names) > MAX_PAID_ONLINE_INVOICES or not all(isinstance(n, str) and n for n in names):
        frappe.throw(_("Send a list of up to {0} invoice names").format(MAX_PAID_ONLINE_INVOICES), frappe.ValidationError)
    names = list(dict.fromkeys(names))
    for name in names:
        if not frappe.db.exists("POS Invoice", name):
            frappe.throw(_("Not permitted"), frappe.PermissionError)
        frappe.has_permission("POS Invoice", "read", doc=name, throw=True)
        assert_user_branch(frappe.db.get_value("POS Invoice", name, "branch"))
    rows = frappe.get_all(
        "Payment Request",
        filters={"reference_doctype": "POS Invoice", "reference_name": ["in", names], "docstatus": 1, "status": "Paid"},
        fields=["reference_name", "grand_total", "currency", "mode_of_payment"],
    ) if names else []
    out = {}
    for r in rows:
        paid = out.setdefault(r.reference_name, {"amount": 0, "currency": r.currency, "mode": r.mode_of_payment})
        paid["amount"] = flt(paid["amount"] + flt(r.grand_total), 2)
    return out


# ---------------------------------------------------------------------------
# Settlement (VEYQON: S9-25)
#
# Decided path: a verified provider confirmation marks the submitted Payment Request "Paid"
# (what ERPNext itself does for a Phone-channel request, the only kind a POS Invoice gets).
# The POS Invoice stays draft; the cashier submits it in POS with the Phone mode of payment,
# and ERPNext's POSInvoice.check_phone_payments() refuses a Phone amount that differs from
# the Paid request. Nothing here submits an invoice or creates a Payment Entry.
#
# Confirmations come from payment_webhook() (HMAC-signed, any gateway adapter) or from the
# terminal status poll (payment_terminal.py, server -> provider). Never from the guest.
# ---------------------------------------------------------------------------

PAYMENT_WEBHOOK_SECRET_KEY = "ury_payment_webhook_secret"  # site_config; unset = online payment off
_PAYABLE = ("Requested", "Initiated")


_PAID_REF = "ury-paid-ref:"  # VEYQON: H2 -- Comment on the Payment Request holding the provider reference


def _locked_request(pr_name):
    """VEYQON: H3 -- locks the POS Invoice row, then the Payment Request (the order used everywhere).
    The invoice's docstatus at lock time is returned as `invoice_docstatus`."""
    ref = frappe.db.get_value(
        "Payment Request", pr_name, ["reference_doctype", "reference_name"], as_dict=True
    ) if isinstance(pr_name, str) and pr_name else None
    if not ref or ref.reference_doctype != "POS Invoice":
        frappe.throw(_("Unknown payment request"), frappe.ValidationError)
    invoice_docstatus = frappe.db.get_value("POS Invoice", ref.reference_name, "docstatus", for_update=True)
    pr = frappe.db.get_value(
        "Payment Request",
        pr_name,
        ["name", "docstatus", "status", "grand_total", "currency", "reference_doctype", "reference_name"],
        as_dict=True,
        for_update=True,
    )
    if not pr or pr.docstatus != 1 or pr.reference_doctype != "POS Invoice":
        frappe.throw(_("Unknown payment request"), frappe.ValidationError)
    pr.invoice_docstatus = invoice_docstatus
    return pr


def _mismatch(message):
    frappe.log_error(message, "Self-Order Payment Mismatch")


def _paid_reference(pr_name):
    content = frappe.db.get_value(
        "Comment",
        {"reference_doctype": "Payment Request", "reference_name": pr_name, "comment_type": "Info", "content": ["like", _PAID_REF + "%"]},
        "content",
    )
    return content[len(_PAID_REF):] if content else None


def settle_payment_request(pr_name, amount, currency, reference=None):
    """Mark a Payment Request Paid. `amount` / `currency` are what the provider says it captured
    and must equal the request's own (server-made) values. Idempotent: a repeat with the same reference
    returns "Already Paid". VEYQON: H2 / M1 -- a capture that cannot be accepted is logged as
    "Self-Order Payment Mismatch" (staff refund): a second capture throws; one for a Cancelled
    request, or a Failed one with other values, returns "Mismatch" so the gateway stops retrying."""
    reference = str(reference) if reference else None
    with _elevated():
        pr = _locked_request(pr_name)
        if pr.status == "Paid":
            paid_ref = _paid_reference(pr.name)
            if reference and paid_ref and paid_ref != reference:
                _mismatch(f"Payment {reference} for {pr.name}: already paid with reference {paid_ref}; refund needed")
                frappe.throw(_("This payment request is already paid"), frappe.ValidationError)
            return "Already Paid"
        matches = flt(amount, 2) == flt(pr.grand_total, 2) and str(currency or "").upper() == str(pr.currency or "").upper()
        if pr.status not in _PAYABLE and not (pr.status == "Failed" and matches):
            _mismatch(f"Payment {reference} ({amount} {currency}) for {pr.status} request {pr.name}; refund needed")
            return "Mismatch"
        other = _paid_request(pr.reference_name)
        if other:
            _mismatch(f"Payment {reference} for {pr.name}: {pr.reference_name} is already paid by {other}; refund needed")
            frappe.throw(_("This order is already paid"), frappe.ValidationError)
        if not matches:
            _mismatch(f"Payment {reference} for {pr.name}: provider reported {amount} {currency}, request is {pr.grand_total} {pr.currency}")
            frappe.throw(_("Payment amount or currency does not match the request"), frappe.ValidationError)
        if pr.invoice_docstatus != 0:
            # Money was captured but the bill was closed or cancelled meanwhile: staff must refund.
            _mismatch(f"Payment {reference} for {pr.name} arrived after {pr.reference_name} was closed")
            frappe.throw(_("The order is no longer open"), frappe.ValidationError)
        frappe.db.set_value("Payment Request", pr.name, "status", "Paid")
        if reference:
            frappe.get_doc({
                "doctype": "Comment", "comment_type": "Info", "reference_doctype": "Payment Request",
                "reference_name": pr.name, "content": _PAID_REF + reference,
            }).insert(ignore_permissions=True)
        frappe.get_doc("POS Invoice", pr.reference_name).add_comment(
            "Info",
            _("Paid {0} {1} online (Payment Request {2}, reference {3}). Submit the invoice with the online mode of payment.").format(
                pr.grand_total, pr.currency, pr.name, reference or "-"
            ),
        )
    return "Paid"


def fail_payment_request(pr_name):
    """A provider-reported failure. Never downgrades a Paid request."""
    with _elevated():
        pr = _locked_request(pr_name)
        if pr.status not in _PAYABLE:
            return pr.status
        frappe.db.set_value("Payment Request", pr.name, "status", "Failed")
    return "Failed"


@frappe.whitelist(allow_guest=True, methods=["POST"])
def payment_webhook():
    """Gateway confirmation. Body: JSON {"payment_request", "status": "Paid"|"Failed", "amount",
    "currency", "reference"}; header X-URY-Signature: hex HMAC-SHA256 of the raw body with site_config
    `ury_payment_webhook_secret`. A gateway with its own scheme needs a small adapter that verifies it
    and re-signs. Replays are harmless: the request's state is the idempotency key."""
    secret = frappe.conf.get(PAYMENT_WEBHOOK_SECRET_KEY)
    raw = frappe.request.get_data() or b""
    signature = str(frappe.get_request_header("X-URY-Signature") or "").strip().lower()
    expected = hmac.new(str(secret).encode(), raw, hashlib.sha256).hexdigest() if secret else ""
    if not secret or not signature or not hmac.compare_digest(expected, signature):
        frappe.throw(_("Invalid signature"), frappe.PermissionError)
    try:
        event = json.loads(raw)
    except ValueError:
        event = None
    if not isinstance(event, dict):
        frappe.throw(_("Invalid payload"), frappe.ValidationError)
    status = event.get("status")
    if status == "Paid":
        # VEYQON: M1 -- "Mismatch" (logged for a refund) is still a 200: retrying cannot fix it.
        result = settle_payment_request(event.get("payment_request"), event.get("amount"), event.get("currency"), event.get("reference"))
    elif status == "Failed":
        result = fail_payment_request(event.get("payment_request"))
    else:
        frappe.throw(_("Unsupported status"), frappe.ValidationError)
    return {"status": result}


# ---------------------------------------------------------------------------
# Communication provider (Phase 6.5) — extensible, not hardcoded to any one
# channel. No messaging integration (WhatsApp/SMS/email) is installed in
# this app today, so the default provider only logs; a future installed
# app/plugin can register a real one instead of this module hardcoding it.
# ---------------------------------------------------------------------------

def _default_communication_provider(recipient, message):
    frappe.log_error(f"[self-ordering communication stub] to={recipient}: {message}", "Self-Order Notify")


_communication_provider = _default_communication_provider


def register_communication_provider(fn):
    """Install a real communication provider: fn(recipient: str, message: str) -> None.
    Call this from a future installed app's hooks.py (e.g. a WhatsApp
    integration) rather than editing this module directly."""
    global _communication_provider
    _communication_provider = fn


@frappe.whitelist(**_GUEST)
def share_payment_link(session, recipient):
    """Send the current Payment Request's link to `recipient` (whatever
    format the active communication provider expects — a phone number for
    an SMS/WhatsApp provider, an email address for an email provider) via
    the registered provider. The default provider only logs — this is a
    genuine extension point (register_communication_provider), not a
    real send, since no messaging integration is installed in this app.
    `recipient` is customer-supplied input, not derived from the session,
    so validate it's at least non-empty before handing it to the provider.
    """
    _throttle_session("share_link", session, 3, 3600)
    session = _resolve_session(session)
    profile = frappe.get_doc("URY Self Ordering Profile", session.ordering_profile)
    if not profile.enable_payment_link:
        frappe.throw(_("Payment links are not enabled"), frappe.ValidationError)
    # VEYQON: S9-24 -- a phone number or an e-mail address, nothing else.
    if not isinstance(recipient, str) or not re.fullmatch(
        r"\+?[0-9][0-9 -]{6,19}|[^@\s]{1,64}@[^@\s]{1,185}\.[^@\s]{2,}", recipient.strip()
    ):
        frappe.throw(_("A valid recipient is required"), frappe.ValidationError)

    with _elevated():
        pr = frappe.db.get_value(
            "Payment Request",
            {"reference_doctype": "POS Invoice", "reference_name": session.invoice},
            ["name", "grand_total"],
            as_dict=True,
            order_by="creation desc",
        )
        if not pr:
            frappe.throw(_("No payment request found for this order — create one first"), frappe.ValidationError)

        pr_doc = frappe.get_doc("Payment Request", pr.name)
        try:
            payment_url = pr_doc.get_payment_url()
        except Exception:
            payment_url = None

    message = _(
        "Your order total is {0}. {1}"
    ).format(pr.grand_total, payment_url or _("A staff member will assist with payment shortly."))
    _communication_provider(recipient, message)

    return {"status": "Sent", "payment_request": pr.name}
