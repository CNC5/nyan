"""Process-wide load limits, applied on `import nyan` before numpy/torch load.

NYAN_THREADS caps the OpenMP/BLAS/tokenizer thread pools used by embedding,
classification and clustering. Default: half the available CPUs (affinity and
cgroup quota), 0 disables.
NYAN_PRIORITY sets CPU and IO priority:
- idle (default): SCHED_IDLE, nice 19 and the idle IO class, runs only when
  nothing else wants the CPU or disk
- low: nice 19 and the lowest best-effort IO priority
- normal: leave as is
"""

import ctypes
import logging
import os
import platform
from typing import Optional

THREAD_ENV_VARS = (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    # HF fast tokenizers
    "RAYON_NUM_THREADS",
)

IOPRIO_SET_SYSCALLS = {"x86_64": 251, "aarch64": 30, "i686": 289, "armv7l": 314}
IOPRIO_WHO_PROCESS = 1
IOPRIO_CLASS_SHIFT = 13
IOPRIO_CLASS_BE = 2
IOPRIO_CLASS_IDLE = 3

logger = logging.getLogger(__name__)


def cgroup_cpu_quota() -> Optional[int]:
    # cgroup v2 "<quota> <period>", e.g. a kubernetes cpu limit; "max" means none
    try:
        with open("/sys/fs/cgroup/cpu.max") as r:
            quota, period = r.read().split()
    except (OSError, ValueError):
        return None
    if quota == "max":
        return None
    return max(1, -(-int(quota) // int(period)))


def available_cpus() -> int:
    try:
        cpus = len(os.sched_getaffinity(0))
    except AttributeError:
        cpus = os.cpu_count() or 1
    quota = cgroup_cpu_quota()
    return min(cpus, quota) if quota else cpus


def get_threads() -> Optional[int]:
    value = os.getenv("NYAN_THREADS")
    if value is None or value == "":
        return max(1, available_cpus() // 2)
    threads = int(value)
    return threads if threads > 0 else None


def limit_threads(threads: int) -> None:
    # Explicitly set variables win, so one library can still be tuned on its own
    for name in THREAD_ENV_VARS:
        os.environ.setdefault(name, str(threads))


def set_io_priority(io_class: int, level: int) -> None:
    syscall_number = IOPRIO_SET_SYSCALLS.get(platform.machine())
    if syscall_number is None:
        logger.warning("IO priority not supported on %s", platform.machine())
        return
    libc = ctypes.CDLL(None, use_errno=True)
    ioprio = (io_class << IOPRIO_CLASS_SHIFT) | level
    if libc.syscall(syscall_number, IOPRIO_WHO_PROCESS, 0, ioprio) != 0:
        logger.warning("ioprio_set failed: %s", os.strerror(ctypes.get_errno()))


def lower_priority(mode: str) -> None:
    if mode == "normal":
        return
    assert mode in ("idle", "low"), "NYAN_PRIORITY must be idle, low or normal"
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)
    except OSError as e:
        logger.warning("Failed to set nice 19: %s", e)
    if mode == "idle":
        try:
            os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
        except (AttributeError, OSError) as e:
            logger.warning("Failed to set SCHED_IDLE: %s", e)
        set_io_priority(IOPRIO_CLASS_IDLE, 0)
    else:
        set_io_priority(IOPRIO_CLASS_BE, 7)


def apply_load_limits() -> None:
    # Must run before any thread pool starts: threads inherit these settings
    threads = get_threads()
    if threads is not None:
        limit_threads(threads)
    if platform.system() == "Linux":
        lower_priority(os.getenv("NYAN_PRIORITY", "idle"))
    logger.debug(
        "Load limits: threads=%s, priority=%s",
        threads, os.getenv("NYAN_PRIORITY", "idle"),
    )
