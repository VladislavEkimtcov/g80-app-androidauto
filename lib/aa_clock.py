# -*- coding: utf-8 -*-
"""One monotonic clock that never jumps, for every Android Auto process on the head unit.

The head unit steps its wall clock from MICOM while apps run (up to 16 years in one jump).
Import aa_clock before any other local module so time.time() is monotonic from a fixed base
matching aastream.c and aaaudio.c. Dates still use time.strftime() without a timestamp,
wall() gives the real wall clock, and to_wall(t) converts a monotonic time to wall time.
"""
import sys
import time

BASE = 1000000000.0
wall = getattr(time, '_g80_wall', time.time)
_CLOCK_MONOTONIC = 1


def _make():
    if hasattr(time, 'clock_gettime'):
        fn, cid = time.clock_gettime, time.CLOCK_MONOTONIC
        return lambda: BASE + fn(cid)
    try:
        import ctypes

        class Timespec(ctypes.Structure):
            _fields_ = [('sec', ctypes.c_long), ('nsec', ctypes.c_long)]
        get = ctypes.PyDLL('librt.so.1').clock_gettime
        get.argtypes, get.restype = [ctypes.c_int, ctypes.POINTER(Timespec)], ctypes.c_int
        byref = ctypes.byref

        def mono():
            ts = Timespec()
            get(_CLOCK_MONOTONIC, byref(ts))
            return BASE + ts.sec + ts.nsec / 1e9
        if get(_CLOCK_MONOTONIC, byref(Timespec())) == 0 and mono() > BASE:
            return mono
    except Exception:
        pass

    def uptime():
        f = open('/proc/uptime')
        try:
            return BASE + float(f.read().split()[0])
        finally:
            f.close()
    try:
        uptime()
        return uptime
    except Exception:
        return wall


now = _make()


def to_wall(t):
    return t - now() + wall()


def install():
    time._g80_wall = wall
    time.time = now
    for name in ('threading', 'Queue'):
        m = sys.modules.get(name)
        if m is not None and getattr(m, '_time', None) is wall:
            m._time = now


install()
