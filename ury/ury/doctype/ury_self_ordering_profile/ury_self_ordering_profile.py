# Copyright (c) 2026, Tridz Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

_FSA_RE = re.compile(r"[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z]")


class URYSelfOrderingProfile(Document):
    def before_insert(self):
        # Per-profile secret used to sign stateless QR table/pickup tokens
        # (see ury/ury/api/self_ordering.py). Never exposed via the API.
        if not self.qr_signing_secret:
            self.qr_signing_secret = frappe.generate_hash(length=48)

    def validate(self):
        self.validate_online_ordering()

    def validate_online_ordering(self):
        """VEYQON: spec 19 S3.5 -- online ordering settings (OD-17, OD-18, OD-19, PIPEDA privacy link)."""
        self.online_require_accept = 1  # OD-17: auto-accept is not built
        if cint(self.max_hours_ahead) > 3:
            frappe.throw(_("Hours ahead can be at most 3"))
        if not self.enable_online_ordering:
            return
        if not re.fullmatch(r"https://[^\s<>\"']+", (self.privacy_policy_url or "").strip()):
            frappe.throw(_("Online ordering needs a privacy policy link starting with https://"))
        if not (self.online_pickup_enabled or self.online_delivery_enabled):
            frappe.throw(_("Turn on pickup or delivery for online ordering"))
        if self.online_delivery_enabled:
            if not self.delivery_fee_item:
                frappe.throw(_("Delivery needs a delivery fee item"))
            fsas = [p.strip().upper() for p in re.split(r"[\s,;]+", self.delivery_fsas or "") if p.strip()]
            if not fsas or not all(_FSA_RE.fullmatch(p) for p in fsas):
                frappe.throw(_("Delivery postal areas must be 3-character FSAs like M5V"))
            self.delivery_fsas = ", ".join(dict.fromkeys(fsas))
