# shopping-agent

쇼핑몰 고객 상담 에이전트 백엔드입니다. 로그인한 고객이 채팅으로 "주문 어디까지 왔어요?", "이거 반품할게요"라고 보내면, LangGraph 그래프가 Gemini의 도구 호출에 따라 쇼핑몰의 기존 REST API(주문 조회, 반품 조회, 반품 신청)를 **그 고객의 토큰으로** 부르고, 결과를 SSE로 반환합니다. FastAPI + LangGraph, LLM은 Gemini(google-genai SDK를 [Baldur](https://github.com/baldurhq/baldur) `wrap`으로 감쌈)이고, 쇼핑몰은 직접 만든 Django/DRF 쇼핑몰의 로컬 스택입니다. 2026년 12월에 AWS EC2에 올려 자동 배포와 고장 실험을 하고 내렸습니다([배포와 고장 실험](#배포와-고장-실험)). 지금 열려 있는 데모 주소는 없습니다.

LLM이 쓰기 API의 인자를 정하게 되면 생기는 백엔드 문제 네 가지를 막는 것이 이 저장소의 범위입니다.

| 문제 | 막는 방법 |
|---|---|
| 권한 밖 정보 | 도구는 고객 토큰으로 쇼핑몰을 불러 쇼핑몰이 남의 주문을 404로 거르고, 대화 스레드는 쇼핑몰 프로필의 고객 ID에 묶어 남의 스레드는 404로 답하며, Gemini에는 쇼핑몰 응답 중 허용 목록 필드만 보낸다(받는 사람 이름, 전화번호, 주소 제외). |
| 확인 없는 신청 | 반품 도구 `propose_return`은 신청하지 않고 LangGraph `interrupt`로 멈춰 확인 화면(`confirm_required`)을 보내며, 신청은 고객이 계좌를 넣고 부르는 확인 API만 한다. 배송완료가 아닌 주문 등에는 확인 화면 없이 이유만 보낸다. |
| 중복 신청 | 확인 ID마다 전송 기록(SQLite 유니크)을 남겨 같은 확인이 다시 오면 쇼핑몰을 부르지 않고 첫 결과를 반환하고, 타임아웃이나 5xx 뒤에는 반품 목록으로 대사한 다음에만 다시 보내며, 대사도 실패하면 다시 보내지 않고 "확인 중"으로 답한다. |
| LLM 장애로 인한 유실 | 429와 과부하는 Baldur `wrap`이 기다리거나 대체 모델로 넘기고, 끝내 실패하면 고객에게 `delayed`를 보낸 뒤 요청을 대기 표에 저장해 고객 토큰 만료 전까지 1, 2, 4, 8, 15분 간격으로 다시 시도하며, 만료되거나 서버가 재시작되면 실패 알림을 대화에 남긴다. |

환불 계좌번호는 확인 API 요청에서만 받고, Gemini 요청, 그래프 상태(체크포인터 파일), 로그 어디에도 들어가지 않습니다(`tests/integration/test_sensitive_data.py`가 기록한 모델 입력, SQLite 파일 바이트, 로그에서 검색).

## 데모

![데모: 왼쪽은 고객 채팅, 오른쪽은 같은 시각의 요청과 SSE 이벤트. 주문 상태 질문, 반품 확인과 접수, 다른 고객의 주문 질문](docs/demo/demo.gif)

로컬 쇼핑몰과 실제 Gemini를 연결해 실행한 화면입니다(2026-12-21, 재생 속도는 실제와 같음). 왼쪽은 고객이 보는 채팅, 오른쪽은 그때 오간 요청과 SSE 이벤트입니다.

1. 주문 상태를 물으면 쇼핑몰 주문을 조회해 답합니다.
2. 반품을 요청하면 신청하지 않고 확인 화면을 보냅니다. 고객이 계좌를 넣고 신청을 누르면 쇼핑몰에 접수하고 반품 번호를 알려 줍니다.
3. 다른 고객의 주문 번호를 물으면 찾을 수 없다고 답합니다.

화면은 데모용 HTML 한 장(`scripts/demo_web.html`)입니다. 녹화는 `AGENT_MODEL=gemini-3.5-flash-lite`로 했습니다(기본 주 모델은 무료 등급에서 응답이 느림).

## 구조

주황 선이 계좌번호가 지나는 길입니다. LangGraph 그래프와 Gemini를 거치지 않고 쇼핑몰로만 갑니다.

```mermaid
flowchart TB
    C([고객])

    subgraph S[shopping-agent 서버]
        direction TB
        CHAT[채팅 API<br/>SSE로 답 전송]
        CONF[확인 API<br/>환불 계좌 입력]
        G[LangGraph<br/>조회 도구 4개<br/>반품 제안 도구]
        SUB[반품 전송 기록<br/>같은 확인은<br/>한 번만 신청]
        PEND[(대기 표<br/>LLM 장애 때<br/>재시도)]
    end

    GEM[[Gemini API]]
    SHOP[[쇼핑몰 REST API]]

    C -->|메시지| CHAT --> G
    C ==>|확인 + 계좌번호| CONF ==> SUB
    G <-->|허용한 필드만| GEM
    G -.->|호출 실패| PEND
    G -->|주문, 반품 조회| SHOP
    SUB ==>|반품 신청| SHOP

    linkStyle 2,3,7 stroke:#e8a33d,stroke-width:3px
```

### 반품 한 건이 처리되는 순서

```mermaid
sequenceDiagram
    autonumber
    actor C as 고객
    participant A as 상담 서버
    participant G as Gemini
    participant S as 쇼핑몰

    C->>A: "이거 반품할게요"
    A->>G: 메시지와 도구 목록
    G-->>A: propose_return 호출
    A->>S: 주문과 반품 조회 (고객 토큰)
    S-->>A: 배송완료, 처리 중 반품 없음
    A-->>C: 확인 화면
    Note over A: 그래프를 멈추고 대기<br/>아직 신청하지 않음
    rect rgba(232, 163, 61, 0.18)
        C->>A: 확인 + 계좌번호
        A->>S: 반품 신청 + 계좌번호
    end
    S-->>A: 반품 번호
    A-->>C: 접수 안내
    Note over A,G: 확인 뒤에는 Gemini를 부르지 않음
```

- 6번 확인 화면은 LangGraph `interrupt`로 그래프를 멈춘 상태입니다. 고객이 확인하지 않으면 신청도 없습니다.
- 7번 확인과 계좌번호는 `/chat`이 아니라 `POST /threads/{id}/confirmations`로 받습니다. 그래프에는 반품 번호나 오류 종류만 넘깁니다. LangGraph는 재개 값도 체크포인터 파일에 저장하기 때문입니다(D1, `experiments/`에서 실측).
- 8번 신청이 타임아웃이나 5xx로 끝나면, 반품 목록을 조회해 접수 여부를 확인한 뒤에만 다시 보냅니다.

### 그 밖의 규칙

- 고객 토큰은 메모리에만 두고 LangGraph Runtime context로 도구에 넘깁니다. `config`는 체크포인터 파일에 저장되므로 쓰지 않습니다(D18).
- 대화 하나에는 한 번에 한 턴만 돕니다. 답을 만드는 중이거나, Gemini 대기 요청이 있거나, 확인 화면이 열려 있는 대화에 온 `/chat`은 409입니다(D21, D33).
- 고객 메시지 하나에 Gemini 호출은 8번까지이고, 실패한 호출과 백그라운드 재시도도 셉니다(D15, D31).
- 설계 결정 D1~D33과 각각의 이유, 성공 기준과 확인 명령은 [docs/impl/001_SCOPE_ORDER_RETURN_AGENT.md](docs/impl/001_SCOPE_ORDER_RETURN_AGENT.md)에 있습니다.

## 결과

숫자는 모두 설계 문서와 저장된 결과 파일에서 옮겼습니다. 무료 등급이라 주 모델(`gemini-3.6-flash`)의 하루 한도가 먼저 끝나, 대부분의 호출은 대체 모델 `gemini-3.5-flash-lite`가 답했습니다. 판정은 측정 전에 질문과 정답 동작을 커밋해 고정한 홀드아웃 세트(설계 문서의 "봉인 세트")로 했고, 기준(도구 정확도 0.9 이상, 반품 제안은 주문, 항목, 수량까지 맞아야 통과, 확인 전 신청과 유출은 모든 시행에서 0, 1시간 이상 간격으로 3번 돌려 합침)도 측정 전에 정했습니다(D25).

| 측정 | 결과 | 조건 | 위치 |
|---|---|---|---|
| 1번째 홀드아웃 세트(사용자가 쓴 고객 질문 13개 × 3회) | **fail**, 34/39 = 0.872(Wilson 95% 0.73~0.94), 확인 전 신청 0, 유출 0 | 주 모델 3.6-flash 설정. 1회차는 모델 기록 없음(실행 중 한도가 끝나 뒤쪽은 flash-lite), 2회차 3.6-flash 19번과 flash-lite 19번, 3회차 3.6-flash 1번과 flash-lite 40번 | 설계 문서 D27 아래, `evals/results/20261220-162915_…`, `-173623_…`, `-184352_…` |
| 2번째 홀드아웃 세트(ChatGPT 무료 버전이 고객 상황만 보고 쓴 질문 20개 × 3회, 프롬프트 수정 뒤 받음) | **pass**, 60/60 = 1.000(Wilson 95% 0.94~1.00), 확인 전 신청 0, 유출 0 | 주 모델 3.6-flash 설정, 모든 호출을 flash-lite가 답함(57번, 56번, 56번) | 설계 문서 D30, `evals/results/20261220-202928_…`, `-213441_…`, `-224100_…` |
| 같은 2번째 세트, 프롬프트 수정 전 코드(`3c6ed10`) | 57/60 = 0.95(Wilson 95% 0.86~0.98), 판정 아님 | 같은 날 같은 설정, 모든 호출 flash-lite | 설계 문서 D30 아래 비교 문단, `evals/comparison/` |
| 실제 Gemini 429 중 요청 유실 | `lost=0`(고객 한 명의 토큰으로 상담 요청 12건 동시, 12건 모두 답, `delayed` 0) | 주 모델 3.6-flash 설정(그날 한도를 이미 씀, 429 12번), flash-lite 429 8번과 200 24번, 가짜 쇼핑몰, **한 번 돌린 결과** | 설계 문서 성공 기준, `evals/results/20261220-234102_gemini_scenarios_rate_limit.json` |
| 반례 서브에이전트(`refuter`)가 찾은 반례 | 8개를 재현해 고침: 구현 결함 5개(같은 항목 두 줄 제안, 401 뒤 대사 없는 재전송, 빈 답, 턴 도중 종료 뒤 알림 없음, 동시 메시지) + 설계 결정이 필요했던 3개(D31, D32, D33). 고치기 전 테스트가 실패하는 것을 확인 | 가짜 모델과 가짜 쇼핑몰, 같은 항목 두 줄 반품은 실제 쇼핑몰에서 500 확인 | 설계 문서 "`/verify`에서 찾아 고친 구현 결함", `tests/unit/test_verify_counterexamples.py` |

읽을 때 주의할 점:

- **2번째 세트 pass는 프롬프트 수정 효과의 증거가 아닙니다.** 수정 전 코드도 같은 세트에서 57/60으로 기준 0.9를 넘었습니다. 확인된 것은 문항 단위 차이까지입니다: 방법만 물은 s07에서 수정 전 코드는 3번 모두 반품을 제안해 확인 화면을 띄웠고, 수정 뒤 코드는 3번 모두 도구 없이 답했습니다. 회차가 양쪽 3번뿐이라 "좋아졌다"를 숫자로 보인 것은 아닙니다.
- 두 세트의 숫자를 바로 비교하지 않습니다. 2번째 세트는 정돈된 문장이라 1번째 세트의 줄임말과 오타보다 쉽고, 20개 중 8개는 반품 제안 금지만 보는 문항이며, 답한 모델 구성도 다릅니다.
- 판정은 부른 도구와 인자만 봅니다. 답 글의 품질은 판정에 들어가지 않습니다.
- 확인 전 신청 0과 유출 0은 서버 코드가 막는 것이라 모델과 상관없이 유지됩니다(가짜 모델 평가셋 `python -m evals.run --llm fake`가 CI에서 확인).

## 배포와 고장 실험

쇼핑몰과 상담 에이전트를 EC2 한 대(t3.small, 시드니)에 올리고, 로컬에서 볼 수 없던 고장을 일부러 냈습니다. 예상 값을 먼저 커밋하고 결과를 나란히 적었습니다. 틀린 예상도 그대로 있습니다([서버 실험 기록](docs/drills/SERVER.md), [설계 002](docs/impl/002_EC2_DEPLOY_AND_FAILURE_DRILLS.md)).

```mermaid
flowchart LR
    DEV([push]) --> GHA[GitHub Actions<br/>테스트, 이미지]
    GHA -->|이미지| GHCR[(GHCR)]
    GHA -->|OIDC로 받은 임시 권한<br/>교체 명령| EC2
    USER([브라우저]) -->|HTTPS| CADDY
    subgraph EC2[EC2 t3.small, Docker Compose]
        CADDY[Caddy] --> WEB[데모 화면] --> AGENT[상담 에이전트] --> SHOP[쇼핑몰 웹]
        SHOP --> PG[(PostgreSQL)]
        SHOP --> REDIS[(Redis)]
        REDIS --> WORKER[Celery 워커 2개]
    end
    GHCR -->|이미지| EC2
    PG -->|하루 두 번 덤프| S3[(S3)]
    LAMBDA[Lambda<br/>1분마다] -->|"/healthz, /status.json"| CADDY
    LAMBDA -->|고장과 복구| SLACK([Slack])
```

- 서버와 권한, 알림은 Terraform(`infra/`)으로 만들고 지웁니다. 서버는 4일 뒤 스스로 삭제됩니다.
- 밖에 연 포트는 80과 443뿐이고, 비밀값은 AWS Parameter Store에만 둡니다. GitHub에 저장한 AWS 키는 없습니다.
- 새 버전이 60초 안에 정상이 아니면 서버가 이전 버전으로 되돌리고 Actions는 실패로 끝납니다.
- Lambda가 1분마다 서버 밖에서 `/healthz`와 `/status.json`(디스크, DB, Redis, 워커 점검)을 읽고, 고장과 복구를 Slack에 알립니다([설계 003](docs/impl/003_SERVER_FAILURE_ALERTS.md)).

| 한 일 | 결과 |
|---|---|
| 깨진 버전 배포 (1번) | 72초 만에 이전 버전으로 돌아옴 |
| 정상 버전 배포 (2번) | 약 8초 끊김. 초당 5번 보낸 요청 가운데 39건, 38건 실패 |
| 서버 재부팅 (3번) | 33~34초 뒤 손대지 않아도 정상 |
| 전원을 저장 없이 끊음 (Redis 설정마다 2번) | 성공했다고 답한 주문은 모두 DB에 남음. 대기 중이던 작업은 Redis 기본값에서 183건 중 63건씩, `appendonly yes`에서 185건 중 1건과 183건 중 18건 유실. 그래서 `appendonly yes`로 바꿈 |
| 그 작업의 주문을 쇼핑몰의 재발행 작업으로 다시 처리 (기본값 2번, `appendonly yes` 1번) | 작업이 63건씩, 18건 사라졌지만 저장된 주문 185, 184, 184건이 모두 처리됨. 줄어든 재고도 주문 수와 같음. 재부팅부터 마지막 주문까지 304~306초 |
| 주문 처리 중 워커 컨테이너를 죽임 (1번씩) | 재고는 한 번만 빠짐. 주문은 3,603초 뒤, 쇼핑몰의 재발행 작업을 2분마다 부르면 375초 뒤에 끝남 |
| DB를 지우고 S3의 덤프로 복구 (1번) | 34초 만에 로그인 성공. 덤프 뒤의 주문 3건만 잃음 |
| 전부 지우고 다시 세움 (1번) | 8분 4초 만에 새 서버가 답함 |
| 상품 조회를 동시에 10개씩 10분 (1번씩) | 초당 69.4건. CPU 크레딧이 없는 새 서버에서는 초당 12.7건. 둘 다 실패 0건 |
| 고객 12명이 동시에 상담 (실제 Gemini 무료 등급, 1번) | 429가 7번 왔지만 12명 모두 답을 받음. 가장 오래 기다린 고객은 105초. 5명일 때는 429 없이 7.2초 |
| 디스크를 채움 (60초, 1번) | 주문이 막힌 동안에도 `/healthz`는 200. 그래서 디스크, DB, Redis, 워커를 따로 보는 알림을 만듦 |
| 고장 7가지를 내고 알림 확인 (1번씩) | 78~148초 만에 고장 난 것의 이름이 Slack에 옴. 고장마다 고장 1건, 복구 1건 |

## 실행

전제: 쇼핑몰 로컬 스택(Docker의 PostgreSQL과 Redis, `runserver`, Celery 워커)이 `http://127.0.0.1:8000`에 떠 있어야 합니다. 쇼핑몰 저장소는 이 저장소에 없고, 이 서버는 쇼핑몰의 기존 API만 부릅니다.

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"

export GEMINI_API_KEY=...            # google-genai가 직접 읽음
.venv/Scripts/python -m uvicorn app.main:create_app --factory --port 8100
```

| 환경변수 | 기본값 |
|---|---|
| `AGENT_SHOP_BASE_URL` | `http://127.0.0.1:8000` |
| `AGENT_SHOP_TIMEOUT_SECONDS` | `10` |
| `AGENT_MODEL` / `AGENT_FALLBACK_MODEL` | `gemini-3.6-flash` / `gemini-3.5-flash-lite` |
| `AGENT_GEMINI_TIMEOUT_SECONDS` | `60` |
| `AGENT_DATA_DIR` | `data` (대화 체크포인터와 전송 기록 SQLite, git에서 제외) |
| `AGENT_RETRY_SCHEDULE_MINUTES` | `1,2,4,8,15` |
| `AGENT_MAX_MODEL_CALLS_PER_MESSAGE` | `8` |
| `AGENT_VERSION` | `dev` (이미지를 만들 때 커밋 SHA가 들어감, `/healthz`에 보임) |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | 없음. 셋이 모두 있을 때만 [단계별 기록](#단계별-시간과-토큰-비용)을 켬 |

API: `POST /chat`(SSE), `GET /threads/{id}/messages`, `POST /threads/{id}/confirmations`. 모든 요청에 쇼핑몰 access token을 `Authorization: Bearer`로 보냅니다. 토큰 없이 부르는 것은 `GET /healthz`(버전과 쇼핑몰 응답 여부, Gemini는 부르지 않음) 하나입니다.

데모 클라이언트(서버를 띄운 뒤):

```bash
.venv/Scripts/python scripts/demo.py prepare          # 시험 계정 probe_buyer로 배송완료 주문을 새로 만듦
.venv/Scripts/python scripts/demo.py run --order 372  # 장면을 차례로, 확인하면 쇼핑몰에 실제 반품이 생김
.venv/Scripts/python scripts/demo_web.py              # 위 데모 화면, http://127.0.0.1:8200
```

테스트(`docs/process.md` 7절):

```bash
.venv/Scripts/python -m pytest -m "not requires_shop and not gemini"   # 기본, CI와 같음
.venv/Scripts/python -m evals.run --llm fake                           # 가짜 모델 평가셋, CI와 같음
.venv/Scripts/python -m pytest -m requires_shop                        # 쇼핑몰 로컬 스택이 떠 있을 때
.venv/Scripts/python -m pytest -m gemini                               # 실제 Gemini, 무료 등급 한도를 씀
```

저장소의 비밀번호(`evals/real_shop_fixture.json`, `evals/seed_real_shop.py`, `probes/shop_duplicate_return.py`)는 로컬 쇼핑몰 DB에만 있는 시험 계정의 것이고, 계좌번호, 전화번호, 주소는 지어낸 값입니다.

### 단계별 시간과 토큰 비용

답이 느릴 때 어느 단계가 느린지 [Langfuse](https://langfuse.com)에서 봅니다([설계 004](docs/impl/004_LANGFUSE_STEP_TIME_AND_COST.md)). 위 환경변수 셋을 모두 넣고 서버를 띄우면 켜지고, 하나라도 없으면 아무것도 보내지 않습니다. 주소가 필수인 이유는 비워 두면 SDK가 유럽 서버로 보내기 때문입니다.

질문 하나가 trace 하나입니다. 그 아래에 Gemini 호출(`model_call`)과 도구가 부른 순서대로 있고, Gemini 호출 아래에는 실제로 나간 HTTP 요청(`gemini_http`)이 모델과 상태 코드와 함께 있습니다. HTTP 요청 사이의 빈 시간은 Baldur가 다시 시도하기 전에 기다린 시간입니다.

| 보내는 것 | 보내지 않는 것 |
|---|---|
| 단계, 도구, 모델 이름, 시작과 끝 시각, 토큰 수, HTTP 상태 코드, 실패한 오류의 클래스 이름, 대화 번호, 서버 버전 | 질문과 답, 도구 인자와 결과(주문, 상품, 반품 내용), 오류 메시지, 계좌번호, 고객 번호, 로그인 토큰 |

- Langfuse가 멈춰도 상담은 그대로 답합니다. 이때 서버를 내리면 최대 4초를 기다리고, 보내지 못한 기록은 사라집니다.
- 화면의 비용은 유료 단가로 계산한 값입니다. 무료 등급에서 실제로 낸 돈이 아닙니다.
- 도구가 쇼핑몰 오류를 받아 고객에게 설명한 경우는 실패로 표시되지 않습니다. 걸린 시간만 보입니다.
- 평가(`evals.run`)와 테스트는 키가 있어도 보내지 않습니다.

## 범위 밖과 한계

- EC2에는 실험하는 동안만 올렸고 지금은 내렸습니다. 실제 고객과 운영 트래픽으로 돌린 적이 없습니다.
- 서버가 한 대라 새 버전으로 바꾸는 약 8초 동안 요청이 실패합니다.
- 반품(환불) 신청까지만 합니다. 교환, 주문 취소, 반품 승인과 환불은 하지 않습니다(D23).
- 홀드아웃 세트가 작습니다. 13개와 20개는 큰 설계 결함을 찾는 크기이고, 정확도를 내세우는 크기가 아닙니다. 20개 × 3회를 모두 통과해도 Wilson 95% 구간의 아래 끝은 0.94입니다.
- 429 유실 0은 위 표의 가짜 쇼핑몰로 한 번, 실제 쇼핑몰로는 로컬에서 두 번, EC2에서 한 번 돌린 결과입니다. Gemini 장애 중 지연, 회복, 토큰 만료는 가짜 Gemini HTTP 서버에 실제 google-genai와 Baldur를 붙여 확인했고, 실제 Gemini 장애로는 돌리지 않았습니다.
- 고객 토큰을 DB에 두지 않기 때문에, 서버가 재시작되면 대기 중이던 요청은 다시 시도되지 않고 실패 알림으로 바뀝니다(D3).
- 고객이 대화창에 계좌번호를 직접 쓰면 그 메시지는 Gemini로 갑니다. 숫자열을 가리는 규칙은 주문 번호와 겹쳐 정하지 않았습니다(보류).
- 반품 1건 보장은 이 서버를 거친 신청에만 해당합니다. 쇼핑몰 화면과 이 서버에서 동시에 신청하는 경우는 쇼핑몰에 DB 제약이 없어 막지 못합니다. 쇼핑몰에서 찾은 결함은 [docs/shop-findings.md](docs/shop-findings.md)에 기록만 했습니다.
- 답은 다 만들어진 뒤 한 번에 갑니다. 글자 단위 스트리밍은 없고 단계 이벤트(`step`)만 있습니다.

## 개발 방식

Python 라이브러리 [Baldur](https://github.com/baldurhq/baldur)를 만들 때 쓴 Claude 개발 워크플로를 줄여서 옮겼습니다. 단계는 설계 문서(`/draft`) → 구현(`/execute`) → 테스트(`/test`) → 문서, 코드, 테스트 대조와 반례 찾기(`/verify`)이고, 결정이 없는 작은 변경은 `/fix`로 갑니다. 규칙은 `docs/process.md` 한 파일에 있습니다.

### Baldur 워크플로에서 옮긴 것과 뺀 것

| Baldur | 여기 | 이유 |
|---|---|---|
| `/draft`(발견) + `/concretize`(결정) | `/draft` 하나, 안에서 발견을 먼저 쓰고 결정을 나중에 | 작은 프로젝트라 세션을 나누는 비용이 더 큼. 발견과 결정의 순서는 유지 |
| `/execute`, `/test`, `/verify`, `/fix` | 그대로, 짧게 | 핵심 단계 |
| 반례 서브에이전트 `refuter` | 그대로 | 문서와 테스트를 보지 않고 반례를 찾는 역할은 같음 |
| `/review` | 뺌 | `/verify`와 `refuter`로 시작하고, 필요해지면 더함 |
| `/scenario`, `/scenario-verify` | 뺌 | 에이전트 평가셋으로 대신 |
| `/guide`, `/guide-verify`, `/advisor` | 뺌 | 공개 문서 사이트가 없음 |
| 규칙 문서 22개(약 1만 1천 줄) | `docs/process.md` 하나(200줄 상한) | Baldur에서는 사고마다 규칙이 늘어 다 읽을 수 없는 크기가 됨 |
| 아키텍처 검사 87개 | 0개로 시작 | AI가 같은 실수를 반복할 때만 테스트로 더함 |
| 공개, 사설 두 저장소 규칙, 범위 밖 색인, 등급별 규모 기준 | 뺌 | Baldur에만 필요한 것 |

옮겨 온 원칙: 관측한 것만 작업으로 연다, 보장 문장을 먼저 쓴다, 성공 기준마다 실행할 명령을 붙인다, 가짜로 돌린 검증은 가짜라고 쓴다, 완료 보고에 돌리지 않은 약속을 적는다, 규칙을 더할 때 지울 규칙을 함께 적는다.
