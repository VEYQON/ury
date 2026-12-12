# Copyright (c) 2026, VEYQON and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

# set only by ury.ury.api.sms (schedule / cancel / scheduler); a REST save can't change them
SERVER_FIELDS = ("status", "recipients", "estimated_segments", "estimated_cost", "sent_count", "failed_count", "approved_by")


class URYSMSCampaign(Document):
	"""VEYQON: spec 19 §3.4 -- a promotion. Drafts are edited; Schedule / Cancel go through the API."""

	def validate(self):
		if self.flags.ury_sms_internal:
			return
		before = self.get_doc_before_save()
		if before is None:
			for field in SERVER_FIELDS:
				self.set(field, None)
			self.status = "Draft"
			return
		if before.status != "Draft":
			frappe.throw(_("Only a draft campaign can be edited"))
		for field in SERVER_FIELDS:
			self.set(field, before.get(field))

	def on_trash(self):
		if self.status not in ("Draft", "Cancelled"):
			frappe.throw(_("Cancel the campaign before deleting it"))
