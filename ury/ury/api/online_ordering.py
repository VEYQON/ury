# Copyright (c) 2026, VEYQON and contributors
# For license information, please see license.txt
#
# VEYQON: spec 19 S3.5 (chunk O) -- online ordering with pickup and delivery slots.
#
# Guest functions: an Online ordering session (signed `profile|ONLINE` link, self_ordering.py) is the
# only authority; branch, profile, prices, taxes and totals are always server-side. Staff accept every
# order (the KOT fires at accept, OD-17); a pending order expires after the profile timeout.
# No Customer record is ever created here (OD-21): the invoice uses the profile's default customer and
# the guest's name / phone / address sit in custom_* fields that scrub_online_order_pii blanks (OD-22).

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime

from ury.ury.api.self_ordering import (
    _GUEST,
    _clean_items,
    _elevated,
    _ensure_admin_branch_mapping,
    _mismatch,
    _paid_request,
    _place_items,
    _resolve_session,
    _sanitize_invoice_for_customer,
    _throttle,
    _throttle_session,
    online_payment_ready,
)
from ury.ury.api.phone import normalize_phone  # VEYQON: H3 / L2 -- shared with sms.py
from ury.ury.doctype.ury_order.ury_order import (
    _resolve_or_create_pos_invoice,
    menu_name_for_branch,
    price_items_for_invoice,
)

DEFAULT_TZ = "America/Toronto"  # OD-13
# VEYQON: M4 -- "Needs Staff": expiry could not close it (failure, or paid online); staff accept or reject.
NEEDS_STAFF = "Needs Staff"
OPEN_STATUSES = ("Pending", "Accepted", "Ready", "Out for Delivery", NEEDS_STAFF)
PAYABLE_STATUSES = ("Accepted", "Ready", "Out for Delivery")  # VEYQON: M3 -- online payment only after accept
ORDER_TYPES = ("Take Away", "Delivery")
PII_RETENTION_DAYS = 90  # OD-22
MAX_OPEN_PER_PHONE = 3
MAX_DAILY_PER_PHONE = 5  # VEYQON: H3 -- orders placed per phone per branch in a rolling 24 h, any outcome
PLACE_PER_IP_LIMIT = (10, 3600)
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9-]{16,64}")
POSTAL_RE = re.compile(r"[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z] ?\d[ABCEGHJ-NPRSTV-Z]\d", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_QUOTE_SAVEPOINT = "ury_online_quote"
_TRANSITIONS = {
    "accept": ("Pending", NEEDS_STAFF),
    "reject": ("Pending", "Accepted", NEEDS_STAFF),
    "ready": ("Accepted",),
    "out_for_delivery": ("Ready",),
}


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without a bench)
# ---------------------------------------------------------------------------

def clean_text(value, max_len, required=False, label="Value"):
    """Strip control characters (AP-13), trim, cap. Throws when required and empty or too long."""
    text = _CONTROL_RE.sub(" ", value if isinstance(value, str) else "").strip()
    text = re.sub(r" {2,}", " ", text)
    if required and not text:
        frappe.throw(_("{0} is required").format(label), frappe.ValidationError)
    if len(text) > max_len:
        frappe.throw(_("{0} is too long").format(label), frappe.ValidationError)
    return text


def postal_fsa(postal_code):
    """The FSA (first 3 characters, upper case) of a valid Canadian postal code, else None."""
    code = (postal_code or "").strip().upper() if isinstance(postal_code, str) else ""
    return code[:3] if POSTAL_RE.fullmatch(code) else None


def parse_fsas(text):
    return {part.strip().upper() for part in re.split(r"[\s,;]+", text or "") if part.strip()}


def _as_time(value):
    if value in (None, ""):
        return None
    if isinstance(value, time):
        return value
    if isinstance(value, timedelta):  # MariaDB Time columns come back as timedelta
        return (datetime.min + value).time()
    return get_datetime(f"2000-01-01 {value}").time()


def intervals_for_day(today, today_windows, yesterday_windows, tz):
    """Open intervals of `today` (aware datetimes in `tz`), same day only. A window that closes at or
    before it opens crosses midnight: today's runs to midnight, yesterday's carries over until close."""
    midnight = datetime.combine(today, time(0), tz)
    out = []
    for open_t, close_t in today_windows:
        o, c = _as_time(open_t), _as_time(close_t)
        if not o or not c:
            continue
        start = datetime.combine(today, o, tz)
        end = datetime.combine(today, c, tz) if c > o else midnight + timedelta(days=1)
        out.append((start, end))
    for open_t, close_t in yesterday_windows:
        o, c = _as_time(open_t), _as_time(close_t)
        if o and c and c <= o and c > time(0):
            out.append((midnight, datetime.combine(today, c, tz)))
    return sorted(out)


def build_slots(now_local, intervals, lead_minutes, max_hours, slot_minutes):
    """Slot starts aligned to `slot_minutes`, from now + lead to now + max_hours, each fitting inside
    an open interval. Aware datetimes in the branch zone."""
    step = timedelta(minutes=slot_minutes)
    earliest = now_local + timedelta(minutes=lead_minutes)
    latest = now_local + timedelta(hours=max_hours)
    out = []
    for start, end in intervals:
        t = max(start, earliest)
        day_start = datetime.combine(t.date(), time(0), t.tzinfo)
        minutes = (t - day_start).total_seconds() / 60
        aligned = int(-(-minutes // slot_minutes)) * slot_minutes
        t = day_start + timedelta(minutes=aligned)
        while t + step <= end and t <= latest:
            if t not in out:
                out.append(t)
            t += step
    return sorted(out)


def open_state(now_local, intervals):
    open_now = any(start <= now_local < end for start, end in intervals)
    later = [start for start, _end in intervals if start > now_local]
    return open_now, (min(later) if later else None)


# ---------------------------------------------------------------------------
# Time zones (branch zone for guests, system zone for stored Datetimes)
# ---------------------------------------------------------------------------

def _zone(name):
    return ZoneInfo(name)


def _branch_zone(branch):
    tz = frappe.db.get_value("URY Branch Operating Schedule", {"branch": branch, "enabled": 1}, "timezone")
    try:
        return _zone(tz or DEFAULT_TZ)
    except Exception:
        return _zone(DEFAULT_TZ)


def _system_zone():
    from frappe.utils import get_system_timezone

    return _zone(get_system_timezone())


def _now_local(zone):
    return datetime.now(zone)


def _to_system(aware):
    return aware.astimezone(_system_zone()).replace(tzinfo=None)


def _iso_in(naive_system, zone):
    if not naive_system:
        return None
    return get_datetime(naive_system).replace(tzinfo=_system_zone()).astimezone(zone).isoformat()


def _branch_intervals(branch, now_local):
    schedule = frappe.db.get_value("URY Branch Operating Schedule", {"branch": branch, "enabled": 1}, "name")
    if not schedule:
        return []

    def windows(day):
        exception = frappe.db.get_value(
            "URY Branch Operating Exception", {"branch": branch, "exception_date": day},
            ["is_closed", "open_time", "close_time"], as_dict=True,
        )
        if exception and exception.is_closed:
            return []
        if exception and exception.open_time and exception.close_time:
            return [(exception.open_time, exception.close_time)]
        rows = frappe.get_all(
            "URY Branch Service Window",
            filters={"parent": schedule, "parenttype": "URY Branch Operating Schedule", "parentfield": day.strftime("%A").lower()},
            fields=["open_time", "close_time", "enabled"],
            order_by="idx asc",
        )
        return [(r.open_time, r.close_time) for r in rows if cint(r.enabled)]

    today = now_local.date()
    return intervals_for_day(today, windows(today), windows(today - timedelta(days=1)), now_local.tzinfo)


# ---------------------------------------------------------------------------
# Session / profile
# ---------------------------------------------------------------------------

def _online_session(session_token):
    """Every guest function starts here (AC-O2): only an Online session of an enabled profile."""
    session = _resolve_session(session_token)
    if session.source != "Online":
        frappe.throw(_("Not permitted"), frappe.PermissionError)
    profile = frappe.get_doc("URY Self Ordering Profile", session.ordering_profile)
    if not profile.enabled or not profile.get("enable_online_ordering"):
        frappe.throw(_("Online ordering is currently unavailable"), frappe.ValidationError)
    return session, profile


def _type_enabled(profile, order_type):
    if order_type == "Take Away":
        return bool(profile.get("online_pickup_enabled"))
    if order_type == "Delivery":
        return bool(profile.get("online_delivery_enabled")) and bool(profile.get("delivery_fee_item"))
    return False


def _require_type(profile, order_type):
    if order_type not in ORDER_TYPES or not _type_enabled(profile, order_type):
        frappe.throw(_("This order type is not available"), frappe.ValidationError)


def _slot_minutes(profile):
    minutes = cint(profile.get("slot_minutes")) or 15
    return minutes if minutes in (10, 15, 20, 30) else 15


def _capacity(profile, order_type):
    # Pending orders keep counting until they expire (accept timeout, default 15 min): freeing an unpaid
    # Pending slot earlier would overbook it when staff accept that order late (spec 19 H3, documented).
    return cint(profile.get("delivery_slot_capacity" if order_type == "Delivery" else "pickup_slot_capacity"))


def _slot_filters(branch, order_type, slot_system, slot_minutes):
    # Range, not equality: an accepted order's promised time moves to max(slot, now + prep) and must
    # still count against the slot it lands in.
    end = slot_system + timedelta(minutes=slot_minutes) - timedelta(seconds=1)
    return {
        "branch": branch,
        "custom_order_source": "Online",
        "order_type": order_type,
        "custom_online_status": ["in", list(OPEN_STATUSES)],
        "docstatus": ["<", 2],
        "custom_promised_time": ["between", [str(slot_system), str(end)]],
    }


def _slots(profile):
    zone = _branch_zone(profile.branch)
    now_local = _now_local(zone)
    intervals = _branch_intervals(profile.branch, now_local)
    starts = build_slots(
        now_local, intervals,
        cint(profile.get("min_lead_minutes")),
        min(cint(profile.get("max_hours_ahead")) or 3, 3),
        _slot_minutes(profile),
    )
    return zone, now_local, intervals, starts


# ---------------------------------------------------------------------------
# Guest endpoints
# ---------------------------------------------------------------------------

def _price_list(profile, order_type):
    """Display-only price list (the quote is authoritative): same choice as ury_order.get_menu_name,
    from the profile's branch instead of the session user's."""
    restaurant = frappe.db.get_value("URY Restaurant", {"branch": profile.branch}, "name")
    menu = None
    if frappe.db.get_value("URY Restaurant", restaurant, "order_type_wise_menu"):
        menu = frappe.db.get_value("Order Type Menu", {"parent": restaurant, "order_type": order_type}, "menu")
    menu = menu or frappe.db.get_value("URY Restaurant", restaurant, "active_menu")
    return frappe.db.get_value("Price List", {"restaurant_menu": menu, "enabled": 1}, "name")


@frappe.whitelist(**_GUEST)
def get_online_config(session):
    _throttle_session("online_config", session, 60, 60)
    session, profile = _online_session(session)
    with _elevated():
        zone = _branch_zone(profile.branch)
        now_local = _now_local(zone)
        open_now, next_open = open_state(now_local, _branch_intervals(profile.branch, now_local))
        delivery_on = _type_enabled(profile, "Delivery")
        fee = None
        if delivery_on:
            fee = frappe.db.get_value(
                "Item Price",
                {"item_code": profile.delivery_fee_item, "price_list": _price_list(profile, "Delivery")},
                "price_list_rate",
            )
        currency = frappe.db.get_value("POS Profile", profile.pos_profile, "currency")
        branch_label = frappe.db.get_value("URY Restaurant", {"branch": profile.branch}, "name") or profile.restaurant
    return {
        "branch_label": branch_label,
        "currency": currency,
        "pickup_enabled": _type_enabled(profile, "Take Away"),
        "delivery_enabled": delivery_on,
        "delivery_min_order": flt(profile.get("delivery_min_order")),
        "delivery_fee": flt(fee) if fee is not None else None,
        "pay_at_pickup": bool(profile.get("online_pay_at_pickup")),
        "pay_on_delivery": bool(profile.get("online_pay_on_delivery")),
        "online_payment_enabled": online_payment_ready(profile),
        "consent_text": profile.get("online_consent_text") or "",
        "consent_version": profile.get("online_consent_version") or "",
        "privacy_policy_url": profile.get("privacy_policy_url") or "",
        "open_now": open_now,
        "next_open": next_open.isoformat() if next_open else None,
    }


@frappe.whitelist(**_GUEST)
def get_online_slots(session, order_type):
    _throttle_session("online_slots", session, 30, 60)
    session, profile = _online_session(session)
    _require_type(profile, order_type)
    with _elevated():
        zone, _now, _intervals, starts = _slots(profile)
        capacity = _capacity(profile, order_type)
        minutes = _slot_minutes(profile)
        out = []
        for start in starts:
            used = frappe.db.count("POS Invoice", _slot_filters(profile.branch, order_type, _to_system(start), minutes))
            out.append({"start": start.isoformat(), "label": start.strftime("%I:%M %p").lstrip("0"), "available": used < capacity})
    first = next((row for row in out if row["available"]), None)
    if first:
        first["asap"] = True
    return out


def _parse_fulfilment(profile, fulfilment, with_contact):
    if isinstance(fulfilment, str):
        fulfilment = frappe.parse_json(fulfilment)
    if not isinstance(fulfilment, dict):
        frappe.throw(_("Choose pickup or delivery"), frappe.ValidationError)
    order_type = fulfilment.get("order_type")
    _require_type(profile, order_type)
    out = frappe._dict(order_type=order_type, slot=fulfilment.get("slot"))
    if with_contact:
        out.name = clean_text(fulfilment.get("name"), 80, required=True, label=_("Name"))
        out.phone = normalize_phone(fulfilment.get("phone"))
        if not out.phone:
            frappe.throw(_("Enter a 10-digit phone number"), frappe.ValidationError)
    if order_type == "Delivery":
        address = fulfilment.get("address")
        if not isinstance(address, dict):
            frappe.throw(_("Enter the delivery address"), frappe.ValidationError)
        out.line1 = clean_text(address.get("line1"), 120, required=True, label=_("Street address"))
        out.unit = clean_text(address.get("unit"), 20, label=_("Unit"))
        out.city = clean_text(address.get("city"), 60, required=True, label=_("City"))
        out.instructions = clean_text(address.get("instructions"), 200, label=_("Delivery instructions"))
        fsa = postal_fsa(address.get("postal_code"))
        if not fsa:
            frappe.throw(_("Enter a valid Canadian postal code"), frappe.ValidationError)
        if fsa not in parse_fsas(profile.get("delivery_fsas")):
            frappe.throw(_("Sorry, we don't deliver to that postal code"), frappe.ValidationError)
        code = address.get("postal_code").strip().upper().replace(" ", "")
        out.postal_code = f"{code[:3]} {code[3:]}"
    return out


def _add_fee_and_check_minimum(invoice, profile, order_type):
    """Delivery: the subtotal before the fee must reach the minimum; the fee is a normal Item priced
    server-side, so the tax template taxes it (B-14)."""
    if order_type != "Delivery":
        return
    subtotal = sum(flt(row.get("rate")) * flt(row.get("qty")) for row in invoice.items)
    if flt(subtotal, 2) < flt(profile.get("delivery_min_order"), 2):
        frappe.throw(_("The minimum order for delivery is {0}").format(flt(profile.get("delivery_min_order"), 2)), frappe.ValidationError)
    fee_item = profile.delivery_fee_item
    menu = menu_name_for_branch(order_type, invoice.branch)  # VEYQON: L5 -- the order type's own menu
    for row in price_items_for_invoice(
        [{"item": fee_item, "item_name": fee_item, "qty": 1, "comment": ""}],
        invoice.selling_price_list, profile.pos_profile, invoice.branch, menu,
    ):
        invoice.append("items", row)


@frappe.whitelist(**_GUEST)
def quote_online_order(session, items, fulfilment):
    """Server-side totals for the review screen. AP-14: everything runs inside a savepoint that is
    always rolled back, and nothing calls insert / save; the guest gets numbers only."""
    _throttle_session("online_quote", session, 20, 600)
    session, profile = _online_session(session)
    ful = _parse_fulfilment(profile, fulfilment, with_contact=False)
    clean = _clean_items(profile, items, ful.order_type)  # VEYQON: L5 -- validated on the order type's menu
    with _elevated():
        frappe.db.savepoint(_QUOTE_SAVEPOINT)
        try:
            _ensure_admin_branch_mapping(profile.branch)
            invoice, _name = _resolve_or_create_pos_invoice(
                table=None, invoiceNo=None, order_type=ful.order_type, is_payment=None,
                check_permission=False, override_branch=profile.branch,
            )
            invoice.order_type = ful.order_type
            invoice.customer = profile.default_customer
            invoice.pos_profile = profile.pos_profile
            menu = menu_name_for_branch(ful.order_type, invoice.branch)
            for row in price_items_for_invoice(clean, invoice.selling_price_list, profile.pos_profile, invoice.branch, menu):
                invoice.append("items", row)
            _add_fee_and_check_minimum(invoice, profile, ful.order_type)
            invoice.set_missing_values(for_validate=True)
            invoice.calculate_taxes_and_totals()
            result = {
                "items": [
                    {"item_name": row.item_name, "qty": row.qty, "rate": flt(row.rate), "amount": flt(row.amount)}
                    for row in invoice.items
                ],
                "net_total": flt(invoice.net_total),
                "taxes": [{"description": row.description, "amount": flt(row.tax_amount)} for row in (invoice.get("taxes") or [])],
                "grand_total": flt(invoice.grand_total),
                "rounded_total": flt(invoice.rounded_total or invoice.grand_total),
                "currency": invoice.currency,
            }
        finally:
            frappe.db.rollback(save_point=_QUOTE_SAVEPOINT)
    return result


def _check_payment(profile, payment, order_type):
    ok = (
        (payment == "counter" and order_type == "Take Away" and profile.get("online_pay_at_pickup"))
        or (payment == "delivery" and order_type == "Delivery" and profile.get("online_pay_on_delivery"))
        or (payment == "online" and online_payment_ready(profile))
    )
    if not ok:
        frappe.throw(_("This payment option is not available"), frappe.ValidationError)


def _existing_order(invoice_name, request_id, zone):
    """G-4: the same request_id returns the placed order; any other request is refused."""
    invoice = frappe.get_doc("POS Invoice", invoice_name)
    if invoice.get("custom_online_request_id") != request_id:
        frappe.throw(_("This order was already placed"), frappe.ValidationError)
    return _placed_response(invoice, zone)


def _placed_response(invoice, zone):
    out = _sanitize_invoice_for_customer(invoice)
    out["online_status"] = invoice.get("custom_online_status")
    out["promised_time"] = _iso_in(invoice.get("custom_promised_time"), zone)
    return out


@frappe.whitelist(**_GUEST)
def place_online_order(session, items, fulfilment, payment, marketing_consent=False, request_id=None):
    session_token = session
    _throttle_session("online_place", session_token, 3, 600)
    _throttle("online_place_ip", getattr(frappe.local, "request_ip", None), *PLACE_PER_IP_LIMIT)
    session, profile = _online_session(session_token)

    with _elevated():
        zone, now_local, intervals, starts = _slots(profile)
    open_now, next_open = open_state(now_local, intervals)
    if not open_now and not next_open:
        frappe.throw(_("Online ordering is closed for today"), frappe.ValidationError)

    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        frappe.throw(_("Invalid request"), frappe.ValidationError)
    if session.invoice:
        with _elevated():
            return _existing_order(session.invoice, request_id, zone)

    ful = _parse_fulfilment(profile, fulfilment, with_contact=True)
    clean = _clean_items(profile, items, ful.order_type)  # VEYQON: L5
    _check_payment(profile, payment, ful.order_type)

    try:
        slot = datetime.fromisoformat(str(ful.slot))
    except (TypeError, ValueError):
        slot = None
    if not slot or slot.tzinfo is None or slot not in starts:
        frappe.throw(_("That time is no longer available, please pick another"), frappe.ValidationError)
    slot = next(s for s in starts if s == slot)
    slot_system = _to_system(slot)
    minutes = _slot_minutes(profile)

    with _elevated():
        # AC-O5: serialise placements per branch (VEYQON: M8 -- two profiles share the branch's slots),
        # then re-count with locking reads (latest committed rows).
        frappe.db.get_value("Branch", profile.branch, "name", for_update=True)
        placed = frappe.db.get_value("URY Ordering Session", session.name, "invoice", for_update=True)
        if placed:
            return _existing_order(placed, request_id, zone)
        used = frappe.db.get_values("POS Invoice", _slot_filters(profile.branch, ful.order_type, slot_system, minutes), "name", for_update=True)
        if len(used or []) >= _capacity(profile, ful.order_type):
            frappe.throw(_("That time just filled up, please pick another"), frappe.ValidationError)
        open_for_phone = frappe.db.get_values(
            "POS Invoice",
            {
                "branch": profile.branch, "custom_order_source": "Online", "custom_guest_phone": ful.phone,
                "custom_online_status": ["in", list(OPEN_STATUSES)], "docstatus": ["<", 2],
            },
            "name",
            for_update=True,
        )
        if len(open_for_phone or []) >= MAX_OPEN_PER_PHONE:
            frappe.throw(_("You already have {0} open orders here. Please wait for them first.").format(MAX_OPEN_PER_PHONE), frappe.ValidationError)
        placed_today = frappe.db.get_values(
            "POS Invoice",
            {
                "branch": profile.branch, "custom_order_source": "Online", "custom_guest_phone": ful.phone,
                "creation": [">=", now_datetime() - timedelta(days=1)],
            },
            "name",
            for_update=True,
        )
        if len(placed_today or []) >= MAX_DAILY_PER_PHONE:
            frappe.throw(_("This phone number has reached today's online order limit here. Please call the restaurant."), frappe.ValidationError)

    def before_save(invoice):
        invoice.order_type = ful.order_type
        invoice.custom_order_source = "Online"
        invoice.custom_online_status = "Pending"
        invoice.custom_promised_time = slot_system
        invoice.custom_guest_name = ful.name
        invoice.custom_guest_phone = ful.phone
        invoice.custom_online_request_id = request_id
        if ful.order_type == "Delivery":
            invoice.custom_delivery_address = ", ".join(p for p in (ful.line1, ful.unit, ful.city) if p)
            invoice.custom_delivery_postal_code = ful.postal_code
            invoice.custom_delivery_instructions = ful.instructions
        _add_fee_and_check_minimum(invoice, profile, ful.order_type)

    invoice = _place_items(session, profile, clean, ful.order_type, fire_kot=False, before_save=before_save)

    if frappe.parse_json(marketing_consent) is True:
        _request_consent(profile, ful.phone)

    return _placed_response(invoice, zone)


def _request_consent(profile, phone):
    """VEYQON: H1 -- the checkout box is a request, stored "Pending confirmation"; it becomes Express
    only on a YES reply to one of our texts or when staff capture it in person. Nothing is sent to ask.
    No wording or version on the profile: nothing the guest could have agreed to, so nothing is stored."""
    text, version = profile.get("online_consent_text"), profile.get("online_consent_version")
    if not text or not version:
        return
    try:
        from ury.ury.api.sms import PENDING, record_consent  # C-1 (chunk S)
    except ImportError as e:
        frappe.log_error(f"Online order consent not recorded (SMS module missing): {e}", "Online Ordering")
        return
    record_consent(
        phone, frappe.db.get_value("Branch", profile.branch, "company"), PENDING, "Online Order", text, version,
        branch=profile.branch, captured_by="Guest",
    )


def online_status_fields(invoice_name):
    """For self_ordering.get_order_status on an Online session. Run elevated."""
    row = frappe.db.get_value(
        "POS Invoice", invoice_name, ["branch", "custom_online_status", "custom_promised_time", "custom_prep_minutes"], as_dict=True,
    )
    if not row:
        return {}
    return {
        # the guest keeps seeing "waiting for the restaurant" while staff sort it out
        "online_status": "Pending" if row.custom_online_status == NEEDS_STAFF else row.custom_online_status,
        "promised_time": _iso_in(row.custom_promised_time, _branch_zone(row.branch)),
        "prep_minutes": cint(row.custom_prep_minutes) or None,
    }


# ---------------------------------------------------------------------------
# Staff endpoints
# ---------------------------------------------------------------------------

def _staff_invoice(invoice, action=None):
    from ury.ury_pos.api import assert_billing_user, assert_user_branch

    if not isinstance(invoice, str) or not invoice or not frappe.db.exists("POS Invoice", invoice):
        frappe.throw(_("Not permitted"), frappe.PermissionError)
    frappe.has_permission("POS Invoice", "write", doc=invoice, throw=True)
    # VEYQON: H2 -- the state check is the lock: accept / reject / expire on one order run one at a
    # time, and each acts on the status and docstatus this locking read returned.
    state = _locked_state(invoice)
    doc = frappe.get_doc("POS Invoice", invoice)
    assert_user_branch(doc.branch)
    assert_billing_user(doc.pos_profile)
    if state.custom_order_source != "Online" or state.docstatus != 0:
        frappe.throw(_("This is not an open online order"), frappe.ValidationError)
    if action and state.custom_online_status not in _TRANSITIONS[action]:
        frappe.throw(_("This order is {0}; that action is not allowed now").format(state.custom_online_status), frappe.ValidationError)
    return doc


def _locked_state(invoice):
    return frappe.db.get_value(
        "POS Invoice", invoice, ["docstatus", "custom_online_status", "custom_order_source"], as_dict=True, for_update=True,
    ) or frappe._dict()


def _last4(phone):
    digits = re.sub(r"\D", "", phone or "")
    return digits[-4:] if digits else ""


def _paid_amounts(names):
    if not names:
        return {}
    out = {}
    for r in frappe.get_all(
        "Payment Request",
        filters={"reference_doctype": "POS Invoice", "reference_name": ["in", names], "docstatus": 1, "status": "Paid"},
        fields=["reference_name", "grand_total"],
    ):
        out[r.reference_name] = flt(out.get(r.reference_name, 0) + flt(r.grand_total), 2)
    return out


def _accept_by(creation, session_name):
    profile = frappe.db.get_value("URY Ordering Session", session_name, "ordering_profile") if session_name else None
    minutes = cint(frappe.db.get_value("URY Self Ordering Profile", profile, "online_accept_timeout_minutes")) if profile else 0
    return get_datetime(creation) + timedelta(minutes=minutes or 15)


@frappe.whitelist(methods=["POST"])
def list_online_orders(branch):
    from ury.ury_pos.api import assert_user_branch

    if not isinstance(branch, str) or not branch:
        frappe.throw(_("Branch is required"), frappe.ValidationError)
    assert_user_branch(branch)
    frappe.has_permission("POS Invoice", "read", throw=True)
    rows = frappe.get_all(
        "POS Invoice",
        filters={"branch": branch, "custom_order_source": "Online", "docstatus": 0, "custom_online_status": ["in", list(OPEN_STATUSES)]},
        fields=[
            "name", "order_type", "custom_online_status", "custom_promised_time", "custom_guest_name", "custom_guest_phone",
            "grand_total", "currency", "custom_delivery_address", "custom_delivery_postal_code", "creation", "custom_ordering_session",
        ],
        order_by="custom_promised_time asc",
        limit_page_length=200,
    )
    names = [r.name for r in rows]
    counts = {}
    for item in frappe.get_all("POS Invoice Item", filters={"parent": ["in", names or [""]], "parenttype": "POS Invoice"}, fields=["parent", "qty"]):
        counts[item.parent] = counts.get(item.parent, 0) + flt(item.qty)
    paid = _paid_amounts(names)
    return [
        {
            "invoice": r.name,
            "order_type": r.order_type,
            "online_status": r.custom_online_status,
            "promised_time": str(r.custom_promised_time) if r.custom_promised_time else None,
            "guest_name": r.custom_guest_name,
            "guest_phone_last4": _last4(r.custom_guest_phone),
            "item_count": counts.get(r.name, 0),
            "grand_total": flt(r.grand_total),
            "currency": r.currency,
            "paid_online": paid.get(r.name, 0),
            "address": ", ".join(p for p in (r.custom_delivery_address, r.custom_delivery_postal_code) if p) if r.order_type == "Delivery" else None,
            "created": str(r.creation),
            "accept_by": str(_accept_by(r.creation, r.custom_ordering_session)) if r.custom_online_status == "Pending" else None,
        }
        for r in rows
    ]


@frappe.whitelist(methods=["POST"])
def get_online_order(invoice):
    doc = _staff_invoice(invoice)
    return {
        "invoice": doc.name,
        "order_type": doc.order_type,
        "online_status": doc.get("custom_online_status"),
        "promised_time": str(doc.get("custom_promised_time") or "") or None,
        "prep_minutes": cint(doc.get("custom_prep_minutes")) or None,
        "guest_name": doc.get("custom_guest_name"),
        "guest_phone": doc.get("custom_guest_phone"),
        "address": doc.get("custom_delivery_address"),
        "postal_code": doc.get("custom_delivery_postal_code"),
        "instructions": doc.get("custom_delivery_instructions"),
        "items": [{"item_name": r.item_name, "qty": flt(r.qty), "comment": r.get("comment"), "amount": flt(r.amount)} for r in doc.items],
        "grand_total": flt(doc.grand_total),
        "currency": doc.currency,
        "paid_online": _paid_amounts([doc.name]).get(doc.name, 0),
    }


@frappe.whitelist(methods=["POST"])
def accept_online_order(invoice, prep_minutes):
    from ury.ury.api.ury_kot_generate import kot_execute

    doc = _staff_invoice(invoice, "accept")
    try:
        prep = int(str(prep_minutes))
    except (TypeError, ValueError):
        prep = 0
    if not 1 <= prep <= 180:
        frappe.throw(_("Prep time must be 1 to 180 minutes"), frappe.ValidationError)
    promised = max(get_datetime(doc.get("custom_promised_time") or now_datetime()), now_datetime() + timedelta(minutes=prep))
    # update_modified=False: a guest's open Payment Request stays reusable (it is keyed on `modified`).
    frappe.db.set_value(
        "POS Invoice", doc.name,
        {"custom_online_status": "Accepted", "custom_prep_minutes": prep, "custom_promised_time": promised},
        update_modified=False,
    )
    qty_by_item, name_by_item = {}, {}
    for row in doc.items:
        qty_by_item[row.item_code] = qty_by_item.get(row.item_code, 0) + row.qty
        name_by_item[row.item_code] = row.item_name
    current = [{"item_code": c, "item_name": name_by_item[c], "qty": q, "comments": ""} for c, q in qty_by_item.items()]
    try:
        kot_execute(doc.name, doc.customer, None, current, [], None)
    except Exception as e:
        # AC-O9: the whole accept rolls back and the order stays Pending.
        frappe.log_error(f"Online order KOT creation failed: {e}", "KOT Error")
        frappe.throw(_("Failed to create the kitchen ticket: {0}").format(str(e)))
    return {"online_status": "Accepted", "promised_time": str(promised), "prep_minutes": prep}


def _queue_sms(kind, doc):
    phone = doc.get("custom_guest_phone")
    if not phone:
        return
    try:
        from ury.ury.api.sms import queue_transactional  # C-1 (chunk S)
    except ImportError as e:
        frappe.log_error(f"Online order SMS not queued (SMS module missing): {e}", "Online Ordering")
        return
    queue_transactional(kind, phone, doc.branch, "POS Invoice", doc.name, {"order": doc.name, "branch": doc.branch})


def _close_online(doc, status, reason):
    """Reject / expire: cancel the draft, then set the final status (the on_submit hook of C-4 marks it
    Completed during the cancel's submit). Runs under the invoice lock. Returns {refund_needed, amount}."""
    from ury.ury.doctype.ury_order.ury_order import cancel_order_checked, release_order_reservations

    paid_pr = _paid_request(doc.name)
    amount = flt(frappe.db.get_value("Payment Request", paid_pr, "grand_total"), 2) if paid_pr else 0
    if paid_pr:
        _mismatch(f"Online order {doc.name} {status.lower()} after Payment Request {paid_pr} was paid ({amount}); refund needed")
        # guard_paid_online refuses the cancel's submit unless the paid mode carries the paid amount.
        mode = frappe.db.get_value("Payment Request", paid_pr, "mode_of_payment")
        for row in doc.payments:
            row.amount = amount if row.mode_of_payment == mode else 0
        if mode and not any(row.mode_of_payment == mode for row in doc.payments):
            doc.append("payments", {"mode_of_payment": mode, "amount": amount})
        doc.save(ignore_permissions=True)
    # VEYQON: H2 -- locking read: a KOT committed by a concurrent accept is seen.
    if frappe.db.get_value("URY KOT", {"invoice": doc.name}, "name", for_update=True):
        # VEYQON: M5 -- the caller checked branch and rights (_staff_invoice / scheduler); not getBranch().
        cancel_order_checked(frappe.get_doc("POS Invoice", doc.name), reason)
    else:
        # Never fired to the kitchen: no cancel KOT (cancel_order would print one).
        release_order_reservations(doc.name, reason=f"Order cancelled: {reason}")
        fresh = frappe.get_doc("POS Invoice", doc.name)
        fresh.flags.ignore_mandatory = True
        fresh.submit()
        fresh.cancel()
        fresh.db_set("cancel_reason", reason)
    frappe.db.set_value("POS Invoice", doc.name, "custom_online_status", status, update_modified=False)
    if status == "Rejected":
        _queue_sms("Order Rejected", doc)  # VEYQON: H3 -- staff Reject only; an expiry never texts
    return {"refund_needed": bool(paid_pr), "amount": amount}


@frappe.whitelist(methods=["POST"])
def reject_online_order(invoice, reason):
    doc = _staff_invoice(invoice, "reject")
    reason = clean_text(reason, 140, required=True, label=_("Reason"))
    if len(reason) < 3:
        frappe.throw(_("Give a reason of at least 3 characters"), frappe.ValidationError)
    result = _close_online(doc, "Rejected", reason)
    return {"online_status": "Rejected", **result}


@frappe.whitelist(methods=["POST"])
def mark_online_order_ready(invoice):
    doc = _staff_invoice(invoice, "ready")
    frappe.db.set_value("POS Invoice", doc.name, "custom_online_status", "Ready", update_modified=False)
    _queue_sms("Order Ready", doc)
    return {"online_status": "Ready"}


@frappe.whitelist(methods=["POST"])
def mark_out_for_delivery(invoice):
    doc = _staff_invoice(invoice, "out_for_delivery")
    if doc.order_type != "Delivery":
        frappe.throw(_("Only delivery orders go out for delivery"), frappe.ValidationError)
    frappe.db.set_value("POS Invoice", doc.name, "custom_online_status", "Out for Delivery", update_modified=False)
    return {"online_status": "Out for Delivery"}


# ---------------------------------------------------------------------------
# Scheduled jobs (C-3: chunk S wires them in hooks.py)
# ---------------------------------------------------------------------------

def expire_pending_online_orders():
    """Every minute: Pending past the profile's accept timeout -> Expired (draft cancelled, slot freed).
    VEYQON: H2 / M3 / M4 -- acts only on the status read under the lock (an order Accepted meanwhile is
    left alone); a paid order is never cancelled here but marked Needs Staff with one alert; a failure
    marks the order Needs Staff, logs once and is not retried."""
    rows = frappe.get_all(
        "POS Invoice",
        filters={"custom_order_source": "Online", "custom_online_status": "Pending", "docstatus": 0},
        fields=["name", "creation", "custom_ordering_session"],
        limit_page_length=500,
    )
    now = now_datetime()
    for row in rows:
        if _accept_by(row.creation, row.custom_ordering_session) > now:
            continue
        try:
            state = _locked_state(row.name)
            if state.docstatus != 0 or state.custom_online_status != "Pending":
                frappe.db.rollback()
                continue
            paid_pr = _paid_request(row.name)
            if paid_pr:
                _mismatch(f"Online order {row.name} was paid ({paid_pr}) but not accepted in time; accept or reject it")
                _set_needs_staff(row.name)
                frappe.db.commit()
                continue
            _close_online(frappe.get_doc("POS Invoice", row.name), "Expired", "Not accepted in time")
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(frappe.get_traceback(), f"Online order expiry failed: {row.name}")
            try:
                _set_needs_staff(row.name)
                frappe.db.commit()
            except Exception:
                frappe.db.rollback()


def _set_needs_staff(invoice_name):
    frappe.db.set_value("POS Invoice", invoice_name, "custom_online_status", NEEDS_STAFF, update_modified=False)


PII_FIELDS = (
    "custom_guest_name", "custom_guest_phone", "mobile_number",
    "custom_delivery_address", "custom_delivery_postal_code", "custom_delivery_instructions",
)


def scrub_online_order_pii():
    """Daily (OD-22): blank guest PII on Online invoices older than 90 days, any docstatus."""
    cutoff = now_datetime() - timedelta(days=PII_RETENTION_DAYS)
    names = frappe.get_all(
        "POS Invoice",
        filters={"custom_order_source": "Online", "creation": ["<", cutoff]},
        or_filters={field: ["is", "set"] for field in PII_FIELDS},
        pluck="name",
        limit_page_length=5000,
    )
    for name in names:
        frappe.db.set_value("POS Invoice", name, {field: "" for field in PII_FIELDS}, update_modified=False)
    if names:
        frappe.db.commit()
    return len(names)
