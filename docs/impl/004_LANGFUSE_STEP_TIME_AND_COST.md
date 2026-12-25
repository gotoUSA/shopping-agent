# 004: Langfuse로 단계별 시간과 토큰 비용 보기

> 목표: 답이 느릴 때 어느 단계가 느린지, 상담 한 건에 토큰 비용이 얼마인지 운영자가 화면에서 안다.

## 보장 문장

고객 질문 하나가 끝나면 운영자가 Langfuse 화면에서 그 질문이 거친 단계(Gemini 호출, 도구)마다 걸린 시간과 토큰 수, 비용을 본다. 질문과 답의 내용, 주문 내용, 계좌번호, 로그인 토큰은 Langfuse로 가지 않고, Langfuse가 멈춰도 상담은 그대로 답한다.

약속하지 않는 것: 답을 빠르게 만드는 것(재 본 뒤 따로), 답의 품질 채점, 기록이 하나도 빠지지 않는 것.

## 문제

계기: 관측. 2026-12-25에 로컬 데모에서 주문 상태를 묻는 질문 하나에 답까지 10.0초가 걸렸다. 도구를 부르기까지 1.9초였고, 나머지 8.1초가 쇼핑몰 조회와 두 번째 Gemini 호출 중 어디서 걸렸는지 알 수 없었다.

같은 질문을 Gemini에 직접 한 번씩 보낸 결과(2026-12-26, 무료 등급, 도구 선언 포함, google-genai 동기 클라이언트, Baldur 없이):

| 시각 | 모델 | 시간 | 입력 | 출력 | 생각 |
|---|---|---|---|---|---|
| 00:15 | gemini-3.6-flash | 30.5초 | 1,094 | 19 | 51 |
| 00:15 | gemini-3.5-flash-lite | 4.4초 | 1,094 | 19 | 없음 |
| 00:16 | gemini-3.6-flash | 29.7초 | 1,094 | 19 | 66 |
| 00:16 | gemini-3.5-flash-lite | 3.0초 | 1,094 | 19 | 없음 |

토큰 수는 네 번 모두 응답의 `usage_metadata`에 왔다. 두 번의 간격이 1분뿐이라 시간은 참고값이다. 30초가 답을 만든 시간인지, SDK 안에서 다시 시도한 시간인지는 모른다.

## 빈칸

| # | 빈칸 | 위치 | 영향 | 관련된 기존 것 |
|---|---|---|---|---|
| G1 | 서버가 단계별 시간을 남기지 않음 | `app/agent/graph.py`, `app/agent/runner.py` | 느린 단계를 알 수 없음(구조, 관측) | `evals/run.py`의 `llm_calls`는 평가 때만 모델 호출 시간을 남김 |
| G2 | Gemini가 준 토큰 수를 버림 | `app/agent/llm.py` `to_ai_message` | 비용을 알 수 없음(구조) | LangChain `AIMessage.usage_metadata` 칸이 있음 |
| G3 | LangChain 콜백으로 연결하면 Gemini 호출이 안 잡힘 | `GeminiChat`은 google-genai를 Baldur `wrap`으로 부름(001 D4) | 가장 중요한 단계가 빠짐(구조) | - |
| G4 | 예외가 나면 SDK가 예외 메시지와 스택을 기록에 붙임. `interrupt`도 예외라 반품 제안이 통째로 들어감 | Langfuse `start_as_current_observation` | 상품 이름과 반품 내용이 외부로 나감(치명, langfuse 5.3.0으로 가짜 쇼핑몰에서 돌려 확인) | - |
| G5 | 콜백 연결은 메시지와 도구 결과를 기본으로 보냄 | Langfuse LangChain 연결 | 고객 질문과 주문 내용이 외부로 나감(치명) | 001 D17의 허용 목록 |
| G6 | 429를 기다린 시간과 대체 모델로 넘어간 것이 모델 호출 하나에 섞임 | `baldur.llm.wrap` 안 | 기다린 것을 Gemini가 느린 것으로 잘못 읽음(구조) | `evals/run.py` `counting_http_options`의 httpx 훅 |
| G7 | 토큰 칸이 겹치면 비용이 두 번 계산됨 | Langfuse는 칸마다 겹치지 않는 수를 요구함([문서](https://langfuse.com/docs/observability/features/token-and-cost-tracking)) | 비용이 틀림(구조) | Gemini의 입력 수는 캐시된 수를 포함함 |
| G8 | Langfuse가 응답하지 않을 때 상담과 서버 종료가 기다릴 수 있음 | - | 상담이 늦어짐(치명) | SDK는 뒤쪽 스레드에서 묶어 보냄 |
| G9 | 평가와 테스트가 키가 있는 PC에서 돌면 기록이 섞여 나감 | `evals/run.py`가 `Settings.from_env()`를 씀 | 실제 상담 기록과 구별이 안 됨(구조) | - |

## 결정

- D1 (G1, G3, G5): Langfuse SDK를 직접 불러 기록한다. LangChain 콜백은 쓰지 않는다. [전략, 원칙 P1] 콜백은 내용을 보내는 것이 기본이라 빼는 목록이 필요하고, Gemini 호출은 어차피 안 잡힌다.
- D2 (G4, G5): 기록하는 코드는 `app/tracing.py` 하나에 두고, 이 모듈의 함수는 내용을 받는 인자를 두지 않는다. 보내는 것은 허용 목록이다: 단계 이름, 도구 이름, 모델 이름, 시작과 끝 시각, 토큰 수, HTTP 상태 코드, 성공/실패와 오류 클래스 이름, 대화 번호(`thread_id`), 서버 판(`AGENT_VERSION`). 고객 번호, 주문 번호, 도구 인자와 결과는 보내지 않는다. [전략, 원칙 P1] 001 D17과 같은 방식.
- D3 (G4): 예외를 자동으로 붙이는 `start_as_current_observation`을 쓰지 않는다. `start_observation`으로 열고 `finally`에서 닫는다. `interrupt`로 멈춘 도구는 실패가 아니라 `waiting`으로 적는다. [전략, 원칙 P1] 같은 흐름을 두 방식으로 돌려, 앞의 것은 상품 이름이 나가고 뒤의 것은 나가지 않는 것을 확인했다(2026-12-26).
- D4 (G1): 붙이는 곳은 셋이다. `TurnRunner.run`(질문 하나 = trace 하나), `graph.py`의 `agent` 노드(모델 호출), `ToolNode`의 `awrap_tool_call`(도구마다). [전술] 도구 다섯 개를 고치지 않아도 되고, 가짜 모델을 쓰는 테스트에서도 같은 길을 지난다. 다시 시도와 반품 확인은 따로 trace가 되고, 이름(`question`, `retry`, `confirmation`)과 대화 번호로 묶어 본다.
- D5 (G2, G7): `to_ai_message`가 토큰 수를 `AIMessage.usage_metadata`에 담는다. Langfuse에는 겹치지 않게 나눠 보낸다: `input` = 입력 - 캐시, `input_cached_tokens`, `output` = 답, `output_reasoning_tokens` = 생각. [전술] 비용은 Langfuse의 모델 가격표로 계산된다. 두 모델 모두 [가격표](https://github.com/langfuse/langfuse/blob/main/worker/src/constants/default-model-prices.json)에 있다(2026-12-26). 화면의 비용은 유료 단가로 계산한 값이고, 무료 등급에서 실제로 낸 돈이 아니다.
- D6 (G6): Gemini로 나간 HTTP 요청마다 모델 호출 아래에 하위 단계를 만들고 모델과 상태 코드를 적는다. 요청 사이의 빈 시간이 Baldur가 기다린 시간이다. 방법은 평가에서 이미 쓰는 httpx 훅이다. [전술] Baldur를 고치지 않아도 된다. 모델 이름은 실제로 답한 모델(`model_version`)을 적는다.
- D7 (G8): 전송은 SDK의 뒤쪽 스레드에 맡기고, 상담 코드는 전송을 기다리지 않는다. 기록하는 코드의 오류는 `tracing.py`가 잡아 로그 한 줄로 끝낸다. 서버를 내릴 때는 상담을 모두 멈춘 뒤 별도 스레드에서 `shutdown`을 부르고, `timeout`은 3초로 둔다. [전략, 원칙 P2] 응답 없는 주소로 상담 50건을 기록해도 부른 쪽은 0.017초였고, 종료는 `timeout`만큼(2초로 두었을 때 2.0초) 걸렸다.
- D8 (G9): 켜는 조건은 `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL`이 모두 있는 것이다. 하나라도 없으면 Langfuse를 만들지 않는다. 키는 `Settings`에 담지 않고(SDK가 환경변수에서 읽음) 켜졌는지만 담는다. 평가 실행기는 항상 끈다. [전술] `GEMINI_API_KEY`와 같은 방식이다. 주소를 요구하는 이유: 비우면 SDK가 유럽 서버로 보낸다.
- D9 (G5): 전용 `TracerProvider`를 만들어 Langfuse에 넘긴다. [전술] 전역 것을 쓰면 다른 라이브러리의 기록이 함께 나갈 수 있다. OpenTelemetry SDK가 있어도 Baldur의 기본 설정은 OpenTelemetry를 켜지 않는다(`baldur.init()` 뒤 전역 provider가 그대로인 것을 확인).
- D10: Langfuse 무료 클라우드의 일본 지역을 쓴다. [전략, 사용자 결정 2026-12-26] 직접 띄우려면 PostgreSQL, Redis, ClickHouse, S3 호환 저장소가 필요하다.
- D11: `langfuse>=5.3,<6`을 기본 의존성에 넣는다. [전술] 선택 의존성으로 나누면 설치 상태마다 다른 길이 생긴다. 지금 환경에 충돌 없이 설치된다(`pip install --dry-run`).

## 대상 파일

| 파일 | 변경 |
|---|---|
| `app/tracing.py` | (new) Langfuse를 부르는 유일한 곳. 꺼져 있으면 아무것도 하지 않음 |
| `app/settings.py` | 켜졌는지 여부 |
| `app/main.py` | 만들기와 종료 |
| `app/agent/runner.py` | 질문 하나의 기록 |
| `app/agent/graph.py` | 모델 호출과 도구의 기록 |
| `app/agent/llm.py` | 토큰 수 담기, HTTP 요청 훅 |
| `evals/run.py` | 항상 끄기 |
| `pyproject.toml` | `langfuse` |
| `tests/integration/fake_gemini.py` | 응답에 `usageMetadata` |
| `tests/unit/test_tracing.py`, `tests/integration/test_tracing.py` | (new) |
| `README.md` | 켜는 법, 보내는 것과 보내지 않는 것, 잰 결과 |

## 성공 기준

- [ ] 가짜 모델과 가짜 쇼핑몰로 질문 하나를 처리하면 trace 하나에 모델 호출과 도구가 부른 순서대로 있고, 각각 시작과 끝 시각이 있다 (covers D1, D4)
  Verify: `.venv/Scripts/python -m pytest tests/integration/test_tracing.py -k steps` → 통과
- [ ] 반품 신청까지 끝낸 흐름에서 내보낸 기록 전체(속성, 이벤트, 상태 설명)에 질문과 답의 글, 상품 이름, 주문 번호, 계좌번호, 예금주, 주소, 전화번호, 로그인 토큰이 없고, 허용 목록에 없는 속성 이름이 하나도 없다. 쇼핑몰 오류와 처리하지 못한 예외가 난 흐름도 같다 (covers D2, D3, D9)
  Verify: `.venv/Scripts/python -m pytest tests/integration/test_tracing.py -k content` → 통과
- [ ] 가짜 Gemini가 캐시와 생각 토큰을 섞어 답하면 네 칸의 합이 `total_token_count`와 같다 (covers D5)
  Verify: `.venv/Scripts/python -m pytest tests/unit/test_tracing.py -k tokens` → 통과
- [ ] 가짜 Gemini가 주 모델에 429, 대체 모델에 200으로 답하면 모델 호출 하나 아래에 HTTP 단계 둘(429, 200)이 있고, 모델 이름은 대체 모델이다 (covers D6)
  Verify: `.venv/Scripts/python -m pytest tests/integration/test_tracing.py -k fallback` → 통과
- [ ] Langfuse 주소가 응답하지 않아도, 기록하는 코드가 예외를 내도 고객은 같은 답을 받고, 서버 종료는 5초 안에 끝난다(가짜 모델) (covers D7)
  Verify: `.venv/Scripts/python -m pytest tests/integration/test_tracing.py -k unavailable` → 통과
- [ ] 환경변수 셋 중 하나라도 없으면 Langfuse 클라이언트가 만들어지지 않고, 셋이 다 있어도 평가 실행기는 아무것도 보내지 않는다. 키 값은 `repr(Settings)`에 없다 (covers D8)
  Verify: `.venv/Scripts/python -m pytest tests/unit/test_tracing.py -k enabled` → 통과
- [x] 기존 테스트와 가짜 평가가 그대로 통과한다 (covers D11)
  Verify: `.venv/Scripts/python -m pytest -m "not requires_shop and not gemini"`, `.venv/Scripts/python -m evals.run --llm fake` → 실패 0
- [ ] 실제 Gemini, 로컬 쇼핑몰, 실제 Langfuse로 주문 상태 질문 하나를 보내면 화면에 단계별 시간, 토큰 수, 비용이 보이고, 내용은 보이지 않는다 (covers D5, D10)
  Verify: `[직접: Langfuse 화면에서 trace 하나를 열어 단계, 시간, 토큰, 비용을 보고 Input과 Output이 빈 것을 확인]`
- [ ] 같은 질문을 다른 시각에 두 번, 한 번에 5회씩 보내 단계별 시간의 중앙값과 범위를 모델 이름, 조건과 함께 README에 적는다 (covers D4, D6)
  Verify: README의 표와 Langfuse의 trace 10개가 일치

Not behavior: 없음

## 구현 순서

1. `app/tracing.py`와 설정, 켜는 조건: 보통
2. 토큰 수 담기와 HTTP 훅: 쉬움
3. 세 곳에 붙이기: 보통, 1과 2 다음
4. 내용이 나가지 않는 테스트와 멈췄을 때 테스트: 보통, 3 다음
5. 실제로 돌려 재고 README에 적기: 쉬움, 4가 통과하고 Langfuse 키가 준비된 다음

## 위험

| 위험 | 심각도 | 줄이는 방법 |
|---|---|---|
| 나중에 누가 기록에 내용을 더함 | 높음 | 허용 목록에 없는 속성 이름이 나오면 실패하는 테스트 |
| SDK 판이 바뀌어 속성을 스스로 더함 | 중간 | 같은 테스트가 잡음. 주 판을 `<6`으로 고정 |
| 무료 한도(월 5만 단위)를 넘음 | 낮음 | 평가에서는 끔. 상담 한 건은 보통 열 단위 안쪽으로 예상(5단계에서 확인) |
| Langfuse 가격표가 실제 단가와 다름 | 낮음 | README에 잰 날짜와 단가를 같이 적음 |

## 범위 밖

- [하지 않음] MCP, Langfuse를 직접 띄우기, 쇼핑몰 코드 수정
- [보류] 느린 단계 줄이기
  빠진 결정: 재기 전에는 어느 단계인지 모름
  고치면 얻는 것 / 두면 생기는 일: 답이 빨라짐 / 느린 이유만 알고 그대로임
- [보류] EC2 배포본에서 켜기
  빠진 결정: 키를 Parameter Store와 `deploy/compose.yml`에 더할지
  고치면 얻는 것 / 두면 생기는 일: 서버의 상담도 보임 / 로컬에서만 보임
- [보류] 평가 실행의 토큰 비용 남기기
  빠진 결정: Langfuse로 보낼지, 평가 결과 파일에 적을지
  고치면 얻는 것 / 두면 생기는 일: 프롬프트를 바꿀 때 비용도 비교함 / 답이 맞는지만 비교함
- [보류] 그래프 밖의 시간(고객 확인을 위한 쇼핑몰 호출, 반품 신청 POST)
  빠진 결정: 질문의 trace에 넣을지 따로 둘지
  고치면 얻는 것 / 두면 생기는 일: 고객이 기다린 시간 전체와 맞음 / 화면의 합이 고객이 기다린 시간보다 조금 짧음

## 테스트 평가

아직 쓰지 않았다. 새 테스트가 Langfuse를 켤 때는 `Settings(langfuse_enabled=True)`와 환경변수 셋을 직접 넣고, 공개 키는 테스트마다 다르게 한다. SDK가 공개 키마다 클라이언트를 하나만 만들어 두 번째 앱이 이미 닫힌 것을 받기 때문이다.

### 단위

| 대상 | 기법 | 종류 |
|---|---|---|
| `llm.to_usage_metadata`와 `tracing.usage_details`를 이어서: 캐시와 생각이 섞임, 없음, 도구 입력 토큰 있음. 네 칸의 합 = `total_token_count` | 동등 분할, 예외와 가장자리(빈 값) | 동작 확인 |
| `Settings.from_env`: 셋 다 있음, 하나씩 없음, 하나씩 빈 글자. `repr`에 키가 없음 | 동등 분할 | 동작 확인 |
| `Tracer.create(False, ...)`: Langfuse를 만들지 않음. 평가 실행기(`run_scenario`, `run_rate_limit`)는 셋이 다 있어도 끔 | 의존 호출 | 동작 확인 |
| `runner.turn_name`: 질문, 다시 시도, 확인 | 동등 분할 | 동작 확인 |
| `llm.with_tracing_hooks`: 부른 쪽이 넣은 훅이 남음(평가의 429 기록이 이것을 씀) | 부작용 | 동작 확인 |

### 통합

- 필요: 예
- 이유: 기록이 `TurnRunner` → LangGraph 노드 → `GeminiChat` → Baldur → httpx 훅으로 이어지고, 부모를 찾는 것이 asyncio 문맥이라 함수 하나로는 확인할 수 없다. 멈춤(`interrupt`)과 재개도 거친다.
- 인프라: 없음. 실제 Langfuse SDK가 이 PC에 띄운 수신 서버로 보내고, 테스트가 받은 OTLP를 풀어 본다. Gemini와 쇼핑몰은 가짜다.
- `steps`: 순서, 부모, 시작과 끝 시각. 다시 시도와 확인은 따로 trace이고 대화 번호가 같음.
- `content`: 반품 신청까지, 쇼핑몰 오류, 처리하지 못한 예외, 없는 도구 이름, 잘못된 도구 인자. 받은 바이트 전체에서 글, 상품 이름, 주문 번호, 계좌, 토큰을 찾고, 속성 이름을 허용 목록과 비교한다. 주문 번호는 짧은 숫자라 시각이나 토큰 수와 겹칠 수 있으니, 겹치지 않는 번호를 쓴다.
- `fallback`: 429 → 대체 모델 200. Gemini가 답하지 않으면(시간 초과) 그 요청이 실제로 걸린 시간만큼만 기록됨.
- `unavailable`: 받기만 하고 답하지 않는 서버. 전송이 진행 중일 때 서버를 내려도 5초 안에 끝남. SDK의 만들기, 시작, 갱신, 닫기, 종료가 각각 예외를 내도 답이 같음.

### 일부러 깨뜨려 볼 곳

| 약속 | 깨뜨릴 코드 | 실패해야 할 테스트 |
|---|---|---|
| 절대: 내용은 나가지 않는다 | `_running`에서 클래스 이름 대신 `str(exc)` | `content`의 예외 흐름 |
| 절대: 같은 약속, 반품 제안 | `_running`의 `except GraphInterrupt`를 지우고 `str(exc)` | `content`의 반품 흐름 |
| 절대: 같은 약속, Gemini가 지어낸 도구 이름 | `_traced_tool`에서 `request.tool_call["name"]`을 씀 | `content`의 없는 도구 |
| 절대: 허용 목록에 없는 속성은 없다 | `_open`에 `input=` 하나를 더함 | `content`의 속성 이름 |
| 절대: 다른 라이브러리의 기록은 나가지 않는다 | `Tracer.create`에서 `tracer_provider`를 뺌 | `content`에서 전역 provider로 만든 기록 |
| 절대: 토큰을 두 번 세지 않는다 | `usage_details`에서 `- cached` 삭제 | `tokens` |
| 자동: 기다린 시간과 Gemini의 시간이 나뉜다 | `on_transport_event`에서 시각을 남기지 않음 | `fallback`의 시간 초과 |
| 자동: 기록이 실패해도 상담은 답한다 | `_never_raises`가 예외를 그대로 냄 | `unavailable`의 SDK 예외 |
| 자동: 서버 종료가 Langfuse를 오래 기다리지 않는다 | `close`에서 `client.shutdown()`을 바로 부름 | `unavailable`의 종료 시간 |
| 자동: 키가 없으면 보내지 않는다 | `all`을 `any`로 | `enabled` |
| 절대: 평가는 보내지 않는다 | `evals/run.py`의 `langfuse_enabled=False` 삭제 | `enabled`의 평가 |

## 구현 기록

2026-12-26. 구현 순서 1~3을 했다. 4는 `/test`, 5(실제 Gemini와 Langfuse로 재기)는 그다음이다. 성공 기준은 기존 테스트와 가짜 평가만 체크했다(267개 통과, `TEST_REDIS_URL`이 필요한 1개는 건너뜀). 나머지는 확인할 테스트가 아직 없다.

손으로 돌려 본 것. 실제 Langfuse SDK 5.3.0이 이 PC의 수신 서버로 보냈고, 모델과 쇼핑몰은 가짜다. 실제 Langfuse와 Gemini로는 돌리지 않았다.

- 반품 신청까지, 없는 도구, 잘못된 인자, 처리하지 못한 예외를 한 대화에서 돌렸다. 받은 바이트에 질문과 답의 글, 상품 이름, 계좌, 예금주, 토큰이 0건이다. 속성 이름은 `session.id`와 `langfuse.`의 `internal.is_app_root`, `release`, `observation.type`, `observation.level`, `observation.status_message`, `observation.model.name`, `observation.usage_details`, `observation.metadata.model`, `observation.metadata.http_status`뿐이다.
- 429 뒤 대체 모델: HTTP 단계 둘(429, 200), 모델 이름은 대체 모델, 토큰 94 + 1000 + 19 + 51 = 1164.
- Gemini가 0.5초 제한을 세 번 넘긴 경우: 요청 셋이 0.51~0.52초씩, 전체는 5.2초로 기록됐다. 나머지가 Baldur가 기다린 시간이다.
- 답하지 않는 Langfuse: 상담 10건이 0.15초, 전송이 진행 중일 때 종료 4.0초.
- SDK의 만들기, 시작, 갱신, 닫기, 종료가 예외를 내도 고객이 받은 답은 같았다.

문서에 없던 것:

- D8: 테스트도 키를 지우고 시작한다(`tests/conftest.py`). 서버를 따로 띄우는 테스트가 PC의 키를 물려받아 실제 Langfuse로 보낼 수 있었다.
- D4: 도구가 쇼핑몰 오류를 받아 글로 돌려준 것은 실패로 표시하지 않는다. 구별하려면 도구 결과를 읽어야 한다.
- 꺼져 있으면 `langfuse`를 불러오지 않는다(불러오는 데 0.4초).
- 가짜 Gemini가 실제처럼 `modelVersion`과 `usageMetadata`를 보낸다.

## 벗어남

| # | 문서 문장(위치) | 코드가 대신 하는 것 | 이유(근거 파일:줄) | 승인 |
|---|---|---|---|---|
| 1 | "`timeout`은 3초로 둔다"(D7) | `timeout`은 3초 그대로이고, 종료를 기다리는 시간을 4초로 따로 제한한다. 넘으면 남은 기록을 버린다 | 전송이 진행 중이면 `shutdown`의 `flush`가 그 전송을 먼저 기다린 뒤 다시 보내므로 3초를 넘는다(`opentelemetry/sdk/_shared_internal/__init__.py`의 `_export`). 성공 기준은 5초다 | 사용자, 2026-12-26 |
| 2 | "방법은 평가에서 이미 쓰는 httpx 훅이다"(D6) | 훅에 더해 httpx의 `trace` 확장으로 실패한 시각을 받는다 | 응답 훅은 응답이 와야 불린다. 시간 초과한 요청이 모델 호출 끝까지 늘어나 Baldur가 기다린 시간을 가린다(`app/tracing.py`의 `_HttpRequest`) | 사용자, 2026-12-26 |
| 3 | "도구 이름"을 보낸다(D2) | 등록된 도구의 이름만 보내고, 없는 도구는 `unknown_tool`로 적는다 | 이름은 Gemini가 쓴 글이라 내용이 섞일 수 있다(`app/agent/graph.py`의 `_traced_tool`) | 사용자, 2026-12-26 |
