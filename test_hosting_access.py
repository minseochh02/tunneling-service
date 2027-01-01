"""Only hosted sites need a hosting plan, and a database fault must not take one down."""

import os
import unittest
from unittest.mock import MagicMock, patch

import hosting_access
from hosting_access import (
    hosting_blocked_state,
    is_hosted_site_path,
    site_paused_response,
)


def _database(state=None, error=None):
    db = MagicMock()
    execute = db.rpc.return_value.execute
    if error:
        execute.side_effect = error
    else:
        execute.return_value.data = state
    return db


class HostedSitePathTests(unittest.TestCase):
    def test_sites(self):
        for path in ("p/shop", "p/shop/", "/p/shop/a.css", "P/shop/"):
            self.assertTrue(is_hosted_site_path(path), path)

    def test_free_tunnel_features(self):
        for path in (
            "", "mcp", "phone/mcp", "bidnotice/tools/call", "dart/tools", "inventory-scanner/",
            "mobile/messages", "visitor-auth/callback/abc", "webrtc-bootstrap",
        ):
            self.assertFalse(is_hosted_site_path(path), path)


class HostingBlockedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        hosting_access._cache.clear()
        hosting_access._locks.clear()
        env = patch.dict(os.environ, {"HOSTING_PAYMENT_ENFORCED": "true"})
        env.start()
        self.addCleanup(env.stop)

    async def test_paid_and_overdue_are_served(self):
        for state in ("active", "overdue"):
            hosting_access._cache.clear()
            self.assertIsNone(await hosting_blocked_state(_database(state), "t1", served=True))

    async def test_unpaid_paused_and_ended_are_blocked(self):
        for state in ("none", "paused", "ended"):
            hosting_access._cache.clear()
            self.assertEqual(await hosting_blocked_state(_database(state), "t1", served=True), state)

    async def test_switched_off_blocks_and_bills_nothing(self):
        db = _database("none")
        with patch.dict(os.environ, {"HOSTING_PAYMENT_ENFORCED": ""}):
            self.assertIsNone(await hosting_blocked_state(db, "t1", served=True))
        db.rpc.assert_called_once_with("hosting_access", {"p_tunnel": "t1", "p_served": False})

    async def test_database_fault_keeps_the_site_up(self):
        db = _database(error=RuntimeError("down"))
        self.assertIsNone(await hosting_blocked_state(db, "t1", served=True))
        self.assertIsNone(await hosting_blocked_state(db, "t1", served=True))
        self.assertEqual(db.rpc.call_count, 1)

    async def test_answer_is_reused_but_a_served_day_is_still_recorded(self):
        db = _database("overdue")
        await hosting_blocked_state(db, "t1", served=False)
        await hosting_blocked_state(db, "t1", served=True)
        await hosting_blocked_state(db, "t1", served=True)
        self.assertEqual([c.args[1]["p_served"] for c in db.rpc.call_args_list], [False, True])


class SitePausedResponseTests(unittest.TestCase):
    def test_page_for_browsers_and_json_for_the_rest(self):
        page = site_paused_response(MagicMock(method="GET", headers={"accept": "text/html"}))
        self.assertEqual(page.status_code, 503)
        self.assertIn("text/html", page.headers["content-type"])
        data = site_paused_response(MagicMock(method="POST", headers={"accept": "text/html"}))
        self.assertIn(b"site_paused", data.body)


class GatewayRoutesTests(unittest.TestCase):
    """The real gateway with a database that says the plan was never paid."""

    def setUp(self):
        from fastapi.testclient import TestClient

        import main

        hosting_access._cache.clear()
        hosting_access._locks.clear()
        for patcher in (
            patch.dict(os.environ, {"HOSTING_PAYMENT_ENFORCED": "true"}),
            patch.object(main, "supabase", _database("none")),
            patch.dict(main.active_tunnels, {"t1": MagicMock()}),
            patch.dict(main.domain_route_cache, {"shop.example.com": ("t1", main.time.time())}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app, base_url="http://localhost")

    def test_hosted_site_and_own_domain_are_paused(self):
        browser = {"accept": "text/html"}
        site = self.client.get("/t/t1/p/shop/", headers=browser)
        self.assertEqual(site.status_code, 503)
        self.assertIn("Site paused", site.text)
        domain = self.client.get("/", headers={**browser, "host": "shop.example.com"})
        self.assertEqual(domain.status_code, 503)
        self.assertIn("Site paused", domain.text)

    def test_phone_scanner_still_opens(self):
        page = self.client.get("/t/t1/inventory-scanner/", headers={"accept": "text/html"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("egdesk-tunnel-root", page.text)


if __name__ == "__main__":
    unittest.main()
