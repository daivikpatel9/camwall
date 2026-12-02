"""On-demand cameras: decide when a camera's pipeline should run.

Pure Python, unit tested with a fake clock.

Demand signal = the size hints that every open wall page POSTs (via the web
service) for the tiles it shows, plus the viewers actually connected:

* A peer (one open page) counts while it is *live*: it has a viewer session on
  any camera, or its hints are fresh (posted within ``hint_live`` seconds; the
  page re-posts them at least every 5 minutes). A peer whose last viewer
  session ended and that has not posted since is treated as gone (page closed
  or reloaded: a reloaded page gets a new peer id).
* A camera is *wanted* while a live peer's hints include it, while it has a
  viewer, or during a short hold after camwall itself restarted it (a restart
  drops the viewers, who then reconnect).
* Unwanted for ``grace`` seconds -> stop. Wanted -> start.
* Safety net for pages that vanished without a trace: if a camera has been
  delivering video for ``connect_window`` seconds and only hints from peers
  without any viewer session want it, and nobody connected, those hints are
  ignored for this camera until they are posted again.
"""

from __future__ import annotations

from dataclasses import dataclass

START, STOP = "start", "stop"


@dataclass
class PeerView:
    peer: str
    cams: frozenset          # camera ids in this peer's hints
    t: float                 # time of its last hint (same clock as `now`)
    consumers: int           # viewer sessions this peer has (any camera)
    gone: bool               # its sessions all ended and no hint since


def hinted(peers, now: float, hint_live: float, stale_before: dict) -> tuple[set, set]:
    """(strong, weak): camera ids wanted by peers with / without viewer sessions."""
    strong, weak = set(), set()
    for p in peers:
        if p.gone:
            continue
        if p.consumers > 0:
            strong |= set(p.cams)
            continue
        if now - p.t > hint_live:
            continue
        for cam in p.cams:
            if p.t >= stale_before.get(cam, float("-inf")):
                weak.add(cam)
    return strong, weak


class OnDemand:
    """Start/stop decisions for one on-demand camera."""

    def __init__(self, grace: float = 20.0, connect_window: float = 60.0):
        self.grace = float(grace)
        self.connect_window = float(connect_window)
        self.running = False
        self.unwanted_since: float | None = None
        self.hold_until = float("-inf")
        self.consumer_seen = False
        self.reason = ""

    def hold(self, now: float, seconds: float) -> None:
        """Keep the camera wanted for a while (camwall restarted it itself)."""
        self.hold_until = max(self.hold_until, now + seconds)

    def started(self, now: float) -> None:
        self.running = True
        self.unwanted_since = None

    def stopped(self) -> None:
        self.running = False
        self.unwanted_since = None
        self.consumer_seen = False
        self.hold_until = float("-inf")

    def step(self, now: float, strong: bool, weak: bool, consumers: int,
             live_since: float | None) -> str | None:
        """Return START, STOP or None. ``live_since``: when video began
        flowing in the current run (None if not flowing)."""
        if consumers > 0:
            self.consumer_seen = True
        wanted = strong or weak or consumers > 0 or now < self.hold_until
        if wanted:
            self.unwanted_since = None
            if not self.running:
                self.reason = ("viewer connected" if consumers else
                               "a wall page shows it" if (strong or weak) else "restart")
                return START
            if (not strong and consumers == 0 and not self.consumer_seen and now >= self.hold_until
                    and live_since is not None and now - live_since >= self.connect_window):
                self.reason = (f"video ready for {int(now - live_since)} s but no viewer connected "
                               "(stale size hints)")
                return STOP
            return None
        if not self.running:
            return None
        if self.unwanted_since is None:
            self.unwanted_since = now
        if now - self.unwanted_since >= self.grace:
            self.reason = f"no viewer for {int(now - self.unwanted_since)} s"
            return STOP
        return None
