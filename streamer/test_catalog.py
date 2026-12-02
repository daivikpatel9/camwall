"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)"""

import os
import stat
import struct
import sys
import tempfile
import unittest

from catalog import (CameraInfoStore, Entry, Registry, SnapshotStore, jpeg_size, redact,
                     ring_camera_id, write_atomic)


def fake_jpeg(w, h, extra=b""):
    """Minimal JPEG-shaped bytes: SOI, an APP0 segment, SOF0 with the size, EOI."""
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + extra + sof + b"\xff\xd9"


class IdTests(unittest.TestCase):
    def test_ring_ids(self):
        self.assertEqual(ring_camera_id("5C475E0A1B2C"), "ring_5c475e0a1b2c")
        self.assertEqual(ring_camera_id("5c:47:5e:0a:1b:2c"), "ring_5c_47_5e_0a_1b_2c")
        self.assertEqual(ring_camera_id(123456789), "ring_123456789")
        self.assertIsNone(ring_camera_id(""))
        self.assertIsNone(ring_camera_id(None))
        self.assertLessEqual(len(ring_camera_id("x" * 100)), 40)

    def test_same_id_from_both_sources(self):
        # ring-mqtt uses device.data.device_id; ring_doorbell's .device_id is the same field
        self.assertEqual(ring_camera_id("0123456789ab"), ring_camera_id("0123456789AB"))

    def test_redact(self):
        self.assertEqual(redact("rtsp://u:p@h:8554/x"), "rtsp://***@h:8554/x")
        self.assertEqual(redact("rtsp://h:8554/x"), "rtsp://h:8554/x")


class JpegTests(unittest.TestCase):
    def test_size(self):
        self.assertEqual(jpeg_size(fake_jpeg(1920, 1080)), (1920, 1080))
        self.assertEqual(jpeg_size(fake_jpeg(640, 360, extra=b"\xff\xfe\x00\x05abc")), (640, 360))

    def test_not_jpeg(self):
        self.assertIsNone(jpeg_size(b""))
        self.assertIsNone(jpeg_size(b"\x89PNG...."))
        self.assertIsNone(jpeg_size(b"\xff\xd8\xff"))


class FileTests(unittest.TestCase):
    def test_atomic_write_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "secret.json")
            write_atomic(p, b"{}", mode=0o600)
            with open(p, "rb") as f:
                self.assertEqual(f.read(), b"{}")
            if sys.platform != "win32":
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertEqual([n for n in os.listdir(os.path.dirname(p)) if n.startswith(".tmp")], [])


class InfoStoreTests(unittest.TestCase):
    def test_persist_and_snapshot_never_overrides_stream(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "camera_info.json")
            s = CameraInfoStore(p)
            self.assertEqual(s.get("a"), {"width": None, "height": None, "fps": None})
            self.assertTrue(s.update("ring_x", 640, 360, None, source="snapshot"))
            self.assertEqual(s.get("ring_x"), {"width": 640, "height": 360, "fps": None})
            self.assertTrue(s.update("ring_x", 1920, 1080, 15.0))
            self.assertFalse(s.update("ring_x", 640, 360, None, source="snapshot"))
            self.assertFalse(s.update("ring_x", 1920, 1080, 15.0))   # unchanged: no write
            s2 = CameraInfoStore(p)
            self.assertEqual(s2.get("ring_x"), {"width": 1920, "height": 1080, "fps": 15.0})

    def test_ignores_garbage(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "camera_info.json")
            with open(p, "w") as f:
                f.write("[1, 2")
            s = CameraInfoStore(p)
            self.assertFalse(s.update("a", 0, 10))
            self.assertTrue(s.update("a", 10, 10))


class SnapshotStoreTests(unittest.TestCase):
    def test_memory_disk_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            now = [1000.0]
            s = SnapshotStore(d, disk_every=300, clock=lambda: now[0])
            self.assertFalse(s.put("cam", b"not a jpeg"))
            j1 = fake_jpeg(10, 10)
            self.assertTrue(s.put("cam", j1, ts=999.0))
            self.assertEqual(s.get("cam"), (j1, 999.0))
            self.assertTrue(os.path.exists(os.path.join(d, "cam.jpg")))
            now[0] += 10
            j2 = fake_jpeg(20, 20)
            s.put("cam", j2)              # in memory at once, on disk only after disk_every
            self.assertEqual(s.get("cam")[0], j2)
            with open(os.path.join(d, "cam.jpg"), "rb") as f:
                self.assertEqual(f.read(), j1)
            self.assertAlmostEqual(s.age("cam"), 0.0)
            s.flush()
            with open(os.path.join(d, "cam.jpg"), "rb") as f:
                self.assertEqual(f.read(), j2)
            s2 = SnapshotStore(d)
            self.assertEqual(s2.get("cam")[0], j2)
            self.assertIsNone(s2.get("other"))


def E(cid, kind="ring-mqtt", name=None, **kw):
    return Entry(id=cid, name=name or cid, kind=kind, on_demand=kind != "rtsp", **kw)


class RegistryTests(unittest.TestCase):
    def test_merge_order_and_dedupe(self):
        changes = []
        r = Registry([E("driveway", "rtsp"), E("garden", "rtsp")], prefer="mqtt", on_change=changes.append)
        r.set_source("ring", [E("ring_aa", "ring", "Zebra", battery=True), E("ring_bb", "ring", "Back")])
        r.set_source("ring-mqtt", [E("ring_aa", "ring-mqtt", "Zebra cam")])
        ids = [(e.id, e.kind) for e in r.entries()]
        self.assertEqual(ids, [("driveway", "rtsp"), ("garden", "rtsp"), ("ring_bb", "ring"), ("ring_aa", "ring-mqtt")])
        # battery known only from the other source is kept
        self.assertTrue(r.get("ring_aa").battery)
        self.assertEqual(len(changes), 2)
        self.assertFalse(r.set_source("ring-mqtt", [E("ring_aa", "ring-mqtt", "Zebra cam")]))  # no change
        self.assertEqual(r.count("ring"), 2)

    def test_prefer_direct(self):
        r = Registry([], prefer="direct")
        r.set_source("ring-mqtt", [E("ring_aa", "ring-mqtt")])
        r.set_source("ring", [E("ring_aa", "ring")])
        self.assertEqual(r.get("ring_aa").kind, "ring")
        r.set_source("ring", [])
        self.assertEqual(r.get("ring_aa").kind, "ring-mqtt")    # falls back when it leaves

    def test_config_wins_and_exclude(self):
        warned = []
        r = Registry([E("ring_aa", "rtsp")], exclude=["Garage", "ring_cc"], log=warned.append)
        r.set_source("ring-mqtt", [E("ring_aa"), E("ring_bb", name="Garage"), E("ring_cc"), E("ring_dd")])
        self.assertEqual([e.id for e in r.entries()], ["ring_aa", "ring_dd"])
        self.assertEqual(r.get("ring_aa").kind, "rtsp")
        self.assertEqual(len(warned), 1)

    def test_bad_prefer(self):
        with self.assertRaises(ValueError):
            Registry([], prefer="both")


if __name__ == "__main__":
    unittest.main()
