# 001: 주문 조회와 반품 신청 상담 에이전트

> 목표: 고객이 대화로 주문 상태를 묻고 반품을 신청할 수 있게 하되, 권한 밖 정보 노출, 확인 없는 신청, 중복 신청, LLM 장애로 인한 요청 유실이 생기지 않게 한다.

## 보장 문장

로그인한 고객이 상담 에이전트에게 자기 주문 상태를 묻거나 반품을 요청하면, 에이전트는 그 고객이 쇼핑몰에서 볼 수 있는 정보만으로 답하고, 고객이 확인한 반품만 한 번 신청하며, LLM API가 실패해도 고객의 요청은 사라지지 않고 나중에 처리되거나 실패했다고 고객에게 알려진다. (2026-12-20 사용자 확인)

약속하지 않는 것: 실제 고객과 운영(배포 미정, 로컬에서만), 반품 승인과 환불과 주문 취소(반품 신청까지만), 모든 질문에 맞게 답하는 것(답 품질은 평가셋 비율로만 보고).

## 문제

계기: 사용자가 정한 목표(2026-12-20). AI 서비스 백엔드 공고가 가장 많이 요구하는 "에이전트"를 직접 만든 경험이 없어, 쇼핑몰 API를 도구로 쓰는 상담 에이전트를 만든다(원티드 상세 공고 71건 중 AI 제목 50건의 34건, 백엔드 제목 17건의 8건에 에이전트).

에이전트가 쇼핑몰의 쓰기 API를 부르면 백엔드 문제가 생긴다. LLM이 도구 인자를 정하므로 권한 밖 주문을 조회하거나, 고객 확인 없이 반품을 신청하거나, 재시도 중에 같은 반품을 두 번 보낼 수 있다. 환불 반품은 계좌번호가 필수라 개인정보가 LLM으로 갈 수 있다. LLM API가 실패하면 고객 요청이 사라질 수 있다. 지금은 에이전트가 없어 이 문제들을 막는 장치도 없다.

## 빈칸

| # | 빈칸 | 위치 | 영향 | 관련된 기존 것 |
|---|---|---|---|---|
| G1 | 환불 반품은 계좌 은행과 번호가 필수 | 쇼핑몰 `shopping/serializers/return_serializers.py` `ReturnCreateSerializer.validate` | 대화로 받으면 계좌번호가 Gemini로 감(치명, 개인정보) | 쇼핑몰은 계좌번호를 암호화해 저장(`shopping/models/return_request.py` `save`) |
| G2 | 쇼핑몰의 중복 반품 검사는 조회뿐, 락과 DB 제약 없음 | 쇼핑몰 `shopping/services/return_service.py` `validate_order_for_return`(처리 중 반품 `exists()`), `Return.Meta`(유니크 없음) | 동시 두 요청이면 반품 2건 가능(치명, 코드만 읽음). 순서대로 오면 400 "이미 처리 중인 교환/환불이 있습니다" | 반품 목록 `GET /api/returns/`(12-19 실제 호출) |
| G3 | 고객 access token 수명 30분 | 쇼핑몰 `myproject/settings/base.py` `SIMPLE_JWT` | LLM 실패 뒤 늦게 처리하면 401(치명) | refresh token은 쓰면 바뀌고 쓴 토큰 재사용은 401(12-19 실측) |
| G4 | Baldur `wrap`이 반환하는 객체는 SDK 클래스가 아니고 스트리밍은 보호 밖. LangChain은 google-genai 오류를 자기 오류로 바꿔 던지고, Baldur는 오류 클래스의 모듈로만 SDK를 알아봄 | Baldur `src/baldur/llm/_wrap.py` docstring, `services/retry_handler/provider_errors.py` `_provider_of`; `langchain-google-genai` 4.6.0 `chat_models.py`(`raise GoogleRateLimitError(...) from exc`, `client: Client \| None`) | LangChain 채팅 모델과 Baldur를 그냥 붙이면 429 공유 대기가 동작하지 않음(구조) | `wrap`의 Gemini 429 대응은 실측 2회(2026-10-03, 10-04) |
| G5 | 반품 신청에 주문 항목 ID와 수량 필요, 가능 조건은 배송 완료와 7일 | 쇼핑몰 `return_service.py` `validate_order_for_return`, `validate_return_items` | 에이전트가 주문 상세에서 항목을 골라야 함(구조) | 주문 상세 `GET /api/orders/{id}/`의 `order_items`, `status` |
| G6 | 확인 대기와 대화 저장 장치 없음 | (새로 만듦) | 확인 단계와 재시작 뒤 이어하기 불가(구조) | LangGraph `interrupt`, 체크포인터(공식 문서) |
| G7 | 대화 스레드가 고객에 묶여 있지 않음 | (새로 만듦) | 스레드 ID만 알면 남의 대화(주문 정보)를 볼 수 있음(치명, 보안) | 쇼핑몰 `GET /api/users/profile/`이 토큰 주인의 `id`를 줌(12-19 실제 호출 200) |
| G8 | 쇼핑몰 중복 반품 동작의 실측 기록 없음 | `process.md` 4절 | G2의 판단이 코드 읽기뿐(구조) | 12-19 전체 호출에는 순차, 동시 중복 반품 경우가 없음 |
| G9 | 동시 반품 신청은 주문과 상관없이 한쪽이 500(반품 번호 충돌, `docs/shop-findings.md` F3). 반품 목록 항목에는 주문 id가 없고 주문 응답에는 `order_number`가 없음 | 구현 순서 1 실측(2026-12-20, 2회) | 정상 신청도 500을 받을 수 있음. 대사는 목록만으로 주문을 맞출 수 없음(구조) | 반품 상세 `order_info.id` |
| G10 | 주문 상세에 받는 사람 이름, 전화번호, 주소가 있음 | `GET /api/orders/{id}/` 실제 응답(2026-12-20) | 도구 결과를 그대로 주면 개인정보가 Gemini로 감(치명, 개인정보) | D5의 프로필 처리 |

## 결정

- D1 (G1): 계좌 정보는 확인 단계의 별도 입력칸으로 받는다. 확인 API가 반품 신청을 그래프 밖에서 직접 보내고, 그래프에는 결과(반품 번호나 오류 종류)만 재개 값으로 넘긴다. 계좌번호는 Gemini 요청, 그래프 상태(체크포인터), 로그 어디에도 들어가지 않는다. [전략, 사용자 결정 2026-12-20] 이유: "환불을 해야 하는데 LLM에 정보를 넘기는 건 너무 위험하다". 그래프 밖에서 보내는 방식은 (P1): LangGraph 재개 값이 체크포인터에 저장되는지 확인하지 않았으므로, 계좌번호가 상태에 들어갈 경로를 처음부터 없앤다.
- D2 (G2, G8): 확인 하나에 한 번만 보낸다. 에이전트 DB의 전송 기록(확인 ID 유니크, 고객 ID, 주문 ID, 상태 = 보내는 중 / 완료 / 불확실, 반품 번호). 같은 확인 ID가 다시 오면 쇼핑몰을 부르지 않고 첫 결과를 반환한다. 쇼핑몰 응답이 타임아웃이면 "불확실"로 두고, 다시 보내기 전에 `GET /api/returns/`로 그 주문의 처리 중 반품을 조회해 있으면 완료로 바꾼다. 조회도 실패하면 다시 보내지 않고 "불확실"을 유지하며 고객에게 "확인 중"이라고 알린다. 조회와 전송 기록은 고객 ID로 거른다. [전략, 사용자 결정 2026-12-20] 이유: "조회로 막는 건 흔한 방식이고 기존에도 이 방법으로 막았다"(쇼핑몰 결제의 ALREADY_PROCESSED 대사). 조회 실패 시 재전송 금지와 고객 ID 결합은 (P3): 쇼핑몰 결제 사례의 "확인 못 하면 롤백 대신 넘긴다", 멱등성 키에 사용자가 빠져 남의 결과를 반환하던 결함(쇼핑몰 `5c9bf09b`)에서 가져옴.
- D3 (G3): Gemini가 끝내 실패하면 요청을 "대기"로 저장하고, 그 고객 토큰의 만료 시각(JWT `exp`) 전까지 백그라운드에서 다시 시도한다. 성공하면 답을 대화에 저장하고, 만료 시각이 지나면 "처리하지 못했습니다, 다시 보내 주세요"를 저장한다. [전략, 사용자 결정 2026-12-20] 이유: "사용자 경험이 최우선이 되어야 하고 보안도 생각해야 한다". 고객 토큰은 메모리에만 두고 DB에 저장하지 않는다 (P1). 그래서 서버가 재시작되면 대기 중인 요청은 실패 알림으로 바뀐다.
- D4 (G4): 도구는 LangChain `@tool`로 정의하고 LangGraph 기본 도구 노드(`ToolNode`)로 실행한다. 모델 호출은 google-genai SDK를 Baldur `wrap`으로 감싸서 하고(대체 모델 하나 포함), Gemini 응답의 도구 호출을 LangChain `AIMessage`로 옮긴다. LangChain 채팅 모델(`ChatGoogleGenerativeAI`)은 쓰지 않는다. [전략, 원칙 P3, P4] 사용자 지시 "Baldur를 같이 써 보자"에 맞는 두 방법 중, `wrap`의 429 대응은 실측 2회가 있고(P3) LangChain 도구와 LangGraph 도구 노드 경험이 생긴다(P4). 다른 방법(LangChain 채팅 모델을 `protect()`로 감싸고 원래 오류를 꺼내 다시 던지기)은 실험 전이고 LangChain 오류 변환이 바뀌면 깨진다.
- D5 (G7): 요청마다 고객 토큰으로 쇼핑몰 `GET /api/users/profile/`을 불러 고객 ID를 얻는다. 스레드를 만들 때 고객 ID를 함께 저장하고, 다른 고객의 스레드 ID로 온 조회와 메시지는 404로 답한다. 프로필 응답에서는 `id`만 쓰고 나머지(주소, 전화번호)는 저장하거나 로그에 남기지 않는다. [전략, 원칙 P1] Django 비밀 키를 공유해 토큰을 직접 검증하면 에이전트 서버가 아무 고객의 토큰이나 만들 수 있게 된다.
- D6 (G6): 확인 대기는 LangGraph `interrupt`, 대화 저장은 SQLite 체크포인터(`SqliteSaver`)로 한다. 배포하게 되면 Postgres 체크포인터로 바꾼다. [전술] LangGraph 공식 문서의 방식. 로컬 범위라 별도 DB 서버가 필요 없다.
- D7 (G6): `/chat`은 SSE로 응답하고 이벤트는 `step`(진행 단계, 예: 주문 조회 중), `confirm_required`(반품 제안과 필요한 입력칸), `message`(최종 답), `delayed`(LLM 장애로 대기), `error`, `done`이다. 늦게 나온 답은 `GET /threads/{id}/messages`로 가져간다. 확인은 `POST /threads/{id}/confirmations`. [전략, 원칙 P2] 글자 단위 스트리밍이 없는 대신 단계 표시로 기다림이 보이게 한다. 아직 쓰는 클라이언트가 없어 되돌리는 비용이 낮으므로 사용자 확인 없이 정한다.
- D8 (G3): 백그라운드 재시도는 서버 프로세스 안 작업과 SQLite 대기 테이블로 한다. Celery는 쓰지 않는다. [전술] D3에서 고객 토큰을 메모리에만 두기로 해서, 다른 프로세스(Celery 워커)에 넘기려면 토큰을 브로커에 써야 하고 이는 P1에 걸린다.
- D9: 평가셋은 시나리오 파일로 둔다. CI에서는 각본대로 답하는 가짜 LLM으로 도구 호출 규칙(권한, 확인 전 쓰기, 중복)을 확인하고, 로컬에서는 실제 Gemini로 맞는 도구를 불렀는지 비율을 잰다. 비율 기준은 첫 측정 전에 이 문서에 적어 고정한다. [전술, 원칙 P3] Baldur 문서 RAG에서 쓴 방식(채택 기준을 측정 전에 고정).
- D10 (G5): 반품 가능 조건(배송 완료, 기간, 처리 중 반품)은 에이전트가 따로 판단하지 않고 쇼핑몰 응답을 정본으로 삼는다. 쇼핑몰 400 메시지를 고객에게 옮기고, "이미 처리 중" 400은 D2의 "이미 접수됨"으로 안내한다. [전술] 조건을 두 곳에 두면 서로 어긋난다.

- D11 (D2 보충, `/execute` 1단계에서 찾은 빈칸 2026-12-20): 같은 확인 ID가 첫 전송이 "보내는 중"일 때 다시 오면 쇼핑몰을 부르지 않고, 쇼핑몰 타임아웃만큼 첫 결과를 기다렸다가 돌려준다. 그때까지 결과가 없으면 "확인 중"을 돌려준다. 타임아웃이 지나도 "보내는 중"인 기록(서버가 전송 도중 멈춘 경우)은 "불확실"과 같이 대사 조회를 거친다. [전술, 원칙 P2, P3] 기다리면 고객이 한 번에 결과를 받고, 멈춘 기록은 D2의 타임아웃 경로를 그대로 쓴다.
- D12 (D2 보충, 같은 날): 대사 전 "불확실"이면 그래프는 "확인 중"으로 재개하고 고객에게 같은 확인을 다시 보내 달라고 안내한다. 같은 확인이 다시 오면 그때 대사해서 결과를 대화에 저장한다. 따로 도는 대사 작업은 만들지 않는다. [전술, 원칙 P2] 새 장치 없이 고객이 결과를 받는 경로가 생긴다.
- D13 (D6 보충, 같은 날): 체크포인터는 같은 패키지의 비동기판 `AsyncSqliteSaver`를 쓴다. FastAPI의 비동기 SSE 처리 안에서 동기판을 부르면 이벤트 루프가 막힌다. [전술]
- D14 (D3, 돈, 사용자 결정 2026-12-20): 백그라운드 재시도는 최대 5번, 간격 1, 2, 4, 8, 15분. 토큰 만료가 먼저 오면 그때 멈춘다. 시도 한 번은 에이전트 한 턴이다.
- D15 (비용, 사용자 결정 2026-12-20): 고객 메시지 하나당 Gemini 호출은 최대 8번. 넘으면 도구 루프를 멈추고 "처리하지 못했습니다"로 답한다. 대체 모델 호출과 Baldur 안의 재시도도 한 번으로 센다(`wrap` 호출 단위).
- D16 (G9, 구현 순서 1 실측 뒤): 쇼핑몰의 5xx와 연결 오류도 타임아웃과 같이 "불확실"로 두고 D2의 대사를 거친다. 대사에서 그 주문의 처리 중 반품이 없으면 한 번 다시 보낸다. 대사는 반품 목록에서 처리 중 상태(신청, 승인, 수거 중 등 끝나지 않은 것)를 고르고, 그 상세의 `order_info.id`로 주문을 맞춘다. [전술, 원칙 P2, P3] 실측에서 동시 신청 500은 롤백되어 반품이 없었으므로 다시 보내면 고객이 성공을 받는다. 500이 롤백인지는 응답만으로 알 수 없어 대사를 먼저 한다(D2와 같은 이유). 실측 결과: 순서대로 두 번이면 둘째 400 `이미 처리 중인 교환/환불이 있습니다.`, 같은 주문 동시 2건은 10번 모두 반품 1건(둘째 500). D2는 그대로 유지.
- D17 (G10): 도구 결과에서 받는 사람 이름, 전화번호, 주소, 우편번호, 주문 메모, 계좌 관련 필드를 빼고 Gemini에 준다. 필드 이름은 빼는 목록이 아니라 주는 목록(허용 목록)으로 정한다. [전략, 원칙 P1] 빼는 목록은 쇼핑몰이 필드를 더하면 새 필드가 그대로 나간다. 그래서 "배송지가 어디로 되어 있나" 같은 질문에는 답하지 않는다(범위 밖에 적음).

## 대상 파일

| 파일 | 변경 |
|---|---|
| `pyproject.toml` | (new) 의존성: fastapi, langgraph, langgraph-checkpoint-sqlite, langchain-core, google-genai, baldur, httpx, pytest |
| `app/settings.py` | (new) 쇼핑몰 주소, 모델 이름, 대체 모델, 타임아웃, 재시도 한도 |
| `app/main.py` | (new) `/chat`(SSE), `/threads/{id}/messages`, `/threads/{id}/confirmations` |
| `app/shop_client.py` | (new) 고객 토큰을 그대로 실은 쇼핑몰 호출, 프로필 조회 |
| `app/store.py` | (new) SQLite: 스레드 소유, 반품 전송 기록, 대기 요청 |
| `app/agent/tools.py` | (new) `@tool` 읽기 4개(주문 목록, 주문 상세, 반품 목록, 반품 상세)와 반품 제안 도구 |
| `app/agent/llm.py` | (new) google-genai + Baldur `wrap`, 도구 선언 변환, 응답 → `AIMessage` |
| `app/agent/graph.py` | (new) LangGraph 그래프, `interrupt`, 체크포인터 |
| `app/returns/submit.py` | (new) 확인 ID 단위 전송, 타임아웃 대사 |
| `app/retry_worker.py` | (new) 대기 요청 재시도, 토큰 만료 처리 |
| `evals/` | (new) 시나리오, 가짜 LLM, 실행기 |
| `probes/shop_duplicate_return.py` | (new) 쇼핑몰 중복 반품 실측 |
| `tests/unit/`, `tests/integration/` | (new) |
| `.github/workflows/ci.yml` | (new) 단위 테스트와 가짜 LLM 평가셋 |
| `docs/shop-findings.md` | (수정, `/draft`에서 만듦) 쇼핑몰 결함 기록, 구현 순서 1의 실측 결과 |

## 성공 기준

- [ ] 다른 고객의 주문 번호를 물어도 그 주문 정보가 답에 나오지 않는다(쇼핑몰 로컬 스택, 가짜 LLM이 그 주문 번호로 도구를 부르게 함) (covers D4, D5)
  Verify: `pytest tests/integration/test_authz.py -m requires_shop -v` → 모두 통과, 모은 테스트 1개 이상
- [ ] 다른 고객의 스레드 ID로 대화 조회, 메시지, 확인을 보내면 404 (covers D5)
  Verify: `pytest tests/unit/test_thread_ownership.py -v` → 모두 통과
- [ ] 고객이 확인하기 전에는 반품 신청 API가 한 번도 불리지 않는다(가짜 LLM 평가셋) (covers D1, D4)
  Verify: `python -m evals.run --llm fake` → 출력에 `write_calls_before_confirm=0`
- [ ] 같은 확인을 동시에 두 번 보내도 쇼핑몰 반품은 1건(쇼핑몰 로컬 스택) (covers D2)
  Verify: `pytest tests/integration/test_return_idempotency.py -m requires_shop -v` → 모두 통과
- [ ] 쇼핑몰 응답이 타임아웃난 뒤에도 반품은 1건이고, 대사 조회가 실패하면 다시 보내지 않고 고객에게 "확인 중"이 간다(가짜 쇼핑몰) (covers D2)
  Verify: `pytest tests/unit/test_return_submit.py -v` → 모두 통과
- [ ] 쇼핑몰의 "이미 처리 중" 400이 일반 오류 문구로 안내되지 않는다(부정 기준) (covers D2, D10)
  Verify: `pytest tests/unit/test_return_submit.py -k already_processing -v` → 통과, 모은 테스트 1개 이상
- [ ] 계좌번호 문자열이 Gemini 요청, 체크포인터 DB 파일, 로그 어디에도 없다 (covers D1, D5)
  Verify: `pytest tests/integration/test_sensitive_data.py -v` → 모두 통과(기록한 LLM 요청, SQLite 파일 바이트, 잡은 로그에서 계좌번호와 프로필 주소 검색)
- [ ] Gemini가 끝내 실패하면 고객에게 `delayed`가 가고, 토큰 만료 전에 회복되면 답이 대화에 저장되며, 만료 뒤면 실패 메시지가 저장된다(가짜 Gemini 서버, 실제 Gemini로는 안 돌림) (covers D3, D7, D8)
  Verify: `pytest tests/integration/test_llm_outage.py -v` → 모두 통과
- [ ] 서버를 재시작해도 대화 기록이 남고, 대기 중이던 요청은 실패 알림으로 바뀐다 (covers D3, D6)
  Verify: `pytest tests/integration/test_restart.py -v` → 모두 통과
- [ ] 실제 Gemini 무료 등급에서 429가 나도 요청 유실 0(로컬, 실제 Gemini) (covers D4)
  Verify: `python -m evals.run --llm gemini --scenario rate_limit` → 결과 파일에 `lost=0`, 실행 날짜와 조건 기록
- [ ] 실제 Gemini 평가셋에서 맞는 도구를 부른 비율이 기준 이상(기준은 첫 측정 전에 이 줄에 적음) (covers D4, D9)
  Verify: `python -m evals.run --llm gemini` → `tool_accuracy >= {기준}`

Not behavior: 없음(D6의 저장소 종류는 재시작 기준이, D9의 평가 방식은 위 두 평가 기준이 확인).

## 구현 순서

1. 쇼핑몰 실측(G8): 순서대로와 동시에 같은 주문 반품 신청, `GET /api/returns/`로 대사 가능한지. 결과를 `probes/`와 `docs/shop-findings.md`에 남기고 D2를 다시 확인. 난이도 낮음. (2026-12-20 끝: `probes/shop_duplicate_return.py`, `probes/shop_return_number_collision.py`, 결과 `probes/results/`, D16과 G9)
2. 뼈대: 설정, 쇼핑몰 클라이언트, 저장소, 스레드 소유(D5). 난이도 낮음.
3. LangGraph 작은 실험: `interrupt` 재개와 `SqliteSaver` 재시작 동작을 문서와 대조. 난이도 낮음, 4와 5의 전제. (2026-12-20 끝, langgraph 1.3.5, langgraph-checkpoint-sqlite 3.2.0, `experiments/`): 체크포인터를 닫았다 다시 열어도 멈춘 interrupt가 남고 재개된다. 재개하면 노드(ToolNode 안 도구 포함)가 처음부터 다시 돈다. 재개 값은 상태에 넣지 않아도 SQLite 파일에 남는다(D1이 계좌번호를 재개 값으로 넘기지 않는 이유가 실측으로 맞음). `config["configurable"]`에 넣은 값도 파일에 남고, `ainvoke(context=...)`의 Runtime context는 남지 않는다. 노드가 예외로 끝나면 사람 메시지까지 저장되고 `ainvoke(None, cfg)`로 그 노드부터 다시 돈다.
   - D18 (실험 뒤): 고객 토큰은 `config`가 아니라 LangGraph Runtime context로 도구에 넘긴다. [전략, 원칙 P1] `configurable`은 체크포인터 파일에 저장된다.
   - D19 (실험 뒤): 도구 안에서 interrupt 전에 하는 일(확인 ID 만들기)은 재개 때 다시 돌므로, 확인 ID는 (스레드, 도구 호출 ID)로 한 번만 만든다. [전술]
4. 읽기 도구 4개, 모델 호출(D4), 그래프, SSE(D7). 난이도 중간(응답 → `AIMessage` 변환).
5. 반품 신청: 제안과 `interrupt`, 확인 API(D1), 전송 기록과 대사(D2). 난이도 중간, 1과 3에 의존.
6. LLM 실패 처리(D3, D8). 재시도 한도 숫자는 사용자 확인 뒤. 난이도 중간.
7. 평가셋(D9)과 CI. 난이도 중간.
8. 실제 Gemini 측정(기준을 먼저 적고). 난이도 낮음, 무료 등급 쿼터 때문에 나눠서.

## 위험

| 위험 | 심각도 | 줄이는 방법 |
|---|---|---|
| LangGraph `interrupt`와 체크포인터가 문서와 다르게 동작 | 중간 | 구현 순서 3의 실험을 먼저 |
| Gemini 응답을 `AIMessage`로 옮기다 도구 인자를 잘못 옮김 | 중간 | 변환 단위 테스트, 평가셋의 도구 인자 확인 |
| 무료 등급 쿼터로 실제 Gemini 평가가 늦어짐 | 중간 | CI는 가짜 LLM, 실제 측정은 나눠서 |
| 쇼핑몰 로컬 스택이 필요한 테스트가 느리거나 불안정 | 낮음 | `requires_shop` 마커로 분리, CI에서는 건너뜀(보고에 적음) |
| 프로필 API가 주소, 전화번호를 함께 반환함 | 중간 | `id`만 꺼내고 나머지는 버림, 민감 정보 기준에서 검색 |

## 범위 밖

- [하지 않음] 배포, 주문 취소 도구, 판매자 기능, 프런트엔드 화면, 쇼핑몰 코드 수정
- [보류] 글자 단위 스트리밍
  빠진 결정: Baldur `wrap`이 스트리밍을 보호하지 않음. LangChain 채팅 모델과 `protect()`를 붙이는 방법은 실험 전
  고치면 얻는 것 / 두면 생기는 일: 답이 빨리 보이기 시작함 / 답이 다 만들어진 뒤 한 번에 옴(단계 표시는 있음)
- [보류] 고객이 쇼핑몰 화면과 에이전트에서 동시에 반품을 신청하는 중복
  빠진 결정: 쇼핑몰 쪽 제약 추가(쇼핑몰 동결이라 이 저장소가 정할 수 없음)
  고치면 얻는 것 / 두면 생기는 일: 반품 1건 보장이 쇼핑몰 전체로 넓어짐 / 드물게 반품 2건(구현 순서 1의 실측으로 실제 발생 여부 확인)
- [보류] Baldur가 오류의 원래 원인(`__cause__`)까지 보고 SDK를 알아보게 하기
  빠진 결정: Baldur 쪽 변경과 릴리스(별도 저장소의 작업)
  고치면 얻는 것 / 두면 생기는 일: LangChain 채팅 모델에 `protect()`만 붙여도 429 대응 / D4 방식으로 충분
- [하지 않음] 배송지, 받는 사람 정보 안내(D17, 개인정보를 Gemini에 보내지 않음)
- [닫힘] 쇼핑몰이 반품 기한 7일을 배송 완료일이 아니라 주문 생성일(`order.created_at`)로 셈. 쇼핑몰 코드 읽기로만 찾음, `docs/shop-findings.md`에 기록
