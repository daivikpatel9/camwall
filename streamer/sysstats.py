"""Host / process / GPU numbers for the Health page. Pure stdlib, Linux /proc
and /sys readers; every reader is guarded and ``Sampler.sample()`` never
raises. Unit tested against a fake root directory (test_sysstats.py).

  Sampler(root="/").sample() ->
    {"host": {"cpu_pct", "cpus", "load", "mem_total_mb", "mem_used_mb", "mem_pct", "uptime_s"},
     "processes": [{"name", "pid", "cpu_pct", "rss_mb"}],
     "gpu": {"available", "reason", "busy_pct", "video_pct", "freq_mhz", "max_freq_mhz", "source"},
     "temps": [{"name", "c"}],
     "container_uptime_s"}

CPU percentages need two samples: the first call reports null.

GPU busy % comes from ``intel_gpu_top -J`` (igt-gpu-tools), which reads the
i915 PMU through perf_event_open: inside a container that needs the PERFMON
capability (CAP_SYS_ADMIN on kernels before 5.8). Without it only the GPU
frequency from sysfs is available.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import threading
import time

GPU_EVERY = 10.0          # run intel_gpu_top at most this often (seconds)
GPU_TIMEOUT = 3.0
NO_BUSY_REASON = "busy % needs intel_gpu_top with CAP_PERFMON (see README)"
PROC_NAMES = (            # (cmdline substring, name)
    ("gst-webrtc-signalling-server", "signalling"),
    ("streamer.py", "streamer"),
    ("server.py", "web"),
    ("entrypoint.py", "entrypoint"),
)


def _read(path: str, limit: int = 1 << 20) -> str | None:
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None


def _float(s) -> float | None:
    try:
        v = float(str(s).strip())
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def parse_cpu_line(text: str | None):
    """/proc/stat -> (busy_jiffies, total_jiffies) of the "cpu" line, and the cpu count."""
    if not text:
        return None, None
    total = busy = None
    cpus = 0
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "cpu":
            try:
                nums = [int(x) for x in parts[1:]]
            except ValueError:
                continue
            if len(nums) < 4:
                continue
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)     # idle + iowait
            # guest/guest_nice (9, 10) are already included in user/nice
            total = sum(nums[:8]) if len(nums) >= 8 else sum(nums)
            busy = total - idle
        elif parts[0].startswith("cpu") and parts[0][3:].isdigit():
            cpus += 1
    return ((busy, total) if total is not None else None), (cpus or None)


def parse_btime(text: str | None) -> float | None:
    for line in (text or "").splitlines():
        if line.startswith("btime "):
            return _float(line.split()[1])
    return None


def parse_meminfo(text: str | None) -> dict:
    out = {}
    for line in (text or "").splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts:
            try:
                out[k.strip()] = int(parts[0])      # kB
            except ValueError:
                pass
    return out


def parse_pid_stat(text: str | None):
    """/proc/<pid>/stat -> (utime+stime jiffies, starttime jiffies) or None."""
    if not text:
        return None
    r = text.rfind(")")
    if r < 0:
        return None
    rest = text[r + 2:].split()
    # fields after ")": state(3) ppid(4) ... utime(14) stime(15) ... starttime(22)
    try:
        return int(rest[11]) + int(rest[12]), int(rest[19])
    except (IndexError, ValueError):
        return None


def parse_status_rss_kb(text: str | None) -> int | None:
    for line in (text or "").splitlines():
        if line.startswith("VmRSS:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def parse_intel_gpu_top(text: str | None) -> dict | None:
    """intel_gpu_top -J output (a JSON array, possibly unterminated, or a
    stream of objects) -> {"busy_pct", "video_pct", "freq_mhz"} from the
    LAST complete sample, or None."""
    if not text:
        return None
    samples = []
    dec = json.JSONDecoder()
    i, n = 0, len(text)
    while i < n:
        j = text.find("{", i)
        if j < 0:
            break
        try:
            obj, end = dec.raw_decode(text, j)
        except ValueError:
            i = j + 1
            continue
        if isinstance(obj, dict) and isinstance(obj.get("engines"), dict):
            samples.append(obj)
        i = end
    if not samples:
        return None
    s = samples[-1]
    eng = s.get("engines") or {}

    video, allb = [], []
    for k, v in eng.items():
        b = _float(v.get("busy")) if isinstance(v, dict) else None
        if b is None:
            continue
        allb.append(b)
        name = k.lower()
        if name.startswith("video") and not name.startswith("videoenhance"):
            video.append(b)
    video = max(video) if video else None
    freq = s.get("frequency") or {}
    return {"busy_pct": round(max(allb), 1) if allb else None,
            "video_pct": round(video, 1) if video is not None else None,
            "freq_mhz": _float(freq.get("actual")) if isinstance(freq, dict) else None}


def _default_run(argv, timeout):
    """Run a command, return its stdout (str) even when it is killed by the timeout."""
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.stdout.decode("utf-8", "replace"), p.returncode, p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        out = e.stdout or b""
        return (out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)), None, ""
    except OSError as e:
        return "", None, str(e)


class Sampler:
    def __init__(self, root: str = "/", now=time.monotonic, run=None, which=None, clock=time.time):
        self.root = root
        self.now = now
        self.clock = clock
        self.run = run or _default_run
        self.which = which or shutil.which
        self._lock = threading.Lock()
        self._prev_cpu = None             # (busy, total)
        self._prev_pids: dict[int, tuple[int, float]] = {}   # pid -> (jiffies, monotonic)
        self._gpu_cache = None
        self._gpu_at = None
        self._hz = 100
        try:
            self._hz = os.sysconf("SC_CLK_TCK") or 100
        except (AttributeError, ValueError, OSError):
            pass

    def p(self, *parts) -> str:
        return os.path.join(self.root, *parts)

    # ------------------------------------------------------------------ public
    def sample(self) -> dict:
        with self._lock:
            out = {"host": {}, "processes": [], "gpu": {"available": False, "reason": "not checked",
                                                         "busy_pct": None, "video_pct": None, "freq_mhz": None,
                                                         "max_freq_mhz": None, "source": "none"},
                   "temps": [], "container_uptime_s": None}
            for key, fn in (("host", self._host), ("processes", self._processes), ("gpu", self._gpu),
                            ("temps", self._temps), ("container_uptime_s", self._container_uptime)):
                try:
                    out[key] = fn()
                except Exception:      # noqa: BLE001 - never raise
                    pass
            return out

    # ------------------------------------------------------------------ host
    def _host(self) -> dict:
        h = {"cpu_pct": None, "cpus": None, "load": None, "mem_total_mb": None, "mem_used_mb": None,
             "mem_pct": None, "uptime_s": None}
        cur, cpus = parse_cpu_line(_read(self.p("proc", "stat")))
        h["cpus"] = cpus or (os.cpu_count() if self.root == "/" else None)
        if cur is not None:
            prev, self._prev_cpu = self._prev_cpu, cur
            if prev is not None and cur[1] > prev[1]:
                h["cpu_pct"] = round(max(0.0, min(100.0, 100.0 * (cur[0] - prev[0]) / (cur[1] - prev[1]))), 1)
        la = _read(self.p("proc", "loadavg"))
        if la:
            vals = [_float(x) for x in la.split()[:3]]
            if len(vals) == 3 and all(v is not None for v in vals):
                h["load"] = vals
        mi = parse_meminfo(_read(self.p("proc", "meminfo")))
        if "MemTotal" in mi:
            total = mi["MemTotal"] / 1024.0
            avail = mi.get("MemAvailable", mi.get("MemFree", 0) + mi.get("Buffers", 0) + mi.get("Cached", 0)) / 1024.0
            used = max(0.0, total - avail)
            h["mem_total_mb"], h["mem_used_mb"] = round(total, 1), round(used, 1)
            h["mem_pct"] = round(100.0 * used / total, 1) if total else None
        up = _read(self.p("proc", "uptime"))
        if up:
            h["uptime_s"] = _float(up.split()[0]) if up.split() else None
        return h

    # ------------------------------------------------------------------ processes
    def _processes(self) -> list:
        out = []
        now = self.now()
        seen = set()
        for d in glob.glob(self.p("proc", "[0-9]*")):
            try:
                pid = int(os.path.basename(d))
            except ValueError:
                continue
            cmd = _read(os.path.join(d, "cmdline"), 4096)
            if not cmd:
                continue
            cmd = cmd.replace("\x00", " ")
            name = next((n for sub, n in PROC_NAMES if sub in cmd), None)
            if name is None:
                continue
            st = parse_pid_stat(_read(os.path.join(d, "stat")))
            rss = parse_status_rss_kb(_read(os.path.join(d, "status")))
            cpu = None
            if st is not None:
                prev = self._prev_pids.get(pid)
                if prev is not None and now > prev[1]:
                    cpu = round(max(0.0, 100.0 * (st[0] - prev[0]) / self._hz / (now - prev[1])), 1)
                self._prev_pids[pid] = (st[0], now)
            seen.add(pid)
            out.append({"name": name, "pid": pid, "cpu_pct": cpu,
                        "rss_mb": round(rss / 1024.0, 1) if rss is not None else None})
        for pid in list(self._prev_pids):
            if pid not in seen:
                del self._prev_pids[pid]
        out.sort(key=lambda x: (x["name"], x["pid"]))
        return out

    def _container_uptime(self):
        st = parse_pid_stat(_read(self.p("proc", "1", "stat")))
        up = _read(self.p("proc", "uptime"))
        if st is None or not up or not up.split():
            return None
        host_up = _float(up.split()[0])
        if host_up is None:
            return None
        return round(max(0.0, host_up - st[1] / float(self._hz)), 1)

    # ------------------------------------------------------------------ GPU
    def _gpu(self) -> dict:
        g = {"available": False, "reason": None, "busy_pct": None, "video_pct": None,
             "freq_mhz": None, "max_freq_mhz": None, "source": "none"}
        fs = self._sysfs_freq()
        if fs:
            g["freq_mhz"], g["max_freq_mhz"] = fs
        top = self._intel_gpu_top()
        if top is not None and isinstance(top, dict):
            g.update({k: v for k, v in top.items() if v is not None})
            g["available"], g["source"], g["reason"] = True, "intel_gpu_top", None
            return g
        if fs:
            g["available"], g["source"] = True, "sysfs"
            g["reason"] = top if isinstance(top, str) else NO_BUSY_REASON
            return g
        g["reason"] = top if isinstance(top, str) else (
            "no Intel GPU visible in the container (pass /dev/dri through; see README)")
        return g

    def _sysfs_freq(self):
        for card in sorted(glob.glob(self.p("sys", "class", "drm", "card[0-9]*"))):
            if "-" in os.path.basename(card):
                continue
            for act, mx in (("gt_act_freq_mhz", "gt_max_freq_mhz"),
                            (os.path.join("gt", "gt0", "rps_act_freq_mhz"), os.path.join("gt", "gt0", "rps_max_freq_mhz"))):
                a = _float(_read(os.path.join(card, act), 64))
                if a is not None:
                    return a, _float(_read(os.path.join(card, mx), 64))
        return None

    def _intel_gpu_top(self):
        """dict of numbers, a str reason (tool present but failed), or None (no tool)."""
        now = self.now()
        if self._gpu_at is not None and now - self._gpu_at < GPU_EVERY:
            return self._gpu_cache
        self._gpu_at = now
        res = None
        exe = None
        try:
            exe = self.which("intel_gpu_top")
        except Exception:      # noqa: BLE001
            exe = None
        if exe:
            try:
                out, rc, err = self.run([exe, "-J", "-s", "500", "-o", "-"], GPU_TIMEOUT)
            except Exception as e:      # noqa: BLE001
                out, rc, err = "", None, str(e)
            parsed = parse_intel_gpu_top(out)
            if parsed is not None:
                res = parsed
            else:
                low = (err or "").lower()
                if "permission" in low or "perf" in low or "capabilit" in low:
                    res = NO_BUSY_REASON
                else:
                    res = "intel_gpu_top gave no data" + (f" ({err.strip()[:120]})" if err and err.strip() else "")
        self._gpu_cache = res
        return res

    # ------------------------------------------------------------------ temps
    def _temps(self) -> list:
        out = []
        for z in sorted(glob.glob(self.p("sys", "class", "thermal", "thermal_zone*"))):
            v = _float(_read(os.path.join(z, "temp"), 64))
            if v is None:
                continue
            name = (_read(os.path.join(z, "type"), 128) or os.path.basename(z)).strip()
            out.append({"name": name, "c": round(v / 1000.0, 1)})
        for h in sorted(glob.glob(self.p("sys", "class", "hwmon", "hwmon*"))):
            hname = (_read(os.path.join(h, "name"), 128) or os.path.basename(h)).strip()
            for t in sorted(glob.glob(os.path.join(h, "temp*_input"))):
                v = _float(_read(t, 64))
                if v is None:
                    continue
                label = _read(t.replace("_input", "_label"), 128)
                name = hname + (" " + label.strip() if label and label.strip() else "")
                out.append({"name": name, "c": round(v / 1000.0, 1)})
        # plausible values only, at most 16
        return [t for t in out if -40 < t["c"] < 150][:16]
