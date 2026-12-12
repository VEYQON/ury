# Copyright (c) 2026, VEYQON and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class URYSMSMessage(Document):
	"""VEYQON: spec 19 §3.4 -- SMS log and outbox. Rows are written only by ury.ury.api.sms."""
