"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)"""

import unittest

from demand import START, STOP, OnDemand, PeerView, hinted

LIVE = 330.0


def P(peer, cams, t, consumers=0, gone=False):
    return PeerView(peer, frozenset(cams), t, consumers, gone)


class HintedTests(unittest.TestCase):
    def test_strong_weak_gone_old(self):
        peers = [P("a", {"ring_1"}, 0.0, consumers=2),          # watching something: strong
                 P("b", {"ring_2"}, 90.0),                       # fresh hint, no session yet: weak
                 P("c", {"ring_3"}, 0.0),                        # hint too old
                 P("d", {"ring_4"}, 95.0, gone=True)]            # page closed
        strong, weak = hinted(peers, 100.0 + LIVE - 50, LIVE, {})
        self.assertEqual(strong, {"ring_1"})
        self.assertEqual(weak, {"ring_2"})

    def test_stale_marker_needs_a_newer_hint(self):
        peers = [P("b", {"ring_2"}, 50.0)]
        self.assertEqual(hinted(peers, 100.0, LIVE, {"ring_2": 60.0})[1], set())
        peers = [P("b", {"ring_2"}, 70.0)]
        self.assertEqual(hinted(peers, 100.0, LIVE, {"ring_2": 60.0})[1], {"ring_2"})
        # a peer with sessions is never subject to the stale marker
        peers = [P("b", {"ring_2"}, 50.0, consumers=1)]
        self.assertEqual(hinted(peers, 100.0, LIVE, {"ring_2": 60.0})[0], {"ring_2"})


class OnDemandTests(unittest.TestCase):
    def run_steps(self, ctl, steps):
        out = []
        for now, strong, weak, consumers, live in steps:
            a = ctl.step(now, strong, weak, consumers, live)
            if a == START:
                ctl.started(now)
            elif a == STOP:
                ctl.stopped()
            out.append(a)
        return out

    def test_start_when_wanted_stop_after_grace(self):
        ctl = OnDemand(grace=20)
        self.assertIsNone(ctl.step(0, False, False, 0, None))      # nobody: stays idle
        acts = self.run_steps(ctl, [
            (1, False, True, 0, None),     # page shows it -> start
            (5, False, True, 0, None),
            (8, True, False, 1, 7.0),      # viewer connected
            (100, True, False, 1, 7.0),
            (101, False, False, 0, 7.0),   # page closed: grace starts
            (115, False, False, 0, 7.0),
            (121, False, False, 0, 7.0),   # 20 s later: stop
            (130, False, False, 0, None),
        ])
        self.assertEqual(acts, [START, None, None, None, None, None, STOP, None])

    def test_comes_back_within_grace(self):
        ctl = OnDemand(grace=20)
        acts = self.run_steps(ctl, [
            (0, True, False, 1, None),
            (10, False, False, 0, 5.0),
            (25, False, False, 1, 5.0),    # browser retried within the grace period
            (60, False, False, 1, 5.0),
        ])
        self.assertEqual(acts, [START, None, None, None])

    def test_hold_after_own_restart(self):
        ctl = OnDemand(grace=20)
        self.run_steps(ctl, [(0, False, False, 1, None)])
        ctl.hold(10, 50)                    # camwall restarted it: viewers dropped
        acts = self.run_steps(ctl, [(11, False, False, 0, None), (59, False, False, 0, None),
                                    (61, False, False, 0, None), (80, False, False, 0, None),
                                    (81, False, False, 0, None)])
        self.assertEqual(acts, [None, None, None, None, STOP])

    def test_stale_hints_stop_when_nobody_connects(self):
        ctl = OnDemand(grace=20, connect_window=60)
        acts = self.run_steps(ctl, [
            (0, False, True, 0, None),      # weak hint (page maybe gone)
            (10, False, True, 0, 8.0),      # video flowing since t=8
            (60, False, True, 0, 8.0),
            (69, False, True, 0, 8.0),      # 61 s of video, nobody came
        ])
        self.assertEqual(acts, [START, None, None, STOP])
        self.assertIn("stale", ctl.reason)

    def test_strong_hint_is_never_stale(self):
        ctl = OnDemand(grace=20, connect_window=60)
        acts = self.run_steps(ctl, [(0, True, False, 0, None), (200, True, False, 0, 1.0)])
        self.assertEqual(acts, [START, None])

    def test_viewer_seen_disables_stale_rule(self):
        ctl = OnDemand(grace=20, connect_window=60)
        acts = self.run_steps(ctl, [(0, False, True, 1, None), (10, False, True, 0, 5.0),
                                    (200, False, True, 0, 5.0)])
        self.assertEqual(acts, [START, None, None])


if __name__ == "__main__":
    unittest.main()
