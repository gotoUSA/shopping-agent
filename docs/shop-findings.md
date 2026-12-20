# 쇼핑몰에서 찾은 결함

쇼핑몰 저장소(`Desktop/python/CRUD/myproject`)는 고치지 않고 여기에 기록만 합니다(`process.md` 8절). 쇼핑몰 README나 면접 문서에 옮길지는 사용자가 정합니다.

| # | 찾은 날 | 내용 | 근거 | 관측 여부 |
|---|---|---|---|---|
| F1 | 2026-12-20 | 같은 주문의 반품 중복 검사가 "처리 중 반품이 있나" 조회뿐이고, 락이나 DB 유니크 제약이 없어 동시에 온 두 신청이 둘 다 통과할 수 있음 | `shopping/services/return_service.py` `validate_order_for_return`, `shopping/models/return_request.py` `Return.Meta`(인덱스만 있음) | 코드 읽기만. 001 구현 순서 1에서 실측 예정 |
| F2 | 2026-12-20 | 반품 기한 "배송 완료 후 7일"을 배송 완료일이 아니라 주문 생성일(`order.created_at`)로 셈 | `shopping/services/return_service.py` `validate_order_for_return`의 `days_passed` | 코드 읽기만 |
