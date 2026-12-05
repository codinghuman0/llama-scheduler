#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Four-arm CPU experiment on a fixed server CPU envelope."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

HERE = Path(__file__).resolve().parent
WS = HERE.parents[1]
REPO = WS.parent
STATE = WS / "state/factorial"
BUILDS = STATE / "builds"
BASELINE = "7a2db1a0cf38e5f4eb278a58c3903d295258d0ea"
STOCK_SOURCE = BUILDS / ("stock-source-" + BASELINE[:8])
STOCK = BUILDS / ("stock-" + BASELINE[:8])
INTEGRATED = BUILDS / "integrated"
FLAGS = WS / "experiments/team-integration-v2/cmake-common.json"
sys.path[:0] = [str(WS / "tools"), str(WS / "tools/integration_v2"),
                str(WS / "src/llama/tools/server/bench/cpu")]
import runner
import runtime
import scx
from cli_ko import ArgumentParser, main_entry
from intel_experiment import FIXTURES, MODEL_SHA, clean_env, read, require, save, sha, text
from batch_stream import request_payload, stream_cohort
from cpu_load import loads

ARMS = {"B0-L": ("stock", False), "I-L": ("integrated", False),
        "B0-S": ("stock", True), "I-S": ("integrated", True)}
# Each arm appears once in each position and each directed predecessor pair once per four blocks.
ORDERS = (("B0-L", "I-L", "I-S", "B0-S"), ("I-L", "B0-S", "B0-L", "I-S"),
          ("B0-S", "I-S", "I-L", "B0-L"), ("I-S", "B0-L", "B0-S", "I-L"))
APP_NAMES = {"codex", "codex.js", "codex-desktop", "codex-tui", "codex-app", "discord", "firefox",
             "firefox-bin", "chrome", "chromium", "chromium-browser", "brave", "brave-browser",
             "msedge", "code", "code-insiders", "cursor", "teams", "slack"}
CONFUNDS = {"llama-server", "llama-bench", "newa-load", "stress-ng", "sysbench", "llama_scx_simple", "cpu_burn"}
SSE_TIMEOUT = 120
CANCEL = threading.Event()


def machine_guard():
    require(os.geteuid() != 0 and os.sched_getscheduler(0) == os.SCHED_OTHER,
            "일반 계정과 기본 Linux 스케줄링 정책으로 실행하세요.")
    require(scx.SCHED_EXT.is_file() and scx.BTF.is_file(), "sched_ext와 실행 중인 커널의 BTF가 필요합니다.")
    require(scx.SCHED_EXT.read_text().strip() == "disabled", "이미 활성화된 커널 스케줄러가 있습니다.")


def applications():
    found = []
    for item in Path("/proc").glob("[0-9]*"):
        try:
            if item.stat().st_uid != os.getuid():
                continue
            args = (item / "cmdline").read_bytes().split(b"\0", 3)[:3]
            if not args[0]:
                continue
            comm = (item / "comm").read_text().strip()
            names = {comm.lower(), *(Path(os.fsdecode(a)).name.lower() for a in args)}
            if names & (APP_NAMES | CONFUNDS):
                found.append((int(item.name), comm))
        except OSError:
            continue
    return sorted(found)


def check_applications():
    found = applications()
    for pid, comm in found:
        print(f"  {pid:>7}  {comm}", flush=True)
    require(not found, "표시된 앱이나 기존 부하를 직접 종료한 뒤 다시 실행하세요.")


@contextmanager
def measurement_lock():
    shared = REPO.parent / "new-a-workspace/state/.measurement.lock"
    path = shared if shared.is_file() else WS / "state/.measurement.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("같은 머신에서 다른 빌드 또는 실험이 진행 중입니다.") from None
        yield


def stock_paths(git_repo):
    return ["git", "--no-optional-locks", "-C", str(git_repo)]


def check_archived_source(git_repo):
    # Check the exact Git blob and executable mode of each source file before sealing the rebuild.
    tree = subprocess.check_output([*stock_paths(git_repo), "ls-tree", "-r", "-z", BASELINE])
    expected = set()
    for item in tree.split(b"\0"):
        if not item:
            continue
        info, name = item.split(b"\t", 1)
        mode, kind, blob = info.split()
        relative = Path(os.fsdecode(name))
        path = STOCK_SOURCE / relative
        require(kind == b"blob", f"B0 소스에 지원하지 않는 Git 객체가 있습니다 ({relative}).")
        expected.add(relative)
        if mode == b"120000":
            body = os.fsencode(os.readlink(path))
        else:
            require(not path.is_symlink() and path.is_file() and
                    bool(path.stat().st_mode & 0o100) == (mode == b"100755"), f"B0 소스 형식이 다릅니다 ({relative}).")
            body = path.read_bytes()
        digest = hashlib.sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
        require(digest.encode() == blob, f"B0 소스가 원본 커밋과 다릅니다 ({relative}).")
    actual = {p.relative_to(STOCK_SOURCE) for p in STOCK_SOURCE.rglob("*") if p.is_file() or p.is_symlink()}
    require(actual == expected, "B0 추출본에 원본 커밋 밖의 파일이 있습니다.")
    return hashlib.sha256(tree).hexdigest()


def validate_artifacts(build):
    return {p.name: runtime.elf_identity(p) for p in sorted((build / "bin").iterdir())
            if p.is_file() and not p.is_symlink() and
            (p.name == "llama-server" or (p.name.startswith(("libllama", "libggml", "libmtmd")) and ".so" in p.name))}


def build_stock(git_repo):
    git = stock_paths(git_repo)
    require(subprocess.check_output([*git, "rev-parse", BASELINE + "^{commit}"], text=True).strip() == BASELINE,
            "지정한 로컬 llama.cpp 저장소에 동결 B0 커밋이 없습니다.")
    if not STOCK_SOURCE.exists():
        with tempfile.TemporaryDirectory(dir=BUILDS, prefix="stock-source-") as scratch:
            extracted = Path(scratch) / "source"
            extracted.mkdir()
            with subprocess.Popen([*git, "archive", BASELINE], stdout=subprocess.PIPE) as archive:
                subprocess.run(["tar", "-xf", "-", "-C", str(extracted)], stdin=archive.stdout, check=True)
                archive.stdout.close()
                require(archive.wait() == 0, "원본 소스를 추출하지 못했습니다.")
            extracted.rename(STOCK_SOURCE)
    inputs = {"revision": BASELINE, "tree_sha256": check_archived_source(git_repo), "flags": read(FLAGS),
              "gcc": runtime.run_capture(["gcc", "--version"]), "g++": runtime.run_capture(["g++", "--version"]),
              "cmake": runtime.run_capture(["cmake", "--version"])}
    receipt = STOCK / "factorial-stock.json"
    if receipt.exists():
        old = read(receipt)
        require(old["inputs"] == inputs, "B0 빌드 설정이 변경됐습니다. 기존 빌드를 따로 보존한 뒤 다시 준비하세요.")
        return verify_stock()
    STOCK.mkdir(exist_ok=True)
    runtime.run_logged(["cmake", "-S", str(STOCK_SOURCE), "-B", str(STOCK), *inputs["flags"]], STOCK / "configure.log")
    runtime.run_logged(["cmake", "--build", str(STOCK), "--target", "llama-server", "-j", "2"], STOCK / "build.log")
    commands = STOCK / "compile_commands.json"
    flags = "\n".join(row["command"] for row in read(commands))
    require(all(flag in flags for flag in ("-mavx2", "-mfma", "-mf16c", "-fopenmp"))
            and not re.search(r"-march=native|-mtune=native|-mavx512|-mavxvnni|-mamx", flags),
            "B0의 실제 AVX2/OpenMP 컴파일 인자가 예상과 다릅니다.")
    save(receipt, {"inputs": inputs, "backend": "openmp", "artifacts": validate_artifacts(STOCK),
                   "compile_commands_sha256": sha(commands)})
    return verify_stock()


def verify_stock():
    result = read(STOCK / "factorial-stock.json")
    artifacts = result["artifacts"]
    require(result["inputs"]["revision"] == BASELINE and "llama-server" in artifacts and len(artifacts) >= 8
            and result["compile_commands_sha256"] == sha(STOCK / "compile_commands.json")
            and validate_artifacts(STOCK) == artifacts, "B0 바이너리 또는 라이브러리 해시가 바뀌었습니다.")
    return result


def configuration(args, manifest):
    parser = ArgumentParser()
    runtime.add_configuration(parser)
    parser.set_defaults(action="doctor", relaxed_host_checks=False)
    options = parser.parse_args(["--resources", args.resources, "--reserve-controller",
                                 "--profile", "unified-conservative", "--pool", "roles", "--transport", "off"])
    fixed = None
    if args.server_cpus is not None:
        require(args.resources == "auto", "--server-cpus와 별도 --resources 프로필은 함께 지정할 수 없습니다.")
        fixed = (runtime.cpu_list(args.server_cpus), args.threads, args.batch_threads)
    else:
        require(args.threads is None and args.batch_threads is None,
                "--threads와 --batch-threads를 지정하려면 --server-cpus가 필요합니다.")
    selected = runtime.resolve(options, manifest, fixed_resources=fixed)
    selected.pop("run_id")
    scx.placement_input(selected["topology"]["portable_plan"], set(selected["cpus"]), "neutral")
    return selected


def cpu_layout(effective, load_cpus):
    plan = effective["topology"]["portable_plan"]
    snapshot = plan["snapshot"]
    selected = effective["cpus"]
    priority = [] if load_cpus is None else [cpu for part in load_cpus.split(",") for cpu in runtime.cpu_list(part)]
    require(len(priority) <= 4 and len(priority) == len(set(priority)) and set(priority) <= set(selected),
            "--load-cpus는 서버 CPU 범위의 최대 네 CPU를 중복 없이 지정하세요.")
    demand_cpus = (priority + [cpu for cpu in reversed(selected) if cpu not in priority])[:4]
    by_rep = {core["representative"]: core for core in plan["cores"]}
    usable = set(snapshot["online_cpus"]) & set(snapshot["process_allowed_cpus"])
    outside = usable - set(selected)
    require(outside, "서버 CPU 범위 밖에 제어용 논리 CPU가 필요합니다.")
    server_siblings = {cpu for rep in selected for cpu in by_rep[rep]["usable_siblings"]}
    demand_siblings = {cpu for rep in demand_cpus for cpu in by_rep[rep]["usable_siblings"]}
    controller = min(outside, key=lambda cpu: (cpu in server_siblings, cpu in demand_siblings, cpu))
    siblings = []
    for rep in [*demand_cpus, *[cpu for cpu in reversed(selected) if cpu not in demand_cpus]]:
        choices = sorted((set(by_rep[rep]["usable_siblings"]) & outside) - {controller})
        if choices:
            siblings.append((rep, choices[0]))
    return controller, demand_cpus, siblings[:2]


def scenarios(effective, load_cpus=None):
    controller, cpus, siblings = cpu_layout(effective, load_cpus)
    types = {row["representative"]: row["core_type"]
             for row in effective["topology"]["portable_plan"]["cores"]}
    rows = [{"id": "ambient", "placements": [], "reference": "no-load"}]
    skipped = {}
    for count, percent in ((1, 12.5), (1, 25), (1, 40), (2, 20), (2, 40), (4, 20)):
        name = f"{count}x{percent:g}"
        if count > len(cpus):
            skipped[name] = f"서버에 배정된 물리 코어 {len(cpus)}개, 조건에는 {count}개 필요"
            continue
        rows.append({"id": name, "reference": "server-mask",
                     "placements": [{"cpu": c, "percent": percent, "core_type": types[c]} for c in cpus[:count]]})
    if len(siblings) == 2:
        pinned, outside = zip(*siblings)
        # Reuse the same physical cores as the SMT comparison, even on hybrid machines.
        if pinned != tuple(cpus[:2]):
            rows.append({"id": "smt-pair-direct", "reference": "server-mask",
                         "placements": [{"cpu": cpu, "percent": 20, "core_type": types[cpu]} for cpu in pinned]})
        rows.append({"id": "smt-2x20", "reference": "siblings",
                     "placements": [{"cpu": cpu, "server_sibling": peer, "percent": 20, "core_type": types[peer]}
                                    for peer, cpu in zip(pinned, outside)]})
    else:
        skipped["smt-2x20"] = "제어 CPU와 겹치지 않는 SMT 형제 CPU 두 개를 확보할 수 없음"
    return controller, rows, skipped


def run_order(rows, blocks):
    # Rotating load order also distributes warm-machine and time-of-day effects.
    rng = random.Random(20261205)
    order = [row["id"] for row in rows]
    rng.shuffle(order)
    for idx in range(blocks):
        seq = order[idx % len(order):] + order[:idx % len(order)]
        for load_id in seq:
            slot = order.index(load_id)
            yield {"block": idx + 1, "load": load_id, "fixture": ("heldout-1", "heldout-2")[idx % 2],
                   "order": list(ORDERS[(idx + slot) % 4])}


def host_identity():
    return {"kernel": os.uname().release, "boot_id": text("/proc/sys/kernel/random/boot_id", None),
            "allowed": sorted(os.sched_getaffinity(0))}


def source_hashes():
    paths = [Path(__file__), HERE / "analysis.py", HERE / "batch_stream.py", HERE / "cpu_load.py",
             Path(runner.__file__), Path(runtime.__file__), Path(scx.__file__),
             WS / "tools/intel_experiment.py", Path(FIXTURES), FLAGS, REPO / "scripts/run-factorial-contention.sh",
             WS / "experiments/a-component-scheduler-replication-v1/code/contention.py"]
    return {str(path.relative_to(REPO)): sha(path) for path in paths}


def prepare(args):
    machine_guard()
    model = args.model.resolve(strict=True)
    require(sha(model) == MODEL_SHA, "실험에 고정된 원본 model.gguf와 SHA-256이 다릅니다.")
    with measurement_lock():
        BUILDS.mkdir(parents=True, exist_ok=True)
        stock = build_stock(args.baseline_repo.resolve(strict=True))
        runtime.build_runtime(INTEGRATED, "openmp", "state-only", jobs=2, reuse=True)
        integrated = runtime.verify_build(INTEGRATED)
        effective = configuration(args, integrated)
        controller, cases, skipped = scenarios(effective, args.load_cpus)
        scheduler_source = [*sorted(scx.CODE.glob("*")), *sorted(scx.SCHEDULER_HEADERS.glob("*.h")),
                            scx.HEADER / "newa-state-abi.h"]
        signature = hashlib.sha256("".join(sha(path) for path in scheduler_source if path.is_file()).encode()).hexdigest()[:12]
        scheduler = BUILDS / f"scheduler-{os.uname().release}-{signature}"
        if not scheduler.exists():
            scx.build(scheduler)
        bundle = scx.verify_bundle(scheduler)
        if args.profile == "pilot":
            cases = [c for c in cases if c["id"] in ("ambient", "1x25", "2x20", "4x20")]
        blocks = 2 if args.profile == "pilot" else 8
        schedule = list(run_order(cases, blocks))
        protocol = {"profile": args.profile, "model": str(model), "model_sha256": MODEL_SHA,
                    "cpu_model": effective["topology"]["summary"]["cpu_model"], "host": host_identity(),
                    "effective": effective, "controller": controller, "loads": cases, "skipped_loads": skipped,
                    "blocks": blocks, "schedule": schedule, "output_per_request": 64, "request_count": 8,
                    "primary": "cohort_output_tokens / monotonic cohort wall seconds",
                    "primary_cells": ["ambient", "2x20"], "primary_contrast": ["I-S", "I-L"],
                    "decision": {"minimum_win_fraction": 0.75, "paired_95pct_lower_bound": "strictly-positive",
                                 "mean_gain": "strictly-positive", "scope": "one full campaign"},
                    "scheduler_mode": "lite/neutral --no-phase", "bundle": str(scheduler),
                    "scheduler_artifacts": bundle["artifacts"], "source_sha256": source_hashes(),
                    "revision": runtime.run_capture(["git", "-C", str(REPO), "rev-parse", "HEAD"]),
                    "stock": stock, "integrated": integrated}
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = Path(tempfile.mkdtemp(dir=STATE, prefix=f"{args.profile}-{stamp}-"))
        save(out / "protocol.json", protocol)
        (out / "protocol.sha256").write_text(sha(out / "protocol.json") + "\n")
        print(f"사전등록 완료  {len(schedule) * 4}회, 일반 계정 준비만 완료  {out}", flush=True)
        print(f"서버 CPU {effective['cpus']} / 생성·배치 스레드 {effective['threads']}/{effective['batch_threads']}"
              f" / 제어 CPU {controller}", flush=True)
        for case in cases:
            print(case["id"], [(x["cpu"], x["percent"], x["core_type"]) for x in case["placements"]], flush=True)
        for name, reason in skipped.items():
            print(f"{name} 생략  {reason}", flush=True)
        print("앱을 닫고 일반 터미널에서 다음 명령을 실행하세요.", flush=True)
        print(shlex.join(["bash", str(REPO / "scripts/run-factorial-contention.sh"), "run", str(out)]))


def read_protocol(out):
    path = out / "protocol.json"
    require(sha(path) == (out / "protocol.sha256").read_text().strip(), "사전등록 파일이 변경됐습니다.")
    return read(path)


def verify_protocol(out):
    protocol = read_protocol(out)
    require(sha(Path(protocol["model"])) == protocol["model_sha256"] == MODEL_SHA, "모델 해시가 변경됐습니다.")
    require(source_hashes() == protocol["source_sha256"] and
            runtime.run_capture(["git", "-C", str(REPO), "rev-parse", "HEAD"]) == protocol["revision"],
            "실험 코드 또는 커밋이 사전등록 후 변경됐습니다.")
    require(verify_stock() == protocol["stock"] and runtime.verify_build(INTEGRATED) == protocol["integrated"],
            "B0/I 실행 파일이 사전등록과 다릅니다.")
    bundle = scx.verify_bundle(Path(protocol["bundle"]))
    require(bundle["artifacts"] == protocol["scheduler_artifacts"], "스케줄러 번들이 사전등록과 다릅니다.")
    verify_host_identity(protocol)
    require(list(run_order(protocol["loads"], protocol["blocks"])) == protocol["schedule"], "실행 순서 계약이 다릅니다.")
    return protocol


def verify_host_identity(protocol):
    require(host_identity() == protocol["host"],
            "커널, 부팅 세션 또는 허용 CPU 범위가 변경됐습니다. 새로 준비하세요.")


def wait_log(path, expected, process, seconds):
    deadline = time.monotonic() + seconds
    while True:
        body = path.read_text(errors="replace")
        if found := re.search(expected, body, re.M):
            require(process.poll() is None, f"준비 직후 프로세스가 종료됐습니다 ({path}).")
            return found
        require(process.poll() is None and time.monotonic() < deadline, f"실행 준비 신호를 받지 못했습니다 ({path}).")
        time.sleep(0.05)


def scheduler_inputs(path, protocol, server):
    effective = protocol["effective"]
    plan = effective["topology"]["portable_plan"]
    snapshot = plan["snapshot"]
    allowed = snapshot["process_allowed_cpus"]
    selected = effective["cpus"]
    require(set(os.sched_getaffinity(0)) == set(allowed), "제어 프로세스의 허용 CPU 범위가 다릅니다.")
    topology, proof = scx.placement_input(plan, set(selected), "neutral")
    path.mkdir(mode=0o700)
    (path / "topology.bin").write_bytes(topology)
    guard = path / "guard.bin"
    guard.write_bytes(scx.guard_domain_bytes(snapshot, selected, os.getpid()))
    guard.chmod(0o600)
    socket = "@newa-factorial-" + uuid.uuid4().hex
    bundle = Path(protocol["bundle"])
    command = ["sudo", "-n", "timeout", "--signal=TERM", "--kill-after=15s", "425s",
               "taskset", "-c", str(protocol["controller"]), str(bundle / "lite/neutral/loader"),
               "--guard-config", str(path / "guard.bin"), "--topology", str(path / "topology.bin"),
               "--diagnostics-output", str(path / "scheduler-stats.json"), "--phase-uid", str(os.getuid()),
               "--phase-register-socket", socket, "--server-exe", str(server), "--no-phase", "-v"]
    save(path / "checkpoint.json", {"variant": "lite", "policy": "neutral", "effective": effective,
                                    "object_sha256": protocol["scheduler_artifacts"]["lite/neutral/full_object.bpf.o"],
                                    "loader": command, "topology_sha256": sha(path / "topology.bin"),
                                    "guard_sha256": sha(path / "guard.bin"), **proof})
    return socket, command


def scheduler_audit(folder, pid):
    path = folder / "scheduler"
    checkpoint = read(path / "checkpoint.json")
    stats = read(path / "scheduler-stats.json")
    log = (path / "loader.log").read_text(errors="replace")
    obj = re.search(r"^UNIVERSAL_OBJECT_IDENTITY (.+)$", log, re.M)
    require(obj is not None, "실제 로드한 BPF 오브젝트의 증빙이 없습니다.")
    identity = json.loads(obj[1])
    programs = identity["programs"]
    require(identity["object_sha256"] == checkpoint["object_sha256"] and len(programs) == 9
            and len({row["id"] for row in programs}) == 9
            and not any(row["symbol"] in ("llama_phase", "llama_phase_state_v2") for row in programs)
            and "NEWA_PHASE_DISABLED" in log and
            re.search(rf"^llama_scx: registered tgid={pid} uid={os.getuid()}$", log, re.M),
            "선택한 자식, 스케줄러 또는 무마커 모드가 적용되지 않았습니다.")
    require(stats["instrumentation_mode"] == "LITE" and stats["live_monitor"]["status"] == "PASS"
            and stats["live_monitor"]["samples"] > 0 and not stats["live_monitor"]["failures"]
            and stats["events_export_error"] == 0 and sum(row["running"] for row in stats["cpus"]) > 0
            and not any(row[k] for row in stats["cpus"] for k in
                        ("mask_violations", "tracking_failures", "events_dropped", "phase_seen"))
            and not any(row["running"] or row["stopping"] for row in stats["cpus"]
                        if row["cpu"] not in checkpoint["effective"]["cpus"]),
            "커널 보호 검사 또는 CPU 범위 증빙이 유효하지 않습니다.")
    require(scx.audit_prefill(checkpoint, stats)["status"] == "NEUTRAL_CONTROL", "중립 정책 진단이 일치하지 않습니다.")
    return {"object_sha256": identity["object_sha256"], "programs": programs, "selected_pid": pid,
            "mode": "LITE_NEUTRAL_NO_PHASE", "monitor_samples": stats["live_monitor"]["samples"]}


def wait_disabled():
    deadline = time.monotonic() + 20
    while scx.SCHED_EXT.read_text().strip() != "disabled":
        require(time.monotonic() < deadline, "커널 스케줄러 분리가 확인되지 않았습니다. loader 로그를 확인하세요.")
        time.sleep(0.1)


@contextmanager
def selected_scheduler(folder, protocol, binary):
    socket, command = scheduler_inputs(folder, protocol, binary)
    # Authentication happens before starting the loader or the measurement window.
    subprocess.run(["sudo", "-v"], check=True)
    with (folder / "loader.log").open("xb") as log:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        normal = False
        try:
            wait_log(folder / "loader.log", "waiting for selected child", proc, 25)
            runtime.check_scheduler()
            yield socket
            require(proc.wait(timeout=15) == 0, f"선택 서버 전용 loader가 실패했습니다 ({folder}).")
            normal = True
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    # The finite loader and owner-identity guard remain armed when the controller exits.
                    raise RuntimeError(f"loader 종료를 확인하지 못했습니다 ({folder}).") from None
            save(folder / "loader-exit.json", {"returncode": proc.returncode, "normal": normal})
            wait_disabled()


def server_command(mode, enabled, protocol, port, socket):
    effective = protocol["effective"]
    build = INTEGRATED if mode == "integrated" else STOCK
    env = clean_env() | {"LD_LIBRARY_PATH": str(build / "bin"), "OMP_DYNAMIC": "FALSE",
                         "OMP_NUM_THREADS": str(effective["batch_threads"])}
    binary = build / "bin/llama-server"
    args = ["taskset", "-c", ",".join(map(str, effective["cpus"]))]
    if enabled:
        args.extend((str(Path(protocol["bundle"]) / "llama_scx_child"), "--phase-register-socket", socket, "--"))
    args.extend((str(binary), "--model", protocol["model"], "--host", "127.0.0.1", "--port", str(port),
                 "-ngl", "0", "--threads", str(effective["threads"]), "--threads-batch", str(effective["batch_threads"]),
                 "--threads-http", str(effective["threads_http"]), "--ctx-size", "8192", "--parallel", "8",
                 "--batch-size", "512", "--ubatch-size", "256", "--flash-attn", "on", "--no-ui", "--offline",
                 "--perf", "--no-kv-unified", "--spec-type", "none"))
    if mode == "integrated":
        env = runtime.environment(type("Options", (), {"state_log": False, "worker_log": False})(), effective, build)
        args.extend(["--server-compute-profile-mode", "phase", *runtime.mixed_prefill_arguments(effective)])
    return args, env


def worker_stats(pid):
    result = {}
    for task in Path(f"/proc/{pid}/task").iterdir():
        try:
            start = (task / "stat").read_text().rsplit(")", 1)[1].split()[19]
            raw = (task / "sched").read_text()
        except FileNotFoundError:
            continue
        fields = dict(re.findall(r"^(se\.nr_migrations|nr_switches)\s*:\s*(\d+)\s*$", raw, re.M))
        if len(fields) != 2:
            return {}
        result[f"{task.name}/{start}"] = [int(fields["se.nr_migrations"]), int(fields["nr_switches"])]
    return result


def cohort(server, pid, fixture, tokens, folder, controller, load_snapshot):
    folder.mkdir()
    go = threading.Event()
    ready = threading.Event()

    def request():
        os.sched_setaffinity(0, {controller})
        ready.set()
        if not go.wait(10):
            raise TimeoutError("측정 시작 신호가 지연됐습니다.")
        return stream_cohort(server.port, request_payload(fixture, tokens), folder / "responses.sse.jsonl",
                             SSE_TIMEOUT, CANCEL)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(request)
        require(ready.wait(5), "스트리밍 클라이언트 CPU 준비 실패")
        before_threads = worker_stats(pid)
        before_load = load_snapshot()
        server_cpu = runner.cpu_seconds(pid)
        client_cpu = time.process_time_ns()
        begin = time.monotonic_ns()
        go.set()
        response = future.result()
        end = time.monotonic_ns()
        client_seconds = (time.process_time_ns() - client_cpu) / 1e9
        cpu = runner.cpu_seconds(pid) - server_cpu
        after_load = load_snapshot()
        after_threads = worker_stats(pid)
    save(folder / "raw.json", response | {"begin_ns": begin, "end_ns": end, "server_cpu_s": cpu,
                               "client_cpu_s": client_seconds, "load": [before_load, after_load],
                               "threads": [before_threads, after_threads],
                               "server_status": {k: int(v) for k, v in re.findall(
                                   r"^(VmHWM|VmRSS):\s*(\d+)\s*kB", text(f"/proc/{pid}/status", ""), re.M)}})
    require(response["http_error"] is None and all(r["status"] == "ok" for r in response["requests"]),
            f"일부 HTTP 요청이 실패했습니다 ({folder / 'raw.json'}).")


def visit(folder, arm, protocol, fixture, case, tokens):
    mode, enabled = ARMS[arm]
    binary = (INTEGRATED if mode == "integrated" else STOCK) / "bin/llama-server"
    folder.mkdir(parents=True)
    scheduler = selected_scheduler(folder / "scheduler", protocol, binary) if enabled else nullcontext(None)
    manifest = protocol[mode]
    effective = protocol["effective"] | {"scheduler": "SCHED_EXT" if enabled else "SCHED_OTHER"}
    port = runner.free_port()
    with scheduler as socket:
        argv, env = server_command(mode, enabled, protocol, port, socket)
        save(folder / "launch.json", {"argv": argv, "environment": env, "arm": arm, "fixture": fixture["id"]})
        server = runner.Server(argv, port, folder / "server.log", cleanup_timeout=15, env=env)
        child_fd = None
        try:
            server.start(120, CANCEL)
            pid = server.process.pid
            if enabled:
                ack = wait_log(folder / "server.log", r"^phase_uprobe_registered_tgid=(\d+)", server.process, 5)
                pid = int(ack[1])
                registered_fd = os.pidfd_open(pid)
                try:
                    require(re.search(rf"^PPid:\s+{server.process.pid}$", text(f"/proc/{pid}/status", ""), re.M)
                            and os.sched_getscheduler(server.process.pid) == os.SCHED_OTHER
                            and Path(f"/proc/{pid}/exe").resolve(strict=True) == binary,
                            "선택한 서버의 부모, 정책 또는 실제 실행 파일이 다릅니다.")
                except BaseException:
                    os.close(registered_fd)
                    raise
                child_fd = registered_fd
                os.sched_setaffinity(server.process.pid, {protocol["controller"]})
            loaded = runtime.verify_loaded(binary.parent.parent, manifest, effective, Path(protocol["model"]),
                                           pid, runner.loaded_libraries(pid))
            for item, expected in zip(fixture["items"], fixture["requests"], strict=True):
                actual = runner.json_request(port, "POST", "/tokenize",
                                             {"content": item["prompt"], "add_special": True})["tokens"]
                require(actual[:fixture["input_token_cap"]] == expected["prompt"], "공통 토크나이저 입력이 다릅니다.")
            if mode == "integrated":
                runtime.verify_effective((folder / "server.log").read_text(), effective)
            save(folder / "runtime.json", loaded | {"server_pid": pid})
            with loads(folder, case["placements"]) as sample_load:
                for stage in ("warmup", "measured"):
                    require(not CANCEL.is_set(), "실험을 중단했습니다.")
                    (runtime.check_scheduler if enabled else machine_guard)()
                    cohort(server, pid, fixture, tokens, folder / stage, protocol["controller"], sample_load)
                    (runtime.check_scheduler if enabled else machine_guard)()
                    proof = runtime.verify_loaded(binary.parent.parent, manifest, effective, Path(protocol["model"]),
                                                  pid, runner.loaded_libraries(pid))
                    save(folder / f"{stage}-runtime.json", proof)
        finally:
            try:
                if child_fd is not None:
                    runtime.stop_registered_child(server, child_fd)
            finally:
                server.stop()
                save(folder / "cleanup.json", server.cleanup)
        require(server.cleanup["returncode"] == 0 and not server.cleanup["forced_leader_kill"]
                and not server.cleanup["live_group_members"], f"서버가 정상 종료되지 않았습니다 ({folder}).")
    if enabled:
        save(folder / "kernel-evidence.json", scheduler_audit(folder, pid))


def frozen_fixtures():
    fixtures = {row["id"]: row for row in read(FIXTURES) if row["id"] in ("heldout-1", "heldout-2")}
    require(len(fixtures) == 2 and all(len(row["requests"]) == 8 and
            len({tuple(request["prompt"]) for request in row["requests"]}) == 8 for row in fixtures.values()),
            "서로 다른 요청 8개로 구성한 두 프롬프트 세트가 필요합니다.")
    return fixtures


def seal_visit(folder, out, arm, block):
    files = {str(path.relative_to(folder)): sha(path) for path in sorted(folder.rglob("*")) if path.is_file()}
    save(folder / "visit-seal.json", {"protocol_sha256": sha(out / "protocol.json"),
                                    "arm": arm, "block": block, "files": files})


def run(out):
    import analysis
    require(sys.stdin.isatty() and sys.stderr.isatty(), "Codex와 다른 앱을 닫은 뒤 별도의 일반 터미널에서 실행하세요.")
    check_applications()
    machine_guard()
    with measurement_lock():
        protocol = verify_protocol(out)
        fixtures = frozen_fixtures()
        cases = {case["id"]: case for case in protocol["loads"]}
        start = out / "visits"
        require(not start.exists(), "이미 시작된 캠페인입니다. analyze로 기존 결과를 읽거나 새로 prepare 하세요.")
        start.mkdir()
        total = len(protocol["schedule"]) * 4
        attempted = 0
        try:
            for block in protocol["schedule"]:
                case = cases[block["load"]]
                fixture = fixtures[block["fixture"]]
                block_path = start / case["id"] / f"block-{block['block']:02}"
                outputs, metrics = {}, {}
                for arm in block["order"]:
                    check_applications()
                    machine_guard()
                    verify_host_identity(protocol)
                    folder = block_path / arm
                    attempted += 1
                    print(f"{attempted}/{total}  {case['id']}  블록 {block['block']}  {arm}", flush=True)
                    visit(folder, arm, protocol, fixture, case, protocol["output_per_request"])
                    check_applications()
                    verify_host_identity(protocol)
                    outputs[arm], metrics[arm] = analysis.visit_metrics(folder, fixture, case, protocol["output_per_request"])
                    seal_visit(folder, out, arm, block)
                require(all(x == outputs[block["order"][0]] for x in outputs.values()), "네 구성의 출력 토큰이 다릅니다.")
                analysis.verify_load_comparability(metrics, case)
            require(source_hashes() == protocol["source_sha256"], "실행 중 측정 코드가 변경됐습니다.")
        except BaseException as exc:
            save(out / "failure.json", {"attempted": attempted, "error": repr(exc),
                                        "sched_ext": text(scx.SCHED_EXT, None)})
            # Partial results retain failed visits and report only verified complete blocks.
            analysis.analyze(out, protocol, fixtures, ARMS)
            raise
        analysis.analyze(out, protocol, fixtures, ARMS)
        require(read(out / "results.json")["status"] == "COMPLETE", "일부 측정이 감사 기준을 충족하지 못했습니다.")


def smoke(out):
    import analysis
    machine_guard()
    with measurement_lock():
        protocol = verify_protocol(out)
        fixture = frozen_fixtures()["heldout-1"]
        cases = {case["id"]: case for case in protocol["loads"]}
        case = cases.get("2x20") or cases["1x25"]
        trial = Path(tempfile.mkdtemp(dir=out, prefix="linux-smoke-"))
        print(f"기능 점검 경로  {trial}", flush=True)
        outputs = []
        for arm in ("B0-L", "I-L"):
            visit(trial / arm, arm, protocol, fixture, case, 8)
            ids, metrics = analysis.visit_metrics(trial / arm, fixture, case, 8)
            save(trial / arm / "metrics.json", metrics)
            outputs.append(ids)
        require(outputs[0] == outputs[1], "B0/I 기능 점검의 생성 토큰 ID가 다릅니다.")
        save(trial / "summary.json", {"status": "LINUX_SMOKE_PASS", "timed_performance": False})
        print(f"LINUX_SMOKE_PASS  {trial}", flush=True)


def main():
    parser = ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("apps")
    plan = sub.add_parser("prepare")
    plan.add_argument("--profile", choices=("pilot", "full"), default="full")
    plan.add_argument("--resources", choices=("auto", "amd-5-6", "intel-4-8", "intel-fixed6", "physical"), default="auto")
    plan.add_argument("--server-cpus", help="서버에 사용할 물리 코어 대표 CPU 목록 (예: 0,2,4,6,8,9)")
    plan.add_argument("--threads", type=int, help="생성 스레드 수 (--server-cpus 사용 시)")
    plan.add_argument("--batch-threads", type=int, help="배치 스레드 수 (--server-cpus 사용 시)")
    plan.add_argument("--load-cpus", help="부하 배치 우선순위 (예: 8,9,10,11)")
    plan.add_argument("--model", type=Path, default=REPO.parent / "model.gguf")
    plan.add_argument("--baseline-repo", type=Path, default=REPO.parent / "llama.cpp")
    for action in ("run", "smoke", "analyze"):
        cmd = sub.add_parser(action)
        cmd.add_argument("campaign", type=Path)
    args = parser.parse_args()

    def discontinue(_sig, _frame):
        CANCEL.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, discontinue)
    signal.signal(signal.SIGINT, discontinue)
    if args.action == "apps":
        found = applications()
        if not found:
            print("점검 대상 앱이나 충돌하는 부하가 없습니다.")
        for pid, comm in found:
            print(f"  {pid:>7}  {comm}")
        return
    if args.action == "prepare":
        prepare(args)
        return
    out = args.campaign.resolve(strict=True)
    if args.action == "run":
        run(out)
    elif args.action == "smoke":
        smoke(out)
    else:
        import analysis
        with measurement_lock():
            analysis.analyze(out, read_protocol(out), frozen_fixtures(), ARMS)


if __name__ == "__main__":
    main_entry(main)
