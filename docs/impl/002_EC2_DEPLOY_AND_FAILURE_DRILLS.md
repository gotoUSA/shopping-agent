# 002: EC2에 며칠 올려 보고 고장 내 보기

> 목표: 쇼핑몰과 상담 에이전트를 AWS EC2에 3일 올려, 배포와 되돌리기를 실제로 하고, 로컬에서 볼 수 없던 고장을 일부러 내서 결과를 기록한 뒤 전부 내린다.

## 보장 문장

명령 하나로 AWS에 쇼핑몰과 상담 에이전트를 HTTPS로 띄우고 지울 수 있고, push한 버전은 자동으로 올라가며, 잘못된 버전은 이전 버전으로 돌아가고, 아래 고장 실험마다 예상과 실제 결과가 숫자로 남는다. (2026-12-21 사용자 확인)

약속하지 않는 것: 계속 열려 있는 데모 링크, 실제 사용자가 있는 서비스 운영, 많은 요청을 견디는 구성, 실험에서 찾은 결함을 이 문서 안에서 모두 고치는 것.

## 문제

계기: 사용자가 정한 목표(2026-12-21). 001까지는 로컬에서만 돌렸다. Django와 DB와 워커를 서버에 직접 올려 본 적이 없고, 자동 배포와 되돌리기도 없다. 서버 재부팅, 배포 중 종료처럼 로컬에서 흉내만 낸 상황에서 "실패해도 주문과 작업이 남는다"를 확인하지 못했다.

사용자가 정한 조건(2026-12-21): 짧게 켜고 내린다. 그동안 해 볼 수 있는 것은 다 해 본다. 비용은 2만 원 이하. Baldur가 서버에서 제대로 동작하는지도 보고, 쇼핑몰에도 연결해 본다(쇼핑몰 동결의 예외, 범위는 D13).

## 빈칸

| # | 빈칸 | 위치 | 영향 | 관련된 기존 것 |
|---|---|---|---|---|
| G1 | 이미지와 서버 구성이 없음 | 저장소에 `Dockerfile` 없음. 쇼핑몰 `Dockerfile`은 개발용 의존성까지 설치해 2.03GB | 배포할 것이 없음(구조) | 2026-12-21 메모리 측정에 쓴 컨테이너 구성 |
| G2 | 자동 배포와 되돌리기가 없음 | `.github/workflows/ci.yml`은 테스트까지 | 새 버전을 손으로 올려야 하고, 잘못된 버전을 알아낼 방법이 없음(구조) | GitHub Actions |
| G3 | 서버가 정상인지 알려 주는 경로가 없음 | `app/main.py`(경로 3개뿐) | 되돌릴 기준이 없음(구조) | 쇼핑몰 `GET /health/` |
| G4 | 데모 화면은 시험 계정으로 로그인하고 누구에게나 열림 | `scripts/demo_web.py` | 인터넷에 그대로 두면 아무나 Gemini 한도를 씀(치명) | - |
| G5 | 쇼핑몰에 고치지 않기로 한 결함이 있음 | `docs/shop-findings.md`, 쇼핑몰 README | 쇼핑몰 API를 인터넷에 열면 드러남(치명, 보안) | - |
| G6 | 쇼핑몰 운영 설정은 HTTP 요청을 HTTPS로 돌려보냄 | 쇼핑몰 `production.py` `SECURE_SSL_REDIRECT` | 서버 안에서 HTTP로 부르는 에이전트가 실패(구조) | 환경변수로 끌 수 있음 |
| G7 | 워커가 통째로 죽으면 처리 중이던 작업이 최대 1시간 뒤에 다시 나올 수 있음 | 쇼핑몰 `myproject/celery.py` `visibility_timeout` 3600. 자식 프로세스만 죽으면 `task_reject_on_worker_lost`로 바로 돌아옴 | 재부팅이나 강제 종료 뒤 주문이 1시간 멈출 수 있음(구조, 코드만 읽음) | `acks_late=True` |
| G8 | Redis가 디스크에 저장하는 설정이 정해지지 않음 | `redis:7-alpine` 기본값 | 갑자기 꺼지면 대기 중인 Celery 작업과 Baldur DLQ가 사라질 수 있음(치명, 코드만 읽음) | - |
| G9 | 에이전트의 Baldur는 Redis 없이 메모리로 돎. 쇼핑몰은 Baldur를 쓰지 않음 | 에이전트 시작 로그 `storage: memory`. `wrap`은 DLQ를 쓰지 않음(baldur 1.18.0 `llm/_wrap.py` `dlq=False`) | 이 두 앱만 올려서는 DLQ, 워커 간 공유, 재부팅 뒤 보존을 확인할 수 없음(구조) | Baldur 저장소의 데모 스택은 관측 도구까지 8개라 이 서버에 무거움 |
| G10 | 내리는 것을 잊으면 요금이 계속 나감 | - | 비용(치명) | - |
| G11 | 토스가 느려지면 결제 승인 워커가 요청마다 20초씩 묶임 | 쇼핑몰 `shopping/constants.py` `TOSS_CONFIRM_TIMEOUT = (3, 20)`, `shopping/tasks/payment_tasks.py` `call_toss_confirm_api`(재시도 3번) | 장애가 길면 뒤에 온 결제가 모두 밀림(구조, 코드만 읽음) | 외부 호출 큐(`external_api`)는 따로 있어 다른 작업은 밀리지 않음 |

## 결정

서버와 비용

- D1 (G1): EC2 `t3.small`(2GB) 한 대, 서울 리전, 디스크 30GB. Terraform으로 만들고 지운다. [돈, 사용자 결정 2026-12-21] 서버 시간당 0.026달러, 공인 IP 0.005달러, 디스크 0.004달러로 3일이면 약 2.5달러(약 3,400원)다. 측정한 메모리(워커와 Beat까지 켠 부하 중 최대 857MiB)로 2GB면 된다.
- D2: CPU 크레딧은 `standard`로 둔다. [돈] T3는 기본이 `unlimited`라 평균 사용률이 기준을 넘으면 추가 요금이 나간다(EC2 문서). `standard`면 요금 대신 느려진다.
- D3 (G10): 켠 지 4일이 지나면 서버가 스스로 종료되고 삭제된다(정해진 시각의 systemd 타이머와 `instance_initiated_shutdown_behavior = terminate`). AWS 예산 알림을 5달러와 10달러에 건다. 끝나면 `terraform destroy`를 하고 남은 자원이 0개인지 확인한다. [돈]

구성과 보안

- D4 (G1, G6): Docker Compose로 Caddy, 데모 화면, 에이전트, 쇼핑몰 웹, Celery 워커, PostgreSQL, Redis를 띄운다. Beat는 띄우지 않는다. [전술] 워커 실험에 필요하다. Beat는 오래된 미결제 주문을 자동으로 취소해 실험 결과를 흐린다(2026-12-21 복사한 DB에서 131건). 쇼핑몰은 `DJANGO_ENV=production`, `SECURE_SSL_REDIRECT`만 끈다. 코드는 고치지 않는다(`process.md` 8절).
- D5 (G4, G5): 인터넷에는 80과 443만 연다. 데모 화면은 Caddy의 기본 인증(아이디와 비밀번호) 뒤에 두고, `/healthz`만 인증 없이 연다. 쇼핑몰, 에이전트, DB, Redis는 포트를 열지 않는다. [전략, P1] 여러 사람에게 나눠 줄 링크가 아니므로 방문자별 계정과 횟수 제한은 만들지 않는다.
- D6: SSH 포트를 열지 않는다. 서버에는 AWS Systems Manager(SSM)로 접속한다. [전략, P1] 열어 둘 포트와 관리할 SSH 키가 없다.
- D7: 비밀값은 SSM Parameter Store에 암호화해 두고, 서버의 IAM 역할로만 읽는다. Terraform 파일과 상태 파일, 이미지, GitHub에는 넣지 않는다. 모두 이번 배포용으로 새로 만든다. [전략, P1]

배포

- D8 (G2): push하면 GitHub Actions가 테스트 → 이미지 만들기(GHCR, 이름표는 커밋 SHA) → SSM으로 서버에 교체 명령 → `/healthz` 확인까지 한다. AWS 키는 GitHub에 저장하지 않고 OIDC로 그때만 쓸 수 있는 권한을 받는다. [전략, P1]
- D9 (G2, G3): 에이전트와 화면에 `GET /healthz`(버전 SHA, 에이전트와 쇼핑몰 확인, Gemini는 부르지 않음)를 둔다. 교체 뒤 60초 안에 정상이 아니면 서버가 이전 SHA로 되돌리고 Actions는 실패로 끝난다. [전술]
- D10 (G8): PostgreSQL은 하루 두 번 `pg_dump`해 S3에 올린다. Redis는 처음에 기본값으로 실험하고, 그다음 `appendonly yes`로 같은 실험을 다시 해 차이를 본다. [전술]

Baldur

- D11 (G9): 에이전트에는 `BALDUR_REDIS_URL`을 준다. DLQ와 워커 간 공유는 작은 확인용 앱(`deploy/baldur_check/`, PyPI의 baldur 1.18.0, 프로세스 2개, 외부 API 역할의 mock 서버)으로 본다. 확인용 앱은 해당 실험 때만 켠다. [전술, P3] Baldur를 고쳐서 올리지 않고 배포판 그대로 쓴다. 결함이 나오면 이 문서에는 재현 방법만 적고 Baldur 저장소에서 따로 다룬다.

실험

- D12 (G7): 실험은 아래 표대로 한다. 서버에 올리기 전에 예상 값을 커밋하고, 결과는 예상과 달라도 그대로 적는다. 로컬에서 먼저 한 번씩 해 보고 올린다. [전술, P3] 서버를 켜 두고 도구를 만들면 돈과 시간이 샌다.
- D13 (G11): 쇼핑몰의 토스 결제 승인 호출에 Baldur 서킷 브레이커를 붙인다. [전략, 사용자 결정 2026-12-21] 쇼핑몰 동결(`process.md` 8절)의 예외다. 동결 이유는 고치기 시작하면 끝이 없다는 것이라, 아래 범위를 넘으면 멈춘다.
  - 고치는 곳: `shopping/utils/toss_payment.py`의 `confirm_payment`가 토스에 보내는 부분 한 곳, Baldur를 켜는 설정, 의존성. 별도 브랜치에서 하고, 환경변수로 끄면 지금과 같은 동작이어야 한다.
  - 서킷 브레이커만 쓴다. 재시도와 DLQ는 켜지 않는다. 쇼핑몰은 Celery로 이미 재시도하고 끝내 실패하면 주문을 되돌리므로, DLQ가 나중에 다시 실행하면 되돌린 주문의 결제를 승인할 수 있다. Baldur 문서도 작업 큐가 재시도하는 함수에는 `replay`를 쓰지 말라고 한다(`protect_facade.py` `protected`의 `replay` 설명).
  - 카드 거절 같은 4xx는 장애로 세지 않는다. `protected`에는 오류 종류를 빼는 인자가 없으므로, 4xx는 예외가 아니라 값으로 돌려받아 바깥에서 기존 오류로 바꾼다. 네트워크 오류와 5xx만 실패로 센다.
  - 서킷이 열려 막힌 호출은 쇼핑몰이 아는 오류(`TossPaymentError`, `NETWORK_ERROR`)로 바꾼다. 바꾸지 않으면 `call_toss_confirm_api`의 `except`에 걸리지 않아 결제가 진행 중 상태로 남는다.
  - 다른 결함을 찾으면 `docs/shop-findings.md`에 기록만 한다. 기존 테스트가 깨지거나 B6의 비교가 나쁘면 합치지 않고 결과만 적는다.
- D14 (G1): 쇼핑몰 이미지는 PC에서 만들어 비공개 S3 버킷에 올리고, 서버가 처음 켜질 때 내려받아 쓴다. [사용자 결정 2026-12-22] DB 복사본도 같은 길로 가야 해서 새로 늘어나는 단계가 없다. GHCR로 올리면 새 토큰과 이미지 공개가 필요하고, 이 저장소의 Actions가 만들면 쇼핑몰 `main`을 먼저 push해야 한다. 올리는 버전은 F8 수정이 들어간 `2df075b7`이고, 웹과 두 워커가 같은 이미지로 함께 시작하므로 교체 순서 문제가 없다.
- D15: B6은 서버에서 하지 않는다. [사용자 결정 2026-12-22] 이유는 [서버 실험 예상](../drills/SERVER.md).

## 고장 실험

| # | 하는 일 | 재는 것 | 예상(코드와 로컬 기록 기준) |
|---|---|---|---|
| E1 | `/healthz`가 실패하는 버전을 push | 되돌아가는 데 걸린 시간, 그동안 실패한 요청 수 | 60~90초, 실패 요청 있음 |
| E2 | 정상 버전을 교체하는 동안 초당 5번 요청 | 실패한 요청 수 | 0이 아님(컨테이너 하나라 교체 때 끊김). 로컬 Kubernetes 기록은 7건 → 0건 |
| E3 | 주문 처리 중 워커의 자식 프로세스만 강제 종료 | 주문이 끝나기까지 시간, 재고가 두 번 빠지는지 | 바로 다시 실행, 재고 1번 |
| E4 | 주문 처리 중 워커 컨테이너를 강제 종료하고 다시 켬 | 같은 것 | 최대 1시간 멈춤(G7), 재고 1번 |
| E5 | Celery 작업이 쌓인 상태에서 서버를 갑자기 재시작(`sysrq`로 저장 없이. `shutdown`은 D3 때문에 서버가 삭제되므로 쓰지 않음) | 켠 뒤 남은 작업 수. Redis 기본값과 `appendonly yes` 각각 | 기본값은 일부 사라짐, `appendonly`는 1초분 이내 |
| E6 | 서버 재부팅 | 사람이 손대지 않고 `/healthz` 200까지 걸린 시간 | 3분 안 |
| E7 | DB를 지우고 S3의 덤프로 복구 | 걸린 시간, 잃은 주문 수 | 5분 안, 마지막 덤프 뒤의 주문을 잃음 |
| E8 | 메모리를 채움, 디스크를 채움 | 무엇이 먼저 죽는지, 알림이 오는지, 돌아오는지 | 모름 |
| E9 | 상품 목록에 동시 10개 요청 10분 | 처리량, p95, 병목, CPU 크레딧이 떨어진 뒤의 변화 | 로컬(CPU 2개 제한) 초당 127건보다 낮음 |
| E10 | 전부 지우고 처음부터 다시 세움 | 걸린 시간 | 15분 안 |

Baldur 실험

| # | 하는 일 | 재는 것 | 예상 |
|---|---|---|---|
| B1 | 서로 다른 고객 계정 12개가 동시에 상담(실제 Gemini, 실제 쇼핑몰). 조건은 표 아래 | 유실 수, 모델별 429 수, 가장 오래 기다린 시간 | 유실 0. 근거로 삼은 2026-12-20 로컬 기록(한 번, 유실 0)은 고객 한 명의 토큰으로 요청 12건을 보낸 것이고 가짜 쇼핑몰이었다. 고객 12명으로는 잰 적이 없다 |
| B2 | 확인용 앱의 외부 API를 5분 죽였다가 살림 | DLQ에 저장된 수 = 실패한 수인지, 재실행 뒤 유실 | 유실 0 |
| B3 | DLQ에 작업이 남은 상태에서 서버를 E5와 같은 방법으로 재시작. Redis 기본값과 `appendonly yes` 각각 | 켠 뒤 DLQ에 남은 수 | 기본값은 일부 사라짐(G8) |
| B4 | 외부 API가 죽어 있는 동안 확인용 앱을 새 버전으로 교체 | 교체 중 사라진 작업 수, 새 프로세스가 열린 서킷을 이어받는지 | 유실 0, 서킷은 열린 채 |
| B5 | (로컬, 요금 없음) 가짜 모델로 상담 5,000건을 이어서 보냄 | 1,000건마다 에이전트 메모리. 요청 수에 따라 계속 느는지 | 모름. 메모리는 켜 둔 시간이 아니라 처리한 요청 수에 따라 느므로 서버를 오래 켜 두지 않고 몰아서 본다 |
| B6 | 가짜 토스 서버가 5분 동안 25초 뒤에 답하게 하고 결제를 계속 보냄. 쇼핑몰의 Baldur를 끈 것과 켠 것을 같은 조건으로 비교 | 승인 워커가 묶인 시간, 장애와 상관없는 새 결제가 기다린 시간, 장애 뒤 진행 중으로 남은 결제 수, 되돌려진 결제 수 | 켜면 묶인 시간이 크게 줄고, 진행 중으로 남는 결제는 양쪽 모두 0. 장애가 재시도 3번보다 길면 되돌려지는 결제는 줄지 않음 |

B1의 조건(사용자 결정 2026-12-21):

- 쇼핑몰은 실제 쇼핑몰이다. `evals/run.py`의 `run_rate_limit`은 `FakeShop`과 토큰 하나(`make_token(1)`)로 고정돼 있어 그대로 쓰지 않는다.
- 서로 다른 계정 12개의 토큰을 쓴다.
- 쇼핑몰 운영 설정이 같은 주소의 로그인을 1분에 3번으로 막으므로 토큰 12개는 미리 받아 둔다. 토큰은 30분 뒤 만료되므로, 먼저 받은 토큰이 만료되기 전에 측정을 끝낸다.
- 유실 수, 모델별 429 수, 가장 오래 기다린 시간을 결과 파일로 남긴다.

B2와 B4는 로컬에서도 확인한 적이 있는 동작이다. 서버에서 새로 알게 되는 것은 B3(갑자기 꺼짐)이다. B5와 B6은 로컬에서 하고, B6은 서버에서 한 번 더 한다.

## 대상 파일

| 파일 | 변경 |
|---|---|
| `infra/*.tf`, `infra/user_data.sh.tftpl` | (new) EC2, 보안 그룹, IAM 역할과 OIDC, S3, 예산 알림, 배포용 SSM 문서, 첫 시작 스크립트 |
| `deploy/server/`, `deploy/remote_update.sh` | (new) 비밀값, 시드, 첫 시작, 덤프와 복구, 데모 비밀번호, Actions에서 서버 교체를 부르는 스크립트 |
| `Dockerfile`, `deploy/shop.Dockerfile` | (new) 에이전트와 쇼핑몰 이미지. 쇼핑몰 저장소에는 넣지 않음 |
| `deploy/compose.yml`, `deploy/Caddyfile`, `deploy/update.sh` | (new) 서버 구성, 교체와 되돌리기 |
| `deploy/baldur_check/` | (new) Baldur 확인용 앱, 외부 API와 토스 역할의 mock 서버 |
| 쇼핑몰 저장소 `shopping/utils/toss_payment.py`, 설정, 의존성, 테스트 | 별도 브랜치에서 D13 범위만 |
| `deploy/drills/` | (new) 실험 E1~E10, B1~B6을 돌리는 스크립트 |
| `app/main.py`, `scripts/demo_web.py` | `GET /healthz`, 주소를 환경변수로 |
| `.github/workflows/deploy.yml` | (new) 배포 |
| `docs/drills/` | (new) 실험별 예상, 결과, 원본 숫자 |
| `README.md` | 배포 구성 그림과 실험 결과 표 |

## 성공 기준

> 확인 2026-12-23 @ 8단계: 9/10 통과(건너뜀 1). 남은 것은 내린 지 이틀 뒤의 청구 화면이다. 로컬에서 본 것은 끝의 "구현 기록"에 적었고 체크하지 않았다.

`$HOST`는 배포한 주소다. "실제"는 EC2에서 확인한다는 뜻이다.

- [x] (실제) `terraform apply` 한 번으로 서버가 생기고, HTTPS로 열리며, HTTP는 HTTPS로 옮겨진다 (covers D1, D4)
  Verify: `curl -sI http://$HOST` → 308, `curl -s https://$HOST/healthz` → 200과 SHA
- [x] (실제) 밖에서 열린 포트는 80과 443뿐이고, 인증 없이는 데모 화면과 상담 API가 401이다 (covers D5, D6)
  Verify: 22, 5432, 6379, 8000, 8100 연결 → 모두 실패. `curl -s -o /dev/null -w '%{http_code}' https://$HOST/chat -X POST` → 401
- [x] 비밀값이 저장소, Terraform 상태 파일, 이미지, Actions 로그에 없다 (covers D7)
  Verify: 이번 배포용 비밀값 각각을 `git log -p`, `terraform.tfstate`, 이미지 파일, `gh run view --log`에서 검색 → 0건
- [x] (실제) push하면 사람이 서버에 들어가지 않아도 새 버전이 되고, GitHub에 저장된 AWS 키가 없다 (covers D8)
  Verify: `gh run watch` → 성공, `/healthz` → 새 SHA, `gh secret list` → AWS 키 없음
- [x] (실제) 잘못된 버전은 이전 버전으로 돌아가고 Actions가 실패로 끝난다 (covers D9)
  Verify: 실험 E1
- [x] (실제) S3의 덤프로 DB를 되살리고, Redis 두 설정의 차이가 숫자로 남는다 (covers D10)
  Verify: 실험 E5, E7, B3
- [x] (실제) 실험 E1~E10과 B1~B6의 예상이 결과보다 먼저 커밋되어 있고, 결과가 모두 적혀 있다. 못 한 실험은 이유를 적는다 (covers D11, D12) (서버의 B6은 D15에 따라 하지 않음)
  Verify: `git log --format='%h %ad' -- docs/drills/` → 예상 커밋이 결과 커밋보다 앞
- [x] 쇼핑몰의 Baldur를 끄면 결제 테스트가 지금과 똑같이 통과하고, 켜면 카드 거절 20번에도 서킷이 닫혀 있으며, 막힌 결제는 기존 재시도와 되돌리기를 거쳐 끝난다. 가짜 토스 서버로 확인한다 (covers D13) (통과했지만 B6의 비교가 나빠 쇼핑몰에 합치지 않았다)
  Verify: 쇼핑몰에서 결제 관련 테스트를 환경변수 끔과 켬으로 각각 실행 → 모두 통과, 실험 B6에서 진행 중으로 남은 결제 0
- [x] CPU 크레딧이 `standard`이고 예산 알림과 4일 자동 종료가 걸려 있다 (covers D2, D3)
  Verify: `aws ec2 describe-instance-credit-specifications` → standard, 서버에서 `systemctl list-timers` → 종료 시각. [직접: AWS 예산 화면]
- [ ] (실제) 내린 뒤 남은 자원이 0개이고, 이틀 뒤 청구 화면에서 새 요금이 없다 (covers D3) (건너뜀: 자원 0개는 2026-12-23에 확인. 청구 화면은 2026-12-25 뒤에 사용자가 본다)
  Verify: `terraform state list` → 빈 결과, 태그로 검색한 EC2, 디스크, IP, S3 → 0개. [직접: AWS 청구 화면]

Not behavior: 없음

## 구현 순서

돈이 들지 않는 준비(로컬)

1. 이미지, `compose.yml`, `/healthz`, 교체와 되돌리기 스크립트. 로컬에서 E1, E2, E6을 해 본다
2. 실험 스크립트와 Baldur 확인용 앱. 로컬에서 E3, E4, E5, B2~B5를 해 본다(1에 의존)
   - B1이 이 목록에 빠져 있었다. 로컬에서 먼저 한 번 재고 3단계로 간다(사용자 결정 2026-12-22, 2의 도구에 의존). 서버에서는 7에서 다시 잰다
3. 쇼핑몰에 Baldur 연결(D13)과 B6 비교. 별도 브랜치(2의 mock 서버에 의존)
4. Terraform과 배포 워크플로를 쓰고 문법까지 확인한다. 예상 값을 커밋한다(1에 의존)

AWS(이때부터 요금)

5. 가입, 2단계 인증, 예산 알림. 사용자가 직접(1~4가 끝난 뒤)
6. 1일차: 올리기, HTTPS, 자동 배포, E1, E2(5에 의존)
7. 2일차: E3~E8, B1~B4, B6(6에 의존)
8. 3일차: E9, E10, 기록 정리, `terraform destroy`(7에 의존)

1~4까지 해 보고 그만둘 수 있다. 그 경우 로컬 결과만 남는다.

## 위험

| 위험 | 심각도 | 줄이는 방법 |
|---|---|---|
| 내리는 것을 잊음 | 중간 | 4일 자동 종료, 예산 알림(D3). 자동 종료는 서버만 지우므로 S3와 IP는 `terraform destroy`로 지운다 |
| 실험 도구 준비가 길어져 면접 준비가 밀림 | 중간 | 면접 연습을 먼저 한다. 1~4단계를 나눠서 하고, 밀리면 멈춘다 |
| 쇼핑몰 수정이 번짐 | 중간 | D13의 범위 밖은 기록만 한다. 결제 코드라 끈 상태와 켠 상태의 테스트를 모두 통과해야 합친다 |
| E4가 실제로 1시간 걸림 | 낮음 | 기다리는 동안 다른 실험을 하지 않고 시간만 잰다. 로컬에서 먼저 재 본다 |
| 무료 주소의 인증서 발급이 안 됨 | 낮음 | 다시 세울 때마다 새로 발급하면 한도에 걸릴 수 있으므로, 연습 때는 Let's Encrypt 시험용 서버를 쓴다 |
| Gemini 무료 한도 | 낮음 | 상담 실험은 B1 하나로 줄인다 |

구현 때 확인할 것: Parameter Store와 SSM 접속의 요금, S3 요청 요금, 부가세. 공식 요금표로 확인하지 않았다.

## 범위 밖

- [하지 않음] 클라우드 Kubernetes(EKS), 로드밸런서, 서버 여러 대, 계속 열어 두는 데모 링크
- [하지 않음] 쇼핑몰의 다른 외부 호출(메일, 소셜 로그인, 토스 취소와 조회)에 Baldur 연결. 메일은 쇼핑몰에 다시 보내는 작업이 이미 있다
- [하지 않음] 실험에서 찾은 쇼핑몰 결함 수정. `docs/shop-findings.md`에 기록만 한다(`process.md` 8절)
- [보류] DB를 RDS로 옮겨 보기(`db.t4g.micro` 시간당 0.025달러)
  빠진 결정: 3일차에 시간이 남는지
  고치면 얻는 것 / 두면 생기는 일: 직접 운영과 관리형의 차이를 말할 수 있음 / E7의 직접 복구 기록만 남음

## 구현 기록

1단계(2026-12-21, 로컬). 결과는 [E1, E2, E6 로컬 실행](../drills/E1_E2_E6_local.md).

- D4의 Celery 워커는 두 개로 나눴다(일반, 외부 호출 전용). G11의 "다른 작업은 밀리지 않음"은 쇼핑몰의 원래 구성처럼 워커가 나뉘어 있을 때만 참이다. D1의 메모리 측정은 워커 하나와 Beat로 한 것이라 다르다. 지금 구성은 한가할 때 합계가 막 띄웠을 때 약 730MiB, 실험 뒤 약 840MiB이고, 부하 중에는 아직 재지 않았다.
- D11의 `BALDUR_REDIS_URL`은 넣지 않았다. 에이전트에 `redis` 패키지가 없어 주소만 주면 동작하지 않는다. 2단계에서 `baldur[redis]`와 함께 넣는다.
- 쇼핑몰의 운영 의존성에 gunicorn이 없어 이미지에서 따로 설치한다(`docs/shop-findings.md` F5).
- 화면과 에이전트는 이미지 하나를 같이 쓰고 함께 교체한다. `update.sh`는 두 컨테이너가 모두 새 버전이라고 답해야 정상으로 본다.
- `/verify`(2026-12-21)에서 `update.sh`를 네 곳 고쳤다. 60초를 넘겨 온 정상 응답은 세지 않는다. 기다리는 중에 멈추라는 신호(HUP, INT, TERM)를 받으면 이전 버전으로 되돌리고 끝난다. `.env`를 바꿔 쓸 때 만드는 복사본은 처음부터 주인만 읽을 수 있다. `.env`의 값에 따옴표가 있어도 읽는다. 강제 종료(KILL)는 막지 못한다. 그때 `.env`는 이전 버전을 가리키지만 새 버전이 떠 있을 수 있다.
- 로컬에서 본 것(2026-12-21, `https://localhost`): HTTP는 308로 옮겨지고, `/healthz`는 200과 SHA, 인증 없는 `/`와 `/chat`은 401, 호스트에 열린 포트는 80과 443뿐이다. `.env`의 비밀값과 데모 비밀번호는 git 기록과 두 이미지의 모든 층에서 0건이다. Beat 프로세스는 없고 워커 둘이 큐 여섯 개를 나눠 받는다.
- `/healthz`의 "쇼핑몰 확인"은 쇼핑몰의 `GET /health/`이고, 이것은 웹 프로세스가 답하는지만 본다. DB를 끄면 로그인은 500인데 `/healthz`는 200이다(로컬에서 확인). E7처럼 DB를 다루는 실험은 `/healthz`로 복구를 판단하지 않는다.
- 4단계에서 할 것(사용자 결정 2026-12-21): 데모 화면이 쓰는 시험 계정 `probe_buyer`의 비밀번호가 저장소와 에이전트 이미지에 있다(`probes/shop_duplicate_return.py`). 복사한 DB를 서버에 올리면 거기서도 통하므로 D7에 어긋난다. 서버에 올리기 전에 서버 DB의 비밀번호를 새로 바꾸고, 화면은 환경변수로 받는다.
- `update.sh`는 두 개가 동시에 실행되는 것을 막지 않는다. 4단계에서 배포 워크플로가 한 번에 하나만 돌게 한다.

2단계(2026-12-21~22, 로컬). E3, E4, E5, B2~B5를 모두 돌렸다. 방법과 예상, 결과는 [E3, E4, E5와 B2~B5 로컬 실행](../drills/E3_E4_E5_B2_B5_local.md).

- D11: `BALDUR_REDIS_URL`만 주면 서킷은 Redis로 가지만 캐시는 메모리에 남는다. `baldur.init()`을 부르지 않으면 환경변수를 다 읽지 않기 때문이다. 이때도 시작 로그의 `storage`는 `redis`라고 나온다(설정만 보고 쓴 값). 그래서 에이전트가 시작할 때 `baldur.init()`을 부르게 했다(사용자 결정 2026-12-21). 시작 로그는 `storage: redis`, `init_called: true`이고, Redis 2번 DB에 키가 생긴 것도 확인했다.
- `baldur.init()`의 대가(로컬에서 한 번씩 잼): 한가할 때 컨테이너 메모리가 98MiB에서 130MiB로 늘었다. Baldur 관리 화면이 컨테이너 안쪽 주소(127.0.0.1:9090)에 켜지고 밖으로는 열리지 않는다.
- Redis가 꺼져 있어도 에이전트는 뜬다. 다만 시작이 약 10초 걸리고(켜져 있으면 약 3초), 첫 모델 호출이 약 8초 늦다. 그 뒤 호출은 평소와 같다(가짜 Gemini).
- 그래도 Redis가 꺼지면 상담은 되지 않는다. 쇼핑몰의 로그인한 고객 API가 500이 되어 에이전트가 503으로 답한다(`docs/shop-findings.md` F7). 이때 `/healthz`는 200이다. DB뿐 아니라 Redis를 다루는 실험도 `/healthz`로 복구를 판단하지 않는다.
- 첫 모델 호출 때 Redis가 답하지 않으면 429 대기 공유는 에이전트를 다시 켤 때까지 메모리에 남는다(Baldur 소스만 읽음, 재현 안 함).
- Redis 번호: 쇼핑몰 0과 1, 에이전트 2, 확인용 앱 3, B5의 에이전트 4.
- D10: 데이터가 있는 Redis를 `appendonly yes`로 바꿔 다시 켜면 빈 채로 뜬다(redis 7.4.9에서 확인, 키 1개가 0개). 서버에서 설정을 바꿀 때는 켜 둔 채 `CONFIG SET appendonly yes`로 바꾸거나 빈 Redis에서 시작한다. `CONFIG SET`은 아직 해 보지 않았다. 실험은 매번 빈 디스크에서 시작한다.
- G7과 G8에 빠진 것: 쇼핑몰은 Beat로 5분 넘게 처리되지 않은 주문을 다시 보내고 30분이 지나면 실패로 닫는다(`shopping/tasks/order_tasks.py` `republish_stalled_orders`, 코드만 읽음). 1시간 멈춤과 사라진 작업의 주문이 그대로 남는 것은 Beat를 띄우지 않는 이 구성(D4)의 결과다.
- G7: 워커를 통째로 죽이자 처리 중이던 주문이 3,628초 뒤에 끝났다. kombu가 약 100초마다 찾으므로 최대 1시간이 아니라 1시간에 100초쯤 더한 시간까지 멈출 수 있다. 재고는 한 번만 빠졌다.
- G8, D10: 갑자기 끊는 흉내에서 Redis 기본값은 마지막 저장 뒤의 작업을 모두 잃었고(E5 81건과 80건, B3 78건과 73건), `appendonly yes`는 끊기 전 1초 안의 7~20건만 잃었다.
- `agent_memory.py`(B5)는 처음에 가짜 Gemini를 PC에서 띄웠는데, Docker Desktop에서는 도중에 요청이 도착하지 않아 끝까지 돌지 못했다. 그래서 가짜 Gemini를 에이전트 옆의 컨테이너(`fake_gemini_server.py`)로 띄우게 고쳤다.
- `/verify`(2026-12-22)에서 프로세스끼리 무엇을 함께 쓰는지 쟀다(로컬, 한 번씩).
  - 429 대기는 함께 쓴다. 에이전트 프로세스 두 개를 같은 Redis에 붙이고 가짜 Gemini가 한쪽에 12초 기다리라고 답하게 하자, 다른 쪽도 그 시각까지 요청을 보내지 않았다. Redis 번호를 다르게 주면 기다리지 않고 바로 보냈다.
  - 서킷은 떠 있는 프로세스끼리 바로 함께 쓰지 않는다. 확인용 앱의 프로세스 하나가 5번 실패해 서킷을 연 뒤 26초 동안 다른 프로세스는 닫힌 채였고, 자기도 5번 실패한 뒤에 열렸다. Baldur는 메모리의 상태로 판단하고, Redis의 상태는 새로 뜨는 프로세스가 이어받는다(B4). 에이전트는 프로세스가 하나라 지금 구성에는 영향이 없다. 프로세스를 늘리면 장애 때 죽은 API를 부르는 횟수가 프로세스 수만큼 는다.
  - Redis가 꺼진 동안 503이던 상담은 Redis를 다시 켜고 0.4초 뒤 첫 요청부터 됐다. 에이전트가 Redis 없이 시작한 경우다(가짜 Gemini).
- `/verify`의 반례 찾기에서 실험 도구를 고쳤다(E3의 시간 기준, B2와 B4에서 두 번 도착한 작업과 답을 받지 못한 작업을 세는 방법, 정리하다 실패해도 서버 구성으로 되돌리기).

B1 로컬 측정(2026-12-22, 3단계 전). 방법과 예상은 [B1 로컬 실행](../drills/B1_local.md).

- D12는 모든 실험을 로컬에서 먼저 해 본다고 정했는데 구현 순서의 로컬 단계(1~4)에 B1이 없었다. 2단계 뒤, 3단계 앞에 넣었다.
- 스크립트는 `deploy/drills/chats.py`다. 가짜 Gemini로 확인하고 예상을 커밋한 뒤 실제 Gemini로 한 번 돌렸다.
- 결과: 12명 모두 답을 받았고 유실 0. 429는 주 모델 gemini-3.5-flash-lite 7번, 보조 gemini-3.6-flash 0번(부르지 않음). 가장 오래 기다린 시간은 100.1초다. 6명은 분당 한도를 두 번 기다렸다.
- 두 번 기다린 이유를 보려고 한 번 더 쟀다. 12명 모두 답, 유실 0, 429 1번, 가장 긴 대기 60.4초다. Gemini가 알려 주는 시간은 다음 정각 분까지이고, 다시 걸리는 것은 매번 생기지 않는다. 첫 측정에서 다시 걸린 이유는 모른다.

3단계(2026-12-22, 로컬). 방법과 예상, 결과는 [B6 로컬 실행](../drills/B6_local.md). 토스는 모두 가짜다.

- 쇼핑몰 브랜치 `feat/toss-confirm-circuit-breaker`(`c81351c9`)에 D13을 구현했다. B6의 비교가 나빠 `main`에 합치지 않았다. 환경변수는 `TOSS_CONFIRM_CIRCUIT_BREAKER_ENABLED`이고 기본은 꺼짐이다. 끄면 Baldur를 불러오지도 않는다.
- B6: 켜면 워커가 묶인 시간은 585.7초에서 280.9초로 줄었지만, 되돌려진 결제가 90건 중 0건에서 60건으로 늘었다. 그중 12건은 가짜 토스가 승인한 결제다. 진행 중으로 남은 결제는 양쪽 모두 0이다.
- D13의 "막힌 호출은 `NETWORK_ERROR`로 바꾼다"의 결과다. 막힌 호출은 바로 실패해 재시도 3번을 장애보다 먼저 다 쓰고, 쇼핑몰은 토스에 조회하지 않고 주문을 되돌린다. 고치려면 `shopping/tasks/payment_tasks.py`를 바꿔야 해서 D13의 범위를 넘는다. 1차에서는 고치지 않았다. 조회 없이 되돌리는 것 자체는 끈 채로도 재현된 원래 결함이다(`docs/shop-findings.md` F8).
- 그 뒤 사용자가 범위를 넓혀 F8을 고쳤다(`9978b7b9`, 벗어남 7). 재시도를 다 쓰면 30초 뒤 별도 작업(`settle_unanswered_confirm`)이 토스에 조회해 완료나 되돌리기로 끝낸다. 조회가 끝내 실패하면 진행 중으로 두고 알린다. 승인 작업 안에서 조회하지 않는 이유: 승인 호출이 20초를 쓰면 작업 시간 제한 25초를 넘긴다.
- B6 2차(F8을 고친 뒤): 켠 쪽의 "승인됐는데 되돌려진 결제"가 12건에서 0건이 됐다. 되돌려진 결제는 끔 0건, 켬 47건이라 서킷은 여전히 합치지 않는다.
- 사용자 결정(2026-12-22)으로 서킷은 빼고 F8 수정만 쇼핑몰 `main`에 합쳤다(`2df075b7`, push 전). CI가 돌리는 테스트 2,339개와, CI에서 빠진 결제 파일 2개의 27개가 통과했다. CI에서 빠진 결제 동시성 테스트 21개 중 포인트 적립 2개는 전체를 함께 돌리면 실패하는데, 고치기 전 `main`에서도 같은 조건에서 같은 2개가 실패한다(그 파일만 돌리면 양쪽 모두 통과). 원인은 찾지 않았다.
- D13의 "4xx는 값으로 돌려받는다"만으로는 429가 장애로 세진다. Baldur는 돌려받은 값에 상태 코드가 있으면 읽어서 429를 실패로 센다(baldur 1.18.0 `services/circuit_breaker/policy.py` `_on_success`, 실제로 돌려 429 5번에 열리는 것을 확인). 응답을 튜플에 넣어 넘기는 방법으로 막았다.
- 서킷 상태는 `BALDUR_REDIS_URL`이 없으면 쇼핑몰의 `REDIS_URL`로 간다(Baldur가 이 이름도 읽음). B6에서는 6번을 따로 줬다.
- 서킷은 프로세스마다 따로 열린다(2단계에서 본 것과 같음). 워커 프로세스 2개가 각각 5번씩 실패해야 해서 열리기까지 약 105초 걸렸다.
- 켠 워커 프로세스는 첫 승인 호출이 약 1초 늦다(Baldur를 불러오고 준비하는 시간, 짧은 실행에서 한 번 봄).

4단계(2026-12-22, AWS에는 아무것도 만들지 않음). 서버 실험의 예상은 [서버 실험](../drills/SERVER.md)에 커밋했다.

흐름: PC에서 `deploy/server/secrets.sh put`(비밀값을 Parameter Store에)과 `prepare_seed.sh`(쇼핑몰 이미지와 DB 덤프) → `terraform apply` → 서버가 `user_data`로 Docker를 설치하고 `bootstrap.sh`가 비밀값, 이미지, DB, 컨테이너, 덤프 타이머를 차례로 준비한다. 그 뒤 push는 `deploy.yml`이 처리한다.

확인한 것과 방법:

- 문법: `terraform fmt -check`, `validate`(1.17.3, AWS provider 6.75.0), `actionlint` 1.7.12, `shellcheck`. 모두 컨테이너로 돌렸다. `plan`과 `apply`는 하지 않았다.
- 첫 시작 전체: systemd를 켠 Amazon Linux 2023 컨테이너에서 `user_data`를 끝까지 돌렸다. S3와 Parameter Store는 가짜(moto), GHCR은 로컬 레지스트리다. 앱 컨테이너는 PC의 Docker에 띄웠다. 3분 51초 뒤 `/healthz` 200, 4일 뒤로 잡힌 삭제 타이머와 하루 두 번 덤프 타이머, 인증 없는 `/chat` 401을 확인했다. 아래 반례로 스크립트를 고친 뒤에는 복구, 교체, 비밀값 부분만 다시 돌렸고 첫 시작 전체는 다시 돌리지 않았다.
- D9: 정상 버전 교체 7초. 깨진 버전은 69초 뒤 이전 버전으로 돌아가고 종료 코드 1.
- D10: 덤프 → DB 볼륨 삭제 → 복구가 19초. 덤프 뒤에 만든 주문 3건만 잃었다. 고친 `restore.sh`는 실제 PostgreSQL에서 잘린 덤프를 주면 기존 DB와 화면을 그대로 둔다.
- D7: 복구한 DB에서 `probe_buyer`는 새 비밀번호로만 로그인된다(예전 비밀번호는 400). 로컬 스택의 비밀번호도 새로 바꿨다.

정하고 알게 된 것:

- OIDC: 이 저장소는 2026-07-15 뒤에 만들어져 GitHub 토큰의 `sub`에 변하지 않는 ID가 들어간다(`repo:소유자@ID/저장소@ID:ref:...`, [GitHub 문서](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws)). 예전 모양으로 역할을 만들면 배포가 권한 오류로 실패한다. 값은 API로 읽어 `terraform.tfvars`에 넣는다.
- D8: GitHub의 역할은 셸이 아니라 "이 이름표로 교체"라는 SSM 문서 하나만 부를 수 있다. 역할 이름(ARN)에는 계정 번호가 들어 있어 변수가 아니라 GitHub secret에 둔다. AWS 키는 아니다.
- D8: AWS를 준비하기 전에는 저장소 변수 `DEPLOY_ENABLED`가 없어 `deploy` 작업을 건너뛴다. 테스트와 이미지 올리기는 돈다. `ci.yml`은 push 때 혼자 돌지 않고 `deploy.yml`의 첫 작업으로 돈다.
- GHCR 패키지는 처음에 비공개다([GitHub 문서](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)). 서버는 로그인 없이 받으므로 첫 push 뒤에 한 번 공개로 바꿔야 한다. 바꾸지 않으면 첫 시작이 실패한다.
- 배포는 이미지만 바꾼다. `compose.yml`이나 서버 스크립트가 바뀐 커밋은 서버의 `/opt/shopping-agent`에서 따로 받아야 한다.
- 주소는 `<IP>.sslip.io`다(가입 필요 없음). Public Suffix List에 없어서 Let's Encrypt의 "도메인마다 7일에 50장"([문서](https://letsencrypt.org/docs/rate-limits/))을 다른 사용자와 나눠 쓴다. 발급이 막히면 `site_address`에 다른 이름을 준다. "위험" 표의 시험용 인증서 서버는 넣지 않았다. 세울 때마다 IP와 이름이 달라져 같은 이름의 한도에는 걸리지 않는다.
- 고정 IP는 서버가 켜진 뒤에 붙고 그때 연결이 끊기므로, 첫 시작은 고정 IP가 붙을 때까지 기다린 뒤에 내려받는다.
- 컨테이너는 서버의 AWS 권한을 얻지 못하게 했다(IMDSv2, hop 1).
- 예산: 새 계정의 크레딧을 빼고 센다. 넣으면 쓴 돈이 0으로 보여 알림이 오지 않는다.
- D2: T3는 처음 켤 때 크레딧이 없다([문서](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html)). 막 세운 서버는 CPU 0.4개로 돈다. E9의 "크레딧이 떨어진 뒤"는 10분 부하로는 볼 수 없어 막 세운 서버에서 잰다.
- 비밀값은 Terraform 밖에 있으므로 `terraform destroy` 뒤에 `secrets.sh delete`로 지운다.
- 저장소에 비밀번호가 있는 시험 계정은 둘이 더 있다(`probe_buyer2`, `eval_customer`). 서버에서는 로그인할 수 없게 막는다.
- 요금("위험" 절의 확인할 것): Parameter Store 표준 매개변수와 EC2에 대한 Session Manager, Run Command는 추가 요금이 없다([요금표](https://aws.amazon.com/systems-manager/pricing/)). 동작이 없는 예산도 무료다([요금표](https://aws.amazon.com/aws-cost-management/aws-budgets/pricing/)). S3의 서울 요금과 부가세는 확인하지 못했다.

반례 찾기(주장 10개): 5개에서 반례가 나왔다. 다음은 모두 고쳤다.

| 반례 | 고친 것 |
|---|---|
| 복구 도중의 빈 DB가 가장 새 덤프가 됨. 끝이 잘린 덤프는 목록만 읽으면 정상으로 보여, 복구하면 기존 DB를 잃음 | 새 DB에 먼저 되살리고 비밀번호까지 바꾼 뒤 이름을 바꾼다 |
| 손으로 돌린 `update.sh`와 배포가 겹치면 서로 되돌림 | 잠금을 SSM 문서에서 `update.sh` 안으로 옮김 |
| SSM의 600초 제한에 걸려 강제 종료되면 되돌리지 못함 | 1,800초로 늘림. 그보다 오래 걸리면 여전히 되돌리지 못한다 |
| 손으로 복구한 뒤 `bootstrap.sh`를 다시 돌리면 시드가 덮어씀 | 복구가 끝나는 순간 표시를 남긴다 |
| 빈 볼륨에서 PostgreSQL의 임시 서버를 준비된 것으로 봄 | 상태 확인을 TCP로 한다(재현 안 함) |
| 비밀번호를 Parameter Store에서 바꾸고 복구하면 예전 값이 쓰임 | 복구할 때 비밀값을 다시 읽는다 |
| 배포 역할이 SSM 출력 파일을 덤프 자리에 쓸 수 있음 | `.dump`로 끝나는 것만 고른다 |

서버용 실험 도구(E5, B3, E8, E9)를 만들었다(사용자 결정 2026-12-22). 방법과 로컬에서 확인한 범위는 [서버 실험](../drills/SERVER.md)의 "도구". 서버를 다치게 하는 두 가지(전원 끊기, 끝까지 채우기)는 서버가 아니면 시작하지 않는다. E9가 남은 크레딧을 읽을 수 있게 서버 역할에 `cloudwatch:GetMetricStatistics`를 더했다.

확인 안 함(AWS나 GitHub가 있어야 함): `terraform plan`과 `apply`, IAM 정책이 충분하고 과하지 않은지, OIDC 로그인, SSM 명령, GHCR 올리기와 받기, 인증서 발급, 고정 IP로 자기 자신에게 접속, 4일 뒤 삭제, 예산 메일, 실제 EC2의 부팅.

5단계(2026-12-22, 사용자가 직접). 가입, 카드, 2단계 인증, 월 지출 한도 20달러를 마쳤다. 서버는 아직 없다.

- 계정은 [새 가입 방식](https://docs.aws.amazon.com/accounts/latest/reference/sign-up-for-aws.html)으로 만들어졌다. 루트 사용자가 없고, 2단계 인증과 지출 한도는 `settings.aws.com`에 있다. 무료 플랜 대상이 아니라 크레딧은 0이다.
- D1: [리전](https://docs.aws.amazon.com/accounts/latest/reference/project-regions.md)은 시드니로 정해져 있다(화면에서 확인). 서울을 쓰려면 다시 가입하거나, 되돌릴 수 없고 지출 한도도 사라지는 [고급 기능](https://docs.aws.amazon.com/accounts/latest/reference/activate-advanced-features.md)을 켜야 한다. Terraform, `deploy.yml`, `secrets.sh`의 리전을 바꿨다.
- 요금(AWS 공개 가격 파일, 시드니): `t3.small` 시간당 0.0264달러, 공인 IP 시간당 0.005달러, gp3 GB당 월 0.096달러, S3 GB당 월 0.025달러. 서버까지 합쳐 3일이면 약 2.5달러로 서울과 같다. 부가세는 확인하지 못했다.
- D3: [지출 한도](https://docs.aws.amazon.com/accounts/latest/reference/create-spend-limit.html)에 닿으면 AWS가 프로젝트의 자원을 멈춘다. 20달러는 고를 수 있는 가장 작은 값이고 비용 조건 2만 원보다 조금 크다. 5달러와 10달러 알림은 그대로 Terraform이 만든다.
- 6단계에서 먼저 확인할 것: [지원 서비스 목록](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.md)에 EC2, S3, IAM, Systems Manager, Budgets는 있지만 GitHub OIDC 공급자, 고정 IP, 직접 만든 SSM 문서는 따로 적혀 있지 않다. Terraform은 기본 VPC가 있다고 보고 쓰였는데 이 계정에 있는지도 모른다.

6단계(2026-12-22, EC2). 서버를 올리고 자동 배포, E1, E2를 했다. 결과는 [서버 실험](../drills/SERVER.md)의 "1일차".

- 계정에서 먼저 확인한 것: 기본 VPC와 서브넷 3개가 있다. 지원 목록에 없던 GitHub OIDC 공급자, 고정 IP, 직접 만든 SSM 문서도 모두 만들어졌다. `aws login`으로 받은 임시 자격 증명을 Terraform이 그대로 쓴다.
- D1, D4: 자원 20개가 오류 없이 만들어졌다. OIDC 공급자와 SSM 문서는 되는지 보려고 먼저 만들었으므로 `apply`는 두 번이었다. 처음부터 한 번에 만드는 것은 E10에서 본다.
- D5, D6: HTTP는 308, 인증 없는 `/`와 `/chat`은 401이다. 밖에서 22, 5432, 6379, 8000, 8100, 8200은 연결되지 않는다.
- D2, D3: 크레딧은 `standard`, 종료하면 삭제, 삭제 타이머는 처음 켠 때부터 4일 뒤다. 예산 알림 5달러와 10달러는 API로 확인했다. 실제로 메일이 오는지와 4일 뒤 삭제되는지는 확인하지 않았다.
- D7: 이번 비밀값 6개와 데모 화면의 비밀번호를 값으로 검색해 git 기록, Terraform 상태 파일, 공개 이미지(파일 14,505개와 빌드 기록), Actions 로그에서 0건이었다.
- D8: GitHub secret에는 역할 이름 하나뿐이다. 이미지 패키지는 처음부터 로그인 없이 받을 수 있어 공개로 바꾸는 작업이 필요 없었다.
- 첫 이미지 올리기가 `denied`로 한 번 실패했다. 권한과 로그인은 정상이었고 같은 커밋으로 다시 돌리자 성공했다. 원인은 모른다.
- `secrets.sh put`은 환경변수 `GEMINI_API_KEY`가 있으면 묻지 않고 그 값을 쓴다. 평소 쓰는 키가 들어가 지우고 새 키로 다시 넣었다. 새 키를 넣으려면 `GEMINI_API_KEY= deploy/server/secrets.sh put`으로 부른다.
- 실제 Gemini로 상담 한 번("최근 주문 어디까지 왔어요?")이 3.2초 만에 답했다.

7단계(2026-12-22, EC2). 서버에서 E3~E8, B1~B4를 했다. 결과는 [서버 실험](../drills/SERVER.md)의 "2일차".

- D10: 전원을 실제로 끊어도 PostgreSQL의 주문은 사라지지 않았다(4번). Redis의 작업은 기본값이면 마지막 저장 뒤의 것이 모두(63건씩), `appendonly yes`면 끊기 전 1초 안의 1~18건이 사라졌다. 이 결과로 서버의 Redis를 `appendonly yes`로 바꿨다(사용자 결정 2026-12-22). 데이터가 있는 Redis라 켜 둔 채 `CONFIG SET appendonly yes`를 먼저 한 뒤 컨테이너를 새 설정으로 바꿨고, 로컬과 서버 모두 키가 하나도 사라지지 않았다.
- D10: DB 볼륨을 지우고 S3의 덤프로 34초 만에 로그인까지 돌아왔다. 덤프 뒤의 주문 3건만 잃었다.
- D4, G7: 죽은 워커가 잡고 있던 주문은 Beat 없이 3,603초 멈춘다. 쇼핑몰의 재발행 작업만 2분마다 부르면 375초다.
- D9: 디스크가 차서 주문이 막힌 동안에도 `/healthz`는 200이었다. 교체를 판단하는 데는 쓸 수 있지만 고장을 알아채는 데는 부족하다.
- 사용자가 더한 실험: Baldur의 Slack 알림(서킷이 열릴 때와 닫힐 때)이 실제 Slack까지 간다. 서버 자체의 고장 알림은 없다.
- 도구: `chats.py`가 서버의 `.env`(따옴표가 있고 모델 이름이 없음)를 읽지 못할 것이어서 고쳤다. 밖에서 시간을 재는 `from_pc.py`, E7의 `lose_database.sh`, `slack_alert.py`, `kill_worker.py --republish`를 더했다. 이 도구들의 자동 테스트는 없다.

8단계(2026-12-23, EC2). E9와 E10을 했다. 결과는 [서버 실험](../drills/SERVER.md)의 "3일차".

- D2: CPU 크레딧이 있으면 초당 69.4건, 없으면 12.7건이다. `standard`라 요금 대신 느려지는 것을 확인했다. 요청은 실패하지 않았다.
- D1: 전부 지우고 다시 세우는 데 8분 4초 걸렸다. 자원 29개를 `apply` 한 번으로 만들었다. 비밀값은 Terraform 밖에 있어 남아 있던 것을 새 서버가 그대로 읽었다.
- D3: 2026-12-23 01:17 UTC에 `terraform destroy`로 29개를, `secrets.sh delete`로 비밀값 8개를 지웠다. 서버, 디스크, 스냅샷, IP, S3, IAM 역할, OIDC 공급자, SSM 문서, 예산을 직접 조회해 남은 것이 0개다. 태그 검색은 지운 직후라 삭제된 자원의 이름을 아직 돌려줬다. 4일 뒤의 자동 삭제는 그 전에 내려서 확인하지 못했다.

## 테스트 평가

1단계 코드만 다룬다. 2026-12-21에 테스트를 썼다. 2단계는 이 절 끝에 있다.

### 단위
| 대상 | 기법 | 종류 | 테스트 |
|---|---|---|---|
| `ShopClient.is_up`: 200, 503, 301, 연결 실패, 시간 초과. 토큰을 보내지 않고 짧은 시간만 기다림 | 동등 분할, 의존 호출 | 동작 확인 | `tests/unit/test_healthz.py` |
| 에이전트 `GET /healthz`: 쇼핑몰이 답할 때 200, 아닐 때 503. 토큰 없이 되고, 모델을 한 번도 부르지 않음 | 동등 분할, 부작용 | 동작 확인 | 같음 |
| 화면 `GET /healthz`: 에이전트 정상, 503, 연결 실패, JSON이 아닌 500. 쇼핑몰에 로그인하지 않음 | 동등 분할, 부작용 | 동작 확인 | 같음 |
| 기다리는 시간의 순서: 쇼핑몰 3초 < 화면 5초 < `update.sh` 8초 | 경계 | 사양 값 확인 | 같음 |
| `Settings.version`과 `AGENT_VERSION` | 사양 값 | 사양 값 확인 | `tests/unit/test_settings.py`의 기존 테스트에 더함 |

### 통합
- 필요: 예
- 이유: `update.sh`가 Docker, `.env`, `/healthz`를 함께 바꾸고 읽으며 교체 → 정상 또는 되돌리기로 상태가 바뀐다.
- 인프라: 없음. `tests/integration/test_update_script.py`가 스크립트를 그대로 실행하고 `docker`, `curl`, `sleep`만 가짜 셸 함수로 바꾼다. 60초도 가짜 시간으로 흘린다. 가짜 `curl`의 답은 화면 코드의 `/healthz`가 실제로 만든 응답이다. 실제 컨테이너로는 E1, E2에서 돌렸다.
- 확인하는 것: 종료 코드 0, 1, 2와 그때 실행 중인 버전, `.env`에서 바뀌는 것이 이름표뿐인지, 시간 제한, 두 컨테이너 중 하나만 옛 버전인 경우, 이미지를 못 받거나 컨테이너가 못 뜨는 경우, 인증서 확인을 `localhost`에서만 건너뛰는지. `/verify`에서 더함: 제한 시간 뒤에 온 응답, 기다리는 중의 종료 신호, 비밀값 복사본의 권한(윈도우에서는 건너뜀, 리눅스 컨테이너와 CI에서 돎), 따옴표가 있는 `.env` 값.

### 일부러 깨뜨려 본 결과
| 약속 | 깨뜨린 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 자동: 60초 안에 정상이 아니면 되돌린다 | `update.sh`의 `run_version "$previous"` 삭제 | `..._goes_back_after_60_seconds` 등 6개 | 예 |
| 자동: 같은 약속의 시간 | 60초를 90초로 | `..._goes_back_after_60_seconds`, `..._slow_start_counts_only_within_the_limit` | 예 |
| 지킴: 정상이 확인된 버전만 `.env`에 남는다 | `.env` 쓰기를 `wait_healthy` 앞으로 옮김 | `..._goes_back_after_60_seconds`, `..._exits_2_and_keeps_the_old_tag` | 예 |
| 자동: 이전 버전이 아직 답하고 있으면 정상으로 보지 않는다 | `version`, `agent_version` 비교를 하나씩 삭제 | `..._one_container_still_answering_with_the_old_version_is_not_healthy`의 해당 경우 | 예 |
| 절대: `/healthz`는 Gemini를 부르지 않는다 | 에이전트 `healthz`에 모델 호출 추가 | `test_agent_healthz_follows_the_shop_without_a_token_or_a_model_call` | 예 |
| 보안: 실제 주소의 인증서는 항상 확인한다 | 항상 `-k` | `test_update_certificate_is_checked_except_on_localhost` | 예 |
| 쇼핑몰이 200이 아니면 정상이 아니다 | `is_up`이 500 미만을 모두 인정 | `test_is_up_only_a_200_from_the_shops_health_path_counts` | 예 |
| 에이전트가 비정상이면 화면도 비정상 | 화면 `healthz`가 에이전트의 상태 코드를 무시 | `test_page_healthz_reports_both_versions_and_who_is_down` | 예 |

`/verify`에서 더한 테스트는 고치기 전의 `update.sh`로 돌려 실패하는지 확인했다(리눅스 컨테이너, 4개 실패).

| 약속 | 고치기 전 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 자동: 60초 안에 정상이 아니면 되돌린다 | 59초에 보낸 요청의 답을 67초까지 기다림 | `..._answer_that_arrives_after_the_limit_does_not_count` | 아니오(`/verify`에서 더함) |
| 자동: 같은 약속, 도중에 멈춘 경우 | 신호를 받으면 나쁜 버전을 둔 채 끝남 | `..._stopped_while_waiting_goes_back` | 아니오(같음) |
| 보안: 비밀값 복사본은 주인만 읽는다 | 만든 뒤에 `chmod 600`(그 사이 644) | `..._copy_of_the_secrets_is_never_readable_by_others` | 아니오(같음) |
| `.env`를 compose와 같게 읽는다 | 따옴표를 주소에 넣음 | `..._certificate_is_checked_except_on_localhost`의 따옴표 경우 | 아니오(같음) |

테스트하지 않은 것: `compose.yml`, `Caddyfile`, 두 Dockerfile과 `build.sh`는 실제로 띄워 확인했고 자동 테스트는 없다. `deploy/drills/`는 실험 도구라 테스트를 쓰지 않았다.

### 2단계

2026-12-22에 테스트를 썼다.

| 대상 | 기법 | 종류 | 테스트 |
|---|---|---|---|
| 에이전트 시작: 실제 모델을 쓸 때만 `baldur.init()`을 모델을 만들기 전에 한 번 부름. 테스트용 모델을 주면 부르지 않음 | 의존 호출, 순서 | 동작 확인 | `tests/unit/test_startup.py` |
| `deploy/compose.yml`: 에이전트의 `BALDUR_REDIS_URL`이 쇼핑몰의 0번, 1번과 겹치지 않음 | 사양 값 | 사양 값 확인 | `tests/unit/test_compose_redis.py` |

- 통합: `tests/integration/test_baldur_redis.py`. 에이전트를 별도 프로세스로 띄운다(`agent_process.py`). google-genai와 Baldur, Redis는 실제이고 Gemini와 쇼핑몰은 가짜다. 실제 Gemini로는 돌리지 않았다.
  - 한 프로세스에서 주 모델이 500으로 5번 이어서 실패해 서킷이 열리면, 그 프로세스를 죽이고 새로 띄운 프로세스는 주 모델이 살아났어도 부르지 않고 보조 모델로 답한다. 프로세스마다 작업 폴더가 달라 상태가 넘어갈 길은 Redis뿐이다. 500을 쓰는 이유: Baldur는 503도 429처럼 기다리므로, 503이면 서킷이 아니라 대기 때문에 부르지 않은 것일 수 있다.
  - `BALDUR_REDIS_URL`에 아무것도 없을 때 떠서, 주문을 조회하고 답한다.
- Redis가 필요한 테스트는 `requires_redis` 마커를 붙이고 `TEST_REDIS_URL`이 없으면 건너뛴다. 기본 주소는 두지 않는다(PC의 6379는 다른 프로젝트의 Redis일 수 있다). 주소가 있는데 Redis가 답하지 않으면 건너뛰지 않고 실패한다.
- CI에 Redis를 더했다(`redis:7-alpine`). 없으면 서킷을 이어받는 테스트가 CI에서 항상 건너뛰어져 `baldur[redis]`가 빠져도 알 수 없다. push 전이라 GitHub Actions에서는 아직 돌지 않았고, 리눅스 컨테이너(`python:3.12-slim`)에서 새 테스트 5개가 통과했다.
- 테스트하지 않은 것: `deploy/baldur_check/`와 `deploy/drills/`는 실험 도구라 결과 파일로 확인한다. 429 대기를 프로세스끼리 함께 쓰는 것은 끝까지 돌리는 테스트가 없다(`/verify`에서 손으로 한 번 확인, 위 "구현 기록"). 서킷은 `baldur.init()` 없이도 Redis로 가므로 서킷 통합 테스트는 `init()`을 지워도 통과한다. `init()`을 부르는 것만 단위 테스트로 본다. 에이전트가 떠 있는 도중에 Redis가 꺼지는 경우도 테스트가 없다.

| 약속 | 깨뜨린 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 429 대기를 프로세스끼리 함께 쓰고, 새 프로세스는 열린 서킷을 이어받는다(D11) | `app/main.py`의 `baldur.init()` 삭제 | `test_startup_with_the_real_model_runs_baldur_init_once_before_building_it` | 예 |
| 같은 약속 | `baldur.init()`을 모델을 만든 뒤로 옮김 | 같음 | 예 |
| 같은 약속 | `pyproject.toml`의 `baldur[redis]`를 `baldur`로 바꾸고 새 가상환경에 설치 | `test_open_breaker_is_taken_over_by_a_new_process` | 예 |
| 테스트용 모델을 주면 Baldur를 켜지 않는다 | 항상 `baldur.init()`을 부름 | `test_startup_with_a_given_model_leaves_baldur_alone` | 예 |
| 에이전트의 Redis 번호는 쇼핑몰과 겹치지 않는다 | `compose.yml`의 2번을 1번으로 | `test_compose_agent_redis_database_is_not_one_of_the_shops` | 예 |
| Redis가 없어도 답한다 | 시작할 때 Redis에 `ping`을 보내게 함 | `test_agent_answers_when_redis_is_not_there` | 예 |

### 3단계

2026-12-22에 테스트를 썼다. 쇼핑몰 저장소의 브랜치에 있다. 실제 Baldur와 실제 HTTP를 쓰고 토스는 가짜 서버다.

| 대상 | 기법 | 종류 | 테스트 |
|---|---|---|---|
| 카드 거절과 429를 20번 이어서 받아도 서킷이 닫혀 있고 다음 결제가 나감 | 경계, 동등 분할 | 동작 확인 | `shopping/tests/unit/utils/test_toss_confirm_breaker.py` |
| 응답 없음, 500, 504는 5번에 열림. 그 뒤는 토스를 부르지 않고 `NETWORK_ERROR` | 경계, 부작용 | 동작 확인 | 같음 |
| 켜도 오류의 코드, 문구, 상태 코드가 끈 것과 같음. 끄면 막지 않고 Baldur가 없어도 돎 | 동등 분할 | 동작 확인 | 같음 |
| Baldur의 재시도와 DLQ는 환경변수로 켜도 이 호출에는 적용되지 않음 | 의존 호출 | 동작 확인 | 같음 |
| 막힌 결제는 기존 재시도를 다 쓰고 되돌려지며 재고가 돌아옴 | 상태 전이 | 통합(DB) | 같음 |

결제와 관련된 쇼핑몰 테스트: 고치기 전 1,067개 통과. 고친 뒤 끔 1,080개, 켬 1,080개 통과(새 테스트 13개). 따로 띄운 DB와 Redis로 돌렸다. 쇼핑몰의 전체 테스트와 CI는 돌리지 않았다. `shopping/tests/conftest.py`가 테스트마다 서킷을 새로 만든다. 없으면 네트워크 오류를 흉내 낸 테스트가 서킷을 열어 다른 테스트를 막는다.

| 약속 | 깨뜨린 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 4xx는 장애로 세지 않는다 | 응답을 튜플에 넣지 않고 그대로 돌려줌 | `test_refusals_never_open_the_breaker[429]` | 예 |
| 같은 약속 | 400 이상을 모두 실패로 셈 | `test_refusals_never_open_the_breaker` 둘 다 | 예 |
| 5xx는 장애로 센다 | 5xx를 값으로 돌려줌 | `test_outage_opens_...[500]`, `[504]` | 예 |
| 막힌 호출은 쇼핑몰이 아는 오류로 끝난다 | `CircuitBreakerOpenError`를 바꾸지 않음 | `test_outage_opens_...` 3개, `test_blocked_payment_goes_through_retry_and_rollback` | 예 |
| 끄면 지금과 같다 | 항상 서킷을 거침 | `test_off_never_blocks_and_never_loads_baldur` | 예 |
| 재시도와 DLQ는 켜지 않는다 | `retry=False, dlq=False` 삭제 | `test_failed_calls_are_not_retried_or_parked` | 예 |

`/verify`의 반례 찾기: 주장 9개 중 2개에 반례가 나왔다. "켜도 돈이 나간 주문이 되돌려질 가능성은 늘지 않는다"는 B6에서 12건으로 재현됐고 범위 밖이라 남아 있다(그래서 합치지 않는다). "한 프로세스가 5번 실패하면 다음 호출은 막힌다"는 다른 프로세스가 60초보다 먼저 서킷을 열어 둔 경우 시험 호출 하나가 더 나갈 수 있다는 것이다(코드만 읽음, 재현 안 함).

F8 수정의 테스트: `shopping/tests/tasks/test_payment_tasks.py`의 `TestUnansweredConfirmIsSettledByLookup`과 재시도 소진 테스트. 결제 관련 테스트 1,089개가 끔과 켬 모두에서 통과했다(전체 실행에서 새 테스트 1개가 테스트 쪽 문제로 실패해, 고친 뒤 그 파일과 서킷 테스트 39개만 다시 돌림).

| 약속 | 깨뜨린 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 조회하기 전에는 되돌리지 않는다 | 예전처럼 바로 되돌림 | `test_retries_exhausted_waits_for_a_lookup_...` 2개, `test_approved_payment_is_finalized` | 예 |
| 늦은 승인을 기다렸다가 조회한다 | 기다리지 않음 | `test_retries_exhausted_waits_for_a_lookup_...` 2개 | 예 |
| 승인됐으면 완료한다 | 마감 작업을 부르지 않음 | `test_approved_payment_is_finalized` | 예 |
| 토스가 모르는 결제는 되돌린다 | 404를 조회 실패로 봄 | `test_unapproved_payment_...[unknown_to_toss]` | 예 |
| 조회가 실패하면 되돌리지 않는다 | 모든 조회 오류를 승인 아님으로 봄 | `test_failed_lookup_neither_finalizes_nor_rolls_back` | 예 |
| 이미 끝난 결제는 건드리지 않는다 | 상태를 보지 않음 | `test_payment_settled_meanwhile_is_left_alone` | 예 |
| 기다리는 동안 고객이 포기해도 조회한다 | `aborted`를 건너뜀 | `test_approved_payment_is_recorded_even_if_...` 2개 | 아니요(반례 검토) |
| 조회 중에 완료된 결제를 덮어쓰지 않는다 | 조건 없이 `aborted`로 바꿈 | `test_webhook_finishing_during_the_lookup_is_not_overwritten` | 아니요(반례 검토) |
| 조회가 시간 제한에 걸려도 재시도하고 알린다 | 처리 삭제 | `test_lookup_hitting_the_time_limit_is_retried_then_escalated` | 아니요(반례 검토) |

F8 수정의 반례 찾기: 주장 8개 중 6개에 반례가 나왔다. 위의 마지막 세 줄은 테스트로 재현한 뒤 고쳤다. 원래 있던 고객 화면 쪽 결함은 F9, 되돌려진 주문을 완료로 바꿀 수 있는 결함은 F10으로 기록만 했다(둘 다 코드만 읽음, 재현 안 함). 조회할 때 토스가 아직 처리 중이면 되돌린 뒤 승인될 수 있는 것은 남아 있다.

테스트하지 않은 것: 켰는데 Baldur가 설치되지 않은 경우(결제가 진행 중으로 남을 것으로 봄, 코드만 읽음). 켠 채로 Redis가 꺼지는 경우.

### 4단계

2026-12-22에 테스트를 썼다. AWS 명령은 가짜다.

| 대상 | 기법 | 종류 | 테스트 |
|---|---|---|---|
| `remote_update.sh`: 서버의 결과 여섯 가지, 서버가 정확히 하나일 때만 명령을 보냄 | 상태 전이, 동등 분할 | 동작 확인 | `tests/integration/test_server_scripts.py` |
| `make_env.sh`: 필요한 이름이 모두 있음, 값을 찍지 않음, 배포된 버전을 지킴, 빠진 값이 있으면 예전 파일을 둠, 권한 600 | 예외와 가장자리, 부작용 | 동작 확인 | 같음 |
| `restore.sh`: 실패하면 기존 DB와 화면을 건드리지 않음, 비밀번호를 바꾼 뒤에 화면을 켬 | 순서, 부작용 | 동작 확인 | 같음 |
| `update.sh`: 다른 교체가 도는 중이면 아무것도 하지 않음 | 동시성 | 동작 확인 | `tests/integration/test_update_script.py`(리눅스에서만) |
| `deploy.yml`: 스위치가 없으면 AWS에 닿는 작업이 없음, 한 번에 하나, 테스트 다음에 | 사양 값 | 사양 값 확인 | `tests/unit/test_deploy_workflow.py` |
| 데모 화면의 쇼핑몰 비밀번호를 환경변수로 받음 | 동등 분할 | 동작 확인 | `tests/unit/test_demo_password.py` |

| 약속 | 깨뜨린 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 서버가 실패하면 Actions도 실패 | 마지막 상태 비교를 `true`로 | `..._is_green_only_when_the_server_says_success` 5개 | 예 |
| 서버가 하나일 때만 보냄 | 검사 삭제 | `..._without_exactly_one_server_sends_nothing` 3개 | 예 |
| 비밀값을 다시 읽어도 배포된 버전을 지킴 | 항상 첫 버전 | `..._keeps_the_deployed_version_...` | 예 |
| 비밀값이 빠지면 멈춤 | 검사 삭제 | `..._missing_or_unusable_secret_...` | 예 |
| 값을 찍지 않음 | `.env`를 출력 | `..._prints_no_value` | 예 |
| AWS 준비 전 push는 서버를 건드리지 않음 | `if` 삭제 | `test_deploy_touches_aws_only_...` | 예 |
| 한 번에 하나 | `cancel-in-progress: true` | `test_deploy_runs_one_at_a_time_...` | 예 |
| 화면은 환경변수의 비밀번호를 씀 | 상수로 되돌림 | `test_login_uses_the_given_password_...` | 예 |
| 실패한 복구는 기존 DB를 두고, 비밀번호가 먼저 | 고치기 전의 `restore.sh` | `test_restore_...` 2개 | 아니요(반례 검토) |
| 교체는 한 번에 하나 | 잠금 삭제 | `test_update_while_another_one_runs_...` | 아니요(반례 검토) |

테스트하지 않은 것: `infra/*.tf`는 문법만 확인했다. `bootstrap.sh`, `backup.sh`, `secrets.sh`, `prepare_seed.sh`, `user_data`는 손으로 한 번씩 돌렸고 자동 테스트는 없다.

## 벗어남

| # | 문서 문장(위치) | 코드가 대신 하는 것 | 이유(근거 파일:줄) | 승인 |
|---|---|---|---|---|
| 1 | "Caddy, 데모 화면, 에이전트, 쇼핑몰 웹, Celery 워커, PostgreSQL, Redis를 띄운다" (D4) | Celery 워커를 두 개 띄운다(일반, 외부 호출 전용) | 쇼핑몰의 원래 구성과 같다. 하나로 합치면 토스가 느려질 때 주문 처리도 밀려 G11의 "다른 작업은 밀리지 않음"이 거짓이 된다. 부하 중 메모리는 아직 재지 않았다. `deploy/compose.yml`의 `worker`, `worker_external` | 사용자, 2026-12-21 |
| 2 | "`GET /healthz`(버전 SHA, ...)" (D9) | 커밋 SHA의 앞 12자리를 쓴다 | 이미지 이름표와 같은 값이다. `deploy/build.sh:15` | 해당 없음, 동작 변화 없음 |
| 3 | "에이전트에는 `BALDUR_REDIS_URL`을 준다" (D11) | 시작할 때 `baldur.init()`도 부른다 | 주소만으로는 캐시가 메모리에 남는다. `app/main.py` lifespan | 사용자, 2026-12-21 |
| 4 | "작은 확인용 앱(..., 프로세스 2개, ...)" (D11) | 웹 프로세스 2개에 Celery 워커 1개를 더한다 | Baldur의 자동 재실행은 Celery 작업으로만 돈다(baldur 1.18.0 `services/replay_service/recovery.py` `dispatch_recovery_sweep`). `deploy/baldur_check/compose.yml`의 `check_worker` | 사용자, 2026-12-21 |
| 5 | "`sysrq`로 저장 없이" (E5), "E5와 같은 방법" (B3) | 로컬에서는 Redis 전용 가상 디스크를 저장 없이 끊고 모든 컨테이너를 강제 종료해 흉내 낸다. 서버에서는 문서대로 한다 | `sysrq`는 이 PC의 다른 컨테이너가 쓰는 VM까지 끊는다. `deploy/drills/crash_disk.py` | 사용자, 2026-12-21 |
| 6 | "고치는 곳: `shopping/utils/toss_payment.py`의 `confirm_payment`가 토스에 보내는 부분 한 곳, Baldur를 켜는 설정, 의존성" (D13) | `.env.example`에 환경변수 설명 한 줄, `shopping/tests/conftest.py`에 테스트마다 서킷을 새로 만드는 준비를 더한다 | 환경변수를 알리고, 켠 채로 기존 테스트를 돌리는 데 필요하다. 쇼핑몰 브랜치 `c81351c9` | 해당 없음, 동작 변화 없음 |
| 7 | "고치는 곳: `shopping/utils/toss_payment.py`의 `confirm_payment`가 토스에 보내는 부분 한 곳" (D13) | `shopping/tasks/payment_tasks.py`와 `shopping/constants.py`도 고친다. 답을 못 받고 재시도를 다 쓴 결제는 30초 뒤 토스에 조회한 다음 완료하거나 되돌린다 | F8: 승인된 결제를 조회 없이 되돌려 돈만 나간다. B6 1차에서 확인. 쇼핑몰 브랜치 `9978b7b9` | 사용자, 2026-12-22 |
| 8 | "연습 때는 Let's Encrypt 시험용 서버를 쓴다" (위험) | 넣지 않는다 | 세울 때마다 IP와 이름이 달라져 같은 이름의 한도에 걸리지 않는다. 시험용 인증서로는 `update.sh`의 인증서 확인이 실패한다 | 사용자, 2026-12-22 |
| 9 | "실험 E1~E10과 B1~B6의 ... 결과가 모두 적혀 있다" (성공 기준), "B6은 서버에서 한 번 더 한다" (Baldur 실험) | 서버에서 B6을 하지 않는다 | D15 | 사용자, 2026-12-22 |
| 10 | "서울 리전" (D1) | 시드니(`ap-southeast-2`) | 5단계에서 만든 계정은 AWS의 새 가입 방식이라 리전이 가입 주소로 정해지고 바꿀 수 없다. 아래 "5단계" | 사용자, 2026-12-22 |

1단계에 적은 것: D11의 `BALDUR_REDIS_URL`은 벗어남이 아니라 아직 안 한 단계(2단계)다.
