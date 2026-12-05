# AMD·Intel CPU 부하 변화에 따른 네 구성 비교

같은 장비에서 Linux 기본 스케줄러와 저장소 스케줄러를 각각 원본과 통합 llama.cpp에 교차 적용한다. 주 비교는 **통합 런타임을 유지한 채 스케줄러만 바꾸는 I-S/I-L**이다. B0는 동결 커밋 `7a2db1a0cf38e5f4eb278a58c3903d295258d0ea`에서 별도로 추출하고, I는 이 저장소의 `new-a-workspace/src/llama`를 쓴다.

| 구성 | 런타임 | 스케줄러 |
|---|---|---|
| B0-L | 동결 원본 llama.cpp | Linux 기본 |
| I-L | 통합 llama.cpp | Linux 기본 |
| B0-S | 동결 원본 llama.cpp | 저장소 중립 weighted-vtime |
| I-S | 통합 llama.cpp | 저장소 중립 weighted-vtime |

두 커널 구성은 같은 Lite BPF 오브젝트, selected-child 등록, 고정 affinity 보호 장치와 `--no-phase` 모드를 쓴다. 원본에는 소스 패치가 없다. 두 커널 구성 모두 phase probe를 비활성화해 저장소 스케줄러의 공통 배치·dispatch 효과를 비교한다. Intel P-core 우선 선택이나 Prefill Gate까지 평가하려면 다른 사전등록의 별도 변형이 필요하다.

## 부하 조건

아래 CPU 번호는 이번 Ryzen 5 5500U의 실제 사전등록에서 얻었다. 네 구성의 서버 CPU는 `0,2,4,6,8,10`이고 생성·배치 스레드는 5/6, 제어용 CPU는 1이다. CPU 목록은 감지된 토폴로지와 허용 범위에 따라 달라진다.

| 조건 | 배경 부하 worker | 공통 측정에서 보는 차이 | Ryzen 배치 |
|---|---|---|---|
| ambient | 없음 | 추가 배경 부하 없이 전체 구성 비교 | — |
| 1x12.5 | 한 코어 12.5% | 약한 집중 경합 | 10 |
| 1x25 | 한 코어 25% | 기존 연구의 부하 조건 | 10 |
| 1x40 | 한 코어 40% | 한 코어 부하 강도 변화 및 2x20 대조 | 10 |
| 2x20 | 두 코어 각 20% | 1x40과 같은 목표 CPU 수요를 분산 | 10, 8 |
| 2x40 | 두 코어 각 40% | 4x20과 같은 목표 CPU 수요로 두 코어에 집중 | 10, 8 |
| 4x20 | 네 코어 각 20% | 2x40의 목표 수요를 네 코어에 분산 | 10, 8, 6, 4 |
| smt-2x20 | SMT 형제 논리 CPU 두 개 각 20% | 같은 물리 코어에서 서버와 같은 논리 CPU를 쓰는 경우와 비교 | 11, 9 |

0.4코어와 0.8코어는 목표 CPU 시간의 합이다. 각 worker의 실제 소비량을 요청 구간 양쪽에서 읽고, 실제 소비량을 보고한 뒤 분산 효과를 해석한다. 각 50ms 주기에서 worker가 할당된 CPU 시간을 소비하며 여러 worker의 시작 위상을 일정하게 분산한다. worker는 고정한 논리 CPU와 Linux 기본 정책을 사용한다. 목표와 실제 소비의 차이는 worker당 최대 0.05코어, 같은 블록에서 네 구성 사이의 차이는 worker당 최대 0.04코어로 사전에 고정한다.

## 다른 코어 수와 Intel P/E 배치

- `--resources auto`는 감지된 토폴로지에 맞는 기존 프로필을 선택한다. `--resources physical`은 사용 가능한 물리 코어의 대표 CPU를 선택하며, 필요하면 제어용 논리 CPU 하나를 서버 범위 밖에 둔다. Intel의 `intel-fixed6`은 6개 물리 코어의 5/6 스레드 설정이고, `intel-4-8`은 사용 가능한 P코어가 정확히 4개이며 E코어가 4개 이상인 하이브리드 CPU의 4/8 설정이다.
- 프로필 대신 `--server-cpus LIST`를 주면 물리 코어당 대표 논리 CPU 하나를 선택할 수 있다. 필요하면 `--threads N`, `--batch-threads N`도 지정한다. 생략한 스레드 수는 서버 CPU 수를 사용한다. 예를 들어 토폴로지에서 번호를 확인한 뒤 `--server-cpus 0,2,4,6,8,9 --threads 5 --batch-threads 6 --load-cpus 8,9,6,4`처럼 준비한다. Intel 하이브리드에서는 현재 로더 배치 검증을 위해 서버 마스크에 P코어 대표가 하나 이상 필요하다.
- `--load-cpus LIST`는 부하를 먼저 줄 서버 CPU를 순서대로 최대 4개 지정한다. 일부만 지정하면 나머지는 서버 CPU의 역순으로 채운다. 같은 조건의 네 조합은 동일한 CPU와 부하를 쓴다. P/E 유형은 사전등록 파일의 토폴로지와 배치 목록에 기록한다. 집중·분산 대조에서 부하 worker의 P/E 유형이 바뀌면 배치 효과에 코어 유형 차이가 포함된다.
- 서버 물리 코어가 부족한 부하 조건은 사전등록과 결과에서 사유와 함께 생략한다. SMT 형제 CPU를 두 개 확보할 수 있으면 같은 물리 코어의 직접 부하와 비교한다. 기본 `2x20`이 다른 물리 코어를 사용하면 러너가 `smt-pair-direct`를 추가한다. `2x20`을 구성할 수 없는 전체 캠페인의 주 판정은 `PRIMARY_CONDITIONS_UNAVAILABLE`이다.

## 비교와 측정

- 전체 모드는 부하별 8블록이다. 각 블록에서 네 구성을 직렬 실행한다. 네 블록마다 각 구성이 시작·종료를 포함한 네 순서 위치에 한 번씩 오고, 모든 선후 구성 쌍이 한 번씩 나타난다. 부하 조건의 순서도 블록마다 회전한다. 이번 Ryzen은 총 256회 방문이다. 탐색 모드는 네 부하만 각각 2블록으로 실행해 32회 방문한다.
- 각 방문에서 새 CPU 서버를 띄우고 같은 모델로 서로 다른 요청 8개를 워밍업한 뒤 같은 요청을 본 측정에 사용한다. 각 요청은 64토큰을 생성하며 요청 간 KV·프롬프트 재사용은 꺼져 있다. 배열형 SSE 한 연결로 서버에 8개 요청을 묶어 접수하고, 응답 인덱스별로 토큰과 도착 시각을 기록한다. 서버 시작·모델 읽기·워밍업은 처리량 시간에서 제외한다.
- **1차 지표는 8요청의 실제 생성 토큰 수를 코호트 전체 시간으로 나눈 tok/s**다. 1차 비교 조건은 무부하와 2x20, 비교 구성은 I-S/I-L이다. 한 전체 캠페인의 두 조건 각각에서 평균 양수, 블록 부트스트랩 95% 하한 양수, 8쌍 가운데 최소 6쌍의 향상 여부를 기록한다. 탐색 모드는 이 판정을 내리지 않는다. 나머지 조건과 지표는 효과의 범위를 살피는 보조 분석이다.
- Prefill/Decode tok/s는 각각 요청별 토큰 합을 해당 시간 합으로 나눈다. TTFT p50/p95, 요청별 p95 ITL 중 최댓값과 최대 전달 공백, p95 완료 시간, 토큰당 CPU초·문맥 전환·CPU 이동, 최고 RSS, 실제 외부 부하를 함께 기록한다. ITL은 연속 두 프레임이 각각 토큰 하나를 가진 경우만 계산하고, 포함된 간격의 비율을 남긴다.
- B0-S/B0-L과 I-S/I-L은 각 런타임에서의 스케줄러 효과, I-L/B0-L과 I-S/B0-S는 각 스케줄러 위에서의 런타임 효과, I-S/B0-L은 전체 조합 효과다. 처리량 상호작용은 블록마다 `(I-S/I-L)/(B0-S/B0-L) − 1`이다. 불확실성은 프롬프트 세트별로 짝지은 블록을 복원 추출한다.
- 원시 HTTP 이벤트, 실제 출력 ID, 바이너리·동적 라이브러리·모델, CPU 마스크, worker 정책과 종료 증거를 남긴다. 커널 방문은 실제 로드한 BPF 오브젝트와 selected-child 정책, 무마커 모드, CPU 범위, 정상 분리를 검증한다. 오류나 토큰·부하 불일치가 발생하면 원인을 기록하고 이후 방문을 중단한다. 완결된 유효 블록은 부분 결과로 다시 읽을 수 있다.

## 터미널에서 실행

```bash
cd ~/projects/llama-scheduler-integration-v2
bash scripts/run-factorial-contention.sh prepare
bash scripts/run-factorial-contention.sh apps
```

`prepare --profile pilot`은 짧은 탐색 일정으로 별도 폴더를 만든다. 준비가 끝나면 Codex, Discord와 Firefox 등 영향이 큰 앱을 직접 닫고 일반 터미널에서 `prepare`가 출력한 `run` 명령을 실행한다. 앱과 기존 부하는 방문 전후에 확인한다. 선택 서버 전용 커널 loader 앞에서만 해당 터미널의 sudo 인증을 사용한다. 제어 프로세스와 배경 부하는 Linux 기본 정책을 사용한다. 온도, AC, 전원 프로필, governor, 터보, 클럭 및 고정 디스크 여유량은 실행 조건에서 제외한다.

```bash
bash scripts/run-factorial-contention.sh run /absolute/prepared/campaign
bash scripts/run-factorial-contention.sh analyze /absolute/prepared/campaign
```

`result-summary.md`에는 절대 처리량과 다섯 대비의 변화율·불확실성을, `results.json`에는 세부 지표와 블록별 대비를 기록한다. 준비 후 재부팅했거나 소스·모델·허용 CPU 범위가 달라졌으면 새로 준비한다. `smoke CAMPAIGN`은 Codex를 켠 상태에서도 기본 Linux 위에서 두 런타임과 부하를 짧게 점검할 수 있다.

체크아웃 옆에 같은 `model.gguf`와 고정 B0 커밋이 들어 있는 `llama.cpp` Git 저장소가 필요하다. 얕은 클론으로 커밋이 없으면 upstream에서 해당 커밋을 가져온다. `prepare`는 그 커밋을 별도로 추출해 빌드한다.

```bash
git -C ../llama.cpp fetch --depth=1 https://github.com/ggml-org/llama.cpp.git 7a2db1a0cf38e5f4eb278a58c3903d295258d0ea
```
