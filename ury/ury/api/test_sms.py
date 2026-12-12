"""VEYQON: spec 19 §3.4 (chunk S) -- SMS acceptance criteria that need no gateway.

Pure helpers are tested directly; site flows are mock-based (frappe.db / get_doc / enqueue
patched), matching the established pattern in this package (test_ury_customer.py)."""

import hashlib
import hmac
import json
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import frappe
from frappe.tests.utils import FrappeTestCase

from ury.ury.api import sms

APP = Path(sms.__file__).resolve().parents[2]  # .../ury (the app package: hooks.py lives here)
DOCTYPES = APP / "ury" / "doctype"
TZ = ZoneInfo("America/Toronto")

POLICY = frappe._dict(
	branch="B1", enabled=1, business_name="Maple Grill", language="English", allow_international=0,
	order_ready_enabled=1, reservation_confirm_enabled=1, reservation_reminder_enabled=1, promotions_enabled=1,
	tpl_order_ready="Your order {order} is ready for pickup at {branch}.",
	tpl_order_ready_fr="Votre commande {order} est prête à {branch}.",
	tpl_order_rejected="Sorry, {branch} could not accept your order {order}.",
	tpl_reservation_confirm="Your table for {pax} at {branch} is confirmed for {time}.",
	tpl_reservation_reminder="Reminder: your table for {pax} at {branch} is at {time}.",
	quiet_start="21:00:00", quiet_end="09:00:00", daily_cap=300, monthly_segment_cap=5000,
	recipient_daily_cap=5, promo_min_days=7, max_segments=2, cost_per_segment=0.01,
)


def policy(**kw):
	return frappe._dict(POLICY, **kw)


class TestNormalizePhone(FrappeTestCase):
	def test_ac_s1_vectors(self):
		for raw in ("(416) 555-0199", "416-555-0199", "+1 416 555 0199", "14165550199"):
			self.assertEqual(sms.normalize_phone(raw), "+14165550199", raw)
		for raw in ("555-0199", "+44 20 7946 0958", "", None, "016-555-0199", "416-055-0199", "+4165550199"):
			self.assertIsNone(sms.normalize_phone(raw), raw)

	def test_h3_canada_us_only_shared_helper(self):
		# VEYQON: H3 / L2 -- one helper for SMS and online ordering; international is never accepted.
		from ury.ury.api import phone

		self.assertIs(sms.normalize_phone, phone.normalize_phone)
		for raw in ("+1 876 555 0199", "242-555-0199", "(787) 555-0199", "+1 441 555 0199", "671-555-0199", "809 555 0199",
				"900-555-0199", "416-976-0199", "411-555-0199", "416-411-0199", "116-555-0199", "416-155-0199",
				"+44 20 7946 0958", "+442079460958"):
			self.assertIsNone(phone.normalize_phone(raw), raw)
		for raw, out in (("604-555-0199", "+16045550199"), ("+1 (212) 555-0199", "+12125550199"), ("1.514.555.0199", "+15145550199")):
			self.assertEqual(phone.normalize_phone(raw), out, raw)


class TestBody(FrappeTestCase):
	def test_segments(self):
		self.assertEqual(sms.count_segments(""), 0)
		self.assertEqual(sms.count_segments("a" * 160), 1)
		self.assertEqual(sms.count_segments("a" * 161), 2)
		self.assertEqual(sms.count_segments("a" * 306), 2)
		self.assertEqual(sms.count_segments("a" * 307), 3)
		self.assertEqual(sms.count_segments("{" * 80), 1)  # extension chars count 2
		self.assertEqual(sms.count_segments("{" * 81), 2)
		self.assertEqual(sms.count_segments("ê" * 70), 1)  # UCS-2
		self.assertEqual(sms.count_segments("ê" * 71), 2)
		self.assertEqual(sms.count_segments("Répondez ARRET"), 1)

	def test_render_only_allowed_placeholders_and_escaped_values(self):
		out = sms.render_template("Hi {order} {name} {pax}", {"order": "A1\n\x1b[31m{pax}", "pax": 2, "name": "x"})
		self.assertEqual(out, "Hi A1 [31m{pax} {name} 2")  # control chars gone, value not re-expanded
		self.assertEqual(sms.unknown_placeholders("{order} {phone} {0}"), ["0", "phone"])
		self.assertEqual(sms.clean_value("a\u2028b\u202ec\ufeffd"), "a b c d")  # line separator / bidi / BOM

	def test_ac_s2_suffix_in_policy_language(self):
		values = {"order": "POS-1", "branch": "Downtown"}
		en = sms.fit_body(sms.message_text(POLICY, "Order Ready", values), sms.suffix_for(POLICY), 2)
		self.assertTrue(en.endswith(" - Maple Grill. Reply STOP to opt out."), en)
		self.assertTrue(en.startswith("Your order POS-1 is ready for pickup at Downtown."))
		fr = policy(language="French")
		body = sms.fit_body(sms.message_text(fr, "Order Ready", values), sms.suffix_for(fr), 2)
		self.assertTrue(body.endswith("Répondez ARRET pour vous désabonner."), body)
		both = policy(language="Both")
		self.assertIn(" / Votre commande", sms.message_text(both, "Order Ready", values))

	def test_ac_s2_suffix_survives_truncation(self):
		long = policy(tpl_order_ready="x" * 500 + " {order}")
		suffix = sms.suffix_for(long)
		for cap in (1, 2):
			body = sms.fit_body(sms.message_text(long, "Order Ready", {"order": "A"}), suffix, cap)
			self.assertTrue(body.endswith(suffix))
			self.assertLessEqual(sms.count_segments(body), cap)

	def test_shortener_and_stop_words(self):
		for text in ("see bit.ly/abc", "https://tinyurl.com/x", "WWW.BIT.LY/z", "go t.co/x"):
			self.assertTrue(sms.has_shortener(text), text)
		for text in ("https://maplegrill.ca/menu", "habit.ly", "visit tinyurl.community", None):
			self.assertFalse(sms.has_shortener(text), text)
		for text in ("STOP", " stop ", "Arrêt", "désabonner", "Unsubscribe", "quit"):
			self.assertTrue(sms.is_stop_keyword(text), text)
		for text in ("stop please", "STOPP", "", None):
			self.assertFalse(sms.is_stop_keyword(text), text)


class TestQuietHours(FrappeTestCase):
	Q = (time(21), time(9))

	def test_overnight_window(self):
		self.assertTrue(sms.in_quiet_hours(time(22, 30), *self.Q))
		self.assertTrue(sms.in_quiet_hours(time(8, 59), *self.Q))
		self.assertFalse(sms.in_quiet_hours(time(9), *self.Q))
		self.assertFalse(sms.in_quiet_hours(time(20, 59), *self.Q))
		self.assertFalse(sms.in_quiet_hours(time(1), time(9), time(9)))

	def test_ac_s5_reminder_deferred_or_suppressed(self):
		now = datetime(2026, 12, 12, 7, 0, tzinfo=TZ)
		self.assertEqual(sms.reminder_decision(now, datetime(2026, 12, 12, 11, 0, tzinfo=TZ), *self.Q),
			("defer", datetime(2026, 12, 12, 9, 0, tzinfo=TZ)))
		self.assertEqual(sms.reminder_decision(now, datetime(2026, 12, 12, 9, 30, tzinfo=TZ), *self.Q),
			("defer", datetime(2026, 12, 12, 9, 0, tzinfo=TZ)))  # exactly 30 min before
		self.assertEqual(sms.reminder_decision(now, datetime(2026, 12, 12, 9, 15, tzinfo=TZ), *self.Q), ("suppress", None))
		late = datetime(2026, 12, 12, 22, 0, tzinfo=TZ)
		self.assertEqual(sms.reminder_decision(late, datetime(2026, 12, 13, 12, 0, tzinfo=TZ), *self.Q),
			("defer", datetime(2026, 12, 13, 9, 0, tzinfo=TZ)))
		self.assertEqual(sms.reminder_decision(datetime(2026, 12, 12, 12, 0, tzinfo=TZ), None, *self.Q), ("send", None))


class _Doc(frappe._dict):
	def __init__(self, *a, **kw):
		super().__init__(*a, **kw)
		self.flags = frappe._dict()
		self.inserted = False

	def insert(self):
		self.inserted = True
		self.name = "SMS-1"
		return self


class TestQueue(FrappeTestCase):
	def run_queue(self, kind="Order Ready", pol=None, withdrawn=False, cap=None, now=datetime(2026, 12, 12, 22, 30), context=None):
		docs = []

		def get_doc(d):
			docs.append(_Doc(d))
			return docs[-1]

		with patch.object(sms, "_policy", return_value=pol or policy()), \
			patch.object(sms, "_company", return_value="Maple Co"), \
			patch.object(sms, "_withdrawn_anywhere", return_value=withdrawn), \
			patch.object(sms, "_cap_reason", return_value=cap), \
			patch.object(sms, "branch_tz", return_value=TZ), \
			patch.object(sms, "get_system_timezone", return_value="America/Toronto"), \
			patch.object(sms, "now_datetime", return_value=now), \
			patch.object(sms.frappe, "get_doc", side_effect=get_doc), \
			patch.object(sms.frappe, "enqueue") as enqueue, \
			patch.object(sms.frappe, "db") as db, \
			patch.object(sms.frappe, "log_error") as log_error:
			name = sms.queue_transactional(kind, "416-555-0199", "B1", "POS Invoice", "POS-1", context or {"order": "POS-1"})
		return name, docs, enqueue, db, log_error

	def test_order_ready_at_2230_is_queued_now(self):
		name, docs, enqueue, _db, _log = self.run_queue()
		self.assertEqual(name, "SMS-1")
		self.assertEqual(docs[0].status, "Queued")
		self.assertEqual(docs[0].phone, "+14165550199")
		self.assertTrue(docs[0].flags.ignore_permissions)
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["name"], "SMS-1")
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])

	def test_ac_s3_withdrawn_suppressed_for_every_kind_without_send(self):
		for kind in sms.TEMPLATES:
			name, docs, enqueue, _db, _log = self.run_queue(kind=kind, withdrawn=True, context={"reserved_at": datetime(2026, 12, 13, 12)})
			self.assertIsNone(name, kind)
			self.assertEqual((docs[0].status, docs[0].reason), ("Suppressed", "opted out"))
			enqueue.assert_not_called()

	def test_ac_s4_cap_named_on_suppressed_row(self):
		name, docs, enqueue, _db, _log = self.run_queue(cap="branch daily cap")
		self.assertIsNone(name)
		self.assertEqual(docs[0].reason, "branch daily cap")
		enqueue.assert_not_called()

	def test_ac_s5_reminder_in_quiet_hours_deferred(self):
		ctx = {"reserved_at": datetime(2026, 12, 13, 12), "time": "noon", "pax": 2}
		name, docs, enqueue, _db, _log = self.run_queue(kind="Reservation Reminder", now=datetime(2026, 12, 12, 22), context=ctx)
		self.assertEqual(name, "SMS-1")
		self.assertEqual((docs[0].status, docs[0].send_after), ("Deferred", datetime(2026, 12, 13, 9)))
		enqueue.assert_not_called()
		ctx["reserved_at"] = datetime(2026, 12, 13, 9, 10)
		name, docs, _e, _db, _log = self.run_queue(kind="Reservation Reminder", now=datetime(2026, 12, 12, 22), context=ctx)
		self.assertEqual((name, docs[0].status, docs[0].reason), (None, "Suppressed", "quiet hours"))

	def test_disabled_policy_or_kind_queues_nothing(self):
		for pol in (policy(enabled=0), policy(order_ready_enabled=0)):
			name, docs, _enqueue, _db, _log = self.run_queue(pol=pol)
			self.assertEqual((name, docs), (None, []))

	def test_invalid_phone_logged_without_number(self):
		with patch.object(sms, "normalize_phone", return_value=None):
			name, docs, _e, _db, _log = self.run_queue()
		self.assertEqual((name, docs[0].phone, docs[0].reason), (None, None, "invalid phone number"))

	def test_ac_s10_never_raises_into_caller(self):
		with patch.object(sms, "message_text", side_effect=RuntimeError("boom")):
			name, _docs, _e, db, log_error = self.run_queue()
		self.assertIsNone(name)
		db.rollback.assert_called_once_with(save_point="ury_sms_queue")
		self.assertNotIn("416", log_error.call_args.kwargs["message"].split("\n")[0])


class TestSendMessage(FrappeTestCase):
	def send(self, gateway=False, withdrawn=False, error=None):
		row = frappe._dict(name="SMS-1", phone="+14165550199", body="hi", status="Queued", campaign=None)
		with patch.object(sms.frappe, "db") as db, \
			patch.object(sms, "_withdrawn_anywhere", return_value=withdrawn), \
			patch.object(sms, "_gateway_configured", return_value=gateway), \
			patch.object(sms, "_gateway_send", side_effect=error) as send:
			db.get_value.return_value = row
			sms.send_message("SMS-1")
		return db.set_value.call_args.args[2], send

	def test_ac_s10_no_gateway_fails_cleanly(self):
		values, send = self.send()
		self.assertEqual(values, {"status": "Failed", "reason": "SMS Settings not configured"})
		send.assert_not_called()

	def test_gateway_error_records_class_only(self):
		values, _send = self.send(gateway=True, error=frappe.ValidationError("https://gw.example/secret?key=1"))
		self.assertEqual(values, {"status": "Failed", "reason": "ValidationError"})

	def test_withdrawn_after_queueing_is_suppressed(self):
		values, send = self.send(gateway=True, withdrawn=True)
		self.assertEqual(values["status"], "Suppressed")
		send.assert_not_called()

	def test_sent(self):
		values, send = self.send(gateway=True)
		self.assertEqual(values["status"], "Sent")
		send.assert_called_once_with("+14165550199", "hi")


class TestReservationEvent(FrappeTestCase):
	def event(self, status="Confirmed", changed=True, phone="4165550199", already=False):
		doc = frappe._dict(doctype="URY Table Reservation", name="TR-1", status=status, customer_phone=phone, branch="B1",
			reserved_at=datetime(2026, 12, 12, 19), no_of_pax=4)
		doc.has_value_changed = lambda f: changed
		with patch.object(sms, "_already_sent", return_value=already), \
			patch.object(sms, "_reservation_context", return_value={"pax": 4}), \
			patch.object(sms, "queue_transactional") as q:
			sms.on_reservation_update(doc)
		return q

	def test_ac_s6_confirm_queues_once(self):
		q = self.event()
		q.assert_called_once_with("Reservation Confirm", "4165550199", "B1", "URY Table Reservation", "TR-1", {"pax": 4})
		self.event(changed=False).assert_not_called()  # saved again while Confirmed
		self.event(already=True).assert_not_called()
		self.event(status="Requested").assert_not_called()
		self.event(phone="").assert_not_called()

	def test_time_formatting(self):
		self.assertEqual(sms.format_local_time(datetime(2026, 12, 12, 19, 5)), "Sat Dec 12, 7:05 PM")
		self.assertEqual(sms.format_local_time(datetime(2026, 12, 12, 0, 30)), "Sat Dec 12, 12:30 AM")


class TestWebhook(FrappeTestCase):
	SECRET = "s3cret"

	def call(self, body, signature=None, secret=SECRET):
		raw = json.dumps(body).encode()
		sig = hmac.new(self.SECRET.encode(), raw, hashlib.sha256).hexdigest() if signature is None else signature
		request = MagicMock()
		request.get_data.return_value = raw
		throttle = MagicMock()
		with patch.dict("sys.modules", {"ury.ury.api.self_ordering": MagicMock(_throttle=throttle)}), \
			patch.object(sms.frappe, "request", request, create=True), \
			patch.object(sms.frappe, "conf", frappe._dict({sms.WEBHOOK_SECRET_KEY: secret} if secret else {})), \
			patch.object(sms.frappe, "get_request_header", return_value=sig), \
			patch.object(sms, "withdraw_everywhere") as withdraw:
			result = sms.sms_inbound_webhook()
		throttle.assert_called_once()
		return result, withdraw

	def test_ac_s9_bad_missing_or_unconfigured_signature(self):
		for kw in ({"signature": "00" * 32}, {"signature": ""}, {"secret": None}):
			with self.assertRaises(frappe.PermissionError):
				self.call({"from": "+14165550199", "text": "STOP"}, **kw)

	def test_ac_s9_arret_withdraws_and_other_text_ignored(self):
		result, withdraw = self.call({"from": "+1 416 555 0199", "text": "Arrêt"})
		self.assertEqual(result, {"ok": True})
		withdraw.assert_called_once_with("+14165550199", "Inbound STOP")
		result, withdraw = self.call({"from": "+14165550199", "text": "thanks!"})
		self.assertEqual(result, {"ok": True})
		withdraw.assert_not_called()

	def test_withdraw_everywhere_is_idempotent(self):
		with patch.object(sms.frappe, "get_all", return_value=[]), \
			patch.object(sms.frappe, "db") as db, \
			patch.object(sms, "record_consent") as record:
			db.exists.return_value = True  # repeat: rows already withdrawn, global row exists
			sms.withdraw_everywhere("+14165550199", "Inbound STOP")
		record.assert_not_called()


class TestCampaignPlan(FrappeTestCase):
	def plan(self, pol=None, recipients=3, used=0, message="20% off tonight", scheduled_at=None):
		doc = frappe._dict(branch="B1", message=message, message_fr=None, scheduled_at=scheduled_at)
		with patch.object(sms, "_policy", return_value=pol or policy()), \
			patch.object(sms, "_audience", return_value=[f"+1416555010{i}" for i in range(recipients)]), \
			patch.object(sms, "_company", return_value="Maple Co"), \
			patch.object(sms, "_month_segments", return_value=used), \
			patch.object(sms, "branch_tz", return_value=TZ), \
			patch.object(sms, "get_system_timezone", return_value="America/Toronto"), \
			patch.object(sms, "now_datetime", return_value=datetime(2026, 12, 12, 12)), \
			patch.object(sms.frappe, "get_cached_value", return_value="CAD"):
			return sms._campaign_plan(doc)

	def test_preview_figures(self):
		p = self.plan()
		self.assertEqual((p["recipients"], p["segments_per_message"], p["estimated_segments"], p["estimated_cost"], p["currency"]), (3, 1, 3, 0.03, "CAD"))
		self.assertIsNone(p["blocked_reason"])

	def test_ac_s8_refusals(self):
		self.assertIn("Promotions are turned off", self.plan(pol=policy(promotions_enabled=0))["blocked_reason"])
		self.assertIn("shorteners", self.plan(message="Deal at bit.ly/x")["blocked_reason"])
		self.assertIn("monthly segment cap", self.plan(used=4999)["blocked_reason"])
		self.assertIn("quiet hours", self.plan(scheduled_at=datetime(2026, 12, 12, 22))["blocked_reason"])
		self.assertIn("express consent", self.plan(recipients=0)["blocked_reason"])
		self.assertIn("segments long", self.plan(message="x" * 400)["blocked_reason"])

	def test_ac_s8_audience_sql_excludes_withdrawn_other_company_recent(self):
		with patch.object(sms.frappe, "db") as db, patch.object(sms, "_company", return_value="Maple Co"), \
			patch.object(sms, "now_datetime", return_value=datetime(2026, 12, 12, 12)):
			db.sql.return_value = []
			sms._audience(policy())
		query, params = db.sql.call_args.args
		self.assertIn("c.company = %(company)s and c.status = 'Express'", query)  # never Implied, never another company
		self.assertIn("w.status = 'Withdrawn'", query)
		self.assertIn("m.kind = 'Promotion'", query)
		self.assertEqual((params["company"], params["since"]), ("Maple Co", datetime(2026, 12, 5, 12)))

	def test_ac_s8_schedule_needs_manager(self):
		doc = MagicMock(branch="B1")
		with patch.object(sms.frappe, "get_doc", return_value=doc), patch.object(sms, "assert_user_branch"), \
			patch.object(sms.frappe, "get_roles", return_value=["URY Cashier"]):
			with self.assertRaises(frappe.PermissionError):
				sms.schedule_campaign("SMS-CMP-1")
		doc.check_permission.assert_called_once_with("write")

	def test_ac_s8_schedule_checks_branch(self):
		doc = MagicMock(branch="B2")
		with patch.object(sms.frappe, "get_doc", return_value=doc), \
			patch.object(sms, "assert_user_branch", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				sms.schedule_campaign("SMS-CMP-1")


class TestPermissionHooks(FrappeTestCase):
	def test_ac_s13_query_conditions(self):
		with patch.object(sms, "user_branches", return_value=["B-A"]), \
			patch.object(sms.frappe, "get_roles", return_value=["URY Manager"]), \
			patch.object(sms.frappe, "get_all", return_value=["Co A"]), \
			patch.object(sms.frappe, "db") as db:
			db.escape.side_effect = lambda v: "'" + v.replace("'", "''") + "'"
			msg = sms.query_conditions("m@x", doctype="URY SMS Message")
			consent = sms.query_conditions("m@x", doctype="URY SMS Consent")
			self.assertEqual(sms.query_conditions("m@x", doctype=None), "1=0")
		self.assertEqual(msg, "`tabURY SMS Message`.branch in ('B-A')")
		self.assertEqual(consent, "(`tabURY SMS Consent`.branch in ('B-A') or (ifnull(`tabURY SMS Consent`.branch, '') = '' and `tabURY SMS Consent`.company in ('Co A')))")
		with patch.object(sms, "user_branches", return_value=[]), patch.object(sms.frappe, "get_roles", return_value=[]):
			self.assertEqual(sms.query_conditions("x@x", doctype="URY SMS Message"), "1=0")
		with patch.object(sms.frappe, "get_roles", return_value=["System Manager"]):
			self.assertEqual(sms.query_conditions("s@x", doctype="URY SMS Message"), "")

	def test_ac_s13_has_permission(self):
		def doc(**kw):
			return frappe._dict(doctype="URY SMS Consent", is_new=lambda: False, **kw)

		with patch.object(sms, "user_branches", return_value=["B-A"]), \
			patch.object(sms.frappe, "get_roles", return_value=["URY Manager"]), \
			patch.object(sms.frappe, "get_all", return_value=["Co A"]):
			self.assertTrue(sms.has_permission(doc(branch="B-A"), "read", "m@x"))
			self.assertFalse(sms.has_permission(doc(branch="B-B"), "read", "m@x"))
			self.assertTrue(sms.has_permission(doc(branch=None, company="Co A"), "read", "m@x"))
			self.assertFalse(sms.has_permission(doc(branch=None, company="Co B"), "read", "m@x"))
			self.assertFalse(sms.has_permission(doc(branch=None, company=None), "read", "m@x"))  # global STOP row


class TestSourceAndSchema(FrappeTestCase):
	def test_ac_s11_no_send_sms_hook_or_override(self):
		hooks = (APP / "hooks.py").read_text(encoding="utf-8")
		code = "\n".join(line.split("#")[0] for line in hooks.splitlines())
		self.assertNotRegex(code, r"\bsend_sms\b")
		self.assertNotIn("sms", re.search(r"override_whitelisted_methods\s*=\s*\{[^}]*\}", code).group(0).lower())
		self.assertNotIn("SMS Settings", code)
		for line in ("ury.ury.api.sms.process_campaigns", "ury.ury.api.sms.release_deferred", "ury.ury.api.sms.queue_reservation_reminders",
				"ury.ury.api.sms.purge_sms_messages", "ury.ury.api.sms.on_reservation_update",
				"ury.ury.api.online_ordering.expire_pending_online_orders", "ury.ury.api.online_ordering.scrub_online_order_pii",
				"ury.ury.api.menu_display.query_conditions", "ury.ury.api.menu_display.has_permission"):
			self.assertIn(f'"{line}"', code, line)

	def test_ac_s12_consent_no_delete_for_manager_and_tracked(self):
		meta = json.loads((DOCTYPES / "ury_sms_consent" / "ury_sms_consent.json").read_text(encoding="utf-8"))
		self.assertEqual(meta["track_changes"], 1)
		deleters = [p["role"] for p in meta["permissions"] if p.get("delete")]
		self.assertEqual(deleters, ["System Manager"])

	def test_every_sms_doctype_has_branch_and_policy_templates_valid(self):
		for dt in sms.SMS_DOCTYPES:
			meta = json.loads((DOCTYPES / dt.lower().replace(" ", "_") / (dt.lower().replace(" ", "_") + ".json")).read_text(encoding="utf-8"))
			self.assertIn("branch", meta["field_order"], dt)
		policy_meta = json.loads((DOCTYPES / "ury_sms_policy" / "ury_sms_policy.json").read_text(encoding="utf-8"))
		defaults = {f["fieldname"]: f.get("default") for f in policy_meta["fields"]}
		for _kind, field in sms.TEMPLATES.values():
			for name in (field, field + "_fr"):
				self.assertTrue(defaults[name], name)
				self.assertEqual(sms.unknown_placeholders(defaults[name]), [], name)
		message = json.loads((DOCTYPES / "ury_sms_message" / "ury_sms_message.json").read_text(encoding="utf-8"))
		self.assertEqual(message["track_changes"], 0)
		self.assertFalse(any(p.get("create") or p.get("write") for p in message["permissions"]))

	def test_ac_s14_no_guest_endpoint_sends(self):
		source = Path(sms.__file__).read_text(encoding="utf-8")
		guest = re.findall(r"@frappe\.whitelist\(allow_guest=True[^)]*\)\ndef (\w+)", source)
		self.assertEqual(guest, ["sms_inbound_webhook"])
		body = source.split("def sms_inbound_webhook", 1)[1].split("\ndef ", 1)[0]
		self.assertNotRegex(body, r"queue_transactional|_queue\(|send_message|enqueue")


class _ConsentDoc(frappe._dict):
	def __init__(self, *a, **kw):
		super().__init__(*a, **kw)
		self.flags = frappe._dict()
		self.saved = 0

	def update(self, values):
		for k, v in values.items():
			self[k] = v

	def save(self):
		self.saved += 1
		self.name = self.name or "CON-1"


class TestConsentH1(FrappeTestCase):
	"""VEYQON: H1 -- online checkout stores a pending request; only a YES reply or staff in person make it Express."""

	NOW = datetime(2026, 12, 12, 12, 0)

	def record(self, status, source, existing=None, text="Text me offers", version="v1", company="Maple Co"):
		doc = existing if existing is not None else _ConsentDoc()
		with patch.object(sms.frappe, "db") as db, \
			patch.object(sms.frappe, "get_doc", return_value=doc), \
			patch.object(sms.frappe, "new_doc", return_value=doc), \
			patch.object(sms, "now_datetime", return_value=self.NOW):
			db.get_value.return_value = "CON-1" if existing is not None else None
			sms.record_consent("416-555-0199", company, status, source, text, version, branch="B1", captured_by="Guest")
		return doc

	def test_online_request_is_pending_with_proof_and_request_time(self):
		doc = self.record(sms.PENDING, "Online Order")
		self.assertEqual((doc.status, doc.source, doc.consent_text, doc.consent_text_version), (sms.PENDING, "Online Order", "Text me offers", "v1"))
		self.assertEqual(doc.requested_at, self.NOW)
		self.assertEqual(doc.saved, 1)

	def test_empty_wording_refused_server_side(self):
		for text, version in (("", "v1"), ("Text me", ""), (None, None)):
			for status in (sms.PENDING, "Express"):
				with self.assertRaises(frappe.ValidationError, msg=(status, text, version)):
					self.record(status, "Online Order", text=text, version=version)

	def test_guest_sources_never_overwrite_withdrawn(self):
		for status, source in ((sms.PENDING, "Online Order"), ("Express", "Online Order"), ("Express", "Inbound YES")):
			row = _ConsentDoc(name="CON-1", status="Withdrawn")
			self.record(status, source, existing=row)
			self.assertEqual((row.status, row.saved), ("Withdrawn", 0), (status, source))
		row = _ConsentDoc(name="CON-1", status="Withdrawn")
		self.record("Express", "Verbal", existing=row)  # staff, in person
		self.assertEqual(row.status, "Express")

	def test_pending_never_downgrades_express(self):
		row = _ConsentDoc(name="CON-1", status="Express")
		self.record(sms.PENDING, "Online Order", existing=row)
		self.assertEqual((row.status, row.saved), ("Express", 0))

	def test_yes_confirms_recent_pending_rows_only(self):
		rows = [frappe._dict(company="Maple Co", source="Online Order", consent_text="Text me offers", consent_text_version="v1", branch="B1")]
		with patch.object(sms.frappe, "db") as db, patch.object(sms.frappe, "get_all", return_value=rows) as get_all, \
			patch.object(sms, "now_datetime", return_value=self.NOW), patch.object(sms, "record_consent") as record:
			db.exists.return_value = False
			self.assertEqual(sms.confirm_pending_consent("+14165550199"), 1)
		filters = get_all.call_args.kwargs["filters"]
		self.assertEqual(filters["status"], sms.PENDING)
		self.assertEqual(filters["requested_at"][0], ">=")
		record.assert_called_once_with("+14165550199", "Maple Co", "Express", "Online Order", "Text me offers", "v1",
			branch="B1", captured_by="Guest", confirmed_via="Inbound YES")

	def test_yes_after_stop_confirms_nothing(self):
		with patch.object(sms.frappe, "db") as db, patch.object(sms.frappe, "get_all") as get_all, \
			patch.object(sms, "record_consent") as record:
			db.exists.return_value = True  # the company-less STOP row
			self.assertEqual(sms.confirm_pending_consent("+14165550199"), 0)
		get_all.assert_not_called()
		record.assert_not_called()

	def test_yes_keyword(self):
		for text in ("YES", " yes ", "Oui"):
			self.assertTrue(sms.is_yes_keyword(text), text)
		for text in ("yes please stop", "STOP", "", None):
			self.assertFalse(sms.is_yes_keyword(text), text)

	def test_staff_withdraw_writes_company_and_global_rows(self):
		with patch.object(sms.frappe, "has_permission"), patch.object(sms, "assert_user_branch"), \
			patch.object(sms, "_company", return_value="Maple Co"), patch.object(sms, "record_consent", return_value="CON-1") as record:
			sms.withdraw_sms_consent("416-555-0199", "B1")
		companies = [c.args[1] for c in record.call_args_list]
		self.assertEqual(companies, ["Maple Co", None])
		self.assertTrue(all(c.args[2] == "Withdrawn" for c in record.call_args_list))


class TestWebhookYes(FrappeTestCase):
	SECRET = TestWebhook.SECRET
	call = TestWebhook.call

	def call_yes(self, body):
		with patch.object(sms, "confirm_pending_consent") as confirm:
			result, withdraw = self.call(body)
		return result, withdraw, confirm

	def test_yes_confirms_and_never_sends(self):
		result, withdraw, confirm = self.call_yes({"from": "+1 416 555 0199", "text": "Yes"})
		self.assertEqual(result, {"ok": True})
		confirm.assert_called_once_with("+14165550199")
		withdraw.assert_not_called()
		_r, _w, confirm = self.call_yes({"from": "+14165550199", "text": "STOP"})
		confirm.assert_not_called()


class TestPurgeAndReminders(FrappeTestCase):
	def test_m7_purge_removes_only_the_matching_core_sms_log(self):
		old = [frappe._dict(phone="+14165550199", body="Your order is ready - Maple Grill. Reply STOP to opt out.",
			queued_at=datetime(2026, 9, 1, 10), sent_at=datetime(2026, 9, 1, 10, 1))]
		with patch.object(sms.frappe, "db") as db, patch.object(sms.frappe, "get_all", return_value=old) as get_all, \
			patch.object(sms, "now_datetime", return_value=datetime(2026, 12, 12)):
			db.table_exists.return_value = True
			db.sql.return_value = [("LOG-7",)]
			sms.purge_sms_messages()
		self.assertEqual(get_all.call_args.kwargs["filters"]["status"], "Sent")
		query, params = db.sql.call_args.args
		self.assertIn("`tabSMS Log`", query)
		self.assertIn("message=%s", query.replace(" ", ""))
		self.assertIn("limit 1", query)
		self.assertEqual(params[:2], (old[0].body, old[0].phone))
		deletes = [c.args for c in db.delete.call_args_list]
		self.assertIn(("SMS Log", {"name": ["in", ["LOG-7"]]}), deletes)
		self.assertEqual(deletes[-1][0], sms.DT_MESSAGE)

	def test_l4_reminder_window_is_now_to_lead(self):
		now = datetime(2026, 12, 12, 12, 0)
		with patch.object(sms.frappe, "get_all", side_effect=[[frappe._dict(branch="B1", reminder_hours_before=2)], []]) as get_all, \
			patch.object(sms, "now_datetime", return_value=now):
			sms.queue_reservation_reminders()
		filters = get_all.call_args_list[1].kwargs["filters"]
		self.assertIn(["reserved_at", ">", now], filters)
		self.assertIn(["reserved_at", "<=", now + timedelta(hours=2)], filters)


class TestResubscribe(FrappeTestCase):
	"""VEYQON: new express consent after an opt-out. Staff in person may record it over a staff / company
	withdrawal after a confirm step; a gateway STOP is lifted only by START/YES from the number or a System Manager."""

	POL = frappe._dict(consent_text="Text me offers", consent_text_version="v1")

	def capture(self, withdrawn=(), stop=False, confirm=0, superuser=False):
		def exists(dt, filters):
			if filters.get("withdrawn_via") == sms.STOP_VIA:
				return stop
			return ("company" if filters.get("company") == "Maple Co" else "global") in withdrawn

		with patch.object(sms.frappe, "has_permission"), patch.object(sms, "assert_user_branch"), \
			patch.object(sms, "_policy", return_value=self.POL), patch.object(sms, "_company", return_value="Maple Co"), \
			patch.object(sms, "_is_superuser", return_value=superuser), \
			patch.object(sms.frappe, "db") as db, patch.object(sms, "record_consent", return_value="CON-1") as record:
			db.exists.side_effect = exists
			result = sms.capture_sms_consent("416-555-0199", "B1", "Verbal", "v1", confirm_previous_opt_out=confirm)
		return result, record

	def test_clean_number_records_once(self):
		result, record = self.capture()
		self.assertEqual(result, {"name": "CON-1"})
		record.assert_called_once()

	def test_staff_withdrawn_needs_confirm_then_lifts_company_and_global_rows(self):
		result, record = self.capture(withdrawn=("company", "global"))
		self.assertTrue(result["needs_confirm"])
		self.assertIn("opted out", result["message"])
		record.assert_not_called()
		result, record = self.capture(withdrawn=("company", "global"), confirm=1)
		self.assertEqual(result, {"name": "CON-1"})
		self.assertEqual([c.args[1] for c in record.call_args_list], ["Maple Co", None])
		for c in record.call_args_list:
			self.assertEqual(c.args[2:6], ("Express", "Verbal", "Text me offers", "v1"))  # fresh proof

	def test_gateway_stop_refused_unless_system_manager(self):
		with self.assertRaisesRegex(frappe.ValidationError, "START"):
			self.capture(withdrawn=("company", "global"), stop=True, confirm=1)
		result, record = self.capture(withdrawn=("company", "global"), stop=True, confirm=1, superuser=True)
		self.assertEqual(record.call_count, 2)

	def test_record_consent_keeps_a_gateway_stop_from_staff(self):
		row = _ConsentDoc(name="CON-1", status="Withdrawn", withdrawn_via=sms.STOP_VIA)
		with patch.object(sms, "_is_superuser", return_value=False):
			TestConsentH1.record(self, "Express", "Verbal", existing=row)
		self.assertEqual((row.status, row.saved), ("Withdrawn", 0))
		with patch.object(sms, "_is_superuser", return_value=True):
			TestConsentH1.record(self, "Express", "Verbal", existing=row)
		self.assertEqual(row.status, "Express")
		lifted = _ConsentDoc(name="CON-1", status="Withdrawn", withdrawn_via=sms.STOP_LIFTED_VIA)
		with patch.object(sms, "_is_superuser", return_value=False):
			TestConsentH1.record(self, "Express", "Written", existing=lifted)
		self.assertEqual(lifted.status, "Express")

	NOW = TestConsentH1.NOW

	def test_start_or_yes_lifts_the_stop_without_resubscribing(self):
		rows = [_ConsentDoc(name="CON-1", status="Withdrawn", withdrawn_via=sms.STOP_VIA)]
		with patch.object(sms.frappe, "get_all", return_value=["CON-1"]) as get_all, patch.object(sms.frappe, "get_doc", return_value=rows[0]):
			sms.lift_gateway_stop("+14165550199")
		self.assertEqual(get_all.call_args.kwargs["filters"]["withdrawn_via"], sms.STOP_VIA)
		self.assertEqual((rows[0].status, rows[0].withdrawn_via, rows[0].saved), ("Withdrawn", sms.STOP_LIFTED_VIA, 1))
		for text in ("START", "unstop", "Yes"):
			with patch.object(sms, "lift_gateway_stop") as lift, patch.object(sms, "confirm_pending_consent"):
				TestWebhookYes.call(self, {"from": "+14165550199", "text": text})
			lift.assert_called_once_with("+14165550199")

	SECRET = TestWebhook.SECRET
