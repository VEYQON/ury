# Copyright (c) 2026, Tridz Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime

from ury.ury.api.menu_display import is_public_file

MAX_CAPTION = 140


class URYMenuDisplay(Document):
    # VEYQON: AP-6 -- spec 19 §3.3. Pairing fields are written only by ury.ury.api.menu_display.
    def validate(self):
        if self.menu and frappe.db.get_value("URY Menu", self.menu, "branch") != self.branch:
            frappe.throw(_("Menu {0} does not belong to branch {1}").format(self.menu, self.branch))
        if not 1 <= cint(self.columns) <= 4:
            frappe.throw(_("Columns must be between 1 and 4"))
        if cint(self.menu_page_seconds) < 5 or cint(self.slide_seconds) < 5:
            frappe.throw(_("Menu page and slide seconds must be at least 5"))
        if cint(self.refresh_seconds) < 30:
            frappe.throw(_("Refresh seconds must be at least 30"))
        for slide in self.slides or []:
            if not is_public_file(slide.image):
                frappe.throw(_("Slide {0}: the image must be a public file on this site (/files/...)").format(slide.idx))
            if len(getattr(slide, "caption", None) or "") > MAX_CAPTION:
                frappe.throw(_("Slide {0}: the caption is longer than {1} characters").format(slide.idx, MAX_CAPTION))
            if slide.active_from and slide.active_to and get_datetime(slide.active_from) >= get_datetime(slide.active_to):
                frappe.throw(_("Slide {0}: Active From must be before Active To").format(slide.idx))
