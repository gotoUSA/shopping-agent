# 쇼핑몰에서 찾은 결함

쇼핑몰 저장소(`Desktop/python/CRUD/myproject`)는 고치지 않고 여기에 기록만 합니다(`process.md` 8절). 쇼핑몰 README나 다른 문서에 옮길지는 사용자가 정합니다.

| # | 찾은 날 | 내용 | 근거 | 관측 여부 |
|---|---|---|---|---|
| F1 | 2026-12-20 | 같은 주문의 반품 중복 검사가 "처리 중 반품이 있나" 조회뿐이고, 락이나 DB 유니크 제약이 없어 동시에 온 두 신청이 둘 다 통과할 수 있음 | `shopping/services/return_service.py` `validate_order_for_return`, `shopping/models/return_request.py` `Return.Meta`(인덱스만 있음) | 2026-12-20 실측: 같은 주문 동시 2건을 10번 보내 반품은 매번 1건. 다만 막은 것은 중복 검사가 아니라 F3의 반품 번호 충돌(둘째가 500). 순서대로 두 번이면 둘째가 400 `이미 처리 중인 교환/환불이 있습니다.` (`probes/results/shop_duplicate_return_n2_run1.json`, `_run2.json`) |
| F2 | 2026-12-20 | 반품 기한 "배송 완료 후 7일"을 배송 완료일이 아니라 주문 생성일(`order.created_at`)로 셈 | `shopping/services/return_service.py` `validate_order_for_return`의 `days_passed` | 코드 읽기만 |
| F3 | 2026-12-20 | 반품 번호(`RET`+날짜+일련번호)를 "오늘 마지막 반품" 행에 `select_for_update`를 걸고 정하지만, 먼저 끝난 트랜잭션이 넣은 새 행은 기다리던 쪽 조회에 보이지 않아 같은 번호를 만든다. 그래서 서로 다른 주문의 반품도 동시에 오면 한쪽이 유니크 위반 500(IntegrityError, 트랜잭션은 롤백되어 반품은 안 생김) | `shopping/services/return_service.py` `generate_return_number`, `Return.return_number`(unique) | 2026-12-20 실측: 다른 주문 동시 2건 3번 중 3번 한쪽 500(`probes/results/shop_return_number_collision_run1.json`). 같은 주문 동시 2건 10번도 모두 한쪽 500. 개발 서버(runserver, 스레드) 기준, gunicorn으로는 안 돌림. 돈과 보안 문제 아님(롤백) |
| F4 | 2026-12-20 | 한 반품 신청에 같은 주문 항목을 두 줄로 넣으면 수량 검사는 줄마다 통과하고, 반품 항목 저장에서 `unique_together`(반품, 주문 항목) 위반으로 500(IntegrityError). 400 안내가 아니라 서버 오류로 답함 | `shopping/services/return_service.py` `validate_return_items`(줄마다 검사), `shopping/models/return_request.py` `ReturnItem.Meta.unique_together` | 2026-12-20 실측 1회: 수량 1 주문에 수량 1 두 줄 → 500, 반품은 생기지 않음(롤백, `probes/results/shop_duplicate_item_return_run1.json`). 돈과 보안 문제 아님 |
| F5 | 2026-12-21 | 운영 서버로 쓰는 gunicorn이 운영 의존성에 없고 개발용 의존성에만 있어, 운영 의존성만 설치하면 웹 서버가 뜨지 않음 | `pyproject.toml` `[project.optional-dependencies]` | 2026-12-21 실측: 운영 의존성만 설치한 이미지에서 `gunicorn: not found`. 배포용 이미지(`deploy/shop.Dockerfile`)에서 따로 설치해 피함. 돈과 보안 문제 아님 |
| F6 | 2026-12-21 | 소셜 로그인 시험용 화면에 카카오 REST API 키가 값 그대로 적혀 있음. 저장소와 배포용 이미지에 들어감 | `shopping/templates/social_test.html` | 2026-12-21 실측: 배포용 쇼핑몰 이미지의 파일에서 쇼핑몰 `.env`의 값과 같은 문자열 1건. 키가 지금도 통하는지는 확인 안 함. 보안: 새로 발급할지는 사용자가 정함 |
| F7 | 2026-12-21 | Redis가 꺼지면 로그인한 고객의 API가 500으로 실패함. 운영 설정의 전역 요청 제한이 Redis 캐시를 쓰는데, 캐시 오류를 넘기는 설정이 없음. 이때도 `GET /health/`는 200 | `myproject/settings/production.py` `CACHES`, `DEFAULT_THROTTLE_CLASSES`(`IGNORE_EXCEPTIONS` 없음) | 2026-12-21 실측 1회: Redis 컨테이너를 멈춘 상태에서 `GET /api/users/profile/` 500, 상담 에이전트의 `/chat`은 503. 2026-12-22 실측 1회: Redis를 다시 켜고 0.4초 뒤 첫 상담 요청이 200. 돈과 보안 문제 아님 |
