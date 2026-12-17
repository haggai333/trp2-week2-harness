"""Builder sandbox launcher: apply a Landlock filesystem ruleset to THIS process, then exec the builder command.

  python sandbox_exec.py --ro PATH ... --rw PATH ... -- cmd args...

Landlock is the Linux kernel's unprivileged access control (5.13+). After landlock_restrict_self the process and
everything it execs can open, list, write or execute files ONLY beneath the given paths; everything else (the
hidden checks, the harness repo, other products, $HOME, .env) fails with EACCES. It cannot be undone from inside.
Standalone on purpose: it imports nothing from the harness, so the harness can be outside the allowed paths.
Exit 97 = Landlock unavailable (the caller refuses to run a builder without it).
"""
from __future__ import annotations

import ctypes, os, struct, sys

SYS_CREATE, SYS_ADD, SYS_RESTRICT = {"x86_64": (444, 445, 446), "aarch64": (444, 445, 446)}.get(os.uname().machine,
                                                                                               (444, 445, 446))
PR_SET_NO_NEW_PRIVS = 38
CREATE_RULESET_VERSION = 1
RULE_PATH_BENEATH = 1
# fs access rights by ABI version (linux/landlock.h)
EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
ALL_V1 = (1 << 13) - 1                          # execute .. make_sym
ABI_EXTRA = {2: 1 << 13, 3: 1 << 14, 5: 1 << 15}  # refer, truncate, ioctl_dev
UNAVAILABLE = 97

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long


def abi() -> int:
    v = libc.syscall(SYS_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(CREATE_RULESET_VERSION))
    return int(v) if v > 0 else 0


def handled(version: int) -> int:
    h = ALL_V1
    for v, bit in ABI_EXTRA.items():
        if version >= v:
            h |= bit
    return h


def restrict(ro: list[str], rw: list[str]) -> None:
    version = abi()
    if version < 1:
        raise OSError(ctypes.get_errno(), "landlock unavailable")
    h = handled(version)
    attr = struct.pack("Q", h)                                  # struct landlock_ruleset_attr {handled_access_fs}
    buf = ctypes.create_string_buffer(attr)
    fd = libc.syscall(SYS_CREATE, buf, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
    file_only = EXECUTE | WRITE_FILE | READ_FILE | (ABI_EXTRA[3] if version >= 3 else 0) | \
        (ABI_EXTRA[5] if version >= 5 else 0)
    ro_bits = EXECUTE | READ_FILE | READ_DIR
    for paths, bits in ((ro, ro_bits), (rw, h)):
        for p in paths:
            try:
                pfd = os.open(p, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue                                        # a missing path grants nothing
            allowed = bits if os.path.isdir(p) else bits & file_only
            rule = ctypes.create_string_buffer(struct.pack("=Qi", allowed, pfd))   # packed {u64, s32}
            r = libc.syscall(SYS_ADD, ctypes.c_int(fd), ctypes.c_int(RULE_PATH_BENEATH), rule, ctypes.c_uint32(0))
            os.close(pfd)
            if r < 0:
                raise OSError(ctypes.get_errno(), f"landlock_add_rule {p}")
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl no_new_privs")
    if libc.syscall(SYS_RESTRICT, ctypes.c_int(fd), ctypes.c_uint32(0)) != 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    os.close(fd)


def main(argv: list[str]) -> int:
    ro, rw, i = [], [], 0
    while i < len(argv) and argv[i] != "--":
        if argv[i] in ("--ro", "--rw"):
            (ro if argv[i] == "--ro" else rw).append(argv[i + 1])
            i += 2
        else:
            print(f"sandbox_exec: bad argument {argv[i]!r}", file=sys.stderr)
            return 2
    cmd = argv[i + 1:]
    if not cmd:
        print("sandbox_exec: no command", file=sys.stderr)
        return 2
    try:
        restrict(ro, rw)
    except OSError as e:
        print(f"sandbox_exec: LANDLOCK UNAVAILABLE: {e}", file=sys.stderr)
        return UNAVAILABLE
    os.execvp(cmd[0], cmd)
    return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
