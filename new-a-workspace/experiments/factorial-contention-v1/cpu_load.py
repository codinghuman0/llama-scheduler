#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Bounded, per-CPU periodic demand and process identity checks."""

from contextlib import ExitStack, contextmanager
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "a-component-scheduler-replication-v1/code"))
from contention import read_process

PERIOD_NS = 50_000_000
MAX_SECONDS = 500
PER_CPU_TOLERANCE = 0.05
PAIRED_CPU_TOLERANCE = 0.04


def worker(cpu, percent, parent, epoch, offset):
    if not 0 < percent <= 50 or not 0 <= offset < PERIOD_NS:
        raise ValueError("부하 비율 또는 주기 오프셋이 범위를 벗어났습니다.")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) or os.getppid() != parent:
        raise RuntimeError("부하 worker의 부모 종료 감시를 설정할 수 없습니다.")
    if libc.prctl(15, ctypes.c_char_p(b"newa-load"), 0, 0, 0):
        raise RuntimeError("부하 worker 이름을 설정할 수 없습니다.")
    os.sched_setaffinity(0, {cpu})
    if os.sched_getscheduler(0) != os.SCHED_OTHER:
        raise RuntimeError("배경 부하는 기본 Linux 스케줄러를 사용해야 합니다.")

    stopping = False

    def stop(_sig, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    budget = round(PERIOD_NS * percent / 100)
    period_start = epoch + offset
    end = epoch + MAX_SECONDS * 1_000_000_000
    started_cpu = time.process_time_ns()
    periods = 0
    value = 1
    print(json.dumps({"status": "READY", "cpu": cpu, "percent": percent, "budget_ns": budget,
                      "period_ns": PERIOD_NS, "epoch_ns": epoch, "offset_ns": offset}), flush=True)
    while not stopping and (now := time.monotonic_ns()) < end:
        if now < period_start:
            time.sleep(min((period_start - now) / 1e9, 0.05))
            continue
        if now - period_start >= PERIOD_NS:
            period_start += ((now - period_start) // PERIOD_NS) * PERIOD_NS
        target = time.process_time_ns() + budget
        deadline = period_start + PERIOD_NS
        while not stopping and time.process_time_ns() < target and time.monotonic_ns() < deadline:
            for _ in range(256):
                value = (value * 1664525 + 1013904223) & 0xffffffff
        periods += 1
        period_start += PERIOD_NS
    print(json.dumps({"status": "STOPPED", "periods": periods, "checksum": value,
                      "cpu_ns": time.process_time_ns() - started_cpu}), flush=True)


def owned_identity(row):
    return {key: row[key] for key in ("pid", "starttime", "tick_hz", "affinity", "policy")}


class Load:
    def __init__(self, folder, cpu, percent, epoch, offset):
        self.folder = folder
        self.cpu = cpu
        self.percent = percent
        self.epoch = epoch
        self.offset = offset
        self.process = None
        self.identity = None

    def start(self, stack):
        self.folder.mkdir()
        log = stack.enter_context((self.folder / "events.jsonl").open("x"))
        command = [sys.executable, "-B", str(Path(__file__).resolve()), str(self.cpu), str(self.percent),
                   str(os.getpid()), str(self.epoch), str(self.offset)]
        (self.folder / "command.json").write_text(json.dumps(command) + "\n")
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        stack.callback(self.close)
        deadline = time.monotonic() + 5
        while "\n" not in (body := (self.folder / "events.jsonl").read_text()):
            if self.process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(f"배경 부하 시작 실패 ({self.folder}).")
            time.sleep(0.01)
        ready = json.loads(body.splitlines()[0])
        if ready.get("status") != "READY" or ready["cpu"] != self.cpu or ready["percent"] != self.percent:
            raise RuntimeError(f"배경 부하 준비 기록이 예상과 다릅니다 ({self.folder}).")
        row = read_process(self.process.pid)
        self.identity = owned_identity(row)
        self.snapshot()

    def snapshot(self):
        if self.process.poll() is not None:
            raise RuntimeError(f"측정 중 배경 부하가 종료됐습니다 ({self.folder}).")
        row = read_process(self.process.pid)
        if owned_identity(row) != self.identity or row["policy"] != 0 or row["affinity"] != [self.cpu]:
            raise RuntimeError(f"배경 부하의 정책, affinity 또는 프로세스 신원이 변경됐습니다 ({self.folder}).")
        return row

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
                raise RuntimeError(f"배경 부하가 정상 종료되지 않았습니다 ({self.folder}).")
        if self.process.returncode != 0:
            raise RuntimeError(f"배경 부하 종료 코드 {self.process.returncode} ({self.folder}).")


@contextmanager
def loads(folder, demands):
    with ExitStack() as stack:
        epoch = time.monotonic_ns() + 300_000_000
        workers = [Load(folder / f"load-cpu-{x['cpu']}", x["cpu"], x["percent"], epoch,
                        i * PERIOD_NS // len(demands)) for i, x in enumerate(demands)]
        for load in workers:
            load.start(stack)
        if workers:
            time.sleep(max(0, (epoch - time.monotonic_ns()) / 1e9) + 0.15)

        def snapshot():
            begin = time.monotonic_ns()
            values = [load.snapshot() for load in workers]
            return {"timestamp_ns": (begin + time.monotonic_ns()) // 2, "workers": values}

        yield snapshot


def use_fraction(before, after, demands):
    elapsed = (after["timestamp_ns"] - before["timestamp_ns"]) / 1e9
    if elapsed <= 0:
        raise ValueError("부하 측정 구간이 유효하지 않습니다.")
    rates = {}
    for left, right, demand in zip(before["workers"], after["workers"], demands, strict=True):
        cpu = demand["cpu"]
        if (owned_identity(left) != owned_identity(right) or left["policy"] != 0 or left["affinity"] != [cpu]
                or right["cpu_ticks"] < left["cpu_ticks"]):
            raise ValueError(f"CPU {cpu}의 배경 부하 카운터가 유효하지 않습니다.")
        rates[str(cpu)] = (right["cpu_ticks"] - left["cpu_ticks"]) / left["tick_hz"] / elapsed
    return rates


if __name__ == "__main__":
    worker(int(sys.argv[1]), float(sys.argv[2]), *map(int, sys.argv[3:]))
