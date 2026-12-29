"""Read CPU and RSS for the relay alone. Never include the load generators."""
import ctypes
import os
from pathlib import Path
import struct
import sys
import time


def darwin(pid):
    # libproc's rusage_info_v0 times use the machine's absolute clock units.
    lib = ctypes.CDLL(None)
    scale = (ctypes.c_uint32 * 2)()
    if lib.mach_timebase_info(scale) != 0:
        raise OSError("mach_timebase_info")
    data = ctypes.create_string_buffer(96)
    if lib.proc_pid_rusage(pid, 0, data) != 0:
        raise OSError(f"proc_pid_rusage({pid})")
    user, system, _, _, _, _, rss, footprint = struct.unpack_from("=8Q", data, 16)
    ms = scale[0] / scale[1] / 1e6
    return dict(user_ms=user * ms, system_ms=system * ms, rss_mib=rss / 2**20,
                footprint_mib=footprint / 2**20)


def fields(path):
    return {k: int(v) for k, v in (row.split() for row in path.read_text().splitlines())}


def linux_cpu(pid):
    # CLOCK_PROCESS_CPUTIME_ID for the server, including all writer threads.
    clock = ctypes.c_int()
    rc = ctypes.CDLL(None).clock_getcpuclockid(pid, ctypes.byref(clock))
    if rc:
        raise OSError(rc, os.strerror(rc))
    return time.clock_gettime_ns(clock.value) / 1e6


def linux(pid, isolated):
    proc = Path(f"/proc/{pid}")
    result = {"cpu_ms": linux_cpu(pid)}
    for line in (proc / "status").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in ("VmRSS", "VmHWM"):
            field = "rss_mib" if name == "VmRSS" else "high_rss_mib"
            result[field] = int(value.split()[0]) / 1024
    if isolated:
        # The benchmark shares the relay's PID namespace, but has a separate
        # cgroup. Read the relay's own mount rather than the worker cgroup.
        cg = proc / "root/sys/fs/cgroup"
        cpu = fields(cg / "cpu.stat")
        result.update(user_ms=cpu["user_usec"] / 1000, system_ms=cpu["system_usec"] / 1000)
        for name in ("current", "peak"):
            counter = cg / f"memory.{name}"
            if counter.is_file():
                result[f"cgroup_{name}_mib"] = int(counter.read_text()) / 2**20
        mem = fields(cg / "memory.stat")
        for name in ("anon", "kernel", "sock", "slab"):
            if name in mem:
                result[name + "_mib"] = mem[name] / 2**20
    return result


def snapshot(processes, isolated=False):
    result = {}
    for p in processes:
        row = darwin(p.pid) if sys.platform == "darwin" else linux(p.pid, isolated)
        for name, value in row.items():
            result[name] = result.get(name, 0) + value
    result["clock"] = time.monotonic()
    return result


def cpu_delta(before, after):
    delta = {k: after[k] - v for k, v in before.items() if k.endswith("_ms")}
    if "cpu_ms" not in delta:
        delta["cpu_ms"] = sum(delta.values())
    return delta


def resident(snapshot):
    return {k: round(v, 3) for k, v in snapshot.items() if k.endswith("_mib")}


def kernel_snapshot():
    """VM-wide Linux slab and TCP counters. Includes BOTH ends of loopback."""
    if sys.platform != "linux":
        return {}
    mem = {}
    for row in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = row.partition(":")
        if key in ("Slab", "SReclaimable", "SUnreclaim"):
            mem[key + "_mib"] = round(int(rest.split()[0]) / 1024, 3)
    for row in Path("/proc/net/sockstat").read_text().splitlines():
        if row.startswith("TCP:"):
            entries = row.split()[1:]
            mem.update({"tcp_" + key: int(value) for key, value in zip(entries[::2], entries[1::2])})
    mem["page_bytes"] = os.sysconf("SC_PAGE_SIZE")
    flags = Path("/proc/cmdline").read_text().split()
    mem["disabled_accounting"] = [f for f in flags if f.startswith("cgroup.memory=")
                                  and ("nokmem" in f or "nosocket" in f)]
    return mem
