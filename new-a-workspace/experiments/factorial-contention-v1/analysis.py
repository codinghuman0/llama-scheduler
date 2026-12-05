#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Audit saved request windows and summarize matched four-arm blocks."""

from collections import defaultdict
import random
import statistics

from cpu_load import PAIRED_CPU_TOLERANCE, PER_CPU_TOLERANCE, use_fraction
from batch_stream import request_payload
from intel_experiment import read, require, save, sha
from runner import percentile, request_metrics, token_ids

METRICS = ("throughput_tok_s", "prefill_tok_s", "decode_tok_s", "wall_s", "ttft_p50_ms",
           "ttft_p95_ms", "worst_request_itl_p95_ms", "max_delivery_gap_ms",
           "completion_p95_ms", "server_cpu_s_per_1000_output", "client_cpu_s_per_1000_output",
           "migrations_per_1000_output", "switches_per_1000_output", "peak_rss_kib")
COMPARISONS = (("I-L", "B0-L"), ("B0-S", "B0-L"), ("I-S", "I-L"), ("I-S", "B0-L"), ("I-S", "B0-S"))


def audit_raw(raw, case, fixture, tokens):
    rows = raw["requests"]
    require(raw["http_error"] is None and raw["http_payload"] == request_payload(fixture, tokens)
            and len(rows) == len(fixture["requests"]) and fixture["concurrency"] == len(rows),
            "정해진 배치 payload, 동시 요청 수 또는 실제 응답 수가 다릅니다.")
    ids, times, latency = [], [], []
    for index, (row, expected) in enumerate(zip(rows, fixture["requests"], strict=True)):
        require(row["status"] == "ok" and row["role"] == f"request-{index}" and row["prompt"] == expected["prompt"]
                and raw["begin_ns"] <= row["start_ns"] < row["end_ns"] <= raw["end_ns"],
                "스트리밍 요청, 시간 범위 또는 payload가 사전등록과 다릅니다.")
        output = [token for event in row["events"] for token in token_ids(event["data"])]
        terminal = row["events"][-1]["data"]
        timing = terminal["timings"]
        require(terminal["stop"] and not terminal["truncated"] and terminal["stop_type"] == "limit"
                and len(output) == row["streamed_tokens"] == row["output_tokens"] == timing["predicted_n"] == tokens
                and timing["cache_n"] == 0 and timing["prompt_n"] == len(expected["prompt"])
                and timing["prompt_ms"] > 0 and timing["predicted_ms"] > 0,
                "실제 토큰, 무캐시 조건 또는 phase timing이 예상과 다릅니다.")
        ids.append(output)
        times.append(timing)
        latency.append(request_metrics(row))
    a, b = raw["load"]
    require(a["timestamp_ns"] <= raw["begin_ns"] < raw["end_ns"] <= b["timestamp_ns"],
            "배경 부하를 실제 HTTP 측정 구간 양쪽에서 확인하지 못했습니다.")
    rates = use_fraction(a, b, case["placements"])
    require(all(abs(rates[str(item["cpu"])] - item["percent"] / 100) <= PER_CPU_TOLERANCE
                for item in case["placements"]), f"측정 구간의 실제 배경 부하율이 허용 범위를 벗어났습니다 ({rates}).")
    wall = (raw["end_ns"] - raw["begin_ns"]) / 1e9
    generated = sum(map(len, ids))
    require(generated > 0 and raw["server_cpu_s"] > 0, "생성 토큰 또는 서버 CPU 시간 증빙이 없습니다.")
    before, after = raw["threads"]
    counters = [None, None]
    if before and before.keys() == after.keys():
        deltas = [[right - left for left, right in zip(values, after[tid], strict=True)]
                  for tid, values in before.items()]
        require(all(delta >= 0 for row in deltas for delta in row), "동일 스레드의 누적 카운터가 역행했습니다.")
        counters = [1000 * sum(row[k] for row in deltas) / generated for k in range(2)]
    itl = [x["p95_token_interval_ms"] for x in latency]
    coverage = sum(len(x["valid_token_intervals_ms"]) for x in latency) / max(1, generated - len(rows))
    metrics = {"output_tokens": generated, "server_cpu_s": raw["server_cpu_s"],
               "throughput_tok_s": generated / wall, "wall_s": wall,
               "prefill_tok_s": 1000 * sum(t["prompt_n"] for t in times) / sum(t["prompt_ms"] for t in times),
               "decode_tok_s": 1000 * generated / sum(t["predicted_ms"] for t in times),
               "ttft_p50_ms": percentile([m["ttft_ms"] for m in latency], 0.5),
               "ttft_p95_ms": percentile([m["ttft_ms"] for m in latency]),
               "worst_request_itl_p95_ms": max(itl) if all(x is not None for x in itl) else None,
               "itl_coverage": coverage,
               "max_delivery_gap_ms": max((m["max_event_gap_ms"] for m in latency
                                            if m["max_event_gap_ms"] is not None), default=None),
               "completion_p95_ms": percentile([m["completion_ms"] for m in latency]),
               "server_cpu_s_per_1000_output": 1000 * raw["server_cpu_s"] / generated,
               "client_cpu_s_per_1000_output": 1000 * raw["client_cpu_s"] / generated,
               "migrations_per_1000_output": counters[0], "switches_per_1000_output": counters[1],
               "peak_rss_kib": raw["server_status"].get("VmHWM"), "external_cpu_cores": rates,
               "requests_ok": len(rows)}
    return ids, metrics


def visit_metrics(folder, fixture, case, tokens):
    warm_ids, _ = audit_raw(read(folder / "warmup/raw.json"), case, fixture, tokens)
    measured_ids, metrics = audit_raw(read(folder / "measured/raw.json"), case, fixture, tokens)
    require(warm_ids == measured_ids, f"워밍업과 본 측정의 출력 토큰 ID가 다릅니다 ({folder}).")
    return measured_ids, metrics


def verify_load_comparability(arms, case):
    for demand in case["placements"]:
        cpu = str(demand["cpu"])
        rates = [row["external_cpu_cores"][cpu] for row in arms.values()]
        require(max(rates) - min(rates) <= PAIRED_CPU_TOLERANCE,
                f"같은 블록에서 CPU {cpu}의 실제 외부 부하가 구성별로 달랐습니다 ({rates}).")


def compared(values, fixtures):
    if not values:
        return {"n": 0, "mean_pct": None, "interval95_pct": None, "positive": 0}
    parts = [[value for cohort, value in zip(fixtures, values, strict=True) if cohort == name]
             for name in sorted(set(fixtures))]
    rng = random.Random(20261205)
    interval = None
    if len(values) >= 2 and all(len(part) >= 2 for part in parts):
        draws = sorted(sum(sum(rng.choices(part, k=len(part))) for part in parts) / len(values) for _ in range(10000))
        interval = [draws[250], draws[9749]]
    return {"n": len(values), "mean_pct": statistics.mean(values), "interval95_pct": interval,
            "positive": sum(value > 0 for value in values), "block_values_pct": values}


def summarize_case(blocks, arms, metrics=METRICS):
    absolute = {}
    for name in arms:
        absolute[name] = {}
        for metric in metrics:
            values = [b["arms"][name][metric] for b in blocks if b["arms"][name][metric] is not None]
            absolute[name][metric] = {"mean": statistics.mean(values) if values else None, "n": len(values)}
    contrasts = {}
    for candidate, baseline in COMPARISONS:
        contrasts[f"{candidate}/{baseline}"] = {}
        for metric in metrics:
            good = [b for b in blocks if b["arms"][candidate][metric] is not None
                    and b["arms"][baseline][metric] not in (None, 0)]
            values = [100 * (b["arms"][candidate][metric] / b["arms"][baseline][metric] - 1) for b in good]
            contrasts[f"{candidate}/{baseline}"][metric] = compared(values, [b["fixture"] for b in good])
    # (SCX gain with I) / (SCX gain with B0), estimated within each complete block.
    interaction = []
    for b in blocks:
        a = {k: v["throughput_tok_s"] for k, v in b["arms"].items()}
        interaction.append(100 * ((a["I-S"] / a["I-L"]) / (a["B0-S"] / a["B0-L"]) - 1))
    return {"absolute": absolute, "contrasts": contrasts,
            "throughput_interaction": compared(interaction, [b["fixture"] for b in blocks]), "blocks": blocks}


def campaign_verdict(protocol, report):
    if report["status"] != "COMPLETE" or protocol["profile"] == "pilot":
        return "ESTIMATE_ONLY"
    if not all(name in report["cells"] for name in protocol["primary_cells"]):
        return "PRIMARY_CONDITIONS_UNAVAILABLE"
    for name in protocol["primary_cells"]:
        effect = report["cells"][name]["contrasts"]["I-S/I-L"]["throughput_tok_s"]
        minimum = protocol["decision"]["minimum_win_fraction"]
        if (effect["mean_pct"] <= 0 or effect["interval95_pct"][0] <= 0
                or effect["positive"] < minimum * effect["n"]):
            return "PRIMARY_CRITERIA_NOT_MET"
    return "POSITIVE_IN_BOTH_PRIMARY_LOADS_THIS_CAMPAIGN"


def analyze(out, protocol, fixtures, arms):
    cases = {row["id"]: row for row in protocol["loads"]}
    observed = defaultdict(list)
    invalid = []
    pending = 0
    for block in protocol["schedule"]:
        case = cases[block["load"]]
        fixture = fixtures[block["fixture"]]
        folder = out / "visits" / case["id"] / f"block-{block['block']:02}"
        done = [arm for arm in block["order"] if (folder / arm / "visit-seal.json").is_file()]
        if len(done) != 4:
            pending += 1
            if folder.exists():
                invalid.append({**block, "reason": "일부 방문 미완료", "completed_arms": done})
            continue
        try:
            metrics = {}
            outputs = {}
            for arm in done:
                trial = folder / arm
                seal = read(trial / "visit-seal.json")
                require(seal["protocol_sha256"] == sha(out / "protocol.json") and seal["arm"] == arm and
                        seal["block"] == block and
                        all(sha(trial / name) == digest for name, digest in seal["files"].items()),
                        f"방문 증빙이 바뀌었습니다 ({trial}).")
                outputs[arm], metrics[arm] = visit_metrics(trial, fixture, case, protocol["output_per_request"])
            require(all(x == outputs[done[0]] for x in outputs.values()), "네 구성의 생성 토큰 ID가 다릅니다.")
            verify_load_comparability(metrics, case)
        except (RuntimeError, ValueError, KeyError, OSError, TypeError) as exc:
            invalid.append({**block, "reason": str(exc)})
            continue
        observed[case["id"]].append({**block, "arms": metrics})
    success = not invalid and not pending
    skipped = protocol.get("skipped_loads", {})
    if protocol.get("smt_skipped"):
        skipped = skipped | {"smt-2x20": protocol["smt_skipped"]}
    report = {"status": "COMPLETE" if success else "INCOMPLETE", "profile": protocol["profile"],
              "primary_cells": protocol["primary_cells"], "primary_contrast": protocol["primary_contrast"],
              "expected_blocks": len(protocol["schedule"]), "complete_blocks": sum(map(len, observed.values())),
              "invalid_or_partial": invalid, "skipped_loads": skipped,
              "cells": {name: summarize_case(observed[name], arms) for name in cases}}
    report["verdict"] = campaign_verdict(protocol, report)
    save(out / "results.json", report)
    lines = ["# 런타임과 커널 스케줄러의 네 구성 비교", "",
             f"**{report['status']} / {report['verdict']}**", "",
             "처리량의 단위는 출력 tok/s다. 변화율은 같은 블록의 I-S/I-L을 계산한 뒤 평균했다.",
             "", "| 부하 | 유효 블록 | B0-L | I-L | B0-S | I-S | I-S/I-L 및 95% 구간 |",
             "|---|---:|---:|---:|---:|---:|---|"]
    for name, cell in report["cells"].items():
        absolute = [cell["absolute"][a]["throughput_tok_s"]["mean"] for a in arms]
        effect = cell["contrasts"]["I-S/I-L"]["throughput_tok_s"]
        ci = effect["interval95_pct"]
        effect_text = "—" if effect["mean_pct"] is None else f"{effect['mean_pct']:+.2f}%"
        if ci is not None:
            effect_text += f" [{ci[0]:+.2f}%, {ci[1]:+.2f}%]"
        lines.append("| " + " | ".join([name, f"{effect['n']}/{protocol['blocks']}",
                                        *[f"{value:.2f}" if value is not None else "—" for value in absolute],
                                        effect_text]) + " |")
    lines += ["", "I-S/I-L은 같은 통합 런타임에서 스케줄러를 바꾼 효과다.",
              "", "## 처리량의 구성별 비교", "",
              "각 셀은 평균 변화율 [블록 부트스트랩 95% 구간]과 향상 블록 수다.", "",
              "| 부하 | " + " | ".join(f"{a}/{b}" for a, b in COMPARISONS) + " |",
              "|---|" + "---:|" * len(COMPARISONS)]
    for name, cell in report["cells"].items():
        cells = []
        for a, b in COMPARISONS:
            effect = cell["contrasts"][f"{a}/{b}"]["throughput_tok_s"]
            if not effect["n"]:
                cells.append("—")
                continue
            interval = effect["interval95_pct"]
            bounds = f" [{interval[0]:+.2f}%, {interval[1]:+.2f}%]" if interval is not None else ""
            cells.append(f"{effect['mean_pct']:+.2f}%{bounds} ({effect['positive']}/{effect['n']})")
        lines.append("| " + " | ".join([name, *cells]) + " |")
    if skipped:
        lines.extend(["", "## 토폴로지 제약으로 생략한 조건", "",
                      *[f"- {name} — {reason}" for name, reason in skipped.items()]])
    lines += ["",
              "CPU초와 시간 지표의 변화율은 음수일 때 비용이 감소했다.",
              "상세 phase 지표, p95 토큰 간격, 실제 부하, 누락 및 모든 비교는 results.json에 기록했다."]
    (out / "result-summary.md").write_text("\n".join(lines) + "\n")
    print(f"{report['status']}  {report['complete_blocks']}/{report['expected_blocks']} 블록  {out / 'result-summary.md'}",
          flush=True)
    return report
