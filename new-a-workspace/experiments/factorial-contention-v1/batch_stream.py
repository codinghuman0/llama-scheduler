#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""One HTTP admission for a cohort, with per-index timestamps from native SSE."""

import base64
from contextlib import suppress
import http.client
import json
import socket
import threading
import time

from runner import token_ids

LINE_LIMIT = 1024 * 1024
FRAME_LIMIT = 4 * LINE_LIMIT


def request_payload(fixture, tokens):
    base = fixture["requests"][0].copy()
    base.pop("id_slot", None)
    return base | {"prompt": [member["prompt"] for member in fixture["requests"]],
                   "stream": True, "n_predict": tokens, "return_tokens": True,
                   "cache_prompt": False, "n_cache_reuse": 0}


def received_frames(response, raw):
    frame = []
    size = 0
    try:
        while line := response.readline(LINE_LIMIT + 1):
            stamp = time.monotonic_ns()
            size += len(line)
            frame.append(line)
            if len(line) > LINE_LIMIT or size > FRAME_LIMIT:
                raise ValueError("SSE 프레임 길이 제한을 초과했습니다.")
            if line not in (b"\n", b"\r\n"):
                continue
            wire = b"".join(frame)
            frame.clear()
            size = 0
            raw.write(json.dumps({"t_ns": stamp, "raw_b64": base64.b64encode(wire).decode()}) + "\n")
            fields = [part[5:].lstrip(b" ") for part in wire.splitlines() if part.startswith(b"data:")]
            if fields:
                yield stamp, b"\n".join(fields)
    finally:
        if frame:
            raw.write(json.dumps({"t_ns": time.monotonic_ns(), "incomplete": True,
                                  "raw_b64": base64.b64encode(b"".join(frame)).decode()}) + "\n")


def stream_cohort(port, payload, path, timeout, cancel):
    start = time.monotonic_ns()
    expire = start + int(timeout * 1e9)
    requests = [{"role": f"request-{i}", "prompt": ids, "start_ns": start,
                 "events": [], "status": "failed"} for i, ids in enumerate(payload["prompt"])]
    pending = set(range(len(requests)))
    finished = threading.Event()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    watchdog = None
    error = None
    try:
        path.touch(exist_ok=False)
        if cancel.is_set():
            raise InterruptedError("스트리밍 전에 취소됐습니다.")
        connection.connect()
        wire = connection.sock

        def abort():
            while not finished.wait(0.02):
                if cancel.is_set() or time.monotonic_ns() >= expire:
                    with suppress(OSError):
                        wire.shutdown(socket.SHUT_RDWR)
                    return

        watchdog = threading.Thread(target=abort, daemon=True)
        watchdog.start()
        connection.request("POST", "/completion", body=json.dumps(payload),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200 or "text/event-stream" not in response.getheader("Content-Type", ""):
            raise ValueError(f"배치 SSE를 시작하지 못했습니다. HTTP {response.status} {response.read(2048)!r}")
        with path.open("w", buffering=1024 * 1024) as raw:
            for stamp, body in received_frames(response, raw):
                if body == b"[DONE]":
                    break
                data = json.loads(body)
                if data is None:
                    # The native server emits an empty JSON event while the cohort is being admitted.
                    continue
                if not isinstance(data, dict) or "error" in data:
                    raise ValueError(f"SSE 응답 오류 ({data!r}).")
                index = data.get("index")
                if type(index) is not int or index not in pending:
                    raise ValueError(f"중복 종료 또는 범위를 벗어난 SSE 인덱스 ({index}).")
                request = requests[index]
                token_ids(data)
                request["events"].append({"t_ns": stamp, "data": data})
                if data.get("stop"):
                    count = sum(len(token_ids(e["data"])) for e in request["events"])
                    if (count != data.get("tokens_predicted") or count != payload["n_predict"]
                            or data.get("truncated") or data.get("stop_type") != "limit"):
                        raise ValueError(f"요청 {index}의 스트림·서버 출력 수 또는 종료 사유가 일치하지 않습니다.")
                    request.update(status="ok", end_ns=stamp, streamed_tokens=count, output_tokens=count)
                    pending.remove(index)
                if not pending:
                    break
        if pending or time.monotonic_ns() >= expire:
            raise TimeoutError(f"기한 내 완료되지 않은 SSE 인덱스 ({sorted(pending)}).")
    except Exception as exc:
        error = repr(exc)
        for request in requests:
            if request["status"] != "ok":
                request.update(status="cancelled" if cancel.is_set() else
                               "timeout" if time.monotonic_ns() >= expire or isinstance(exc, TimeoutError) else "failed",
                               end_ns=time.monotonic_ns())
    finally:
        finished.set()
        connection.close()
        if watchdog:
            watchdog.join(timeout=1)
    return {"requests": requests, "http_payload": payload, "http_error": error}
