"""Linux filesystem write restriction for the one-shot correction process."""
from __future__ import annotations

import ctypes
import os
import platform
import sys

from deploy.backup.governance import require

WRITE_FILE = 1 << 1
READ_FILE = 1 << 2
READ_DIR = 1 << 3
# REMOVE_DIR/FILE, all MAKE_* operations, REFER and TRUNCATE.
MUTATE = WRITE_FILE | sum(1 << bit for bit in range(4, 15))


class Ruleset(ctypes.Structure):
    _fields_ = [("access", ctypes.c_uint64)]


class Below(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("parent", ctypes.c_int32)]


def restrict(handled, *, paths=(), files=()):
    # The installed VPS architectures share these Linux UAPI syscall numbers.
    require(sys.platform == "linux" and platform.machine() in {"aarch64", "x86_64"},
            "write_fence")
    libc = ctypes.CDLL(None, use_errno=True)
    require(libc.syscall(444, None, 0, 1) >= 3, "write_fence")
    attr = Ruleset(handled)
    rules = libc.syscall(444, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    require(rules >= 0, "write_fence")
    try:
        for path, access in paths:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            try:
                add_rule(libc, rules, fd, access)
            finally:
                os.close(fd)
        for fd, access in files:
            add_rule(libc, rules, fd, access)
        # PR_SET_NO_NEW_PRIVS followed by landlock_restrict_self.
        require(libc.prctl(38, 1, 0, 0, 0) == 0 and libc.syscall(446, rules, 0) == 0,
                "write_fence")
    finally:
        os.close(rules)


def add_rule(libc, rules, fd, access):
    below = Below(access, fd)
    require(libc.syscall(445, rules, 1, ctypes.byref(below), 0) == 0, "write_fence")
