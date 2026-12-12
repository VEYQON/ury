# Copyright (c) 2026, VEYQON and contributors
# For license information, please see license.txt

"""VEYQON: AP-7 / AP-8 / AP-9 / AP-16 -- spec 19 §3.4. Customer SMS under CASL.

Sends through the site-wide Frappe `SMS Settings` gateway. This module never registers a
`send_sms` hook and never changes `SMS Settings`: other apps on the shared tenant keep
their SMS behaviour (AC-S11). No guest-reachable path sends an SMS; the only guest
endpoint is the HMAC-verified inbound STOP webhook, which only withdraws consent.
"""

import hashlib
import hmac
import json
import re
import unicodedata
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, get_system_timezone, get_time, getdate, now_datetime

from ury.ury.api.phone import normalize_phone  # VEYQON: H3 / L2 -- the shared Canada / US helper
from ury.ury_pos.api import assert_user_branch, user_branches

DT_POLICY = "URY SMS Policy"
DT_CONSENT = "URY SMS Consent"
DT_MESSAGE = "URY SMS Message"
DT_CAMPAIGN = "URY SMS Campaign"
SMS_DOCTYPES = (DT_POLICY, DT_CONSENT, DT_MESSAGE, DT_CAMPAIGN)
MANAGER_ROLES = ("URY Manager", "System Manager")
WEBHOOK_SECRET_KEY = "ury_sms_webhook_secret"
DEFAULT_TZ = "America/Toronto"  # OD-13
RETENTION_DAYS = 90  # OD-22
CAMPAIGN_BATCH = 30  # recipients queued per branch per scheduler run
LIVE = ("Queued", "Deferred", "Sent")  # rows that count toward caps
PLACEHOLDERS = ("order", "branch", "time", "pax")
# kind -> (policy switch, template field); "<field>_fr" is the French twin
TEMPLATES = {
	"Order Ready": ("order_ready_enabled", "tpl_order_ready"),
	"Order Rejected": ("order_ready_enabled", "tpl_order_rejected"),
	"Reservation Confirm": ("reservation_confirm_enabled", "tpl_reservation_confirm"),
	"Reservation Reminder": ("reservation_reminder_enabled", "tpl_reservation_reminder"),
}
# Sender identification + unsubscribe on every message (CASL s.6(2)). A plain hyphen, not an
# en dash: the en dash is outside GSM-7 and would double the segment count of every message.
SUFFIX = {
	"English": " - {business}. Reply STOP to opt out.",
	"French": " - {business}. Répondez ARRET pour vous désabonner.",
	"Both": " - {business}. Reply STOP to opt out. Répondez ARRET pour vous désabonner.",
}
STOP_WORDS = frozenset({"STOP", "ARRET", "UNSUBSCRIBE", "DESABONNER", "END", "QUIT", "CANCEL"})
YES_WORDS = frozenset({"YES", "OUI"})
START_WORDS = frozenset({"START", "UNSTOP"})
STOP_VIA = "Inbound STOP"  # withdrawn_via of a gateway STOP: lifted only by START / YES from the number or a System Manager
STOP_LIFTED_VIA = "Inbound STOP, lifted by START/YES"
# VEYQON: H1 -- an online checkout request waits here until a YES reply or staff in person confirm it.
PENDING = "Pending confirmation"
PENDING_CONFIRM_DAYS = 30  # a YES confirms only requests made within this window
STAFF_SOURCES = ("Verbal", "Written")  # in person: the only sources that may replace a Withdrawn row
SHORTENERS = (
	"bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "v.gd", "buff.ly", "rebrand.ly", "cutt.ly",
	"shorturl.at", "rb.gy", "tiny.cc", "t.ly", "s.id", "bl.ink", "lnkd.in", "qrco.de", "shorte.st", "adf.ly",
)
_SHORTENER_RE = re.compile(r"(?i)(?<![\w.-])(?:https?://)?(?:www\.)?(?:" + "|".join(re.escape(d) for d in SHORTENERS) + r")(?![\w-])")
_CTRL = re.compile("[\\x00-\\x1f\\x7f-\\x9f\\u200b-\\u200f\\u2028-\\u202e\\u2066-\\u2069\\ufeff]")
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
GSM7_BASIC = frozenset(
	"@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM7_EXT = frozenset("^{}\\[~]|€\f")


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without a site)
# ---------------------------------------------------------------------------

def count_segments(text):
	"""SMS segments: GSM-7 (160 / 153 per part, extension chars count 2) else UCS-2 (70 / 67 UTF-16 units)."""
	text = text or ""
	if all(c in GSM7_BASIC or c in GSM7_EXT for c in text):
		units, single, multi = sum(2 if c in GSM7_EXT else 1 for c in text), 160, 153
	else:
		units, single, multi = len(text.encode("utf-16-le")) // 2, 70, 67
	if not units:
		return 0
	return 1 if units <= single else -(-units // multi)


def clean_value(value, limit=60):
	"""Strip control / bidi characters and collapse whitespace: a value can never break the template."""
	text = _CTRL.sub(" ", "" if value is None else str(value))
	return re.sub(r"\s+", " ", text).strip()[:limit]


def unknown_placeholders(template):
	return sorted({m for m in _PLACEHOLDER.findall(template or "") if m not in PLACEHOLDERS})


def render_template(template, values):
	"""Single pass over the allowed placeholders only: values are never re-expanded or format()ed."""
	return _PLACEHOLDER.sub(
		lambda m: clean_value(values.get(m.group(1))) if m.group(1) in PLACEHOLDERS else m.group(0),
		clean_value(template, 480),
	)


def suffix_for(policy):
	return SUFFIX.get(policy.get("language"), SUFFIX["English"]).format(business=clean_value(policy.get("business_name"), 40))


def message_text(policy, kind, values):
	"""The template part in the policy language ('' when that template is blank)."""
	field = TEMPLATES[kind][1]
	en = render_template(policy.get(field), values)
	fr = render_template(policy.get(field + "_fr"), values)
	return _pick_language(policy.get("language"), en, fr)


def promotion_text(policy, message, message_fr):
	return _pick_language(policy.get("language"), clean_value(message, 600), clean_value(message_fr, 600))


def _pick_language(language, en, fr):
	if language == "French":
		return fr or en
	if language == "Both" and en and fr:
		return f"{en} / {fr}"
	return en or fr


def fit_body(text, suffix, max_segments):
	"""Truncate the template part to fit max_segments; the identification suffix is never cut (AC-S2)."""
	text = (text or "").strip()
	while text and count_segments(text + suffix) > max_segments:
		text = text[:-1]
	return text.rstrip() + suffix if text else suffix.lstrip(" -")


def in_quiet_hours(t, start, end):
	if start == end:
		return False
	return start <= t < end if start < end else (t >= start or t < end)


def reminder_decision(now_local, reserved_local, quiet_start, quiet_end):
	"""OD-13 / AC-S5: ('send', None) | ('defer', release_local) | ('suppress', None)."""
	if not in_quiet_hours(now_local.time(), quiet_start, quiet_end):
		return "send", None
	release = datetime.combine(now_local.date(), quiet_end, tzinfo=now_local.tzinfo)
	if release <= now_local:
		release += timedelta(days=1)  # wall-clock arithmetic on the branch zone, DST-safe
	if release <= reserved_local - timedelta(minutes=30):
		return "defer", release
	return "suppress", None


def has_shortener(text):
	return bool(_SHORTENER_RE.search(text or ""))


def _keyword(text):
	return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().strip().upper()


def is_stop_keyword(text):
	return _keyword(text) in STOP_WORDS


def is_yes_keyword(text):
	return _keyword(text) in YES_WORDS


def is_start_keyword(text):
	return _keyword(text) in START_WORDS


def verify_signature(secret, raw, signature):
	if not secret:
		return False
	signature = str(signature or "").strip().lower()
	expected = hmac.new(str(secret).encode(), raw or b"", hashlib.sha256).hexdigest()
	return bool(signature) and hmac.compare_digest(expected, signature)


def format_local_time(dt):
	# shortcut: English day/month names in the French template too; add a French formatter with OQ-7.
	return f"{dt:%a %b} {dt.day}, {dt.hour % 12 or 12}:{dt:%M} {'AM' if dt.hour < 12 else 'PM'}"


# ---------------------------------------------------------------------------
# Site helpers
# ---------------------------------------------------------------------------

def _policy(branch):
	return frappe.db.get_value(DT_POLICY, {"branch": branch}, "*", as_dict=True) if branch else None


def _company(branch):
	return frappe.db.get_value("Branch", branch, "company")


def branch_tz(branch):
	name = frappe.db.get_value("URY Branch Operating Schedule", {"branch": branch}, "timezone") or DEFAULT_TZ
	try:
		return ZoneInfo(name)
	except Exception:
		return ZoneInfo(DEFAULT_TZ)


def to_local(dt, tz):
	"""Naive system-time datetime (how Frappe stores them) -> aware branch-local datetime."""
	return get_datetime(dt).replace(tzinfo=ZoneInfo(get_system_timezone())).astimezone(tz)


def to_system(local_dt):
	return local_dt.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)


def _gateway_configured():
	return bool(frappe.db.get_single_value("SMS Settings", "sms_gateway_url") or frappe.get_hooks("send_sms"))


def _withdrawn_anywhere(phone):
	"""OD-12: a withdrawal for any company (or the company-less STOP row) suppresses every kind."""
	return bool(frappe.db.exists(DT_CONSENT, {"phone": phone, "status": "Withdrawn"}))


def _month_start(now):
	return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _month_segments(branch, now):
	return cint(frappe.db.sql(
		"select coalesce(sum(segments), 0) from `tabURY SMS Message` where branch=%s and status in %s and queued_at >= %s",
		(branch, LIVE, _month_start(now)),
	)[0][0])


def _cap_reason(policy, phone, kind, segments, now):
	"""OD-14 caps. Daily caps are a rolling 24 h; the segment cap is per calendar month."""
	day_ago = now - timedelta(days=1)
	live = ["in", LIVE]
	if kind == "Promotion":
		since = now - timedelta(days=cint(policy.get("promo_min_days")))
		if frappe.db.count(DT_MESSAGE, {"phone": phone, "kind": "Promotion", "status": live, "queued_at": [">=", since]}):
			return "recipient promotion limit"
	elif frappe.db.count(DT_MESSAGE, {"phone": phone, "kind": ["!=", "Promotion"], "status": live, "queued_at": [">=", day_ago]}) >= cint(policy.get("recipient_daily_cap")):
		return "recipient daily cap"
	if frappe.db.count(DT_MESSAGE, {"branch": policy.get("branch"), "status": live, "queued_at": [">=", day_ago]}) >= cint(policy.get("daily_cap")):
		return "branch daily cap"
	if _month_segments(policy.get("branch"), now) + segments > cint(policy.get("monthly_segment_cap")):
		return "monthly segment cap"
	return None


def _insert_message(policy, kind, phone, body, segments, status, reason=None, reference_doctype=None, reference_name=None, campaign=None, send_after=None):
	doc = frappe.get_doc({
		"doctype": DT_MESSAGE,
		"branch": policy.get("branch"),
		"company": _company(policy.get("branch")),
		"phone": phone,
		"kind": kind,
		"reference_doctype": reference_doctype,
		"reference_name": reference_name,
		"campaign": campaign,
		"body": body,
		"segments": segments,
		"status": status,
		"reason": reason,
		"queued_at": now_datetime(),
		"send_after": send_after,
	})
	# VEYQON: AP-7 -- a server-written log row (no role may create these); every value is built here.
	doc.flags.ignore_permissions = True
	doc.insert()
	return doc.name


def _queue(policy, kind, phone, text, reference_doctype=None, reference_name=None, campaign=None, reserved_at=None):
	"""Suppress, defer or queue one message. Returns (name, status)."""
	number = normalize_phone(phone)
	if not number:
		return _insert_message(policy, kind, None, "", 0, "Suppressed", "invalid phone number", reference_doctype, reference_name, campaign), "Suppressed"
	if not text:
		return _insert_message(policy, kind, number, "", 0, "Suppressed", "template is blank", reference_doctype, reference_name, campaign), "Suppressed"
	body = fit_body(text, suffix_for(policy), max(cint(policy.get("max_segments")), 1))
	segments = count_segments(body)
	now = now_datetime()
	reason = "opted out" if _withdrawn_anywhere(number) else _cap_reason(policy, number, kind, segments, now)
	send_after = None
	if not reason and kind == "Reservation Reminder":
		tz = branch_tz(policy.get("branch"))
		decision, release = reminder_decision(
			to_local(now, tz), to_local(reserved_at, tz), get_time(policy.get("quiet_start")), get_time(policy.get("quiet_end"))
		)
		if decision == "suppress":
			reason = "quiet hours"
		elif decision == "defer":
			send_after = to_system(release)
	status = "Suppressed" if reason else ("Deferred" if send_after else "Queued")
	name = _insert_message(policy, kind, number, body, segments, status, reason, reference_doctype, reference_name, campaign, send_after)
	if status == "Queued":
		frappe.enqueue("ury.ury.api.sms.send_message", queue="short", name=name, enqueue_after_commit=True)
	return name, status


# ---------------------------------------------------------------------------
# Server contracts (C-1, frozen): chunk O imports these lazily
# ---------------------------------------------------------------------------

def queue_transactional(kind, phone, branch, reference_doctype, reference_name, context):
	"""Queue an order / reservation message to the phone the customer gave for it.
	Returns the URY SMS Message name, or None when disabled or suppressed. Never raises."""
	try:
		frappe.db.savepoint("ury_sms_queue")
		if kind not in TEMPLATES:
			raise ValueError(f"Unknown SMS kind {kind}")
		policy = _policy(branch)
		if not policy or not cint(policy.get("enabled")) or not cint(policy.get(TEMPLATES[kind][0])):
			return None
		values = dict(context or {})
		values.setdefault("branch", branch)
		name, status = _queue(policy, kind, phone, message_text(policy, kind, values), reference_doctype, reference_name, reserved_at=values.get("reserved_at"))
		return None if status == "Suppressed" else name
	except Exception:
		frappe.db.rollback(save_point="ury_sms_queue")
		# no phone or body in the log (PII)
		frappe.log_error(title="URY SMS queue failed", message=f"{kind} {reference_doctype} {reference_name}\n{frappe.get_traceback()}")
		return None


def record_consent(phone, company, status, source, consent_text, consent_text_version, branch=None, customer=None, captured_by=None, confirmed_via=None):
	"""One URY SMS Consent per phone + company. A withdrawal keeps the original proof fields.
	VEYQON: H1 -- consent needs the wording and its version; only staff in person replace a Withdrawn
	row; Pending / Implied never override Express or Withdrawn. Callers do the permission / token check."""
	number = normalize_phone(phone)
	if not number:
		frappe.throw(_("Enter a valid phone number"))
	if status not in (PENDING, "Express", "Implied", "Withdrawn"):
		frappe.throw(_("Invalid consent status"))
	if status != "Withdrawn" and (not consent_text or not consent_text_version):
		frappe.throw(_("The consent wording is not set up, so consent can't be recorded"))
	now = now_datetime()
	name = frappe.db.get_value(DT_CONSENT, {"phone": number, "company": company or ("is", "not set")}, "name", for_update=True)
	doc = frappe.get_doc(DT_CONSENT, name) if name else frappe.new_doc(DT_CONSENT)
	if name and status != "Withdrawn" and doc.status == "Withdrawn" and (
		source not in STAFF_SOURCES or (doc.get("withdrawn_via") == STOP_VIA and not _is_superuser(frappe.session.user))
	):
		return doc.name
	if name and status in (PENDING, "Implied") and doc.status in ("Express", "Withdrawn"):
		return doc.name
	if name and status == "Implied" and doc.status == PENDING:
		return doc.name
	if not name:
		doc.update({"phone": number, "company": company, "source": source, "branch": branch, "customer": customer,
			"captured_by": captured_by or frappe.session.user, "captured_at": now})
	if status == "Withdrawn":
		doc.update({"status": "Withdrawn", "withdrawn_at": now, "withdrawn_via": source})
	else:
		doc.update({"status": status, "source": source, "consent_text": consent_text, "consent_text_version": consent_text_version,
			"captured_by": captured_by or frappe.session.user, "captured_at": now, "withdrawn_at": None, "withdrawn_via": None})
		if status == PENDING:
			doc.requested_at = now
		elif status == "Express":
			doc.confirmed_via = confirmed_via
		if branch:
			doc.branch = branch
		if customer:
			doc.customer = customer
	doc.flags.ury_sms_internal = True
	doc.flags.ignore_permissions = True  # VEYQON: AP-9 -- callers checked permission or a verified token / HMAC
	doc.save()
	return doc.name


def confirm_pending_consent(phone):
	"""VEYQON: H1 -- a YES reply turns this phone's recent pending requests into Express, keeping the
	wording, version and request time the guest saw. Never after a STOP. Returns the count."""
	if frappe.db.exists(DT_CONSENT, {"phone": phone, "company": ("is", "not set"), "status": "Withdrawn"}):
		return 0
	rows = frappe.get_all(
		DT_CONSENT,
		filters={"phone": phone, "status": PENDING, "requested_at": [">=", now_datetime() - timedelta(days=PENDING_CONFIRM_DAYS)]},
		fields=["company", "source", "consent_text", "consent_text_version", "branch"],
	)
	for r in rows:
		record_consent(phone, r.company, "Express", r.source, r.consent_text, r.consent_text_version,
			branch=r.branch, captured_by="Guest", confirmed_via="Inbound YES")
	return len(rows)


def lift_gateway_stop(phone):
	"""VEYQON: an inbound START / YES from the number lifts its gateway STOP so staff may record new
	consent in person. Rows stay Withdrawn: nothing is sent until that new consent is recorded."""
	for name in frappe.get_all(DT_CONSENT, filters={"phone": phone, "status": "Withdrawn", "withdrawn_via": STOP_VIA}, pluck="name"):
		doc = frappe.get_doc(DT_CONSENT, name)
		doc.withdrawn_via = STOP_LIFTED_VIA
		doc.flags.ury_sms_internal = True
		doc.flags.ignore_permissions = True  # VEYQON: AP-8 -- HMAC-verified inbound message from that number
		doc.save()


def withdraw_everywhere(phone, via):
	"""OQ-6 default: withdraw every consent row for the phone, plus one company-less Withdrawn row."""
	for name in frappe.get_all(DT_CONSENT, filters={"phone": phone, "status": ["!=", "Withdrawn"]}, pluck="name"):
		record_consent(phone, frappe.db.get_value(DT_CONSENT, name, "company"), "Withdrawn", via, "", "", captured_by="Guest")
	if not frappe.db.exists(DT_CONSENT, {"phone": phone, "company": ("is", "not set"), "status": "Withdrawn"}):
		record_consent(phone, None, "Withdrawn", via, "", "", captured_by="Guest")


# ---------------------------------------------------------------------------
# Background job
# ---------------------------------------------------------------------------

def send_message(name):
	row = frappe.db.get_value(DT_MESSAGE, name, ["name", "phone", "body", "status", "campaign"], as_dict=True, for_update=True)
	if not row or row.status != "Queued":
		return  # already handled: a retry never sends twice
	if _withdrawn_anywhere(row.phone):
		return _finish(row, "Suppressed", "opted out")
	if row.campaign and frappe.db.get_value(DT_CAMPAIGN, row.campaign, "status") == "Cancelled":
		return _finish(row, "Suppressed", "campaign cancelled")
	if not _gateway_configured():
		return _finish(row, "Failed", "SMS Settings not configured")
	try:
		_gateway_send(row.phone, row.body)
	except Exception as e:
		return _finish(row, "Failed", type(e).__name__)  # never the gateway URL or response
	_finish(row, "Sent")


def _gateway_send(phone, body):
	from frappe.core.doctype.sms_settings import sms_settings

	send = getattr(sms_settings, "_send_sms", None) or sms_settings.send_sms
	send([phone], body, success_msg=False)  # one recipient per call: an exception means this one failed


def _finish(row, status, reason=None):
	values = {"status": status, "reason": reason}
	if status == "Sent":
		values["sent_at"] = now_datetime()
	frappe.db.set_value(DT_MESSAGE, row.name, values, update_modified=False)
	if row.get("campaign"):
		_refresh_campaign_counts(row.campaign)


def _refresh_campaign_counts(campaign):
	frappe.db.set_value(DT_CAMPAIGN, campaign, {
		"sent_count": frappe.db.count(DT_MESSAGE, {"campaign": campaign, "status": "Sent"}),
		"failed_count": frappe.db.count(DT_MESSAGE, {"campaign": campaign, "status": "Failed"}),
	}, update_modified=False)


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------

def _audience(policy, campaign=None, limit=None):
	"""Express consents of the branch's company, minus Withdrawn anywhere, minus phones sent a
	promotion within promo_min_days, minus phones this campaign already has a row for."""
	params = {
		"company": _company(policy.get("branch")),
		"since": now_datetime() - timedelta(days=cint(policy.get("promo_min_days"))),
		"campaign": campaign or "",
		"live": LIVE,
	}
	rows = frappe.db.sql(
		"""
		select c.phone from `tabURY SMS Consent` c
		where c.company = %(company)s and c.status = 'Express'
		and not exists (select 1 from `tabURY SMS Consent` w where w.phone = c.phone and w.status = 'Withdrawn')
		and not exists (select 1 from `tabURY SMS Message` m where m.phone = c.phone and m.kind = 'Promotion'
			and m.status in %(live)s and m.queued_at >= %(since)s)
		and not exists (select 1 from `tabURY SMS Message` m2 where m2.phone = c.phone and m2.campaign = %(campaign)s)
		order by c.phone
		""" + (f" limit {cint(limit)}" if limit else ""),
		params,
	)
	return [r[0] for r in rows]


def _campaign_plan(doc):
	policy = _policy(doc.branch)
	plan = {"recipients": 0, "segments_per_message": 0, "estimated_segments": 0, "estimated_cost": 0, "currency": None, "blocked_reason": None}
	if not policy:
		plan["blocked_reason"] = _("This branch has no SMS policy")
		return plan
	text = promotion_text(policy, doc.message, doc.message_fr)
	per = count_segments(text + suffix_for(policy)) if text else 0
	recipients = len(_audience(policy))
	now = now_datetime()
	plan.update({
		"recipients": recipients,
		"segments_per_message": per,
		"estimated_segments": recipients * per,
		"estimated_cost": flt(recipients * per * flt(policy.get("cost_per_segment")), 2),
		"currency": frappe.get_cached_value("Company", _company(doc.branch), "default_currency"),
	})
	used, cap = _month_segments(doc.branch, now), cint(policy.get("monthly_segment_cap"))
	at = to_local(doc.scheduled_at or now, branch_tz(doc.branch)).time()
	if not cint(policy.get("enabled")):
		reason = _("SMS is turned off in this branch's SMS policy")
	elif not cint(policy.get("promotions_enabled")):
		reason = _("Promotions are turned off in this branch's SMS policy")
	elif not text:
		reason = _("Write the message first")
	elif has_shortener(doc.message) or has_shortener(doc.message_fr):
		reason = _("Link shorteners (bit.ly and similar) are not allowed. Use the full link.")
	elif per > max(cint(policy.get("max_segments")), 1):
		reason = _("The message is {0} segments long; the policy allows {1}").format(per, policy.get("max_segments"))
	elif not recipients:
		reason = _("No one can receive this promotion (express consent is required)")
	elif used + recipients * per > cap:
		reason = _("Sending would pass the monthly segment cap ({0} of {1} used)").format(used, cap)
	elif in_quiet_hours(at, get_time(policy.get("quiet_start")), get_time(policy.get("quiet_end"))):
		reason = _("The scheduled time is inside quiet hours")
	else:
		reason = None
	plan["blocked_reason"] = reason
	return plan


def _staff_campaign(campaign, ptype):
	doc = frappe.get_doc(DT_CAMPAIGN, campaign)
	doc.check_permission(ptype)
	assert_user_branch(doc.branch)
	return doc


@frappe.whitelist(methods=["POST"])
def preview_campaign(campaign):
	return _campaign_plan(_staff_campaign(campaign, "read"))


@frappe.whitelist(methods=["POST"])
def schedule_campaign(campaign):
	doc = _staff_campaign(campaign, "write")
	if not set(frappe.get_roles()) & set(MANAGER_ROLES):
		frappe.throw(_("Only a URY Manager can schedule a campaign"), frappe.PermissionError)
	if frappe.db.get_value(DT_CAMPAIGN, doc.name, "status", for_update=True) != "Draft":
		frappe.throw(_("Only a draft campaign can be scheduled"))
	plan = _campaign_plan(doc)
	if plan["blocked_reason"]:
		frappe.throw(plan["blocked_reason"])
	doc.update({
		"status": "Scheduled",
		"scheduled_at": doc.scheduled_at or now_datetime(),
		"recipients": plan["recipients"],
		"estimated_segments": plan["estimated_segments"],
		"estimated_cost": plan["estimated_cost"],
		"approved_by": frappe.session.user,
	})
	doc.flags.ury_sms_internal = True
	doc.save()
	return plan


@frappe.whitelist(methods=["POST"])
def cancel_campaign(campaign):
	doc = _staff_campaign(campaign, "write")
	if frappe.db.get_value(DT_CAMPAIGN, doc.name, "status", for_update=True) not in ("Draft", "Scheduled", "Sending"):
		frappe.throw(_("This campaign can no longer be cancelled"))
	doc.status = "Cancelled"
	doc.flags.ury_sms_internal = True
	doc.save()
	frappe.db.sql(
		"update `tabURY SMS Message` set status='Suppressed', reason='campaign cancelled' where campaign=%s and status in ('Queued', 'Deferred')",
		doc.name,
	)
	return {"status": "Cancelled"}


# ---------------------------------------------------------------------------
# Staff endpoints
# ---------------------------------------------------------------------------

@frappe.whitelist(methods=["POST"])
def capture_sms_consent(phone, branch, source, consent_text_version, confirm_previous_opt_out=0):
	"""OD-23 (b): express consent read to / signed by the customer, with the staff user recorded.
	VEYQON: new express consent after an opt-out (CASL allows it): over a staff / company withdrawal
	only after the UI confirm step (`needs_confirm` answer, then confirm_previous_opt_out=1); over a
	gateway STOP not lifted by START / YES only for a System Manager. The company row and the
	company-less row both get the fresh proof."""
	frappe.has_permission(DT_CONSENT, "create", throw=True)
	assert_user_branch(branch)
	if source not in ("Verbal", "Written"):
		frappe.throw(_("Source must be Verbal or Written"))
	policy = _policy(branch)
	if not policy:
		frappe.throw(_("This branch has no SMS policy"))
	if not policy.get("consent_text") or policy.get("consent_text_version") != consent_text_version:
		frappe.throw(_("The consent wording has changed. Reload and read the current wording to the customer."))
	number = normalize_phone(phone)
	if not number:
		frappe.throw(_("Enter a valid phone number"))
	company = _company(branch)
	if frappe.db.exists(DT_CONSENT, {"phone": number, "status": "Withdrawn", "withdrawn_via": STOP_VIA}) and not _is_superuser(frappe.session.user):
		frappe.throw(_("This number replied STOP. Only a START or YES text from that number (or a System Manager) can lift it."))
	opted_out = {
		key: bool(frappe.db.exists(DT_CONSENT, {"phone": number, "company": value, "status": "Withdrawn"}))
		for key, value in (("company", company), ("global", ("is", "not set")))
	}
	if any(opted_out.values()) and not cint(confirm_previous_opt_out):
		return {"needs_confirm": True, "message": _("This person previously opted out of texts. Record new consent only if they agreed again just now.")}
	args = (source, policy.get("consent_text"), policy.get("consent_text_version"))
	name = record_consent(number, company, "Express", *args, branch=branch, captured_by=frappe.session.user)
	if opted_out["global"]:
		record_consent(number, None, "Express", *args, branch=branch, captured_by=frappe.session.user)
	return {"name": name}


@frappe.whitelist(methods=["POST"])
def withdraw_sms_consent(phone, branch):
	frappe.has_permission(DT_CONSENT, "write", throw=True)
	assert_user_branch(branch)
	number = normalize_phone(phone)
	if not number:
		frappe.throw(_("Enter a valid phone number"))
	name = record_consent(number, _company(branch), "Withdrawn", "Staff", "", "", branch=branch, captured_by=frappe.session.user)
	# VEYQON: H1 -- plus the company-less row that every send checks, so no company keeps texting this number.
	record_consent(number, None, "Withdrawn", "Staff", "", "", captured_by=frappe.session.user)
	return {"name": name}


@frappe.whitelist(methods=["POST"])
def get_sms_overview(branch=None):
	"""Gateway status for the policy banner; with a branch also the consent wording and log KPIs."""
	if not any(frappe.has_permission(dt, "read") for dt in SMS_DOCTYPES):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	out = {"gateway_configured": _gateway_configured()}
	if not branch:
		return out
	assert_user_branch(branch)
	policy = _policy(branch)
	now = now_datetime()
	counts = dict(frappe.db.sql(
		"select status, count(*) from `tabURY SMS Message` where branch=%s and queued_at >= %s group by status",
		(branch, datetime.combine(getdate(now), time())),
	))
	keys = ("enabled", "business_name", "consent_text", "consent_text_version", "monthly_segment_cap", "daily_cap", "promotions_enabled")
	out.update({
		"policy": {k: policy.get(k) for k in keys} if policy else None,
		"today": {s: cint(counts.get(s)) for s in ("Sent", "Failed", "Suppressed")},
		"month_segments": _month_segments(branch, now),
	})
	return out


# ---------------------------------------------------------------------------
# Inbound opt-out (AP-8)
# ---------------------------------------------------------------------------

@frappe.whitelist(allow_guest=True, methods=["POST"])
def sms_inbound_webhook():
	"""Body {"from", "text"}; header X-URY-Signature: hex HMAC-SHA256 of the raw body with site_config
	`ury_sms_webhook_secret`. A STOP word withdraws consent everywhere; YES confirms pending online
	requests (VEYQON: H1); anything else is ignored. Same answer either way, replays are no-ops,
	and nothing here sends a message."""
	from ury.ury.api.self_ordering import _throttle

	_throttle("sms_inbound", getattr(frappe.local, "request_ip", None), 600, 600)
	raw = frappe.request.get_data() or b""
	if not verify_signature(frappe.conf.get(WEBHOOK_SECRET_KEY), raw, frappe.get_request_header("X-URY-Signature")):
		frappe.throw(_("Invalid signature"), frappe.PermissionError)
	try:
		event = json.loads(raw)
	except ValueError:
		event = None
	if not isinstance(event, dict):
		frappe.throw(_("Invalid payload"), frappe.ValidationError)
	phone = normalize_phone(event.get("from"))
	if phone and is_stop_keyword(event.get("text")):
		withdraw_everywhere(phone, "Inbound STOP")
	elif phone and (is_yes_keyword(event.get("text")) or is_start_keyword(event.get("text"))):
		lift_gateway_stop(phone)
		confirm_pending_consent(phone)
	return {"ok": True}


# ---------------------------------------------------------------------------
# Doc event + scheduler (wired in hooks.py, spec 19 §5)
# ---------------------------------------------------------------------------

def _reservation_context(doc):
	return {
		"branch": doc.branch,
		"time": format_local_time(to_local(doc.reserved_at, branch_tz(doc.branch))),
		"pax": cint(doc.no_of_pax),
		"reserved_at": doc.reserved_at,
	}


def _already_sent(reference_name, kind):
	return frappe.db.exists(DT_MESSAGE, {"reference_doctype": "URY Table Reservation", "reference_name": reference_name, "kind": kind})


def on_reservation_update(doc, method=None):
	"""AC-S6: one confirmation when the status becomes Confirmed, to the reservation's own phone."""
	if doc.status != "Confirmed" or not doc.get("customer_phone") or not doc.has_value_changed("status"):
		return
	if _already_sent(doc.name, "Reservation Confirm"):
		return
	queue_transactional("Reservation Confirm", doc.customer_phone, doc.branch, doc.doctype, doc.name, _reservation_context(doc))


def queue_reservation_reminders():
	now = now_datetime()
	for policy in frappe.get_all(DT_POLICY, filters={"enabled": 1, "reservation_reminder_enabled": 1}, fields=["branch", "reminder_hours_before"]):
		lead = timedelta(hours=cint(policy.reminder_hours_before))
		if not lead:
			continue
		for r in frappe.get_all(
			"URY Table Reservation",
			filters=[["branch", "=", policy.branch], ["status", "=", "Confirmed"], ["customer_phone", "is", "set"],
				["reserved_at", ">", now], ["reserved_at", "<=", now + lead]],  # VEYQON: L4 -- late confirmations too; _already_sent dedupes
			fields=["name", "branch", "customer_phone", "reserved_at", "no_of_pax"],
		):
			if not _already_sent(r.name, "Reservation Reminder"):  # AC-S7
				queue_transactional("Reservation Reminder", r.customer_phone, r.branch, "URY Table Reservation", r.name, _reservation_context(r))


def release_deferred():
	for name in frappe.get_all(DT_MESSAGE, filters={"status": "Deferred", "send_after": ["<=", now_datetime()]}, pluck="name"):
		frappe.db.set_value(DT_MESSAGE, name, "status", "Queued", update_modified=False)
		frappe.enqueue("ury.ury.api.sms.send_message", queue="short", name=name, enqueue_after_commit=True)


def process_campaigns():
	now = now_datetime()
	budget = {}  # branch -> recipients left this run
	for c in frappe.get_all(DT_CAMPAIGN, filters={"status": ["in", ["Scheduled", "Sending"]]},
			fields=["name", "branch", "status", "scheduled_at", "message", "message_fr"], order_by="scheduled_at asc"):
		if c.status == "Scheduled" and c.scheduled_at and get_datetime(c.scheduled_at) > now:
			continue
		policy = _policy(c.branch)
		if not policy or not cint(policy.get("enabled")) or not cint(policy.get("promotions_enabled")):
			continue  # paused until the policy allows promotions again
		if in_quiet_hours(to_local(now, branch_tz(c.branch)).time(), get_time(policy.get("quiet_start")), get_time(policy.get("quiet_end"))):
			continue
		left = budget.setdefault(c.branch, CAMPAIGN_BATCH)
		if not left:
			continue
		if c.status == "Scheduled":
			frappe.db.set_value(DT_CAMPAIGN, c.name, "status", "Sending", update_modified=False)
		batch = _audience(policy, campaign=c.name, limit=left)
		text = promotion_text(policy, c.message, c.message_fr)
		for phone in batch:
			_queue(policy, "Promotion", phone, text, DT_CAMPAIGN, c.name, campaign=c.name)
		budget[c.branch] = left - len(batch)
		if len(batch) < left:
			frappe.db.set_value(DT_CAMPAIGN, c.name, "status", "Sent", update_modified=False)
			_refresh_campaign_counts(c.name)


def purge_sms_messages():
	"""OD-22: message rows (phone + body) are kept 90 days. Consent records are kept (CASL proof).
	VEYQON: M7 -- the core `SMS Log` row Frappe's send_sms wrote for each sent URY message goes too.
	Matched exactly (same body, the one recipient, sent_on on the queue / send date), one log row per
	URY message, so another app's SMS Log rows are never touched."""
	cutoff = now_datetime() - timedelta(days=RETENTION_DAYS)
	if frappe.db.table_exists("SMS Log"):
		logs = []
		for m in frappe.get_all(DT_MESSAGE, filters={"creation": ["<", cutoff], "status": "Sent"},
				fields=["phone", "body", "queued_at", "sent_at"], limit_page_length=5000):
			found = frappe.db.sql(
				"select name from `tabSMS Log` where message=%s and requested_numbers=%s and sent_on between %s and %s"
				" and name not in %s order by creation limit 1",
				(m.body, m.phone, getdate(m.queued_at), getdate(m.sent_at or m.queued_at), tuple(logs) or ("",)),
			)
			if found:
				logs.append(found[0][0])
		if logs:
			frappe.db.delete("SMS Log", {"name": ["in", logs]})
	frappe.db.delete(DT_MESSAGE, {"creation": ["<", cutoff]})


# ---------------------------------------------------------------------------
# Permission hooks (spec 19 §5): branch scoping for the four SMS doctypes
# ---------------------------------------------------------------------------

def _is_superuser(user):
	return user == "Administrator" or "System Manager" in frappe.get_roles(user)


def _user_companies(user):
	branches = user_branches(user)
	return {c for c in frappe.get_all("Branch", filters={"name": ["in", branches]}, pluck="company") if c} if branches else set()


def query_conditions(user=None, doctype=None):
	user = user or frappe.session.user
	if _is_superuser(user):
		return ""
	branches = user_branches(user)
	if doctype not in SMS_DOCTYPES or not branches:
		return "1=0"  # fail closed
	table = f"`tab{doctype}`"
	cond = f"{table}.branch in ({', '.join(frappe.db.escape(b) for b in branches)})"
	if doctype == DT_CONSENT:
		companies = sorted(_user_companies(user))
		if companies:
			cond = f"({cond} or (ifnull({table}.branch, '') = '' and {table}.company in ({', '.join(frappe.db.escape(c) for c in companies)})))"
	return cond


def has_permission(doc, ptype=None, user=None):
	user = user or frappe.session.user
	if _is_superuser(user):
		return True
	branch = doc.get("branch")
	if branch:
		return branch in user_branches(user)
	if doc.doctype == DT_CONSENT and doc.get("company"):
		return doc.company in _user_companies(user)
	return bool(doc.is_new())  # a new record without a branch yet: the required field stops the save
