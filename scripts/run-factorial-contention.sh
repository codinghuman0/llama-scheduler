#!/usr/bin/env bash
set -euo pipefail
umask 077

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
if [[ ${1:-} == --help || ${1:-} == -h || $# == 0 ]]; then
    cat <<'USAGE'
사용법: bash scripts/run-factorial-contention.sh <모드> [인자]

  prepare [--profile full|pilot] [--resources PROFILE] [--model FILE] [--baseline-repo FOLDER]
          [--server-cpus LIST [--threads N] [--batch-threads N]] [--load-cpus LIST]
      동일한 원본·통합 서버와 스케줄러를 빌드하고 부하·실행 순서를 고정합니다.
      --server-cpus는 자동 프로필 대신 공통 서버 CPU 범위를 지정합니다.
      --load-cpus는 서버 범위 안에서 배경 부하 우선순위를 지정합니다.
  apps
      측정 전에 직접 닫아야 할 앱이나 충돌하는 프로세스를 표시합니다.
  smoke CAMPAIGN
      일반 계정에서 기본 Linux 경로의 HTTP 스트리밍과 분산 부하를 짧게 확인합니다.
  run CAMPAIGN
      별도의 일반 터미널에서 Codex·Discord·브라우저를 닫은 뒤 실행하세요.
      선택 서버 전용 loader에만 sudo 인증을 요청합니다.
  analyze CAMPAIGN
      저장된 원시 측정과 증빙으로 results.json 및 result-summary.md를 계산합니다.

기본 경로는 체크아웃 옆의 model.gguf와 llama.cpp입니다.
USAGE
    exit 0
fi
if (( EUID == 0 )); then
    printf '오류: 전체 실험을 sudo로 실행하지 말고 일반 계정을 사용하세요.\n' >&2
    exit 1
fi
command -v python3 >/dev/null || { printf '오류: Python 3.10 이상이 필요합니다.\n' >&2; exit 1; }
exec python3 -B "$repo/new-a-workspace/experiments/factorial-contention-v1/study.py" "$@"
