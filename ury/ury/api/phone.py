# Copyright (c) 2026, VEYQON and contributors
# For license information, please see license.txt

"""VEYQON: spec 19 H3 / L2 -- the one phone normalizer for online ordering and SMS.

Canada and the 50 US states only (+1 NANP). Refused: the other +1 countries and territories
(Caribbean, Atlantic, Pacific), premium 900 / 976, N11 service codes, and area or exchange
codes starting 0 or 1. Every +1 number that is not plainly a Canadian / US subscriber is an
SMS pumping target (AP-7), so no setting turns international numbers back on."""

import re

# NANP area codes outside Canada and the US states (NANPA, 2026): Caribbean / Atlantic countries,
# Bermuda, and the US territories (Puerto Rico, USVI, Guam, CNMI, American Samoa), billed as international by most SMS gateways.
NON_CA_US_NPAS = frozenset({
	"242", "246", "264", "268", "284", "340", "345", "441", "473", "649", "658", "664", "670", "671", "684",
	"721", "758", "767", "784", "787", "809", "829", "849", "868", "869", "876", "939",
})
PREMIUM_NPAS = frozenset({"900", "976"})
PREMIUM_EXCHANGES = frozenset({"976"})
_ALLOWED = re.compile(r"[0-9+()\-. ]{7,25}")


def normalize_phone(raw):
	"""+1XXXXXXXXXX for a Canadian / US number written as 10 digits or 11 starting with 1, else None."""
	if not isinstance(raw, str) or not _ALLOWED.fullmatch(raw.strip()):
		return None
	text = raw.strip()
	if "+" in text[1:] or (text.startswith("+") and not text[1:].lstrip(" (").startswith("1")):
		return None
	digits = re.sub(r"\D", "", text)
	if len(digits) == 11 and digits.startswith("1"):
		digits = digits[1:]
	elif len(digits) != 10 or text.startswith("+"):
		return None
	npa, nxx = digits[:3], digits[3:6]
	if npa[0] in "01" or nxx[0] in "01" or npa[1:] == "11" or nxx[1:] == "11":
		return None
	if npa in NON_CA_US_NPAS or npa in PREMIUM_NPAS or nxx in PREMIUM_EXCHANGES:
		return None
	return "+1" + digits
