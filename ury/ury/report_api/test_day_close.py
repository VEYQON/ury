import unittest
from unittest.mock import patch

import frappe

from ury.ury.report_api.day_close import get_close_day_checklist


def _get_all_by_doctype(fulfilment_rows):
	def get_all(doctype, *args, **kwargs):
		if doctype == "POS Profile":
			return []
		if doctype == "URY Fulfilment Record":
			return fulfilment_rows
		if doctype in ("URY Fulfilment Posting Intent", "URY Stock Reservation"):
			return []
		return []
	return get_all


class TestDayCloseFulfilmentBlocker(unittest.TestCase):
	@patch("ury.ury.report_api.day_close.assert_user_branch", new=lambda *a, **k: None)  # VEYQON: GF-4
	@patch("ury.ury.report_api.day_close.require_manager")
	@patch("ury.ury.report_api.day_close.frappe.get_all")
	@patch("ury.ury.report_api.day_close.frappe.db.get_value", return_value="URY Co")
	@patch("ury.ury.report_api.day_close.frappe.db.count", return_value=0)
	def test_unposted_fulfilment_is_a_blocker(self, _count, _value, get_all, _manager):
		get_all.side_effect = _get_all_by_doctype(
			[{"name": "FR-1", "posted_to_erpnext": 0, "posting_reference": None}]
		)
		result = get_close_day_checklist("BR-1", "2026-09-04")
		item = next(row for row in result["items"] if row["key"] == "fulfilment_posting")
		self.assertTrue(item["blocking"])
		self.assertEqual(item["count"], 1)

	@patch("ury.ury.report_api.day_close.assert_user_branch", new=lambda *a, **k: None)  # VEYQON: GF-4
	@patch("ury.ury.report_api.day_close.require_manager")
	@patch("ury.ury.report_api.day_close.frappe.get_all")
	@patch("ury.ury.report_api.day_close.frappe.db.get_value", return_value="URY Co")
	@patch("ury.ury.report_api.day_close.frappe.db.count", return_value=0)
	def test_posted_fulfilment_does_not_block(self, _count, _value, get_all, _manager):
		get_all.side_effect = _get_all_by_doctype(
			[{"name": "FR-1", "posted_to_erpnext": 1, "posting_reference": "STE-1"}]
		)
		result = get_close_day_checklist("BR-1", "2026-09-04")
		item = next(row for row in result["items"] if row["key"] == "fulfilment_posting")
		self.assertFalse(item["blocking"])


class TestDayClosePaymentsByMode(unittest.TestCase):
	@patch("ury.ury.report_api.day_close.require_manager")
	@patch("ury.ury.report_api.day_close.frappe.get_all", return_value=[None, "Visa Terminal"])
	@patch("ury.ury.report_api.day_close.frappe.db.get_value", return_value="URY Co")
	@patch("ury.ury.report_api.day_close.frappe.db.sql")
	def test_totals_per_mode_and_card_count(self, sql, _value, _get_all, _manager):
		from ury.ury.report_api.day_close import get_payments_by_mode

		sql.side_effect = [
			[
				{"mode_of_payment": "Card", "amount": 40.0, "count": 2},
				{"mode_of_payment": "Cash", "amount": 25.5, "count": 3},
				{"mode_of_payment": "Visa Terminal", "amount": 10.0, "count": 1},
			],
			[[4.5]],
		]
		with patch("ury.ury.report_api.day_close.assert_user_branch") as branch_check:
			result = get_payments_by_mode("BR-1", "2026-09-04")
		branch_check.assert_called_once_with("BR-1")
		self.assertEqual(sql.call_args_list[0].args[1]["branch"], "BR-1")
		self.assertEqual(result["card_total"], 50.0)
		self.assertEqual(result["card_count"], 3)
		self.assertEqual(result["total"], 75.5)
		self.assertEqual(result["change_amount"], 4.5)

	@patch("ury.ury.report_api.day_close.require_manager")
	def test_other_branch_is_refused(self, _manager):
		from ury.ury.report_api.day_close import get_payments_by_mode

		with patch("ury.ury.report_api.day_close.assert_user_branch", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				get_payments_by_mode("BR-OTHER", "2026-09-04")
