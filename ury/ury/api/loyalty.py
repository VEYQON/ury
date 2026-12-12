# VEYQON: AP-2 / AP-3 loyalty points at the POS (Q-Restaurant spec 19 §3.1).
# ERPNext owns earning and redemption; this module only exposes a narrow read for the
# till and the walk-in rule shared by make_invoice and the POS Invoice validate hook.

import math

import frappe
from frappe import _
from frappe.utils import cint, flt, nowdate

from ury.ury_pos.api import assert_billing_user, assert_user_branch


def walk_in_customers(pos_profile, branch=None):
	"""VEYQON: AP-3 customers shared by anonymous sales, who never earn or redeem points: the
	POS Profile's default and per-order-type customers, and every URY Self Ordering Profile
	default customer on the branch."""
	names = set()
	if pos_profile:
		profile = frappe.get_cached_doc("POS Profile", pos_profile)
		names.add(profile.get("customer"))
		names.update(row.get("customer") for row in (profile.get("custom_order_type_customers") or []))
		branch = branch or profile.get("branch")
	if branch:
		names.update(
			frappe.get_all("URY Self Ordering Profile", filters={"branch": branch}, pluck="default_customer")
		)
	names.discard(None)
	names.discard("")
	return names


def _next_expiry(customer, program, company):
	"""Earliest unexpired earned entry that still has points left after FIFO redemptions."""
	from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
		get_loyalty_point_entries,
		get_redemption_details,
	)

	redeemed = get_redemption_details(customer, program, company)
	for entry in get_loyalty_point_entries(customer, program, company):
		left = cint(entry.loyalty_points) + cint(redeemed.get(entry.name) or 0)
		if left > 0:
			return {"date": str(entry.expiry_date), "points": left}
	return None


@frappe.whitelist(methods=["POST"])
def get_customer_loyalty(customer, pos_profile):
	"""VEYQON: AP-2 the till's loyalty view of one customer. Company from the POS Profile, never
	the client. Returns a fixed DTO: no program accounts, cost centre or collection rules."""
	assert_billing_user(pos_profile)
	profile = frappe.get_cached_doc("POS Profile", pos_profile)
	assert_user_branch(profile.branch)
	frappe.has_permission("Customer", "read", doc=customer, throw=True)

	if customer in walk_in_customers(pos_profile, profile.branch):
		return {"enrolled": False, "walk_in": True}
	company = profile.company
	program = frappe.db.get_value("Customer", customer, "loyalty_program")
	if not program:
		return {"enrolled": False}
	meta = frappe.db.get_value("Loyalty Program", program, ["company", "conversion_factor"], as_dict=True)
	if not meta or meta.company != company:
		return {"enrolled": False}

	from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
		get_loyalty_program_details_with_points,
	)

	details = get_loyalty_program_details_with_points(customer, program, company=company, silent=True)
	points = cint(details.get("loyalty_points"))
	conversion_factor = flt(meta.conversion_factor)
	return {
		"enrolled": True,
		"program": program,
		"tier": details.get("tier_name") or None,
		"points": points,
		"conversion_factor": conversion_factor,
		"value": flt(points * conversion_factor, 2),
		"collection_factor": flt(details.get("collection_factor")) or None,
		"next_expiry": _next_expiry(customer, program, company),
		"currency": profile.currency,
	}


def redemption_points(value):
	"""VEYQON: AP-1 make_invoice's redeemLoyaltyPoints → whole points (0 = no redemption)."""
	if value in (None, "", 0, "0"):
		return 0
	try:
		number = float(value)
	except (TypeError, ValueError):
		number = None
	if number is None or not math.isfinite(number) or number != int(number) or number < 0:  # VEYQON: L1
		frappe.throw(_("Points must be a whole number"))
	return int(number)


def assert_points_available(customer, company, program, points, on_date=None):
	"""VEYQON: H2 / AP-1 -- the customer's live balance by a locking read (latest committed entries,
	a concurrent redemption's entry included), same sum as ERPNext's get_loyalty_details. Call it
	after the Customer row lock."""
	on_date = on_date or nowdate()
	available = flt(frappe.db.sql(
		"""select coalesce(sum(loyalty_points), 0) from `tabLoyalty Point Entry`
		where customer=%s and company=%s and loyalty_program=%s and expiry_date>=%s and posting_date<=%s
		for update""",
		(customer, company, program, on_date, on_date),
	)[0][0])
	if available < cint(points):
		frappe.throw(_("This customer only has {0} points").format(cint(available)))


def apply_redemption(invoice, points):
	"""VEYQON: AP-1 / AP-3 state the redemption on a draft: 0 clears all three fields; otherwise
	lock the Customer row first (H2), refuse walk-ins and merged bills, check the balance with a
	locking read, then let ERPNext's validate check total and company on save (and again at submit)."""
	if not points:
		invoice.redeem_loyalty_points = 0
		invoice.loyalty_points = 0
		invoice.loyalty_amount = 0
		return
	frappe.db.get_value("Customer", invoice.customer, "name", for_update=True)
	if invoice.customer in walk_in_customers(invoice.pos_profile, invoice.get("branch")):
		frappe.throw(_("Walk-in customers can't redeem points"))
	if invoice.get("custom_merged_pos_invoice"):
		frappe.throw(_("Points can't be redeemed on a merged bill"))
	program = frappe.db.get_value("Customer", invoice.customer, "loyalty_program")
	if not program:
		frappe.throw(_("Customer isn't in a loyalty program"))
	assert_points_available(invoice.customer, invoice.get("company"), program, points, invoice.get("posting_date"))
	invoice.loyalty_program = program
	invoice.redeem_loyalty_points = 1
	invoice.loyalty_points = points
