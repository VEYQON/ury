# Copyright (c) 2026, VEYQON and contributors
# See license.txt
#
# VEYQON: spec 19 S3.5 (chunk O) -- online ordering. Mock-style unit tests (like
# test_veyqon_selforder_safety.py). Bench-only criteria (AC-O5 two processes, AC-O8 totals equal the
# saved invoice, AC-O18 Customer count) are listed in the chunk report as bench checks.

import base64
import inspect
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ury.ury.api import online_ordering as oo
from ury.ury.api import self_ordering as so

OO = "ury.ury.api.online_ordering"
SO = "ury.ury.api.self_ordering"
TZ = timezone(timedelta(hours=-5))
GUEST_FNS = ("get_online_config", "get_online_slots", "quote_online_order", "place_online_order")
STAFF_FNS = (
    "list_online_orders", "get_online_order", "accept_online_order", "reject_online_order",
    "mark_online_order_ready", "mark_out_for_delivery",
)


def _decorators(fn):
    src = inspect.getsource(inspect.unwrap(fn)).splitlines()
    return [line.split("  #")[0].strip() for line in src if line.strip().startswith("@")]


class _FakeCache:
    def __init__(self):
        self.store = {}

    def make_key(self, key):
        return key

    def get(self, key):
        return self.store.get(key)

    def incrby(self, key, amount):
        self.store[key] = self.store.get(key, 0) + amount
        return self.store[key]

    def expire(self, key, seconds):
        pass


def _profile(**kw):
    p = MagicMock()
    values = dict(
        name="P1", branch="B1", enabled=1, enable_online_ordering=1, online_pickup_enabled=1,
        online_delivery_enabled=1, delivery_fee_item="DELIVERY", delivery_min_order=20, delivery_fsas="M5V, m4w",
        online_pay_at_pickup=1, online_pay_on_delivery=0, slot_minutes=15, pickup_slot_capacity=6,
        delivery_slot_capacity=3, min_lead_minutes=20, max_hours_ahead=3, online_accept_timeout_minutes=15,
        online_consent_text="Text me offers", online_consent_version="v1", pos_profile="POS-1",
        default_customer="Walk-in", restaurant="R1", enable_customer_payment=0, enable_payment_link=0,
    )
    values.update(kw)
    for k, v in values.items():
        setattr(p, k, v)
    p.get.side_effect = lambda k, d=None: values.get(k, d)
    return p


def _session(source="Online", invoice=None):
    s = MagicMock(source=source, invoice=invoice, ordering_profile="P1", table=None)
    s.name = "SESS-1"
    return s


class _Base(FrappeTestCase):
    def setUp(self):
        self.cache = _FakeCache()
        for p in (
            patch(f"{SO}.frappe.cache", self.cache, create=True),
            patch.object(frappe.local, "request", object(), create=True),
            patch.object(frappe.local, "request_ip", "10.0.0.1", create=True),
            patch(f"{OO}.frappe.set_user", create=True),
            patch(f"{OO}.frappe.session", SimpleNamespace(user="Guest"), create=True),
        ):
            p.start()
            self.addCleanup(p.stop)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

class TestPureHelpers(FrappeTestCase):
    def test_phone_vectors_match_ac_s1(self):
        for raw in ("(416) 555-0199", "416-555-0199", "+1 416 555 0199", "14165550199"):
            self.assertEqual(oo.normalize_phone(raw), "+14165550199", raw)
        for bad in ("555-0199", "+44 20 7946 0958", "", None, "abc4165550199", "416555019912345", "+1 416 555 01+99",
                    "+1 876 555 0199", "900-555-0199", "411-555-0199"):  # VEYQON: H3 -- Canada / US only
            self.assertIsNone(oo.normalize_phone(bad), bad)
        from ury.ury.api import phone

        self.assertIs(oo.normalize_phone, phone.normalize_phone)

    def test_postal_and_fsa(self):
        self.assertEqual(oo.postal_fsa("m5v 3l9"), "M5V")
        self.assertEqual(oo.postal_fsa("M5V3L9"), "M5V")
        for bad in ("D5V 3L9", "M5V 3L", "12345", "", None, "M5V-3L9"):
            self.assertIsNone(oo.postal_fsa(bad), bad)
        self.assertEqual(oo.parse_fsas("M5V, m4w\nK1A"), {"M5V", "M4W", "K1A"})

    def test_clean_text_strips_controls_and_caps(self):
        self.assertEqual(oo.clean_text(" Ann\x00\x1b  Lee ", 80), "Ann Lee")
        with self.assertRaises(frappe.ValidationError):
            oo.clean_text("x" * 81, 80)
        with self.assertRaises(frappe.ValidationError):
            oo.clean_text("\x00 ", 80, required=True)

    def test_slots_from_lead_to_max_hours_inside_windows(self):
        # AC-O4: 17:03 now, window 11:00-22:00, lead 20, 3 h ahead, 15-min slots.
        today = date(2026, 12, 12)
        now = datetime(2026, 12, 12, 17, 3, tzinfo=TZ)
        intervals = oo.intervals_for_day(today, [("11:00:00", "22:00:00")], [], TZ)
        starts = oo.build_slots(now, intervals, 20, 3, 15)
        self.assertEqual(starts[0], datetime(2026, 12, 12, 17, 30, tzinfo=TZ))
        self.assertEqual(starts[-1], datetime(2026, 12, 12, 20, 0, tzinfo=TZ))
        self.assertTrue(all(s.minute % 15 == 0 for s in starts))

    def test_slots_stop_before_close_and_skip_gaps(self):
        today = date(2026, 12, 12)
        now = datetime(2026, 12, 12, 13, 50, tzinfo=TZ)
        intervals = oo.intervals_for_day(today, [("11:00", "14:30"), ("17:00", "22:00")], [], TZ)
        starts = oo.build_slots(now, intervals, 20, 3, 15)
        self.assertEqual([s.strftime("%H:%M") for s in starts], ["14:15"])  # 17:00 is past now + 3 h

    def test_timedelta_times_and_overnight_windows(self):
        today = date(2026, 12, 12)
        intervals = oo.intervals_for_day(
            today, [(timedelta(hours=20), timedelta(hours=2))], [(timedelta(hours=20), timedelta(hours=1))], TZ,
        )
        self.assertEqual(intervals[0], (datetime(2026, 12, 12, 0, 0, tzinfo=TZ), datetime(2026, 12, 12, 1, 0, tzinfo=TZ)))
        self.assertEqual(intervals[1][1], datetime(2026, 12, 13, 0, 0, tzinfo=TZ))

    def test_open_state(self):
        today = date(2026, 12, 12)
        intervals = oo.intervals_for_day(today, [("11:00", "14:00"), ("17:00", "22:00")], [], TZ)
        self.assertEqual(oo.open_state(datetime(2026, 12, 12, 12, 0, tzinfo=TZ), intervals), (True, intervals[1][0]))
        self.assertEqual(oo.open_state(datetime(2026, 12, 12, 23, 0, tzinfo=TZ), intervals), (False, None))

    def test_closed_exception_day_has_no_slots(self):
        now = datetime(2026, 12, 12, 12, 0, tzinfo=TZ)

        def gv(doctype, filters, field=None, as_dict=False, **k):
            if doctype == "URY Branch Operating Schedule":
                return "SCHED-1"
            if doctype == "URY Branch Operating Exception" and filters["exception_date"] == now.date():
                return frappe._dict(is_closed=1)
            return None

        with patch(f"{OO}.frappe.db.get_value", side_effect=gv), patch(
            f"{OO}.frappe.get_all", return_value=[frappe._dict(open_time="11:00", close_time="22:00", enabled=1)]
        ):
            self.assertEqual(oo._branch_intervals("B1", now), [])

    def test_no_schedule_means_closed(self):
        with patch(f"{OO}.frappe.db.get_value", return_value=None):
            self.assertEqual(oo._branch_intervals("B1", datetime(2026, 12, 12, 12, tzinfo=TZ)), [])


# ---------------------------------------------------------------------------
# Token + session gates
# ---------------------------------------------------------------------------

class TestOnlineToken(FrappeTestCase):
    def _token(self, payload, secret="s3cret"):
        raw = f"{payload}|{so._sign(payload, secret)}"
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    def test_generate_online_token_signs_profile_online(self):
        with patch(f"{SO}.frappe.has_permission", return_value=True), patch(f"{SO}.frappe.get_doc"), \
            patch(f"{SO}._get_profile_secret", return_value="s3cret"):
            token = so.generate_qr_token("P1", kind="ONLINE")
            with self.assertRaises(frappe.ValidationError):
                so.generate_qr_token("P1", kind="EVIL")
        self.assertEqual(token, self._token("P1|ONLINE"))

    def test_verify_online_needs_enable_online_ordering(self):
        token = self._token("P1|ONLINE")
        with patch(f"{SO}._get_profile_secret", return_value="s3cret"), \
            patch(f"{SO}.frappe.get_doc", return_value=_profile()):
            profile, table, source = so._verify_qr_token(token)
        self.assertEqual((table, source), (None, "Online"))
        with patch(f"{SO}._get_profile_secret", return_value="s3cret"), \
            patch(f"{SO}.frappe.get_doc", return_value=_profile(enable_online_ordering=0)), \
            self.assertRaises(frappe.ValidationError):
            so._verify_qr_token(token)

    def test_tampered_online_token_rejected(self):
        token = self._token("P1|ONLINE", secret="other")
        with patch(f"{SO}._get_profile_secret", return_value="s3cret"), self.assertRaises(frappe.PermissionError):
            so._verify_qr_token(token)

    def test_rotate_closes_online_sessions(self):
        doc = MagicMock()
        doc.name = "P1"
        with patch(f"{SO}.frappe.get_doc", return_value=doc), patch(f"{SO}.frappe.generate_hash", return_value="n", create=True), \
            patch(f"{SO}.frappe.db.set_value") as sv:
            so.rotate_qr_signing_secret("P1")
        self.assertIn("Online", sv.call_args[0][1]["source"][1])


class TestSessionGates(_Base):
    def test_guest_functions_are_post_only(self):
        for name in GUEST_FNS:
            self.assertEqual(_decorators(getattr(oo, name)), ["@frappe.whitelist(**_GUEST)"], name)
        for name in STAFF_FNS:
            self.assertEqual(_decorators(getattr(oo, name)), ['@frappe.whitelist(methods=["POST"])'], name)
        for name in ("expire_pending_online_orders", "scrub_online_order_pii", "normalize_phone"):
            self.assertEqual(_decorators(getattr(oo, name)), [], name)

    def test_qr_or_kiosk_session_refused_by_every_online_function(self):
        calls = {
            "get_online_config": ("tok",), "get_online_slots": ("tok", "Take Away"),
            "quote_online_order": ("tok", [], {}), "place_online_order": ("tok", [], {}, "counter", False, "x" * 20),
        }
        for source in ("QR Table", "QR Pickup", "Kiosk", "Table Tablet"):
            for name, args in calls.items():
                self.cache.store.clear()
                with patch(f"{OO}._resolve_session", return_value=_session(source)), self.assertRaises(frappe.PermissionError, msg=(source, name)):
                    getattr(oo, name)(*args)

    def test_online_session_refused_by_add_customer_items(self):
        with patch(f"{SO}._resolve_session", return_value=_session("Online")), self.assertRaises(frappe.PermissionError):
            so.add_customer_items("tok", [{"item": "TEA", "qty": 1}])

    def test_disabled_online_ordering_refused(self):
        with patch(f"{OO}._resolve_session", return_value=_session()), \
            patch(f"{OO}.frappe.get_doc", return_value=_profile(enable_online_ordering=0)), self.assertRaises(frappe.ValidationError):
            oo.get_online_config("tok")

    def test_m3_online_payment_only_after_accept(self):
        for status in ("Pending", "Needs Staff", None):
            invoice = MagicMock(docstatus=0, custom_online_status=status, custom_order_source="Online")
            with patch(f"{SO}.frappe.db.get_value"), patch(f"{SO}.frappe.get_doc", return_value=invoice), \
                self.assertRaises(frappe.ValidationError, msg=status) as ctx:
                so._open_payment_request("INV-1")
            self.assertIn("once the restaurant accepts", str(ctx.exception))
        invoice = MagicMock(docstatus=0, custom_online_status="Accepted", custom_order_source="Online")
        with patch(f"{SO}.frappe.db.get_value"), patch(f"{SO}.frappe.get_doc", return_value=invoice), \
            patch(f"{SO}._paid_request", return_value="PR-1"), self.assertRaises(frappe.ValidationError) as ctx:
            so._open_payment_request("INV-1")
        self.assertIn("already paid", str(ctx.exception))  # past the accept gate

    def test_payment_request_refused_for_rejected_order(self):
        invoice = MagicMock(docstatus=0, custom_online_status="Rejected")
        with patch(f"{SO}.frappe.db.get_value"), patch(f"{SO}.frappe.get_doc", return_value=invoice), \
            self.assertRaises(frappe.ValidationError) as ctx:
            so._open_payment_request("INV-1")
        self.assertIn("not accepted", str(ctx.exception))


# ---------------------------------------------------------------------------
# Quote (AP-14)
# ---------------------------------------------------------------------------

class TestQuoteWritesNothing(_Base):
    def _quote(self, invoice, fulfilment=None, price_rows=None):
        price_rows = price_rows or [{"item_code": "TEA", "rate": 30, "qty": 1}]
        with patch(f"{OO}._resolve_session", return_value=_session()), patch(f"{OO}.frappe.get_doc", return_value=_profile()), \
            patch(f"{OO}._clean_items", return_value=[{"item": "TEA", "qty": 1}]), \
            patch(f"{OO}._ensure_admin_branch_mapping"), \
            patch(f"{OO}._resolve_or_create_pos_invoice", return_value=(invoice, None)), \
            patch(f"{OO}.price_items_for_invoice", return_value=price_rows), \
            patch(f"{OO}.frappe.db.get_value", return_value="MENU"), \
            patch(f"{OO}.frappe.db.savepoint") as sp, patch(f"{OO}.frappe.db.rollback") as rb:
            try:
                return oo.quote_online_order("tok", [{"item": "TEA", "qty": 1}], fulfilment or {"order_type": "Take Away"}), sp, rb
            except Exception as e:  # noqa: BLE001 -- return for assertions
                return e, sp, rb

    def _invoice(self):
        inv = MagicMock(net_total=30, grand_total=33.9, rounded_total=33.9, currency="CAD", branch="B1", selling_price_list="PL")
        rows = []
        inv.items = rows
        inv.append.side_effect = lambda field, row: rows.append(MagicMock(item_name=row["item_code"], qty=row["qty"], rate=row["rate"], amount=row["rate"] * row["qty"], **{"get.side_effect": row.get}))
        inv.get.side_effect = lambda k, d=None: [MagicMock(description="HST 13%", tax_amount=3.9)] if k == "taxes" else d
        return inv

    def test_quote_returns_server_totals_and_never_saves(self):
        inv = self._invoice()
        result, sp, rb = self._quote(inv)
        self.assertEqual(result["grand_total"], 33.9)
        self.assertEqual(result["taxes"], [{"description": "HST 13%", "amount": 3.9}])
        inv.insert.assert_not_called()
        inv.save.assert_not_called()
        inv.submit.assert_not_called()
        inv.set_missing_values.assert_called_once_with(for_validate=True)
        sp.assert_called_once_with(oo._QUOTE_SAVEPOINT)
        rb.assert_called_once_with(save_point=oo._QUOTE_SAVEPOINT)

    def test_quote_rolls_back_on_error(self):
        inv = self._invoice()
        inv.calculate_taxes_and_totals.side_effect = RuntimeError("boom")
        result, _sp, rb = self._quote(inv)
        self.assertIsInstance(result, RuntimeError)
        rb.assert_called_once_with(save_point=oo._QUOTE_SAVEPOINT)

    def test_quote_delivery_below_minimum_refused(self):
        inv = self._invoice()
        result, _sp, rb = self._quote(inv, {"order_type": "Delivery", "address": {"line1": "1 King", "city": "Toronto", "postal_code": "M5V 3L9"}}, [{"item_code": "TEA", "rate": 5, "qty": 1}])
        self.assertIsInstance(result, frappe.ValidationError)
        self.assertIn("minimum", str(result))
        rb.assert_called_once()

    def test_quote_source_has_no_insert_or_save(self):
        src = inspect.getsource(oo.quote_online_order)
        for banned in (".insert(", ".save(", ".submit(", "db.commit"):
            self.assertNotIn(banned, src)


# ---------------------------------------------------------------------------
# Place order
# ---------------------------------------------------------------------------

SLOT = datetime(2026, 12, 12, 18, 0, tzinfo=TZ)
RID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def _ful(**kw):
    f = {"order_type": "Take Away", "slot": SLOT.isoformat(), "name": "Ann Lee", "phone": "416-555-0199"}
    f.update(kw)
    return f


class TestPlaceOnlineOrder(_Base):
    def setUp(self):
        super().setUp()
        self.profile = _profile()
        self.session = _session()
        self.placed = MagicMock()
        self.placed.name = "INV-9"
        self.placed.get.side_effect = lambda k, d=None: {"custom_online_status": "Pending", "custom_promised_time": None}.get(k, d)
        self.locked_counts = {"slot": [], "phone": [], "daily": []}
        for p in (
            patch(f"{OO}._resolve_session", return_value=self.session),
            patch(f"{OO}._slots", return_value=(TZ, SLOT - timedelta(hours=1), [(SLOT - timedelta(hours=5), SLOT + timedelta(hours=3))], [SLOT, SLOT + timedelta(minutes=15)])),
            patch(f"{OO}._clean_items", return_value=[{"item": "TEA", "qty": 1}]),
            patch(f"{OO}._to_system", side_effect=lambda d: d.replace(tzinfo=None)),
            patch(f"{OO}._sanitize_invoice_for_customer", side_effect=lambda inv: {"invoice": inv.name}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _get_doc(self, doctype, name=None):
        return self.profile if doctype == "URY Self Ordering Profile" else self.existing

    def _get_values(self, doctype, filters, field, for_update=False, **k):
        self.assertTrue(for_update)
        if "creation" in filters:
            return self.locked_counts["daily"]
        return self.locked_counts["phone" if "custom_guest_phone" in filters else "slot"]

    def _place(self, ful=None, payment="counter", consent=False, rid=RID, place=None, get_value=None):
        place = place or MagicMock(return_value=self.placed)
        with patch(f"{OO}.frappe.get_doc", side_effect=self._get_doc), patch(f"{OO}._place_items", place), \
            patch(f"{OO}.frappe.db.get_value", side_effect=get_value or (lambda *a, **k: None)), \
            patch(f"{OO}.frappe.db.get_values", side_effect=self._get_values):
            return oo.place_online_order("tok", [{"item": "TEA", "qty": 1}], ful or _ful(), payment, consent, rid), place

    def test_places_pending_order_without_kot(self):
        result, place = self._place()
        self.assertEqual(result["invoice"], "INV-9")
        self.assertEqual(result["online_status"], "Pending")
        kwargs = place.call_args.kwargs
        self.assertIs(kwargs["fire_kot"], False)
        inv = MagicMock(items=[])
        kwargs["before_save"](inv)
        self.assertEqual(inv.custom_order_source, "Online")
        self.assertEqual(inv.custom_online_status, "Pending")
        self.assertEqual(inv.custom_guest_phone, "+14165550199")
        self.assertEqual(inv.custom_online_request_id, RID)
        self.assertEqual(inv.custom_promised_time, SLOT.replace(tzinfo=None))

    def test_same_request_id_returns_same_order(self):
        # AC-O6: no second invoice, no _place_items.
        self.session.invoice = "INV-9"
        self.existing = MagicMock()
        self.existing.name = "INV-9"
        self.existing.get.side_effect = lambda k, d=None: {"custom_online_request_id": RID, "custom_online_status": "Pending"}.get(k, d)
        result, place = self._place()
        self.assertEqual(result["invoice"], "INV-9")
        place.assert_not_called()

    def test_other_request_id_refused(self):
        self.session.invoice = "INV-9"
        self.existing = MagicMock()
        self.existing.get.side_effect = lambda k, d=None: {"custom_online_request_id": "a" * 20}.get(k, d)
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._place()
        self.assertIn("already placed", str(ctx.exception))

    def test_concurrent_duplicate_seen_after_lock(self):
        self.existing = MagicMock()
        self.existing.name = "INV-9"
        self.existing.get.side_effect = lambda k, d=None: {"custom_online_request_id": RID}.get(k, d)

        def gv(doctype, name, field, for_update=False, **k):
            return "INV-9" if doctype == "URY Ordering Session" and for_update else None

        result, place = self._place(get_value=gv)
        place.assert_not_called()
        self.assertEqual(result["invoice"], "INV-9")

    def test_bad_request_id_refused(self):
        for rid in (None, "short", "x" * 65, "has spaces in it!!"):
            self.cache.store.clear()
            with self.assertRaises(frappe.ValidationError, msg=rid):
                self._place(rid=rid)

    def test_full_slot_after_lock_refused(self):
        # AC-O5 (unit side): the locked re-count decides.
        self.locked_counts["slot"] = ["A"] * 6
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._place()
        self.assertIn("just filled up", str(ctx.exception))

    def test_slot_not_offered_refused(self):
        for slot in ("2026-12-12T18:07:00-05:00", "2026-12-12T18:00:00", "garbage", None):
            self.cache.store.clear()
            with self.assertRaises(frappe.ValidationError, msg=slot):
                self._place(_ful(slot=slot))

    def test_fourth_open_order_per_phone_refused(self):
        # AC-O14
        self.locked_counts["phone"] = ["A", "B", "C"]
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._place()
        self.assertIn("open orders", str(ctx.exception))

    def test_h3_sixth_order_per_phone_per_day_refused(self):
        self.locked_counts["daily"] = ["A"] * 5
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._place()
        self.assertIn("today's online order limit", str(ctx.exception))

    def test_m8_branch_row_is_the_slot_lock(self):
        calls = []
        self._place(get_value=lambda dt, n=None, f=None, **k: calls.append((dt, n, k.get("for_update"))))
        self.assertIn(("Branch", "B1", True), calls)
        self.assertNotIn("URY Self Ordering Profile", [c[0] for c in calls if c[2]])

    def test_l5_items_checked_on_the_order_types_menu(self):
        self.profile = _profile(online_pay_on_delivery=1)
        with patch(f"{OO}._clean_items", return_value=[{"item": "TEA", "qty": 1}]) as clean:
            self._place(_ful(order_type="Delivery", address={"line1": "1 King", "city": "Toronto", "postal_code": "M5V 3L9"}), payment="delivery")
        self.assertEqual(clean.call_args.args[2], "Delivery")

    def test_eleventh_place_per_ip_is_429(self):
        # AC-O14: per-IP 10/h across sessions.
        for i in range(10):
            with patch(f"{SO}._throttle_session"), patch(f"{OO}._throttle_session"):
                self._place()
        with patch(f"{OO}._throttle_session"), self.assertRaises(frappe.TooManyRequestsError):
            self._place()

    def test_payment_rules(self):
        cases = [
            (_ful(), "delivery"),
            (_ful(), "online"),
            (_ful(), "cash"),
        ]
        for ful, payment in cases:
            self.cache.store.clear()
            with self.assertRaises(frappe.ValidationError, msg=payment):
                self._place(ful, payment=payment)

    def test_delivery_address_rules(self):
        good = {"line1": "1 King St W", "city": "Toronto", "postal_code": "M5V 3L9"}
        bad = [
            dict(good, postal_code="K1A 0B1"),  # FSA outside the zone
            dict(good, postal_code="M5V 3L"),  # invalid
            {k: v for k, v in good.items() if k != "city"},  # missing field
            dict(good, line1="x" * 121),
        ]
        self.profile = _profile(online_pay_on_delivery=1)
        for address in bad:
            self.cache.store.clear()
            with self.assertRaises(frappe.ValidationError, msg=address):
                self._place(_ful(order_type="Delivery", address=address), payment="delivery")

    def test_delivery_before_save_adds_fee_and_checks_minimum(self):
        # AC-O7: the fee is priced server-side and lands on the invoice; below the minimum is refused.
        self.profile = _profile(online_pay_on_delivery=1)
        _result, place = self._place(
            _ful(order_type="Delivery", address={"line1": "1 King", "unit": "4", "city": "Toronto", "postal_code": "m5v3l9"}),
            payment="delivery",
        )
        before_save = place.call_args.kwargs["before_save"]
        inv = MagicMock(items=[{"rate": 25, "qty": 1}], branch="B1", selling_price_list="PL")
        with patch(f"{OO}.price_items_for_invoice", return_value=[{"item_code": "DELIVERY", "rate": 5}]) as pi, \
            patch(f"{OO}.frappe.db.get_value", return_value="MENU"):
            before_save(inv)
        self.assertEqual(pi.call_args[0][0][0]["item"], "DELIVERY")
        inv.append.assert_called_once_with("items", {"item_code": "DELIVERY", "rate": 5})
        self.assertEqual(inv.custom_delivery_postal_code, "M5V 3L9")
        self.assertEqual(inv.custom_delivery_address, "1 King, 4, Toronto")
        low = MagicMock(items=[{"rate": 10, "qty": 1}], branch="B1")
        with self.assertRaises(frappe.ValidationError):
            before_save(low)

    def test_marketing_consent(self):
        # AC-O13 / VEYQON: H1 -- a pending request, never Express, and nothing is sent to ask.
        sms = MagicMock(PENDING="Pending confirmation")
        with patch.dict(sys.modules, {"ury.ury.api.sms": sms}):
            self._place(consent=False)
            sms.record_consent.assert_not_called()
            self.cache.store.clear()
            self._place(consent=True)
        args, kwargs = sms.record_consent.call_args
        self.assertEqual(args[0], "+14165550199")
        self.assertEqual(args[2:6], ("Pending confirmation", "Online Order", "Text me offers", "v1"))
        self.assertEqual(kwargs, {"branch": "B1", "captured_by": "Guest"})
        sms.queue_transactional.assert_not_called()

    def test_h1_no_wording_no_consent(self):
        sms = MagicMock(PENDING="Pending confirmation")
        for kw in (dict(online_consent_text=""), dict(online_consent_version="")):
            self.cache.store.clear()
            self.profile = _profile(**kw)
            with patch.dict(sys.modules, {"ury.ury.api.sms": sms}):
                self._place(consent=True)
        sms.record_consent.assert_not_called()

    def test_missing_sms_module_does_not_block_order(self):
        with patch.dict(sys.modules, {"ury.ury.api.sms": None}), patch(f"{OO}.frappe.log_error") as log:
            result, _place = self._place(consent=True)
        self.assertEqual(result["invoice"], "INV-9")
        log.assert_called_once()

    def test_closed_for_the_day_refused(self):
        with patch(f"{OO}._slots", return_value=(TZ, SLOT, [], [])), self.assertRaises(frappe.ValidationError) as ctx:
            self._place()
        self.assertIn("closed", str(ctx.exception))

    def test_no_customer_creation_in_module(self):
        # AC-O18 (source side): online ordering never creates Customer records.
        src = inspect.getsource(oo)
        for banned in ('new_doc("Customer"', '"doctype": "Customer"', "'doctype': 'Customer'"):
            self.assertNotIn(banned, src)


# ---------------------------------------------------------------------------
# Staff endpoints
# ---------------------------------------------------------------------------

def _invoice(status="Pending", source="Online", docstatus=0, order_type="Take Away"):
    inv = MagicMock(docstatus=docstatus, branch="B1", pos_profile="POS-1", order_type=order_type, customer="Walk-in")
    inv.name = "INV-9"
    values = {"custom_order_source": source, "custom_online_status": status, "custom_guest_phone": "+14165550199", "custom_promised_time": None}
    inv.get.side_effect = lambda k, d=None: values.get(k, d)
    inv.items = [MagicMock(item_code="TEA", item_name="Tea", qty=2), MagicMock(item_code="TEA", item_name="Tea", qty=1)]
    inv.payments = []
    return inv


def _state_gv(inv, locked_status=None, extra=None):
    """frappe.db.get_value for the staff paths: the locking state read returns the invoice's (or `locked_status`)."""
    def gv(dt, n=None, f=None, *a, **k):
        if dt == "POS Invoice" and isinstance(f, list):
            return frappe._dict(docstatus=inv.docstatus, custom_order_source=inv.get("custom_order_source"),
                                custom_online_status=locked_status or inv.get("custom_online_status"))
        return extra(dt, n, f, **k) if extra else None
    return gv


class TestStaffEndpoints(FrappeTestCase):
    def _call(self, fn, inv, *args, exists=True, perm_error=None, branch_error=None, locked_status=None):
        hp = MagicMock(side_effect=perm_error)
        ub = MagicMock(side_effect=branch_error)
        with patch(f"{OO}.frappe.db.exists", return_value=exists), patch(f"{OO}.frappe.has_permission", hp), \
            patch(f"{OO}.frappe.get_doc", return_value=inv), patch(f"{OO}.frappe.db.get_value", side_effect=_state_gv(inv, locked_status)), \
            patch("ury.ury_pos.api.assert_user_branch", ub), patch("ury.ury_pos.api.assert_billing_user"), \
            patch(f"{OO}.frappe.db.set_value") as sv:
            return fn("INV-9", *args), sv, hp

    def test_refusals(self):
        # AC-O10
        with self.assertRaises(frappe.PermissionError):
            self._call(oo.accept_online_order, _invoice(), 15, perm_error=frappe.PermissionError)
        with self.assertRaises(frappe.PermissionError):
            self._call(oo.accept_online_order, _invoice(), 15, branch_error=frappe.PermissionError)
        with self.assertRaises(frappe.PermissionError):
            self._call(oo.accept_online_order, _invoice(), 15, exists=False)
        with self.assertRaises(frappe.ValidationError):
            self._call(oo.accept_online_order, _invoice(source="POS"), 15)
        with self.assertRaises(frappe.ValidationError):
            self._call(oo.accept_online_order, _invoice(docstatus=1), 15)
        for fn, status in ((oo.accept_online_order, "Ready"), (oo.mark_online_order_ready, "Pending"), (oo.mark_out_for_delivery, "Accepted")):
            with self.assertRaises(frappe.ValidationError, msg=status):
                self._call(fn, _invoice(status=status), *((15,) if fn is oo.accept_online_order else ()))
        with self.assertRaises(frappe.ValidationError):
            self._call(oo.mark_out_for_delivery, _invoice(status="Ready", order_type="Take Away"))

    def test_h2_locked_status_decides(self):
        # The document said Pending, the locking read says Accepted (a concurrent accept): refused.
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._call(oo.accept_online_order, _invoice(status="Pending"), 15, locked_status="Accepted")
        self.assertIn("Accepted", str(ctx.exception))

    def test_needs_staff_can_be_accepted_or_rejected(self):
        kot = MagicMock()
        with patch("ury.ury.api.ury_kot_generate.kot_execute", kot):
            result, _sv, _hp = self._call(oo.accept_online_order, _invoice(status="Needs Staff"), 15)
        self.assertEqual(result["online_status"], "Accepted")
        self.assertIn("Needs Staff", oo._TRANSITIONS["reject"])
        self.assertIn("Needs Staff", oo.OPEN_STATUSES)

    def test_staff_checks_write_permission(self):
        with patch(f"{OO}.frappe.db.set_value"), patch.dict(sys.modules, {"ury.ury.api.sms": MagicMock()}):
            _r, _sv, hp = self._call(oo.mark_online_order_ready, _invoice(status="Accepted"))
        hp.assert_called_once_with("POS Invoice", "write", doc="INV-9", throw=True)

    def test_accept_fires_kot_and_moves_promised_time(self):
        kot = MagicMock()
        with patch("ury.ury.api.ury_kot_generate.kot_execute", kot):
            result, sv, _hp = self._call(oo.accept_online_order, _invoice(), "20")
        self.assertEqual(result["online_status"], "Accepted")
        values = sv.call_args[0][2]
        self.assertEqual(values["custom_online_status"], "Accepted")
        self.assertEqual(values["custom_prep_minutes"], 20)
        self.assertGreater(values["custom_promised_time"], datetime.now() + timedelta(minutes=19))
        self.assertEqual(sv.call_args.kwargs, {"update_modified": False})
        args = kot.call_args[0]
        self.assertEqual(args[3], [{"item_code": "TEA", "item_name": "Tea", "qty": 3, "comments": ""}])
        self.assertEqual(args[4], [])

    def test_accept_kot_failure_raises(self):
        kot = MagicMock(side_effect=RuntimeError("printer"))
        with patch("ury.ury.api.ury_kot_generate.kot_execute", kot), patch(f"{OO}.frappe.log_error"), \
            self.assertRaises(frappe.ValidationError):
            self._call(oo.accept_online_order, _invoice(), 15)

    def test_accept_prep_bounds(self):
        for prep in (0, 181, "x", None, 1.5):
            with self.assertRaises(frappe.ValidationError, msg=prep):
                self._call(oo.accept_online_order, _invoice(), prep)

    def test_reject_paid_order_flags_refund(self):
        # AC-O11
        inv = _invoice(status="Accepted")
        sms = MagicMock()
        extra = lambda dt, n=None, f=None, **k: "KOT-1" if dt == "URY KOT" else {"grand_total": 33.9, "mode_of_payment": "Card"}.get(f)  # noqa: E731
        with patch(f"{OO}._paid_request", return_value="PR-1"), patch(f"{OO}._mismatch") as mm, \
            patch("ury.ury.doctype.ury_order.ury_order.cancel_order") as cancel_by_getbranch, \
            patch("ury.ury.doctype.ury_order.ury_order.cancel_order_checked") as cancel, \
            patch.dict(sys.modules, {"ury.ury.api.sms": sms}):
            with patch(f"{OO}.frappe.db.exists", side_effect=lambda dt, f=None: True), patch(f"{OO}.frappe.has_permission"), \
                patch(f"{OO}.frappe.get_doc", return_value=inv), \
                patch(f"{OO}.frappe.db.get_value", side_effect=_state_gv(inv, extra=extra)), \
                patch("ury.ury_pos.api.assert_user_branch"), patch("ury.ury_pos.api.assert_billing_user"), \
                patch(f"{OO}.frappe.db.set_value") as sv:
                result = oo.reject_online_order("INV-9", "Out of stock")
        self.assertEqual(result, {"online_status": "Rejected", "refund_needed": True, "amount": 33.9})
        mm.assert_called_once()
        # VEYQON: M5 -- the branch check was _staff_invoice's; cancel_order (getBranch) is never used.
        cancel.assert_called_once_with(inv, "Out of stock")
        cancel_by_getbranch.assert_not_called()
        sms.queue_transactional.assert_called_once()  # a staff Reject texts the guest
        sv.assert_called_with("POS Invoice", "INV-9", "custom_online_status", "Rejected", update_modified=False)
        inv.append.assert_called_once_with("payments", {"mode_of_payment": "Card", "amount": 33.9})

    def test_reject_reason_length(self):
        for reason in ("", "ab", "x" * 141):
            with self.assertRaises(frappe.ValidationError, msg=reason):
                self._call(oo.reject_online_order, _invoice(), reason)

    def test_ready_queues_sms_and_tolerates_missing_module(self):
        sms = MagicMock()
        with patch.dict(sys.modules, {"ury.ury.api.sms": sms}):
            self._call(oo.mark_online_order_ready, _invoice(status="Accepted"))
        sms.queue_transactional.assert_called_once_with("Order Ready", "+14165550199", "B1", "POS Invoice", "INV-9", {"order": "INV-9", "branch": "B1"})
        with patch.dict(sys.modules, {"ury.ury.api.sms": None}), patch(f"{OO}.frappe.log_error") as log:
            result, _sv, _hp = self._call(oo.mark_online_order_ready, _invoice(status="Accepted"))
        self.assertEqual(result["online_status"], "Ready")
        log.assert_called_once()

    def test_list_exposes_last4_only(self):
        # AC-O16
        row = frappe._dict(
            name="INV-9", order_type="Take Away", custom_online_status="Accepted", custom_promised_time=None,
            custom_guest_name="Ann", custom_guest_phone="+14165550199", grand_total=10, currency="CAD",
            custom_delivery_address=None, custom_delivery_postal_code=None, creation="2026-12-12 10:00:00", custom_ordering_session="S",
        )
        with patch("ury.ury_pos.api.assert_user_branch") as ub, patch(f"{OO}.frappe.has_permission"), \
            patch(f"{OO}.frappe.get_all", side_effect=lambda dt, **k: [row] if dt == "POS Invoice" else []):
            out = oo.list_online_orders("B1")
        ub.assert_called_once_with("B1")
        self.assertEqual(out[0]["guest_phone_last4"], "0199")
        self.assertNotIn("+14165550199", repr(out))

    def test_list_refuses_other_branch(self):
        with patch("ury.ury_pos.api.assert_user_branch", side_effect=frappe.PermissionError), self.assertRaises(frappe.PermissionError):
            oo.list_online_orders("B2")


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------

class TestJobs(FrappeTestCase):
    def test_expire_only_past_timeout(self):
        old = frappe._dict(name="OLD", creation=datetime.now() - timedelta(minutes=16), custom_ordering_session="S")
        new = frappe._dict(name="NEW", creation=datetime.now() - timedelta(minutes=5), custom_ordering_session="S")
        inv = _invoice()
        sessions = lambda dt, n=None, f=None, **k: "P1" if dt == "URY Ordering Session" else 15 if f == "online_accept_timeout_minutes" else None  # noqa: E731
        with patch(f"{OO}.frappe.get_all", return_value=[old, new]), \
            patch(f"{OO}.frappe.db.get_value", side_effect=_state_gv(inv, extra=sessions)), patch(f"{OO}._paid_request", return_value=None), \
            patch(f"{OO}.frappe.get_doc", return_value=inv), patch(f"{OO}._close_online") as close, \
            patch(f"{OO}.frappe.db.commit"), patch(f"{OO}.frappe.db.rollback"):
            oo.expire_pending_online_orders()
        close.assert_called_once_with(inv, "Expired", "Not accepted in time")

    def _expire(self, inv, locked_status=None, paid=None, close_error=None):
        old = frappe._dict(name="INV-9", creation=datetime.now() - timedelta(hours=1), custom_ordering_session=None)
        with patch(f"{OO}.frappe.get_all", return_value=[old]), \
            patch(f"{OO}.frappe.db.get_value", side_effect=_state_gv(inv, locked_status)), patch(f"{OO}._paid_request", return_value=paid), \
            patch(f"{OO}.frappe.get_doc", return_value=inv), patch(f"{OO}._close_online", side_effect=close_error) as close, \
            patch(f"{OO}._mismatch") as mm, patch(f"{OO}.frappe.db.set_value") as sv, patch(f"{OO}.frappe.db.commit"), \
            patch(f"{OO}.frappe.db.rollback") as rb, patch(f"{OO}.frappe.log_error") as log, \
            patch(f"{OO}.frappe.get_traceback", return_value="tb", create=True):
            oo.expire_pending_online_orders()
        return close, sv, mm, rb, log

    def test_expire_failure_is_logged_once_and_marked_needs_staff(self):
        # VEYQON: M4 -- no retry loop: the order leaves Pending, so the next run skips it.
        close, sv, _mm, rb, log = self._expire(_invoice(), close_error=RuntimeError("x"))
        rb.assert_called_once()
        log.assert_called_once()
        sv.assert_called_once_with("POS Invoice", "INV-9", "custom_online_status", "Needs Staff", update_modified=False)

    def test_h2_expiry_leaves_an_order_accepted_meanwhile(self):
        close, sv, _mm, _rb, _log = self._expire(_invoice(status="Pending"), locked_status="Accepted")
        close.assert_not_called()
        sv.assert_not_called()

    def test_m3_paid_order_is_not_cancelled_staff_alerted(self):
        close, sv, mm, _rb, _log = self._expire(_invoice(), paid="PR-1")
        close.assert_not_called()
        mm.assert_called_once()
        sv.assert_called_once_with("POS Invoice", "INV-9", "custom_online_status", "Needs Staff", update_modified=False)

    def test_needs_staff_shows_pending_to_the_guest(self):
        row = frappe._dict(branch="B1", custom_online_status="Needs Staff", custom_promised_time=None, custom_prep_minutes=0)
        with patch(f"{OO}.frappe.db.get_value", return_value=row), patch(f"{OO}._branch_zone", return_value=TZ):
            self.assertEqual(oo.online_status_fields("INV-9")["online_status"], "Pending")

    def test_unfired_reject_skips_cancel_kot(self):
        inv = _invoice()
        fresh = MagicMock()
        sms = MagicMock()
        kot_reads = []
        with patch(f"{OO}._paid_request", return_value=None), \
            patch(f"{OO}.frappe.db.get_value", side_effect=lambda dt, *a, **k: kot_reads.append((dt, k.get("for_update")))), \
            patch("ury.ury.doctype.ury_order.ury_order.cancel_order_checked") as cancel, \
            patch("ury.ury.doctype.ury_order.ury_order.release_order_reservations") as release, \
            patch(f"{OO}.frappe.get_doc", return_value=fresh), patch(f"{OO}.frappe.db.set_value") as sv, \
            patch.dict(sys.modules, {"ury.ury.api.sms": sms}):
            result = oo._close_online(inv, "Expired", "Not accepted in time")
        self.assertIn(("URY KOT", True), kot_reads)  # VEYQON: H2 -- KOT existence re-read under the lock
        sms.queue_transactional.assert_not_called()  # VEYQON: H3 -- an expiry never texts
        cancel.assert_not_called()
        release.assert_called_once()
        fresh.submit.assert_called_once_with()
        fresh.cancel.assert_called_once_with()
        sv.assert_called_once_with("POS Invoice", "INV-9", "custom_online_status", "Expired", update_modified=False)
        self.assertEqual(result, {"refund_needed": False, "amount": 0})

    def test_scrub_blanks_pii_without_touching_modified(self):
        # AC-O17
        with patch(f"{OO}.frappe.get_all", return_value=["INV-1", "INV-2"]) as ga, patch(f"{OO}.frappe.db.set_value") as sv, \
            patch(f"{OO}.frappe.db.commit"):
            self.assertEqual(oo.scrub_online_order_pii(), 2)
        filters = ga.call_args.kwargs["filters"]
        self.assertEqual(filters["custom_order_source"], "Online")
        self.assertNotIn("docstatus", filters)
        self.assertLess(filters["creation"][1], datetime.now() - timedelta(days=89))
        blanks = {f: "" for f in oo.PII_FIELDS}
        sv.assert_any_call("POS Invoice", "INV-1", blanks, update_modified=False)
        self.assertEqual(set(blanks), {
            "custom_guest_name", "custom_guest_phone", "mobile_number", "custom_delivery_address",
            "custom_delivery_postal_code", "custom_delivery_instructions",
        })


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

class TestDataModel(FrappeTestCase):
    def _validate(self, **kw):
        from ury.ury.doctype.ury_self_ordering_profile.ury_self_ordering_profile import URYSelfOrderingProfile

        values = dict(
            enable_online_ordering=1, online_pickup_enabled=1, online_delivery_enabled=0, max_hours_ahead=3,
            privacy_policy_url="https://example.com/privacy", delivery_fee_item=None, delivery_fsas="",
        )
        values.update(kw)
        doc = SimpleNamespace(**values)
        URYSelfOrderingProfile.validate_online_ordering(doc)
        return doc

    def test_profile_validation(self):
        self.assertEqual(self._validate().online_require_accept, 1)
        for bad in (
            dict(privacy_policy_url=""), dict(privacy_policy_url="http://example.com"),
            dict(online_pickup_enabled=0), dict(max_hours_ahead=4),
            dict(online_delivery_enabled=1, delivery_fee_item="FEE", delivery_fsas="M5V, 12345"),
            dict(online_delivery_enabled=1, delivery_fsas="M5V"),
        ):
            with self.assertRaises(frappe.ValidationError, msg=bad):
                self._validate(**bad)
        doc = self._validate(online_delivery_enabled=1, delivery_fee_item="FEE", delivery_fsas="m5v\nM4W, m5v")
        self.assertEqual(doc.delivery_fsas, "M5V, M4W")
        self._validate(enable_online_ordering=0, privacy_policy_url="")

    def test_custom_fields(self):
        from ury.setup_customizations import get_custom_fields

        fields = get_custom_fields()
        pos = {f["fieldname"]: f for f in fields["POS Invoice"]}
        self.assertIn("\nOnline", pos["custom_order_source"]["options"])
        self.assertEqual(pos["custom_online_status"]["insert_after"], "custom_ordering_session")
        for name in ("custom_guest_name", "custom_guest_phone", "custom_delivery_address",
                     "custom_delivery_postal_code", "custom_delivery_instructions"):
            self.assertEqual(pos[name].get("allow_on_submit"), 1, name)
        sales = {f["fieldname"] for f in fields["Sales Invoice"]}
        self.assertFalse(sales & {f["fieldname"] for f in pos.values() if f["fieldname"].startswith(("custom_guest", "custom_delivery", "custom_online"))})
