import asyncio
import unittest
from unittest import mock

import deploy_handover as handover

NEWER = {"instance_id": "next", "started_at": handover.STARTED_AT + 60}


class NewerInstanceTests(unittest.TestCase):
    def test_only_a_later_instance_counts(self):
        self.assertTrue(handover.is_newer_instance(NEWER))
        self.assertFalse(handover.is_newer_instance(handover.instance_info()))
        self.assertFalse(handover.is_newer_instance({**NEWER, "started_at": handover.STARTED_AT - 60}))
        # A rollback to a version without this endpoint.
        self.assertFalse(handover.is_newer_instance({"error": "Not found"}))
        self.assertFalse(handover.is_newer_instance(None))


class WatchTests(unittest.IsolatedAsyncioTestCase):
    async def _watch(self, replies):
        replies = iter(replies)
        done = mock.Mock()

        async def fetch():
            reply = next(replies, None)
            if isinstance(reply, Exception):
                raise reply
            return reply

        try:
            await asyncio.wait_for(
                handover.watch_for_newer_instance(
                    done, lambda _: None, fetch=fetch, poll_seconds=0, confirm_seconds=0
                ),
                timeout=0.3,
            )
        except asyncio.TimeoutError:
            pass
        return done.call_count

    async def test_hands_over_once_a_newer_instance_answers_twice(self):
        own = handover.instance_info()
        self.assertEqual(await self._watch([own, OSError("down"), NEWER, NEWER, NEWER]), 1)

    async def test_one_stray_answer_is_not_enough(self):
        own = handover.instance_info()
        self.assertEqual(await self._watch([NEWER, own, NEWER, None]), 0)

    async def test_is_off_outside_render(self):
        with mock.patch.dict("os.environ", {"RENDER_EXTERNAL_URL": ""}):
            await asyncio.wait_for(
                handover.watch_for_newer_instance(self.fail, lambda _: None), timeout=1
            )


class WaitForTunnelTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_a_tunnel_that_is_moving_over(self):
        live = {}
        with mock.patch.object(handover, "_started_monotonic", handover.time.monotonic()):
            asyncio.get_running_loop().call_later(0.2, live.update, {"shop": object()})
            self.assertTrue(await handover.wait_for_tunnel("shop", live, wait_seconds=2))
            self.assertFalse(await handover.wait_for_tunnel("gone", live, wait_seconds=0.2))

    async def test_answers_at_once_when_not_just_started(self):
        long_ago = handover.time.monotonic() - handover.ARRIVAL_WINDOW_SECONDS - 1
        with mock.patch.object(handover, "_started_monotonic", long_ago):
            self.assertFalse(
                await asyncio.wait_for(handover.wait_for_tunnel("gone", {}), timeout=0.5)
            )


if __name__ == "__main__":
    unittest.main()
