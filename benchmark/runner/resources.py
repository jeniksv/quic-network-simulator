import csv
from datetime import datetime
import os
from pathlib import Path
import re
import select
import subprocess
import threading
import time

from .counters import CGROUPS, Counters

SERVICES = ("client", "server", "sim")
COUNTED_SERVICES = ("server",)
STARTUP_INTERVAL = 0.05
INTERVAL = 1.0
RESOLVE_INTERVAL = 0.25
READ_SIZE = 1 << 16
COLUMNS = ("time_ns", "service", "event")


class Source:
    keys = {}
    required = True

    def path(self, container):
        raise NotImplementedError

    def parse(self, text):
        raise NotImplementedError

    def columns(self):
        return tuple(self.keys.values())

    def read(self, container):
        parsed = self.parse(container.read(self.path(container)))
        return {column: parsed[key] for key, column in self.keys.items() if key in parsed}


class CgroupFile(Source):
    file = None

    def path(self, container):
        return container.cgroup / self.file


class FlatKeyedFile(CgroupFile):
    def parse(self, text):
        return {key: int(value) for key, value in (line.split() for line in text.splitlines())}


class SingleValueFile(CgroupFile):
    def parse(self, text):
        return {"value": int(text)}


class PressureFile(CgroupFile):
    required = False

    def parse(self, text):
        return {line.split()[0]: int(line.rpartition("total=")[2]) for line in text.splitlines()}


class CpuStat(FlatKeyedFile):
    file = "cpu.stat"
    keys = {"usage_usec": "cpu_usage_usec", "user_usec": "cpu_user_usec", "system_usec": "cpu_system_usec"}


class CpuPressure(PressureFile):
    file = "cpu.pressure"
    keys = {"some": "cpu_some_usec"}


class MemoryCurrent(SingleValueFile):
    file = "memory.current"
    keys = {"value": "memory_current"}


class MemoryPeak(SingleValueFile):
    file = "memory.peak"
    keys = {"value": "memory_peak"}


class MemoryStat(FlatKeyedFile):
    file = "memory.stat"
    keys = {"anon": "memory_anon", "file": "memory_file", "kernel": "memory_kernel", "sock": "memory_sock",
            "pgfault": "page_faults"}


class UdpStat(Source):
    keys = {"InDatagrams": "udp_in_datagrams", "OutDatagrams": "udp_out_datagrams",
            "RcvbufErrors": "udp_rcvbuf_errors", "SndbufErrors": "udp_sndbuf_errors"}
    required = False

    def path(self, container):
        return Path("/proc") / str(container.pid) / "net/snmp"

    def parse(self, text):
        names, values = (line.split()[1:] for line in text.splitlines() if line.startswith("Udp:"))
        return dict(zip(names, map(int, values)))


SOURCE_TYPES = (CpuStat, CpuPressure, MemoryCurrent, MemoryPeak, MemoryStat, UdpStat)


class DockerTime:
    pattern = re.compile(r"(.+?)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)")

    def __init__(self, text):
        match = self.pattern.fullmatch(text)
        zone = "+00:00" if match[3] == "Z" else match[3]
        seconds = round(datetime.fromisoformat(match[1] + zone).timestamp())
        self.nanoseconds = seconds * 10 ** 9 + int((match[2] or "").ljust(9, "0")[:9])


class Container:
    def __init__(self, service, pid, started):
        self.service = service
        self.pid = pid
        self.started = started
        relative = Path(f"/proc/{pid}/cgroup").read_text().strip().partition("::")[2]
        self.cgroup = CGROUPS / relative.lstrip("/")
        self.descriptors = {}
        self.counters = None
        self.gone = False

    def count(self):
        self.counters = Counters(self.cgroup)

    def read(self, path):
        if path not in self.descriptors:
            self.descriptors[path] = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        return os.pread(self.descriptors[path], READ_SIZE, 0).decode()

    def sample(self, sources):
        values = {}
        for source in sources:
            try:
                values.update(source.read(self))
            except OSError:
                if source.required:
                    self.gone = True
                    return None
        if self.counters is not None:
            values.update(self.counters.read())
        return values

    def close(self):
        for descriptor in self.descriptors.values():
            os.close(descriptor)
        self.descriptors.clear()
        if self.counters is not None:
            self.counters.close()


class CgroupEvents:
    def __init__(self, cgroup):
        self.descriptor = os.open(cgroup / "cgroup.events", os.O_RDONLY | os.O_CLOEXEC)
        self.poller = select.poll()
        self.poller.register(self.descriptor, select.POLLPRI | select.POLLERR)

    def populated(self):
        try:
            return b"populated 1" in os.pread(self.descriptor, READ_SIZE, 0)
        except OSError:
            return False

    def wait(self, seconds):
        self.poller.poll(seconds * 1000)

    def close(self):
        os.close(self.descriptor)


class Sampler(threading.Thread):
    def __init__(self, counters):
        super().__init__(name="resources", daemon=True)
        self.counted = COUNTED_SERVICES if counters else ()
        self.sources = [source_type() for source_type in SOURCE_TYPES]
        self.containers = {}
        self.rows = []
        self.errors = []
        self.halted = threading.Event()

    def run(self):
        events = None
        resolved = None
        try:
            while not self.halted.is_set():
                if events is not None and not events.populated():
                    self.sample("end")
                    return
                if len(self.containers) < len(SERVICES) and (
                        resolved is None or time.monotonic() - resolved >= RESOLVE_INTERVAL):
                    resolved = time.monotonic()
                    self.resolve()
                if events is None and "client" in self.containers:
                    try:
                        events = CgroupEvents(self.containers["client"].cgroup)
                    except OSError:
                        return
                    continue
                self.sample("sample")
                if events is None:
                    self.halted.wait(STARTUP_INTERVAL)
                else:
                    events.wait(INTERVAL)
        except (OSError, ValueError) as error:
            self.errors.append(f"resources: {error}")
        finally:
            if events is not None:
                events.close()

    def resolve(self):
        missing = [service for service in SERVICES if service not in self.containers]
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.Name}} {{.State.Pid}} {{.State.StartedAt}}", *missing],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        for line in result.stdout.splitlines():
            if not line:
                continue
            name, pid, started = line.split()
            service = name.lstrip("/")
            if service not in missing or pid == "0":
                continue
            try:
                container = Container(service, int(pid), DockerTime(started).nanoseconds)
            except OSError:
                continue
            if service in self.counted:
                try:
                    container.count()
                except OSError as error:
                    self.errors.append(f"{service} counters: {error}")
            self.containers[service] = container
            if service == "client":
                self.rows.append({"time_ns": container.started, "service": service, "event": "start"})

    def sample(self, event):
        for service in SERVICES:
            container = self.containers.get(service)
            if container is None or container.gone:
                continue
            now = time.time_ns()
            values = container.sample(self.sources)
            if values is not None:
                self.rows.append({"time_ns": now, "service": service, "event": event, **values})

    def stop(self, path):
        self.halted.set()
        self.join()
        for container in self.containers.values():
            container.close()
        columns = COLUMNS + tuple(column for source in self.sources for column in source.columns())
        if self.counted:
            columns += Counters.columns()
        with Path(path).open("w", newline="") as file:
            writer = csv.DictWriter(file, columns)
            writer.writeheader()
            writer.writerows(self.rows)
        return self.errors
