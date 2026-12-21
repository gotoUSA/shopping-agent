"""Runs in a privileged container (crash.py): a disk of its own for Redis, and a power cut.

    crash_disk.py create <image file>          make an ext4 disk image, print its loop device
    crash_disk.py cut <mount point> <pid>...   SIGKILL the processes, then shut the filesystem down
    crash_disk.py destroy <image file>         detach and delete it

``cut`` uses ext4's own shutdown call without flushing the journal, the one filesystem
tests use to imitate a power failure: what was written but not synced is gone, what was
synced comes back from the journal at the next mount. SIGKILL alone would not do: the
kernel still holds the writes and puts them on the disk later. Only this one disk is cut.
"""

import fcntl
import os
import signal
import struct
import subprocess
import sys
import time

EXT4_IOC_SHUTDOWN = 0x8004587D  # _IOR('X', 125, __u32), linux/fs/ext4/ext4.h
NO_LOG_FLUSH = 2
DISK_SIZE = "256M"


def run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def loops(image: str) -> list[str]:
    return [line.split(":")[0] for line in run("losetup", "-j", image).splitlines()]


action, target, *rest = sys.argv[1:]
if action == "create":
    run("truncate", "-s", DISK_SIZE, target)
    run("mkfs.ext4", "-qF", target)
    print(run("losetup", "-f", "--show", target))
elif action == "cut":
    disk = os.open(target, os.O_RDONLY)
    at = time.time()
    for pid in rest:
        os.kill(int(pid), signal.SIGKILL)
    fcntl.ioctl(disk, EXT4_IOC_SHUTDOWN, struct.pack("I", NO_LOG_FLUSH))
    os.close(disk)
    print(at, round(time.time() - at, 4))
elif action == "destroy":
    for loop in loops(target):
        run("losetup", "-d", loop)
    if os.path.exists(target):
        os.remove(target)
