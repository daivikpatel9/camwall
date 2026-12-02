"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)"""

import os
import shutil
import tempfile
import unittest

import sysstats
from sysstats import Sampler, parse_intel_gpu_top

STAT1 = """cpu  1000 0 500 8000 500 0 0 0 0 0
cpu0 500 0 250 4000 250 0 0 0 0 0
cpu1 500 0 250 4000 250 0 0 0 0 0
intr 1
btime 1700000000
"""
STAT2 = """cpu  1600 0 700 8300 600 0 0 0 0 0
cpu0 800 0 350 4150 300 0 0 0 0 0
cpu1 800 0 350 4150 300 0 0 0 0 0
btime 1700000000
"""
MEMINFO = """MemTotal:       16000000 kB
MemFree:         2000000 kB
MemAvailable:    12000000 kB
Buffers:          100000 kB
"""
PID_STAT = "{pid} (python3 x) S 1 1 1 0 -1 4194560 100 0 0 0 {ut} {st} 0 0 20 0 5 0 {start} 1000 100 1 1 1 1"
GPU_JSON = """[
{
	"period": {"duration": 500.0, "unit": "ms"},
	"frequency": {"requested": 900.0, "actual": 850.5, "unit": "MHz"},
	"engines": {
		"Render/3D": {"busy": 12.5, "sema": 0.0, "wait": 0.0, "unit": "%"},
		"Blitter": {"busy": 0.0, "unit": "%"},
		"Video": {"busy": 40.25, "unit": "%"},
		"VideoEnhance": {"busy": 55.0, "unit": "%"}
	}
},
{
	"period": {"duration": 500.0, "unit": "ms"},
	"frequency": {"requested": 900.0, "actual": 1000.0, "unit": "MHz"},
	"engines": {
		"Render/3D/0": {"busy": 10.0, "unit": "%"},
		"Video/0": {"busy": 30.0, "unit": "%"},
		"Video/1": {"busy": 35.0, "unit": "%"},
		"VideoEnhance/0": {"busy": 20.0, "unit": "%"}
	}
},
{"period": {"dura"""        # killed mid-sample by the timeout


class FakeRoot:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="camwall-sys-")

    def write(self, rel, text):
        p = os.path.join(self.dir, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def proc(self, pid, cmd, ut, st, start=500, rss_kb=51200):
        self.write(f"proc/{pid}/cmdline", "\x00".join(cmd) + "\x00")
        self.write(f"proc/{pid}/stat", PID_STAT.format(pid=pid, ut=ut, st=st, start=start))
        self.write(f"proc/{pid}/status", f"Name:\tpython3\nVmRSS:\t   {rss_kb} kB\n")

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class SamplerTests(unittest.TestCase):
    def setUp(self):
        self.root = FakeRoot()
        r = self.root
        r.write("proc/stat", STAT1)
        r.write("proc/loadavg", "0.50 0.75 1.25 2/300 1234\n")
        r.write("proc/meminfo", MEMINFO)
        r.write("proc/uptime", "10000.00 20000.00\n")
        r.proc(1, ["python3", "/app/entrypoint.py"], 10, 5, start=100 * 9000)
        r.proc(42, ["python3", "/app/streamer/streamer.py"], 1000, 200)
        r.proc(43, ["python3", "/app/web/server.py"], 50, 10)
        r.proc(44, ["gst-webrtc-signalling-server", "--port", "8443"], 5, 5)
        r.proc(99, ["sh", "-c", "sleep 100"], 5, 5)
        r.write("sys/class/drm/card0/gt_act_freq_mhz", "650\n")
        r.write("sys/class/drm/card0/gt_max_freq_mhz", "1300\n")
        r.write("sys/class/drm/card0-HDMI-A-1/status", "connected\n")
        r.write("sys/class/thermal/thermal_zone0/temp", "45000\n")
        r.write("sys/class/thermal/thermal_zone0/type", "x86_pkg_temp\n")
        r.write("sys/class/hwmon/hwmon1/name", "coretemp\n")
        r.write("sys/class/hwmon/hwmon1/temp1_input", "52000\n")
        r.write("sys/class/hwmon/hwmon1/temp1_label", "Package id 0\n")
        r.write("sys/class/hwmon/hwmon1/temp2_input", "999999\n")    # implausible: dropped
        self.clock = Clock()
        self.runs = []

    def tearDown(self):
        self.root.close()

    def sampler(self, gpu_out=None, gpu_err="", tool=True):
        def run(argv, timeout):
            self.runs.append(argv)
            return gpu_out or "", None, gpu_err
        s = Sampler(root=self.root.dir, now=self.clock, run=run,
                    which=lambda name: "/usr/bin/intel_gpu_top" if tool else None)
        s._hz = 100
        return s

    def test_host_cpu_needs_two_samples(self):
        s = self.sampler(tool=False)
        a = s.sample()
        self.assertIsNone(a["host"]["cpu_pct"])
        self.assertEqual(a["host"]["cpus"], 2)
        self.assertEqual(a["host"]["load"], [0.5, 0.75, 1.25])
        self.assertAlmostEqual(a["host"]["mem_total_mb"], 15625.0, places=1)
        self.assertAlmostEqual(a["host"]["mem_pct"], 25.0, places=1)
        self.assertEqual(a["host"]["uptime_s"], 10000.0)
        self.root.write("proc/stat", STAT2)
        self.root.proc(42, ["python3", "/app/streamer/streamer.py"], 1150, 250)   # +200 jiffies = 2 s cpu
        self.clock.t += 10
        b = s.sample()
        # total 10000 -> 11200, idle+iowait 8500 -> 8900: busy 800 of 1200 = 66.7 %
        self.assertEqual(b["host"]["cpu_pct"], 66.7)
        proc = {p["name"]: p for p in b["processes"]}
        self.assertEqual(set(proc), {"entrypoint", "streamer", "web", "signalling"})
        self.assertEqual(proc["streamer"]["cpu_pct"], 20.0)
        self.assertEqual(proc["streamer"]["rss_mb"], 50.0)
        self.assertEqual(proc["web"]["cpu_pct"], 0.0)

    def test_container_uptime(self):
        a = self.sampler(tool=False).sample()
        self.assertEqual(a["container_uptime_s"], 1000.0)    # 10000 - 900000/100

    def test_temps(self):
        a = self.sampler(tool=False).sample()
        self.assertEqual(a["temps"], [{"name": "x86_pkg_temp", "c": 45.0},
                                      {"name": "coretemp Package id 0", "c": 52.0}])

    def test_gpu_sysfs_only(self):
        g = self.sampler(tool=False).sample()["gpu"]
        self.assertTrue(g["available"])
        self.assertEqual(g["source"], "sysfs")
        self.assertEqual(g["freq_mhz"], 650.0)
        self.assertEqual(g["max_freq_mhz"], 1300.0)
        self.assertIsNone(g["busy_pct"])
        self.assertIn("CAP_PERFMON", g["reason"])

    def test_gpu_intel_gpu_top(self):
        s = self.sampler(gpu_out=GPU_JSON)
        g = s.sample()["gpu"]
        self.assertEqual(g["source"], "intel_gpu_top")
        self.assertEqual(g["busy_pct"], 35.0)
        self.assertEqual(g["video_pct"], 35.0)
        self.assertEqual(g["freq_mhz"], 1000.0)
        self.assertEqual(g["max_freq_mhz"], 1300.0)
        # cached: no second run within GPU_EVERY
        self.clock.t += 2
        s.sample()
        self.assertEqual(len(self.runs), 1)
        self.clock.t += sysstats.GPU_EVERY
        s.sample()
        self.assertEqual(len(self.runs), 2)

    def test_gpu_tool_without_permission(self):
        g = self.sampler(gpu_out="", gpu_err="Failed to initialize PMU! (Permission denied)").sample()["gpu"]
        self.assertEqual(g["source"], "sysfs")
        self.assertIn("CAP_PERFMON", g["reason"])

    def test_no_gpu(self):
        shutil.rmtree(os.path.join(self.root.dir, "sys", "class", "drm"))
        g = self.sampler(tool=False).sample()["gpu"]
        self.assertFalse(g["available"])
        self.assertIn("/dev/dri", g["reason"])

    def test_empty_root_never_raises(self):
        d = tempfile.mkdtemp()
        try:
            out = Sampler(root=d, run=lambda a, t: ("", None, ""), which=lambda n: None).sample()
            self.assertIsNone(out["host"]["cpu_pct"])
            self.assertEqual(out["processes"], [])
            self.assertFalse(out["gpu"]["available"])
            self.assertIsNone(out["container_uptime_s"])
        finally:
            shutil.rmtree(d)

    def test_parse_gpu_garbage(self):
        self.assertIsNone(parse_intel_gpu_top("not json"))
        self.assertIsNone(parse_intel_gpu_top(""))
        self.assertEqual(parse_intel_gpu_top('{"engines": {"Video/0": {"busy": 7}}}')["video_pct"], 7.0)


if __name__ == "__main__":
    unittest.main()
