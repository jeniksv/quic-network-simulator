import ctypes
import os
from pathlib import Path
import struct

CGROUPS = Path("/sys/fs/cgroup")
PMUS = Path("/sys/bus/event_source/devices")
HYBRID_PMUS = ("cpu_core", "cpu_atom")
PARANOID = Path("/proc/sys/kernel/perf_event_paranoid")
LIBC = ctypes.CDLL(None, use_errno=True)
PERF_EVENT_OPEN = 298
FLAGS = 1 << 2 | 1 << 3
READ_FORMAT = 1 | 2
EXCLUDE_USER = 1 << 4
EXCLUDE_KERNEL = 1 << 5
EXCLUDE_HV = 1 << 6
ATTRIBUTES = struct.Struct("IIQQQQQIIQ")
VALUE = struct.Struct("QQQ")
MULTIPLEXED = "counters_multiplexed"


class CpuList:
    def __init__(self, text):
        self.cpus = []
        for part in text.strip().split(","):
            if part:
                first, _, last = part.partition("-")
                self.cpus.extend(range(int(first), int(last or first) + 1))

    def __iter__(self):
        return iter(self.cpus)

    def __contains__(self, cpu):
        return cpu in self.cpus


class PerfEvent:
    name = None
    type = 0
    config = None
    exclude = 0

    def attributes(self, pmu):
        return ATTRIBUTES.pack(self.type, ATTRIBUTES.size, pmu << 32 | self.config, 0, 0, READ_FORMAT,
                               self.exclude | EXCLUDE_HV, 0, 0, 0)


class SoftwareEvent(PerfEvent):
    type = 1

    def attributes(self, pmu):
        return super().attributes(0)


class UserInstructions(PerfEvent):
    name = "instructions_user"
    config = 1
    exclude = EXCLUDE_KERNEL


class KernelInstructions(PerfEvent):
    name = "instructions_kernel"
    config = 1
    exclude = EXCLUDE_USER


class Cycles(PerfEvent):
    name = "cycles"
    config = 0


class CacheReferences(PerfEvent):
    name = "cache_references"
    config = 2


class CacheMisses(PerfEvent):
    name = "cache_misses"
    config = 3


class ContextSwitches(SoftwareEvent):
    name = "context_switches"
    config = 3


EVENT_TYPES = (UserInstructions, KernelInstructions, Cycles, CacheReferences, CacheMisses, ContextSwitches)


class Counters:
    def __init__(self, cgroup):
        self.descriptors = []
        directory = os.open(cgroup, os.O_RDONLY | os.O_CLOEXEC)
        try:
            for cpu in CpuList((cgroup / "cpuset.cpus.effective").read_text()):
                pmu = self.pmu(cpu)
                for event_type in EVENT_TYPES:
                    self.descriptors.append((event_type.name, self.open(event_type().attributes(pmu), directory, cpu)))
        except OSError:
            self.close()
            raise
        finally:
            os.close(directory)

    @classmethod
    def columns(cls):
        return tuple(event_type.name for event_type in EVENT_TYPES) + (MULTIPLEXED,)

    @classmethod
    def check(cls):
        try:
            cls(CGROUPS).close()
        except OSError as error:
            raise ValueError(f"Cannot count the events of a cgroup ({error.strerror}); it needs "
                             f"kernel.perf_event_paranoid <= 0, now {PARANOID.read_text().strip()}: "
                             f"sudo sysctl kernel.perf_event_paranoid=0") from error

    def pmu(self, cpu):
        for name in HYBRID_PMUS:
            cpus = PMUS / name / "cpus"
            if cpus.exists() and cpu in CpuList(cpus.read_text()):
                return int((PMUS / name / "type").read_text())
        return 0

    def open(self, attributes, directory, cpu):
        descriptor = LIBC.syscall(ctypes.c_long(PERF_EVENT_OPEN), attributes, ctypes.c_long(directory),
                                  ctypes.c_long(cpu), ctypes.c_long(-1), ctypes.c_ulong(FLAGS))
        if descriptor < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return descriptor

    def read(self):
        values = dict.fromkeys(self.columns(), 0)
        for name, descriptor in self.descriptors:
            value, enabled, running = VALUE.unpack(os.read(descriptor, VALUE.size))
            values[name] += value
            values[MULTIPLEXED] |= running < enabled
        return values

    def close(self):
        for _, descriptor in self.descriptors:
            os.close(descriptor)
        self.descriptors.clear()
