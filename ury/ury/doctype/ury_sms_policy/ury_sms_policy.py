# Copyright (c) 2026, VEYQON and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from ury.ury.api.sms import TEMPLATES, unknown_placeholders

CAP_FIELDS = ("daily_cap", "monthly_segment_cap", "recipient_daily_cap", "promo_min_days", "reminder_hours_before")


class URYSMSPolicy(Document):
	"""VEYQON: spec 19 §3.4 -- one per branch: switches, templates, consent wording, quiet hours, caps."""

	def validate(self):
		for _kind, field in TEMPLATES.values():
			for name in (field, field + "_fr"):
				bad = unknown_placeholders(self.get(name))
				if bad:
					frappe.throw(_("{0}: unknown placeholder {1}. Use {{order}}, {{branch}}, {{time}} or {{pax}}.").format(
						self.meta.get_label(name), ", ".join("{" + b + "}" for b in bad)))
		if not 1 <= (self.max_segments or 0) <= 10:
			frappe.throw(_("Max Segments per Message must be between 1 and 10"))
		for name in CAP_FIELDS:
			if (self.get(name) or 0) < 0:
				frappe.throw(_("{0} cannot be negative").format(self.meta.get_label(name)))
		if self.consent_text and not self.consent_text_version:
			frappe.throw(_("Set a Wording Version for the consent wording"))
		# VEYQON: AP-9 -- a consent record names the wording by version, so new wording needs a new version
		before = self.get_doc_before_save()
		if before and before.consent_text and before.consent_text != self.consent_text and before.consent_text_version == self.consent_text_version:
			frappe.throw(_("Change the Wording Version when you change the consent wording"))
