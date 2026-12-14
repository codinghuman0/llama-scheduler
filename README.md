# LLM 추론 단계 인식 기반 CPU 스케줄링 최적화

건국대학교 컴퓨터공학부 2026학년도 졸업프로젝트(3191) 결과물


3팀 김의찬, 박수언, 백창현, 주현상


## 개요

LLM의 추론 과정은 입력 토큰을 처리하는 Prefill 단계와 출력 토큰을 순차적으로 생성하는 Decode 단계로 구분됩니다. 두 단계는 연산량과 메모리 접근 방식에서 차이가 있으므로 서로 다른 최적화 정책을 적용할 수 있습니다.

본 프로젝트에서는, 이러한 특성 차이를 활용하여 CPU 환경에서의 LLM 추론 성능을 향상시키고자 합니다. 이를 위하여, 기존 llama.cpp의 연산 자원 선택 방식을 분석하고, 추론 단계 인식, CPU 자원 관리 및 커널 수준의 스케줄링 구현을 프로젝트의 목표로 설정했습니다.

### 기존 llama.cpp의 자원 선택 방식

기존 llama.cpp는 `--threads`와 `--threads-batch` 플래그를 통해 Generation과 Batch에 사용할 스레드 수를 명시적으로 설정할 수 있습니다.

그러나 비교 대상으로 사용한 원본 llama.cpp의 CPU 연산 자원 선택 경로에서는 실제 추론 단계가 아닌 물리 ubatch의 토큰 수를 기준으로 두 자원을 선택합니다.

| 추론 작업 | 물리 ubatch 토큰 수 | 선택 자원 |
|---|---:|---|
| 단일 요청 Prefill | 8 | Batch |
| 단일 요청 Decode | 1 | Generation |
| 8개 동시 요청 Decode | 8 | Batch |

코드 상이 아닌, 실제 실행에서도 8개 요청의 Decode 토큰이 하나의 ubatch로 처리되면서, Batch 자원이 선택되는 것을 확인했습니다.

이에 따라, 실제 추론 단계와 CPU 실행 환경을 고려할 수 있도록 기존 자원 선택 방식을 확장했습니다.

## 제안하는 아키텍처

본 프로젝트는 크게 llama.cpp 내부의 추론 최적화와 Linux 커널 수준의 스케줄링으로 구성됩니다.


- 실제 Prefill / Decode / Mixed 단계 인식
- 추론 단계 및 외부 CPU 부하에 따른 연산 자원 선택
- CPU 아키텍처와 코어 구조를 고려한 자원 구성
- 작업 스레드 관리 및 다중 요청 처리 개선
- sched_ext를 활용한 CPU 작업 배치

## 구현 사항

### 1. Phase 인식이 가능한 llama.cpp

Prefill, Decode, Mixed 단계를 구분하고, 실제 추론 단계에 따라 Generation 또는 Batch 자원을 명시적으로 선택할 수 있도록 구현했습니다. Mixed의 경우, Prefill과 Decode가 번갈아서 나오거나, 전환되는 과정의 효율성을 개선하기 위해 만들어진 phase입니다.

추론 단계 정보는 llama.cpp 내부의 연산 자원 선택과 외부 스케줄러 연동에 활용됩니다.

### 2. CPU 자원 관리

- 물리 코어, SMT, P-core 및 E-core 구조 탐지
- CPU 구조에 따른 연산 자원 구성
- 외부 CPU 경합 상태를 고려한 스레드 수 선택
- Persistent Threadpool 및 작업 스레드 관리

### 3. 다중 요청 최적화

다중 요청 환경에서 새로운 Prefill 작업이 기존 Decode 작업의 진행을 지연시키는 문제를 완화하고자 했습니다.

- cap128: 혼합 요청에서 추가되는 Prefill 토큰 수 제한
- head64: 특정 혼합 요청 조건에서의 Prefill 및 CPU Attention 연산 최적화

### 4. 커널 수준의 스케줄링

Linux sched_ext를 이용하여 llama-server의 CPU 작업 배치를 제어할 수 있는 스케줄러를 구현했습니다.

eBPF uprobe를 통해 llama.cpp의 추론 단계 정보를 전달하며, Intel 환경에서는 Prefill 작업의 P-core 우선 배치 정책을 구현했습니다.

시스템 전체에 대한 영향을 제한하기 위해, Extensible scheduling class를 사용합니다.

llama.cpp 이외의 다른 프로세스는 제한하지 않았습니다.

## 지표 평가

### 실험 환경

| CPU | 물리 코어 | 논리 CPU |
|---|---:|---:|
| AMD Ryzen 5 5500U | 6 | 12 |
| AMD Ryzen 5 5600G | 6 | 12 |
| Intel Core i5-1240P | 12 (4P + 8E) | 16 |
| Intel Core i7-12700H | 14 (6P + 8E) | 20 |

- Model: DeepSeek-R1-Distill-Qwen-1.5B (Q4_K Medium)
- CPU-only inference
- 동시 요청 8개
- 요청당 출력 64토큰
- 외부 CPU 부하 조건 8종
- 총 256개 대응 블록, 1,024회 실행 방문

### 실험 설계

llama.cpp의 개선 효과와 커널 스케줄러의 개선 효과를 구분하기 위해 다음 네 가지 조합을 비교했습니다.

| | 기본 Linux | 자체 Neutral 스케줄러 |
|---|---|---|
| 원본 llama.cpp | B0-L | B0-S |
| 통합 llama.cpp | I-L | I-S |

최종 교차 실험의 자체 스케줄러만을 평가할 때는, 추론 단계 정보를 배치 정책에 사용하지 않는 `neutral --no-phase` 구성을 기준으로 합니다.

### llama.cpp 성능 비교

기본 Linux 스케줄러를 유지하고 원본 llama.cpp와 통합 llama.cpp의 성능을 비교한 결과입니다.

#### Prefill token/s 변화

(기준 : 원본 llama.cpp가 100일 경우)

<img width="851" height="341" alt="unnamed" src="https://github.com/user-attachments/assets/051ef52d-4d07-4ae6-970b-bf75fb748acb" />

#### Decode token/s 변화

(기준 : 원본 llama.cpp가 100일 경우)

<img width="852" height="340" alt="unnamed (2)" src="https://github.com/user-attachments/assets/89b1aa7d-53d4-4249-9b09-dfaf93b397a1" />

#### 같은 시간 동안 처리하는 전체 토큰 변화

(기준 : 원본 llama.cpp가 100일 경우)

<img width="848" height="354" alt="unnamed (1)" src="https://github.com/user-attachments/assets/51800311-8afa-4169-bf58-d2832ae484ac" />

| 평가 지표 | 평균 변화 |
|---|---:|
| Prefill 처리율 | +7.81% |
| Decode 처리율 | +20.39% |
| 전체 출력 처리량 | +15.29% |


네 장비의 모든 실험 조건에서 통합 llama.cpp의 평균 출력 처리량이 증가하였으며, 모든 실험 조건에서 원본보다 높은 처리량을 기록했습니다.

### 스케줄러 성능 비교

동일한 통합 llama.cpp에서 기본 Linux 스케줄러와 자체 Neutral 스케줄러를 비교했습니다.


#### 같은 CPU Time 동안 처리하는 토큰 수의 변화

(기준 : 원본 Linux 스케줄러가 100일 경우)

<img width="854" height="345" alt="unnamed (3)" src="https://github.com/user-attachments/assets/d8590cfa-8e34-4c35-8e31-9204ee5a060c" />


외부 부하가 없는 일부 AMD 환경에서는 기본 Linux와 유사한 처리량을 보였으나, 직접적인 CPU 경합 환경에서는 처리량이 크게 감소하는 모습을 보였습니다.


#### 같은 시간 동안 처리하는 토큰의 양 변화

(기준 : 원본 Linux 스케줄러가 100일 경우)

<img width="855" height="350" alt="unnamed (4)" src="https://github.com/user-attachments/assets/b6b0952e-b7c3-4aaa-9447-d73ed18a76e1" />


일부 AMD 환경에서는 단위 CPU 시간당 출력 토큰 수가 증가하였지만, 전체 처리량의 향상으로 이어지지는 않았습니다.

## 설치 및 실제 실행 방법

### 실행 환경

- Ubuntu x86-64
- Git, Python 3.10 이상, CMake, GCC/G++
- AVX2 지원 CPU
- 커널 스케줄러 실험 시 sched_ext 및 BTF 지원 커널 필요

### Clone 방법

```bash
git clone -b integration-v2 https://github.com/codinghuman0/llama-scheduler.git
cd llama-scheduler
```

### CPU 추론 방법

GGUF 모델 파일을 준비한 뒤 일반 사용자 계정에서 실행할 수 있습니다.

```bash
bash scripts/run-cpu-experiment.sh smoke /path/to/model.gguf
```

| 실행 모드 | 설명 |
|---|---|
| `smoke` | 기본 Linux에서 CPU 추론 검증 |
| `m4` | Prefill과 Decode의 혼합 요청 처리 검증 |
| `prefill-linux` | 기본 Linux에서 추론 및 단계 전달 확인 |
| `prepare` | 커널 스케줄러 실험 준비 |
| `scx` | 자체 스케줄러 및 CPU 배치 정책 검증 |
| `placement` | Linux, Neutral, Prefill-Pcore 비교 실험 |

모델 파일과 빌드 결과물은 저장소에 포함되어 있지 않습니다.

세부 실행 방법 및 실험 기록은 별도 기술 문서에 기록되어 있습니다.

## 한계점 및 향후 연구

통합 llama.cpp의 성능 향상은 AMD와 Intel 환경에서 확인하였으나, 자체 커널 스케줄러의 일관된 처리량 향상은 확보하지 못했습니다.

직접 CPU 경합에서 나타난 성능 저하는, Extensible class의 사용으로 인한 우선순위 차이와 관련이 있을 가능성을 제시합니다. 다만 구체적인 CPU 배정 대기 및 스레드 동기화 비용은 추가 분석이 필요합니다.

- CPU 경합 환경에서의 스케줄러 정책 개선
- 개별 런타임 최적화 기법의 성능 기여도 분석
- 기존 Linux의 nice 및 CPU affinity 정책과 비교

## 팀원별 담당 요약

졸업프로젝트 3팀

| 이름 | 담당 내용 | Github 저장소 |
|---|---|---|
| 김의찬 | CPU 구조 인식, 자원 구성 및 CPU 작업 배치 | https://github.com/euichan0418/new-a-llm-scheduler |
| 박수언 | Intel 환경의 Prefill P-core 우선 배치 정책 | https://github.com/sueon00/PA-IPP-LLM-Scheduler |
| 백창현 | 외부 CPU 부하 기반 연산 자원 선택 및 실행 효율 개선 | (현재 저장소) |
| 주현상 | 추론 단계 인식, Threadpool 관리 및 다중 요청 최적화 | https://github.com/hsju2021/llama.cpp-fork |


## 참고 문헌 및 원본 llama.cpp 저장소

- [llama.cpp](https://github.com/ggml-org/llama.cpp)
- [Linux Kernel Documentation - sched_ext](https://docs.kernel.org/scheduler/sched-ext.html)
- [Prefill and Decode in Concurrent LLM Requests](https://huggingface.co/blog/tngtech/llm-performance-prefill-decode-concurrent-requests)
- [llama.cpp Issue #21266 - Disaggregated Prefill/Decode](https://github.com/ggml-org/llama.cpp/issues/21266)
