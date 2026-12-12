# VEYQON: spec 19 §3.1 loyalty (AC-L2, AC-L7, AC-L8, AP-1..AP-3). Mock style, like
# ury/ury/hooks/test_veyqon_payment_safety.py: no DB round trips.

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ury.ury.api import loyalty
from ury.ury.hooks import ury_pos_invoice as hook

LY = "ury.ury.api.loyalty"
HK = "ury.ury.hooks.ury_pos_invoice"


def _profile(**kw):
	base = dict(customer="Walk In", custom_order_type_customers=[frappe._dict(customer="Takeaway Guest")],
		branch="B1", company="Co", currency="CAD")
	base.update(kw)
	return frappe._dict(base)


class _Inv(frappe._dict):
	pass


def _inv(**kw):
	base = dict(name="INV-1", customer="Alice", pos_profile="P", branch="B1", custom_merged_pos_invoice=None,
		redeem_loyalty_points=0, loyalty_points=0, loyalty_amount=0, loyalty_program=None, payments=[])
	base.update(kw)
	return _Inv(base)


class TestWalkInCustomers(FrappeTestCase):
	def test_profile_default_order_type_and_self_order_defaults(self):
		with patch(f"{LY}.frappe.get_cached_doc", return_value=_profile()), \
			patch(f"{LY}.frappe.get_all", return_value=["Kiosk Guest", None]) as get_all:
			names = loyalty.walk_in_customers("P")
		self.assertEqual(names, {"Walk In", "Takeaway Guest", "Kiosk Guest"})
		self.assertEqual(get_all.call_args.kwargs["filters"], {"branch": "B1"})


class TestGetCustomerLoyalty(FrappeTestCase):
	def _call(self, customer="Alice", program="LP", lp_company="Co", details=None, entries=(), redeemed=None):
		db_values = {"Customer": program, "Loyalty Program": frappe._dict(company=lp_company, conversion_factor=0.01)}
		details = details or frappe._dict(loyalty_points=500, tier_name="Silver", collection_factor=1,
			expense_account="Exp - Co", cost_center="Main - Co", collection_rules=[{"x": 1}])
		lpe = MagicMock()
		lpe.get_loyalty_point_entries.return_value = list(entries)
		lpe.get_redemption_details.return_value = frappe._dict(redeemed or {})
		lp = MagicMock()
		lp.get_loyalty_program_details_with_points.return_value = details
		mods = {
			"erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry": lpe,
			"erpnext.accounts.doctype.loyalty_program.loyalty_program": lp,
		}
		with patch.dict("sys.modules", mods), \
			patch(f"{LY}.assert_billing_user") as billing, \
			patch(f"{LY}.assert_user_branch") as branch, \
			patch(f"{LY}.frappe.has_permission") as perm, \
			patch(f"{LY}.frappe.get_cached_doc", return_value=_profile()), \
			patch(f"{LY}.frappe.get_all", return_value=[]), \
			patch(f"{LY}.frappe.db.get_value", side_effect=lambda dt, *a, **k: db_values[dt]):
			out = loyalty.get_customer_loyalty(customer, "P")
		return out, billing, branch, perm, lp

	def test_post_only(self):
		src = inspect.getsource(loyalty.get_customer_loyalty)
		self.assertIn('@frappe.whitelist(methods=["POST"])', src)

	def test_checks_billing_branch_and_customer_read_first(self):
		_, billing, branch, perm, _lp = self._call()
		billing.assert_called_once_with("P")
		branch.assert_called_once_with("B1")
		perm.assert_called_once_with("Customer", "read", doc="Alice", throw=True)

	def test_refusal_propagates(self):
		with patch(f"{LY}.assert_billing_user", side_effect=frappe.PermissionError("no")):
			with self.assertRaises(frappe.PermissionError):
				loyalty.get_customer_loyalty("Alice", "P")

	def test_dto_has_only_the_listed_keys_and_company_from_profile(self):
		out, *_rest, lp = self._call(entries=[frappe._dict(name="E1", loyalty_points=100, expiry_date="2027-01-01"),
			frappe._dict(name="E2", loyalty_points=400, expiry_date="2027-06-01")], redeemed={"E1": -100})
		self.assertEqual(set(out), {"enrolled", "program", "tier", "points", "conversion_factor", "value",
			"collection_factor", "next_expiry", "currency"})
		self.assertEqual(out["points"], 500)
		self.assertEqual(out["value"], 5.0)
		self.assertEqual(out["tier"], "Silver")
		# E1 fully redeemed (FIFO), so the next expiry is E2's
		self.assertEqual(out["next_expiry"], {"date": "2027-06-01", "points": 400})
		self.assertEqual(lp.get_loyalty_program_details_with_points.call_args.kwargs["company"], "Co")
		for banned in ("expense_account", "cost_center", "collection_rules"):
			self.assertNotIn(banned, out)

	def test_walk_in_not_enrolled_and_other_company(self):
		self.assertEqual(self._call(customer="Walk In")[0], {"enrolled": False, "walk_in": True})
		self.assertEqual(self._call(program=None)[0], {"enrolled": False})
		self.assertEqual(self._call(lp_company="Other Co")[0], {"enrolled": False})


class TestRedemption(FrappeTestCase):
	def test_points_must_be_whole(self):
		for v in (None, "", 0, "0"):
			self.assertEqual(loyalty.redemption_points(v), 0)
		self.assertEqual(loyalty.redemption_points("200"), 200)
		for bad in ("1.5", 2.5, "abc", -3):
			with self.assertRaisesRegex(frappe.ValidationError, "whole number"):
				loyalty.redemption_points(bad)

	def test_l1_non_finite_is_a_validation_error(self):
		for bad in ("inf", "-inf", "nan", float("inf"), float("nan"), "1e400"):
			with self.assertRaisesRegex(frappe.ValidationError, "whole number", msg=bad):
				loyalty.redemption_points(bad)

	def _apply(self, inv, points, program="LP", walk_ins=(), available=1000, calls=None):
		calls = calls if calls is not None else []

		def gv(dt, n, f, **k):
			calls.append(("get_value", dt, f, k.get("for_update")))
			return n if f == "name" else program

		def sql(query, params):
			calls.append(("sql", query, params))
			return [(available,)]

		with patch(f"{LY}.walk_in_customers", side_effect=lambda *a: calls.append("walk_in") or set(walk_ins)), \
			patch(f"{LY}.frappe.db.get_value", side_effect=gv) as get_value, patch(f"{LY}.frappe.db.sql", side_effect=sql), \
			patch(f"{LY}.nowdate", return_value="2026-12-12"):
			loyalty.apply_redemption(inv, points)
		return get_value

	def test_zero_clears_all_three_fields(self):
		inv = _inv(redeem_loyalty_points=1, loyalty_points=200, loyalty_amount=2)
		self._apply(inv, 0)
		self.assertEqual((inv.redeem_loyalty_points, inv.loyalty_points, inv.loyalty_amount), (0, 0, 0))

	def test_redeem_locks_customer_and_sets_program(self):
		inv = _inv()
		gv = self._apply(inv, 200)
		self.assertEqual(gv.call_args_list[0].args, ("Customer", "Alice", "name"))
		self.assertTrue(gv.call_args_list[0].kwargs.get("for_update"))
		self.assertEqual((inv.redeem_loyalty_points, inv.loyalty_points, inv.loyalty_program), (1, 200, "LP"))

	def test_h2_lock_is_first_then_locking_balance_read(self):
		calls = []
		self._apply(_inv(company="Co"), 200, calls=calls)
		self.assertEqual(calls[0], ("get_value", "Customer", "name", True))
		query, params = calls[-1][1:]
		self.assertIn("`tabLoyalty Point Entry`", query)
		self.assertIn("for update", query.lower())
		self.assertEqual(params[:3], ("Alice", "Co", "LP"))
		calls = []
		with self.assertRaisesRegex(frappe.ValidationError, "Walk-in"):
			self._apply(_inv(customer="Walk In"), 10, walk_ins={"Walk In"}, calls=calls)
		self.assertEqual(calls[0], ("get_value", "Customer", "name", True))

	def test_h2_short_balance_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "only has 150 points"):
			self._apply(_inv(company="Co"), 200, available=150)

	def test_refusals(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Walk-in"):
			self._apply(_inv(customer="Walk In"), 10, walk_ins={"Walk In"})
		with self.assertRaisesRegex(frappe.ValidationError, "merged bill"):
			self._apply(_inv(custom_merged_pos_invoice="INV-2"), 10)
		with self.assertRaisesRegex(frappe.ValidationError, "loyalty program"):
			self._apply(_inv(), 10, program=None)


class TestWalkInGuardHook(FrappeTestCase):
	"""AC-L7: the validate hook clears loyalty_program for walk-ins, so nothing is earned."""

	def _guard(self, inv, walk_ins, ury=True):
		with patch(f"{HK}.walk_in_customers", return_value=set(walk_ins)), patch(f"{HK}._is_ury_invoice", return_value=ury):
			hook.guard_walk_in_loyalty(inv)

	def test_m1_non_ury_invoice_untouched(self):
		inv = _inv(customer="Walk In", loyalty_program="LP", redeem_loyalty_points=1, loyalty_points=5)
		self._guard(inv, {"Walk In"}, ury=False)
		self.assertEqual((inv.loyalty_program, inv.redeem_loyalty_points), ("LP", 1))

	def _changed(self, inv, changed, ury=True):
		inv.is_new = lambda: False
		inv.has_value_changed = lambda f: changed and f == "customer"
		with patch(f"{HK}._is_ury_invoice", return_value=ury):
			hook.clear_redemption_on_customer_change(inv)

	def test_m6_customer_change_clears_saved_redemption(self):
		inv = _inv(redeem_loyalty_points=1, loyalty_points=200, loyalty_amount=2)
		self._changed(inv, True)
		self.assertEqual((inv.redeem_loyalty_points, inv.loyalty_points, inv.loyalty_amount), (0, 0, 0))
		for changed, ury in ((False, True), (True, False)):
			inv = _inv(redeem_loyalty_points=1, loyalty_points=200, loyalty_amount=2)
			self._changed(inv, changed, ury)
			self.assertEqual(inv.loyalty_points, 200, (changed, ury))

	def test_walk_in_never_earns(self):
		inv = _inv(customer="Walk In", loyalty_program="LP")
		self._guard(inv, {"Walk In"})
		self.assertIsNone(inv.loyalty_program)

	def test_walk_in_redemption_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Walk-in"):
			self._guard(_inv(customer="Walk In", loyalty_program="LP", redeem_loyalty_points=1, loyalty_points=5), {"Walk In"})

	def test_named_customer_untouched(self):
		inv = _inv(loyalty_program="LP")
		self._guard(inv, {"Walk In"})
		self.assertEqual(inv.loyalty_program, "LP")

	def test_validate_runs_the_guard_and_card_check(self):
		src = inspect.getsource(hook.validate)
		self.assertIn("guard_walk_in_loyalty(doc)", src)
		self.assertIn("validate_card_references(doc)", src)
		self.assertIn("clear_redemption_on_customer_change(doc)", inspect.getsource(hook.before_validate))


class TestOnlineCompletedOnSubmit(FrappeTestCase):
	"""C-4: an Online order is marked Completed at submit; no-op for every other bill."""

	def _submit(self, doc):
		with patch(f"{HK}.sync_merged_invoice"), patch(f"{HK}.release_merged_tables"):
			hook.on_submit(doc, "on_submit")

	def test_online_marked_completed(self):
		doc = MagicMock()
		doc.get.side_effect = lambda k, d=None: "Online" if k == "custom_order_source" else d
		self._submit(doc)
		doc.db_set.assert_called_once_with("custom_online_status", "Completed", update_modified=False)

	def test_other_sources_untouched(self):
		doc = MagicMock()
		doc.get.return_value = None
		self._submit(doc)
		doc.db_set.assert_not_called()
