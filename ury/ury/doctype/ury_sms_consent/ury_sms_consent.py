# Copyright (c) 2026, VEYQON and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class URYSMSConsent(Document):
	"""VEYQON: AP-9 -- CASL proof of consent. Written only by ury.ury.api.sms (Record consent,
	Withdraw, online checkout, inbound STOP), so who / when / how / wording can't be forged
	through REST or the desk. Version history (track_changes) is the audit trail."""

	def validate(self):
		if not self.flags.ury_sms_internal:
			frappe.throw(_("Consent records are written only by Record consent and Withdraw."), frappe.PermissionError)
		filters = {"phone": self.phone, "company": self.company or ("is", "not set"), "name": ["!=", self.name]}
		if frappe.db.exists(self.doctype, filters):
			frappe.throw(_("A consent record already exists for this phone and company"))
