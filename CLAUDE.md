# shopping-agent

쇼핑몰 고객 상담 에이전트 백엔드입니다. 고객이 "주문 어디까지 왔어요?", "이거 반품할게요"라고 물으면 에이전트가 쇼핑몰의 기존 API(주문 조회, 반품 조회와 신청)를 고객 권한으로 호출합니다. FastAPI + LangGraph, LLM은 Gemini.

## 답하는 방식

- 사용자에게는 한국어 존댓말(합니다체)로 답합니다. 결론과 사용자에게 미치는 영향을 첫 줄에 씁니다.
- 지어내지 않습니다. 기록이나 코드에 없는 것은 "기록 없음"이라고 씁니다. 라이브러리 기능은 공식 문서나 소스로 확인하고 출처를 적습니다.

## 파일 지도

| 용도 | 위치 |
|---|---|
| 작업 규칙(정본) | `docs/process.md` |
| 작업 명령 | `.claude/commands/` (`/draft`, `/execute`, `/test`, `/verify`, `/fix`) |
| 설계 문서 | `docs/impl/{번호}_{제목}.md` |
| 쇼핑몰에서 찾은 결함 | `docs/shop-findings.md` (기록만) |
| 반례 서브에이전트 | 사용자 수준 `refuter` (`~/.claude/agents/refuter.md`) |

## 작업 흐름

설계 결정이 있는 작업: `/draft` → `/execute` → `/test` → `/verify`. 결정이 없는 작은 변경: `/fix`. 어느 쪽인지는 `docs/process.md` 2절로 판별합니다.

## 쇼핑몰

- 저장소: `C:/Users/admin/Desktop/python/CRUD/myproject` (Django/DRF). 코드는 고치지 않습니다(`docs/process.md` 8절).
- API 목록과 12-19 전체 호출 결과: 쇼핑몰 API 전체 호출 기록(12-19, 이 저장소 밖 비공개 폴더의 `api-probe/EVIDENCE.md`, OpenAPI 스키마 `api-probe/schema.json`).
- 로컬 실행: 쇼핑몰 `.venv` + Docker DB, `DATABASE_HOST=localhost`.
