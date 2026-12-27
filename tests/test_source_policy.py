import unittest

from worker.source_policy import can_switch, timeline_routes


class SourcePolicyTest(unittest.TestCase):
    def test_denials_and_cooldowns_always_win(self):
        for personal in (False, True):
            for code in (400, 401, 403, 410, 429):
                self.assertFalse(can_switch(status=code, private=personal))
            for code in (404, 502, None):
                self.assertFalse(can_switch(status=code, reason="protected", private=personal))
                self.assertFalse(
                    can_switch(
                        status=code, reason="route_not_found", retry_after=45, private=personal
                    )
                )
        self.assertFalse(can_switch(status=404, private=True))
        self.assertTrue(can_switch(status=404, private=True, reason="route_not_found"))
        self.assertTrue(can_switch(status=404))
        self.assertFalse(can_switch(status=200))
        for code in (408, 425, 500, 502, 503, 504, None):
            self.assertTrue(can_switch(status=code, private=True))
            self.assertTrue(can_switch(status=code))

    def test_anonymous_requests_cannot_reach_personal_routes(self):
        self.assertEqual(timeline_routes(), ("replies", "statuses", "media"))
        order = timeline_routes(private=True)
        self.assertEqual(order[:2], ("replies", "profile_replies"))
        self.assertEqual(order[2:4], ("statuses", "profile_statuses"))
        self.assertEqual(set(order[4:]), {"media", "articles", "profile_articles"})
