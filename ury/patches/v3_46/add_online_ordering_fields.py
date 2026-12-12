# VEYQON: spec 19 S3.5 -- online-ordering fields on POS Invoice for existing sites
# Also POS Profile.custom_card_machine_mode (chunk L, integrator request).
# (new sites get them from setup_customizations.after_install).
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from ury.setup_customizations import CARD_MACHINE_MODE_FIELD, get_custom_fields, get_online_ordering_fields


def execute():
	source = next(f for f in get_custom_fields()["POS Invoice"] if f["fieldname"] == "custom_order_source")
	create_custom_fields(
		{"POS Invoice": [source, *get_online_ordering_fields()], "POS Profile": [CARD_MACHINE_MODE_FIELD]},
		update=True,
	)
