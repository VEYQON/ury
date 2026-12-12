# Copyright (c) 2026, Tridz Technologies Pvt. Ltd. and contributors
# See license.txt
"""VEYQON: AP-5 / AP-6 / AP-18 -- TV menu board (spec 19 §3.3, chunk D).

Pure logic with frappe.cache / frappe.db mocked (no fixtures): pairing (AC-D4, AC-D5),
token revocation (AC-D6), the board DTO (AC-D7, AC-D8, AC-D9), last_seen gating (AC-D11)
and the branch permission hooks (C-2).
"""

import hashlib
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from ury.ury.api import menu_display as md
from ury.ury.doctype.ury_menu_display import ury_menu_display as ctl

MODULE = "ury.ury.api.menu_display"


class FakeCache:
    """The raw redis calls menu_display uses; values come back as bytes like redis-py."""

    def __init__(self):
        self.data = {}
        self.ttls = {}

    def make_key(self, key):
        return f"site1|{key}"

    def set(self, key, value, ex=None, nx=False, xx=False):
        if nx and key in self.data:
            return None
        if xx and key not in self.data:
            return None
        self.data[key] = value if isinstance(value, bytes) else str(value).encode()
        if ex:
            self.ttls[key] = ex
        return True

    def get(self, key):
        return self.data.get(key)

    def delete(self, *keys):
        n = 0
        for k in keys:
            if k in self.data:
                del self.data[k]
                self.ttls.pop(k, None)
                n += 1
        return n

    def ttl(self, key):
        return self.ttls.get(key, -1) if key in self.data else -2

    def incrby(self, key, amount):
        value = int(self.data.get(key, b"0")) + amount
        self.data[key] = str(value).encode()
        return value

    def expire(self, key, seconds):
        self.ttls[key] = seconds


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


class _Base(FrappeTestCase):
    def setUp(self):
        self.cache = FakeCache()
        self.db = MagicMock()
        patches = [
            patch.object(frappe, "cache", self.cache),
            patch.object(frappe, "db", self.db),
            patch.object(frappe.local, "request", object(), create=True),
            patch.object(frappe.local, "request_ip", "10.0.0.1", create=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class TestPairing(_Base):
    def _display(self, enabled=1, branch="B1"):
        doc = MagicMock()
        doc.name = "DISP-0001"
        doc.title = "Front TV"
        doc.branch = branch
        doc.enabled = enabled
        return doc

    def _pair(self, doc, code, user="mgr@x"):
        with patch("frappe.get_doc", return_value=doc), patch(f"{MODULE}.assert_user_branch") as branch_check, \
                patch.object(frappe, "session", SimpleNamespace(user=user)):
            result = md.pair_display(doc.name, code)
        branch_check.assert_called_once_with(doc.branch)
        return result

    def test_full_flow_returns_token_once_and_never_to_staff(self):
        started = md.start_display_pairing()
        self.assertEqual(set(started), {"code", "claim_secret", "expires_in"})
        self.assertRegex(started["code"], r"^\d{4}$")
        self.assertEqual(started["expires_in"], 600)
        self.assertEqual(md.claim_display_pairing(started["claim_secret"]), {"pending": True})

        doc = self._display()
        result = self._pair(doc, started["code"])
        self.assertEqual(result, {"paired": True})  # AC-D4: no token for staff
        doc.check_permission.assert_called_once_with("write")
        values = self.db.set_value.call_args.args[2]
        self.assertEqual(len(values["token_hash"]), 64)
        self.assertIsNone(values["last_seen"])

        claimed = md.claim_display_pairing(started["claim_secret"])
        self.assertEqual(set(claimed), {"token", "title"})
        self.assertEqual(sha(claimed["token"]), values["token_hash"])  # stored hashed only
        self.assertEqual(claimed["title"], "Front TV")
        with self.assertRaises(frappe.PermissionError):  # AC-D5: exactly once
            md.claim_display_pairing(started["claim_secret"])
        self.assertFalse([k for k in self.cache.data if ":code:" in k or ":claimkey:" in k])

    def test_unknown_claim_secret_is_expired(self):
        with self.assertRaises(frappe.PermissionError):
            md.claim_display_pairing("nope" * 10)
        for bad in (None, "", 123, "x" * 500):
            with self.assertRaises(frappe.PermissionError):
                md.claim_display_pairing(bad)

    def test_wrong_or_expired_code(self):
        doc = self._display()
        for code in ("9999", "12a4", "", None, "12345"):
            with self.assertRaisesRegex(frappe.ValidationError, "Code not found or expired"):
                self._pair(doc, code)
        self.db.set_value.assert_not_called()

    def test_used_code_cannot_be_rebound(self):
        started = md.start_display_pairing()
        self._pair(self._display(), started["code"])
        other = self._display()
        other.name = "DISP-0002"
        with self.assertRaisesRegex(frappe.ValidationError, "Code not found or expired"):
            self._pair(other, started["code"])

    def test_pair_requires_write_permission_and_branch(self):
        started = md.start_display_pairing()
        doc = self._display()
        doc.check_permission.side_effect = frappe.PermissionError
        with patch("frappe.get_doc", return_value=doc), self.assertRaises(frappe.PermissionError):
            md.pair_display(doc.name, started["code"])
        doc.check_permission.side_effect = None
        with patch("frappe.get_doc", return_value=doc), \
                patch(f"{MODULE}.assert_user_branch", side_effect=frappe.PermissionError), \
                self.assertRaises(frappe.PermissionError):
            md.pair_display(doc.name, started["code"])
        self.db.set_value.assert_not_called()

    def test_disabled_display_cannot_pair(self):
        started = md.start_display_pairing()
        with self.assertRaises(frappe.ValidationError):
            self._pair(self._display(enabled=0), started["code"])

    def test_pair_throttle_per_user(self):
        doc = self._display()
        for _ in range(10):
            with self.assertRaises(frappe.ValidationError):
                self._pair(doc, "0000")
        with self.assertRaises(frappe.TooManyRequestsError):
            self._pair(doc, "0000")

    def test_start_throttle_per_ip_and_collisions(self):
        # VEYQON: L3 -- 10 TVs behind one NAT each restart pairing every 10 min for an hour.
        limit = md.START_PER_IP[0]
        self.assertGreaterEqual(limit, 60)
        for _ in range(limit):
            md.start_display_pairing()
        with self.assertRaises(frappe.TooManyRequestsError):
            md.start_display_pairing()

        self.cache.data.clear()
        with patch(f"{MODULE}.secrets.randbelow", return_value=42):
            md.start_display_pairing()
            with self.assertRaisesRegex(frappe.ValidationError, "Try again"):
                md.start_display_pairing()

    def test_unpair_clears_token(self):
        doc = self._display()
        with patch("frappe.get_doc", return_value=doc), patch(f"{MODULE}.assert_user_branch"):
            self.assertEqual(md.unpair_display(doc.name), {"unpaired": True})
        doc.check_permission.assert_called_once_with("write")
        values = self.db.set_value.call_args.args[2]
        self.assertIsNone(values["token_hash"])
        self.assertIsNone(values["paired_at"])
        self.assertIsNone(values["last_seen"])


class TestBoard(_Base):
    def _menu(self, show_prices=1, show_images=1, hide_sold_out=0):
        display = SimpleNamespace(
            name="DISP-0001", title="Front TV", branch="B1", menu="", columns=9, menu_page_seconds=1,
            slide_seconds=8, refresh_seconds=10, show_prices=show_prices, show_images=show_images,
            hide_sold_out=hide_sold_out, theme="Dark",
            slides=[
                SimpleNamespace(enabled=1, image="/files/a.png", title="A", caption="cap", active_from=None, active_to=None),
                SimpleNamespace(enabled=0, image="/files/off.png", title="Off", caption="", active_from=None, active_to=None),
                SimpleNamespace(enabled=1, image="/files/late.png", title="Late", caption="", active_from="2099-01-01 00:00:00", active_to=None),
                SimpleNamespace(enabled=1, image="/files/old.png", title="Old", caption="", active_from=None, active_to="2000-01-01 00:00:00"),
                SimpleNamespace(enabled=1, image="/private/files/p.png", title="P", caption="", active_from=None, active_to=None),
            ],
        )
        items = [
            frappe._dict(item="I1", item_name="Soup", rate=5.5, special_dish=1, disabled=0, course="Starters"),
            frappe._dict(item="I2", item_name="Steak", rate=30, special_dish=0, disabled=1, course="Mains"),
            frappe._dict(item="I3", item_name="Water", rate=1, special_dish=0, disabled=0, course=None),
        ]
        images = [
            frappe._dict(name="I1", image="/files/soup.png"),
            frappe._dict(name="I2", image="/private/files/steak.png"),
            frappe._dict(name="I3", image="https://evil.example/w.png"),
        ]
        courses = [frappe._dict(name="Starters", icon="s"), frappe._dict(name="Mains", icon="m"), frappe._dict(name="Empty", icon="")]

        def get_all(doctype, **kw):
            return {"URY Menu Item": items, "Item": images, "URY Menu Course": courses}[doctype]

        def get_value(doctype, filters=None, fieldname=None, *a, **kw):
            if doctype == md.DT:
                return frappe._dict(name="DISP-0001") if filters.get("token_hash") == sha("tok") else None
            return {"URY Restaurant": "MENU-1", "POS Profile": "CAD", "URY Branch Operating Schedule": "America/Toronto"}.get(doctype)

        self.db.get_value.side_effect = get_value
        return display, get_all

    def _board(self, version=None, **menu):
        display, get_all = self._menu(**menu)
        with patch("frappe.get_doc", return_value=display), patch("frappe.get_all", side_effect=get_all):
            return md.get_display_board("tok", version)

    def test_payload_has_only_whitelisted_keys(self):
        board = self._board()
        self.assertEqual(set(board), {"version", "title", "currency", "server_time", "refresh_seconds", "layout", "courses", "slides"})
        self.assertEqual(set(board["layout"]), {"columns", "menu_page_seconds", "slide_seconds", "show_prices", "show_images", "hide_sold_out", "theme"})
        self.assertEqual(board["layout"]["columns"], 4)
        self.assertEqual(board["layout"]["menu_page_seconds"], 5)
        self.assertEqual(board["refresh_seconds"], 30)
        self.assertEqual(board["currency"], "CAD")
        self.assertEqual([c["label"] for c in board["courses"]], ["Starters", "Mains", "Other"])
        for course in board["courses"]:
            self.assertEqual(set(course), {"label", "icon", "items"})
            for item in course["items"]:
                self.assertLessEqual(set(item), {"item_name", "rate", "image", "special_dish", "sold_out"})
        soup, steak, water = (c["items"][0] for c in board["courses"])
        self.assertEqual(soup["image"], "/files/soup.png")
        self.assertNotIn("image", steak)  # private file (AC-D7)
        self.assertNotIn("image", water)  # external URL (AP-6)
        self.assertTrue(steak["sold_out"])
        self.assertEqual(board["slides"], [{"image": "/files/a.png", "title": "A", "caption": "cap"}])  # AC-D9

    def test_no_prices_or_images(self):
        board = self._board(show_prices=0, show_images=0)
        for course in board["courses"]:
            for item in course["items"]:
                self.assertNotIn("rate", item)
                self.assertNotIn("image", item)

    def test_hide_sold_out(self):
        board = self._board(hide_sold_out=1)
        self.assertEqual([c["label"] for c in board["courses"]], ["Starters", "Other"])

    def test_unchanged_version(self):
        first = self._board()
        second = self._board(version=first["version"])
        self.assertEqual(second, {"unchanged": True, "version": first["version"], "refresh_seconds": 30})
        self.cache.data = {k: v for k, v in self.cache.data.items() if ":board:" not in k}
        changed = self._board(version=first["version"], hide_sold_out=1)
        self.assertNotEqual(changed["version"], first["version"])  # AC-D8

    def test_unknown_or_revoked_token(self):
        display, get_all = self._menu()
        with patch("frappe.get_doc", return_value=display), patch("frappe.get_all", side_effect=get_all):
            for token in ("other", "", None, 5, "t" * 500):
                with self.assertRaisesRegex(frappe.PermissionError, "Display not paired"):
                    md.get_display_board(token)
        filters = [c.args[1] for c in self.db.get_value.call_args_list if c.args[0] == md.DT]
        self.assertTrue(all(f.get("enabled") == 1 for f in filters))  # AC-D6: disabled refuses the token

    def test_last_seen_at_most_every_5_minutes(self):
        self._board()
        self._board()
        writes = [c for c in self.db.set_value.call_args_list if c.args[2] == "last_seen"]
        self.assertEqual(len(writes), 1)  # AC-D11
        self.assertEqual(writes[0].kwargs, {"update_modified": False})

    def test_board_throttle_per_token(self):
        display, get_all = self._menu()
        with patch("frappe.get_doc", return_value=display), patch("frappe.get_all", side_effect=get_all):
            for _ in range(240):
                md.get_display_board("tok")
            with self.assertRaises(frappe.TooManyRequestsError):
                md.get_display_board("tok")


class TestPermissionHooks(FrappeTestCase):
    def test_query_conditions(self):
        with patch("frappe.get_roles", return_value=["System Manager"]):
            self.assertEqual(md.query_conditions("sm@x"), "")
        self.assertEqual(md.query_conditions("Administrator"), "")
        with patch("frappe.get_roles", return_value=["URY Manager"]), patch(f"{MODULE}.user_branches", return_value=[]):
            self.assertEqual(md.query_conditions("u@x"), "1=0")
        with patch("frappe.get_roles", return_value=["URY Manager"]), \
                patch(f"{MODULE}.user_branches", return_value=["B1", "B'2"]), \
                patch("frappe.db.escape", side_effect=lambda v: "'" + v.replace("'", "\\'") + "'", create=True):
            self.assertEqual(md.query_conditions("u@x"), "`tabURY Menu Display`.`branch` in ('B1', 'B\\'2')")

    def test_has_permission(self):
        doc = frappe._dict(branch="B1")
        with patch("frappe.get_roles", return_value=["URY Manager"]), patch(f"{MODULE}.user_branches", return_value=["B1"]):
            self.assertTrue(md.has_permission(doc, "read", "u@x"))
            self.assertFalse(md.has_permission(frappe._dict(branch="B2"), "read", "u@x"))
            self.assertFalse(md.has_permission(frappe._dict(branch=None), "create", "u@x"))
        with patch("frappe.get_roles", return_value=["System Manager"]):
            self.assertTrue(md.has_permission(frappe._dict(branch="B2"), "write", "sm@x"))


class TestDisplayValidate(FrappeTestCase):
    def _doc(self, **kw):
        doc = ctl.URYMenuDisplay.__new__(ctl.URYMenuDisplay)
        base = dict(branch="B1", menu="", columns=2, menu_page_seconds=12, slide_seconds=8, refresh_seconds=60, slides=[])
        base.update(kw)
        for k, v in base.items():
            setattr(doc, k, v)
        return doc

    def test_slide_images_must_be_public_files(self):
        for bad in ("/private/files/x.png", "http://x/y.png", "https://x/y.png", "/files/../private/x.png", "files/x.png"):
            doc = self._doc(slides=[SimpleNamespace(idx=1, image=bad, active_from=None, active_to=None)])
            with self.assertRaises(frappe.ValidationError):
                doc.validate()
        self._doc(slides=[SimpleNamespace(idx=1, image="/files/ok.png", active_from=None, active_to=None)]).validate()

    def test_slide_dates_ordered(self):
        doc = self._doc(slides=[SimpleNamespace(idx=1, image="/files/a.png", active_from="2026-12-02 00:00:00", active_to="2026-12-01 00:00:00")])
        with self.assertRaises(frappe.ValidationError):
            doc.validate()

    def test_menu_must_belong_to_branch(self):
        with patch("frappe.db.get_value", return_value="B2"):
            with self.assertRaises(frappe.ValidationError):
                self._doc(menu="M").validate()
        with patch("frappe.db.get_value", return_value="B1"):
            self._doc(menu="M").validate()

    def test_layout_bounds(self):
        for kw in ({"columns": 0}, {"columns": 5}, {"menu_page_seconds": 4}, {"slide_seconds": 4}, {"refresh_seconds": 29}):
            with self.assertRaises(frappe.ValidationError):
                self._doc(**kw).validate()


def test_public_file_rule():
    assert md.is_public_file("/files/a.png")
    for bad in (None, "", "/private/files/a.png", "http://x/a.png", "//x/files/a.png", "/files/../x", "/files/a\\b", 5):
        assert not md.is_public_file(bad)


def test_local_now_uses_branch_timezone():
    now = md._branch_now("Not/AZone")
    assert isinstance(now, datetime) and now.tzinfo is None


class TestVenueLimits(_Base):
    """VEYQON: L3 -- one venue (10 TVs, one public IP) fits; codes can't all be held."""

    def test_ten_tvs_claim_and_board_polling_fit_per_ip(self):
        claims_per_window = 10 * md.CLAIM_PER_IP[1] // 5  # every 5 s (useMenuBoard CLAIM_EVERY_MS)
        self.assertGreaterEqual(md.CLAIM_PER_IP[0], claims_per_window)
        boards_per_window = 10 * md.BOARD_PER_IP[1] // 30  # every 30 s at the fastest
        self.assertGreaterEqual(md.BOARD_PER_IP[0], boards_per_window)

    def test_global_ceiling_on_held_codes(self):
        limit, window = md.START_GLOBAL
        self.assertLessEqual(limit, 2000)  # at most a fifth of the 10,000 codes held
        self.assertGreaterEqual(window, md.PAIR_TTL)
        with patch.object(md, "START_GLOBAL", (3, 600)):
            for i in range(3):
                frappe.local.request_ip = f"10.0.1.{i}"  # a fresh IP each time: only the global ceiling applies
                md.start_display_pairing()
            frappe.local.request_ip = "10.0.1.99"
            with self.assertRaises(frappe.TooManyRequestsError):
                md.start_display_pairing()
