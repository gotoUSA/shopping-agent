# 003: 서버 고장 알림

> 목표: 서버가 고장 나 고객이 상담이나 주문을 할 수 없으면, 서버가 꺼져 있어도 운영자가 Slack으로 안다.

## 보장 문장

서버가 꺼지거나, 디스크가 차거나, DB·Redis·쇼핑몰·에이전트가 멈춰 고객이 상담이나 주문을 할 수 없는 상태가 이어지면, 서버가 완전히 꺼져 있어도 5분 안에 운영자의 Slack에 무엇이 안 되는지 적힌 메시지가 오고, 돌아오면 복구 메시지가 온다. (2026-12-23 사용자 확인)

약속하지 않는 것: 고장을 자동으로 고치는 것, 고장 전에 미리 알리는 것(디스크 80% 등), 1~2분 안에 스스로 돌아온 짧은 끊김, Gemini 장애, 느려짐, Slack이나 감시하는 쪽 자체가 멈춘 경우.

## 문제

계기: 관측. 002의 E8에서 디스크를 채우자 주문이 약 40초 막혔는데 알림이 오지 않았고 `/healthz`는 계속 200이었다([서버 실험](../drills/SERVER.md) "2일차"). 그 뒤 사용자가 서버 고장 알림을 8단계 앞에 하기로 정했다.

지금 서버가 고장 나면 운영자가 직접 접속해 보기 전에는 모른다. 확인된 Slack 알림은 Baldur 서킷이 열리고 닫히는 것뿐이고, 서버 안에서 보내므로 서버가 꺼지면 오지 않는다.

## 빈칸

| # | 빈칸 | 위치 | 영향 | 관련된 기존 것 |
|---|---|---|---|---|
| G1 | 서버 밖에서 보는 것이 없음 | `infra/`에 예산 알림(`budget.tf`)뿐 | 서버가 꺼지면 아무도 모름(치명) | `GET /healthz`가 인증 없이 열려 있음(`deploy/Caddyfile`) |
| G2 | `/healthz`가 디스크, DB, Redis를 보지 않음 | `app/main.py` `healthz`, 쇼핑몰 `health_view`(고정된 `ok`) | 주문이 막혀도 200(치명, E8과 로컬에서 관측) | `deploy/drills/fill.py`의 Redis 쓰기 확인 |
| G3 | `/healthz`가 워커를 보지 않음 | 같은 곳 | 워커가 멈추면 주문이 끝나지 않는데 200(치명) | `celery inspect ping` |
| G4 | 서버 안에서 본 결과를 밖으로 낼 길이 없음. 디스크가 차면 파일도 쓸 수 없음 | `deploy/Caddyfile`은 `/healthz`만 엶 | 무엇이 안 되는지 적을 수 없음(구조) | Caddy |
| G5 | Slack 주소를 둘 곳이 없음 | `deploy/server/secrets.sh`의 이름 목록에 없고, `put`은 값에 `:`를 받지 않음 | 보낼 수 없거나 Terraform 상태 파일에 비밀값이 남음(구조, 002 D7) | Parameter Store |
| G6 | 이미 알렸는지 기억할 곳이 없음 | - | 고장 난 동안 1분마다 메시지가 오거나 복구를 알 수 없음(구조) | - |
| G7 | 새로 세운 서버에는 손으로 깐 점검이 없음 | `deploy/server/bootstrap.sh` | E10 뒤에 알림이 사라짐(구조) | `backup.timer`를 까는 줄 |
| G8 | Terraform이 만들지 않은 것은 `destroy` 뒤에 남음 | Lambda가 스스로 만드는 로그 그룹, Parameter Store의 값 | 내린 뒤 자원이 남음(구조) | `secrets.sh delete` |

## 결정

밖에서 보기

- D1 (G1): AWS Lambda 함수 하나를 EventBridge Scheduler가 1분마다 부른다. 함수는 `https://<주소>/healthz`와 `/status.json`(D3)을 밖에서 읽고, 필요하면 Slack에 직접 보낸다. [전략, P2] 5분 약속을 지키는 방법 가운데 고객이 오는 길(DNS, 인증서, Caddy)까지 보고, 새 가입이 없고, `terraform destroy`로 함께 지워진다.
  - 이 계정과 시드니 리전에서 두 서비스의 조회 API가 답한다(2026-12-23 KST, 함수와 일정 0개). 만들어 본 적은 없다.
  - 비용: 4일이면 5,760번이다. 메모리 128MB로 매번 제한 시간 40초를 다 써도 28,800GB-초로, 매달 무료인 100만 번과 40만GB-초 안이다([Lambda 요금](https://aws.amazon.com/lambda/pricing/)). Scheduler는 매달 1,400만 번이 무료다([요금](https://aws.amazon.com/eventbridge/pricing/)).

  | 방법 | 5분 안에 앎 | 밖에서 오는 길을 봄 | 무엇이 안 되는지 | 고르지 않은 이유 |
  |---|---|---|---|---|
  | Lambda와 Scheduler (고름) | 예 | 예 | 예 | - |
  | GitHub Actions 일정 | 아니요 | 예 | 예 | 가장 짧은 간격이 5분이고 늦어질 수 있다([문서](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)) |
  | UptimeRobot 무료 | 아니요 | 예 | 일부 | 간격이 5분이다([요금](https://uptimerobot.com/pricing/)). 새 가입 |
  | Healthchecks.io(서버가 신호를 보내고, 끊기면 알림) | 예 | 아니요 | 일부 | 신호는 나가는데 밖에서 접속이 안 되는 고장을 놓친다. 새 가입 |
  | Route 53 상태 확인과 CloudWatch 경보 | 예 | 예 | 아니요 | Slack으로 보내는 부분이 따로 필요하다. HTTPS 확인은 추가 요금([요금](https://aws.amazon.com/route53/pricing/)) |

서버 안에서 보기

- D2 (G2, G3): 서버의 systemd 타이머가 1분마다 점검 스크립트를 돌린다. 확인은 다섯 가지이고 동시에 돌리며 하나에 30초를 넘기지 않는다. [전략, P3] 이미 실험에서 쓴 확인 방법이고, 에이전트의 API와 쇼핑몰 코드를 바꾸지 않는다.

  | 이름 | 확인 | 잰 비용(서버, 2026-12-23 KST, 연속 2번) |
  |---|---|---|
  | `disk` | 16MB를 `fallocate`로 잡았다가 지운다. PostgreSQL이 다음 WAL 파일에 필요한 크기다 | 안 잼 |
  | `db` | DB 컨테이너에서 `pg_logical_emit_message(true, ...)`로 WAL에 쓰고 커밋한다. 쇼핑몰의 표는 건드리지 않는다 | `select 1`로 잼: 0.16초, CPU 0.2초 |
  | `redis` | `SET`의 답이 `OK`인지 본다. 답만 하고 쓰기를 거절하는 상태(E8)를 잡으려면 `PING`으로는 안 된다 | `PING`으로 잼: 0.14초, CPU 0.2초 |
  | `worker`, `worker_external` | `celery inspect ping` 한 번에 두 워커가 모두 답하는지 | 6.7~6.9초, CPU 2.2~2.3초 |

  - 핑의 CPU는 t3.small 기준 성능(CPU 0.4개)의 약 10%다. 컨테이너가 떠 있는지만 보면 거의 0이지만, 떠 있는데 작업을 받지 않는 워커를 놓친다.
  - `/healthz`에 넣지 않는다. `update.sh`가 이것으로 되돌리기를 정하므로, DB 고장 때 정상 버전까지 되돌리게 된다.
- D3 (G4): 결과를 메모리 파일시스템(`/run/shopping-agent/status.json`)에 쓰고 Caddy가 `GET /status.json`으로 인증 없이 보여 준다. 담는 것은 점검한 시각과 이름별 `ok`/`fail`뿐이고, 오류 내용은 서버의 저널에만 남긴다. [전략, P1] 디스크가 차도 쓸 수 있다. 오류 내용에는 주소나 이름이 섞일 수 있다. 002 D5가 연 경로에 하나를 더한다.
  - 폴더는 재부팅 때 Docker보다 먼저 `tmpfiles.d`가 만든다. 파일은 옆에 쓰고 이름을 바꿔, 반쯤 쓴 것을 읽지 않게 한다.

알리기

- D4 (G6): 고장을 2번 이어서 보면 한 번 보내고, 정상을 2번 이어서 보면 복구를 한 번 보낸다. `/status.json`의 시각이 120초보다 오래되면 "서버 안 점검이 멈춤"으로 보고 한 번만 봐도 보낸다. [전술] 약 8초 걸리는 보통 배포는 최대 한 번만 걸린다.
  - 가장 늦을 때의 계산: 고장 뒤 점검 결과가 나오기까지 90초(간격 60초 + 확인 30초), Scheduler가 두 번째로 볼 때까지 180초([정밀도가 60초](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html)라 간격이 늘 수 있음), 읽기와 보내기 약 25초를 더해 295초다. 점검이 멈춘 경우는 120 + 120 + 25 = 265초다. 3번 이어서 보면 5분을 넘긴다.
- D5 (G6): 이어진 횟수와 알렸는지는 Parameter Store의 값 하나에 둔다. Slack이 200으로 답한 다음에 "알렸음"을 저장한다. [전술] 저장이 실패하면 같은 메시지가 한 번 더 오고, Slack이 실패하면 다음 1분에 다시 보낸다. 빠지는 것보다 두 번 오는 쪽이 낫다.
  - Lambda와 Scheduler의 자동 재시도는 끈다. Lambda는 기본으로 두 번 더 돌려([문서](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html)) 횟수가 어긋난다.
- D6: 메시지에는 안 되는 것의 이름, 처음 본 시각(한국 시각), 서버 주소를 적는다. 복구 메시지에는 이어진 시간을 더한다. 두 요청이 모두 답이 없으면 "서버가 답하지 않음(꺼짐 또는 네트워크)"이라고 쓴다. [전술] 밖에서는 둘을 구분할 수 없다.

비밀값과 설치

- D7 (G5, G8): Slack 주소는 `/shopping-agent-alert/slack_webhook`에 암호화해 두고 Lambda만 쓴다. `secrets.sh webhook`이 `deploy/.env.slack_webhook`에서 읽어 넣고, `names`와 `delete`가 이 경로도 다룬다. Terraform에는 이름만 적는다. [전략, P1] 002 D7과 같은 규칙이다. 켜져 있는 서버의 비밀값은 건드리지 않는다.
  - 서버의 역할도 AWS 관리 정책(`AmazonSSMManagedInstanceCore`의 `ssm:GetParameter`, 대상 `*`)으로 이 값을 읽을 수 있다. 컨테이너는 서버의 자격 증명에 닿지 못한다(`infra/server.tf`의 `http_put_response_hop_limit`).
- D8 (G7): 점검 타이머는 `bootstrap.sh`가 `backup.timer`와 같은 방법으로 깐다. [전술]
- D9 (G8): Lambda, 일정, 역할, 상태 값, 로그 그룹(보관 7일)을 모두 Terraform이 만든다. Slack 주소만 002처럼 `secrets.sh delete`로 지운다. [전술] 함수를 압축하려고 Terraform의 `hashicorp/archive` 공급자를 더한다. PC에서만 쓴다.

확인

- D10: 실제 서버에서 고장 7가지를 내고 Slack에 오는지 본다. 예상 값을 먼저 커밋한다(002 D12). [전술, P3]
  - 서버 끄기는 `aws ec2 stop-instances`로 한다. 서버 안에서 `shutdown`을 하면 삭제된다. 삭제 설정은 이 API로 멈출 때는 적용되지 않는다([문서](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Using_ChangingInstanceInitiatedShutdownBehavior.html)).
  - 디스크는 `fill.py`의 유지 시간 60초로는 알림보다 먼저 풀리므로 시간을 정하는 옵션을 더한다. 6분을 채운 적은 없으므로 그 전에 덤프를 하나 만든다.

## 대상 파일

| 파일 | 변경 |
|---|---|
| `infra/alert.tf` | (new) Lambda, 일정, 역할 2개, 상태 값, 로그 그룹 |
| `infra/alert/handler.py` | (new) 읽기, 판단, Slack. 표준 라이브러리와 Lambda에 있는 boto3만 씀 |
| `infra/versions.tf` | `hashicorp/archive` 공급자 |
| `deploy/server/check.sh`, `check.service`, `check.timer`, `check.tmpfiles.conf` | (new) 서버 안 점검 |
| `deploy/server/bootstrap.sh` | 점검 타이머 설치 |
| `deploy/server/make_env.sh`, `deploy/env.example` | 상태 폴더의 위치. 로컬은 다른 폴더를 씀 |
| `deploy/server/secrets.sh` | `webhook`, 두 경로의 `names`와 `delete` |
| `deploy/Caddyfile`, `deploy/compose.yml` | `/status.json`, 상태 폴더를 읽기 전용으로 연결 |
| `deploy/drills/fill.py` | 채운 채로 두는 시간 옵션 |
| `tests/unit/test_alert_handler.py`, `tests/integration/test_alert_scripts.py` | (new) 판단과 점검 스크립트. AWS, Slack, Docker는 가짜 |
| `docs/drills/SERVER.md` | 예상과 결과 |
| `README.md` | 알림 한 줄 |

## 성공 기준

> 확인 2026-12-23 @ 83bbc2b와 이 확인에서 고친 것: 7/8 통과(직접 확인 3, 건너뜀 1). 건너뛴 하나는 같은 날 002의 8단계에서 통과했다(8/8). "실제" 고장과 조용한 1시간은 고치기 전 코드로 `/execute`에서 돌린 것이고, 이번에는 그 로그를 다시 읽어 확인했다. 고친 `handler.py`는 그 뒤 AWS에 반영했고, 서버를 재부팅했을 때 실제 Slack이 고장과 복구 메시지를 한 번씩 받았다(함수의 로그). `check.sh`와 `compose.yml`도 서버에 반영해 점검 다섯 가지가 모두 `ok`인 것을 봤다. 고친 뒤의 코드로 고장 7가지를 다시 내지는 않았다.

"실제"는 켜져 있는 EC2, 실제 Lambda, 실제 Slack이라는 뜻이다. `$HOST`는 배포한 주소다.

- [x] (실제) 서버를 끄면 5분 안에 "서버가 답하지 않음" 메시지가 1건 오고, 켜면 복구 메시지가 1건 온다 (covers D1, D4, D6, D10)
  Verify: `aws ec2 stop-instances`, 알림 뒤 `start-instances` → Lambda 로그의 보낸 시각 − 멈춘 시각 ≤ 300초, 보낸 기록 2건. [직접: Slack 채널에 2건]
- [x] (실제) 디스크를 6분 채우면 `/healthz`가 200이어도 5분 안에 `disk`가 적힌 메시지가 오고, 비우면 복구 메시지가 온다 (covers D2, D3, D4, D10)
  Verify: 늘린 유지 시간으로 `fill.py disk` → 로그의 보낸 시각 − 채운 시각 ≤ 300초. [직접: Slack 채널]
- [x] (실제) DB, Redis, 쇼핑몰, 에이전트, 워커를 하나씩 멈추면 5분 안에 멈춘 것의 이름이 적힌 메시지가 1건, 다시 켜면 복구 메시지가 1건 온다 (covers D2, D4, D6, D10)
  Verify: `docker compose stop <이름>`을 5번 → 매번 로그의 보낸 기록 2건, 이름이 맞고 ≤ 300초. [직접: Slack 채널]
- [x] (실제) 정상 버전을 배포하는 동안과 아무 일 없는 1시간 동안 메시지가 0건이다 (covers D4)
  Verify: Lambda 로그에서 그 구간의 보낸 기록 → 0건, 실행 기록은 1시간에 58번 이상
- [x] (가짜 Slack과 상태) Slack이 실패하면 다음 실행이 다시 보내고, 고장이 이어지는 동안에는 더 보내지 않으며, 한 번뿐인 실패에는 보내지 않는다. 점검 시각이 120초를 넘기면 한 번 만에 보낸다 (covers D4, D5)
  Verify: `.venv/Scripts/python -m pytest tests/unit/test_alert_handler.py` → 모두 통과
- [x] (실제) `/status.json`은 인증 없이 열리고 시각과 이름별 `ok`/`fail`만 있다. 데모 화면은 여전히 401이다 (covers D3)
  Verify: `curl -s https://$HOST/status.json`, `curl -s -o /dev/null -w '%{http_code}' https://$HOST/` → 401
- [x] Slack 주소가 저장소, Terraform 상태 파일, Lambda 설정과 로그에 없다 (covers D7)
  Verify: 주소의 비밀 부분을 `git log -p`, `infra/terraform.tfstate`, `aws lambda get-function-configuration`, `aws logs filter-log-events`에서 검색 → 0건
- [x] (실제) 새로 세운 서버에서 손대지 않아도 점검이 돌고, 내린 뒤에는 알림 자원이 0개다 (covers D8, D9) (2026-12-23 확인. 새 서버의 첫 점검은 워커 둘이 `fail`이었고 다음 점검부터 모두 `ok`)
  Verify: 002의 E10 뒤 `/status.json`의 시각이 120초 이내. 마지막 `terraform destroy`와 `secrets.sh delete` 뒤 `aws lambda list-functions`, `aws scheduler list-schedules`, `aws logs describe-log-groups`, `/shopping-agent-alert`의 값 → 0개

Not behavior: 없음

## 구현 순서

1. 판단 함수와 단위 테스트: 보통, 의존 없음
2. 점검 스크립트, 타이머, Caddy 경로, 스크립트 테스트. 로컬 스택에서 컨테이너를 하나씩 멈춰 `status.json`을 본다: 보통, 의존 없음
3. `infra/alert.tf`, `secrets.sh`, 문법 검사: 쉬움, 1에 의존
4. 예상 값을 커밋하고, 서버에 점검을 깔고, `terraform plan`에서 서버가 바뀌지 않는 것을 본 뒤 `apply`: 보통, 2와 3에 의존
5. 실제 고장 7가지와 조용한 1시간: 보통, 4에 의존. 서버가 스스로 삭제되는 2026-12-26 10:28 UTC 전에 끝낸다
6. 새 서버와 삭제 확인은 002의 8단계(E10, 내리기)에서 함께 한다. E10은 GitHub에서 받으므로 그 전에 push가 필요하다

## 위험

| 위험 | 심각도 | 줄이는 방법 |
|---|---|---|
| `terraform apply`가 켜져 있는 서버를 바꾸거나 다시 만듦 | 높음 | `plan`에 `aws_instance`의 변경이 있으면 멈춘다. `user_data`는 이미 무시한다(`infra/server.tf`) |
| 핑이 CPU를 써서 E9의 숫자가 달라짐 | 중간 | E9 동안 점검 타이머를 멈추고 기록에 적는다. 그동안 "점검이 멈춤" 메시지가 오는 것은 정상이다 |
| CPU 크레딧이 떨어진 서버에서 핑이 30초를 넘겨 워커가 멈췄다고 알림 | 중간 | 막 세운 서버(E10)에서 핑 시간을 잰다. 넘으면 핑의 간격을 다시 정한다. 결과: 6.5~6.6초. 컨테이너들이 함께 뜨던 첫 점검 한 번만 제한을 넘었고 메시지는 없었다. 간격은 그대로 둔다 |
| 고장 도중 다른 것이 더 고장 나도 메시지가 더 오지 않음 | 낮음 | 첫 메시지에 `/status.json` 주소를 적어 지금 상태를 보게 한다 |
| Lambda가 멈추면 아무도 모름 | 중간 | 약속하지 않는 것. 조용한 1시간의 실행 수로 한 번 확인한다 |
| 디스크를 6분 채우는 동안 PostgreSQL이 멈춤 | 중간 | 먼저 덤프를 만들고, 돌아오지 않으면 `restore.sh latest`(E7에서 34초) |

## 범위 밖

- [하지 않음] 대시보드와 지표 수집, 로그 수집, 당직과 단계별 호출
- [하지 않음] Baldur 서킷 알림을 에이전트에 넣기
- [보류] Lambda가 멈춘 것을 알리기
  빠진 결정: 감시하는 쪽을 무엇으로 감시할지(CloudWatch 경보와 메일 등)
  고치면 얻는 것 / 두면 생기는 일: 알림이 조용히 끊긴 것을 안다 / 며칠 켜는 서버라 그사이 끊기면 모르고 지나간다
- [다른 곳] 서버 부하와 CPU 크레딧에 따른 느려짐: 002의 E9
- [보류] 점검 결과 하나를 두 번 세는 것
  빠진 결정: 점검은 매분 7~8초쯤 끝나고 함수도 8초쯤 읽으므로, 같은 결과를 두 번 읽으면 한 번뿐인 점검 실패에도 메시지가 올 수 있다. 서로 다른 결과 두 개를 요구하면 가장 늦을 때가 295초에서 약 355초가 되어 5분을 넘긴다
  고치면 얻는 것 / 두면 생기는 일: 헛된 알림이 준다 / 점검이 한 번 실패했을 때 고장과 복구 메시지가 올 수 있다(관측한 적 없음)
- [닫힘] 읽은 코드로만 찾았고 관측한 적 없는 것: 지금의 `check.sh`와 화면이 만들지 않는 응답(아주 깊은 JSON, 몇 초에 1바이트씩 오는 본문, 미래의 시각), 디스크가 응답 없이 멈춰 점검 전체가 끝나지 않는 경우(120초 뒤 "서버 안 점검이 멈춤"으로 알린다)

## 테스트 평가

2026-12-23에 테스트를 썼다. AWS, Slack, Docker는 모두 가짜다. 실제로 돌린 것은 아래 "구현 기록"과 [서버 실험](../drills/SERVER.md)에 있다.

### 단위

`tests/unit/test_alert_handler.py`

| 대상 | 기법 | 종류 |
|---|---|---|
| `handler.look`: `/healthz` 200, 에이전트 503, 쇼핑몰 503, Caddy의 502, 답 없음과 `/status.json`의 조합. 둘 다 답이 없을 때만 "서버가 답하지 않음". 503의 본문은 화면 코드의 `/healthz`가 실제로 만든 응답이다 | 동등 분할, 예외와 가장자리(JSON이 아님, 빈 `checks`, 시각이 없거나 이상함, 404) | 동작 확인 |
| `handler.broken_by_status`: 120초와 121초. 오래된 결과의 `fail`은 이름에 넣지 않음 | 경계, 시간 의존 | 동작 확인 |
| `handler.run`을 1분마다 부름(`decide`, `after_sending`, `text`를 함께 지남): 한 번 실패, 두 번, 계속 고장, 한 번 정상, 복구, 다시 고장. 메시지는 글 전체를 비교 | 상태 전이, 멱등성 | 동작 확인 |
| `handler.run`: Slack이 실패하면(500, 시간 초과) 고장과 복구 모두 다음 실행이 다시 보냄. 상태가 그대로면 저장하지 않음. 저장이 실패하면 오류로 끝나고 다음 실행이 다시 보냄 | 부작용, 의존 호출(가짜 `ssm`, 가짜 `urlopen`) | 동작 확인 |
| `handler.read`, `send`: 이 PC에 띄운 실제 HTTP 서버로 오류 응답의 본문, 보낸 JSON, 200만 성공으로 세는 것 | 동등 분할, 의존 호출 | 동작 확인 |
| `handler.send`와 `log`: 실패를 적을 때 Slack 주소가 나오지 않음 | 부작용 | 동작 확인 |
| `handler`의 이름표가 `check.sh`의 `CHECKS`와 맞음. `alert.tf`의 제한 시간이 기다리는 시간의 합보다 길고 자동 재시도는 0 | 사양 값 | 사양 값 확인 |

### 통합

- 필요: 예
- 이유: `check.sh`가 Docker, 파일, 시간 제한을 함께 쓰고 결과 파일을 바꿔 놓는다. `make_env.sh`와 `secrets.sh`도 바뀌었다.
- 위치: `tests/integration/test_alert_scripts.py`(계획은 `test_server_scripts.py`에 더하는 것이었으나, 가짜 `docker`가 셸 함수가 아니라 프로그램이라 파일을 나눴다). `make_env.sh`가 `STATUS_DIR`을 쓰는 것은 `test_server_scripts.py`의 기존 테스트가 본다.
- 인프라: 없음. `docker`, `fallocate`는 `PATH` 앞에 둔 가짜 프로그램, `aws`는 가짜 셸 함수다. `timeout`은 실제 것을 쓴다. 실제 컨테이너와 서버로는 `/execute`에서 손으로 돌렸다(아래 "구현 기록").
- `check.sh`: 하나씩 실패할 때 그 이름만 `fail`, 답이 없거나 도중에 죽은 확인은 `fail`, Redis가 0으로 끝나며 오류 글을 주면 `fail`, 남아 있던 점검 파일은 먼저 지움, 멈춘 컨테이너가 있어도 다른 곳에서 핑, 결과 파일에 오류 글이 없음, 컨테이너 안에도 시간 제한이 있음.
- `secrets.sh`: `webhook`은 Slack 주소가 아니면 넣지 않고 값을 출력하지 않음. `put`은 Slack 주소가 있어도 막히지 않음. `delete`는 두 경로의 비밀값만 지우고, 한 경로를 읽지 못하면 실패로 끝남.
- 파일끼리: 상태 폴더가 `make_env.sh`, `check.tmpfiles.conf`, `compose.yml`, `Caddyfile`에서 같음. `deploy/`의 모든 `.sh`가 실행 권한을 가지고 git에 있음.
- 새 테스트는 윈도우와 리눅스 컨테이너(`python:3.12`)에서 모두 통과했다. push 전이라 GitHub Actions에서는 아직 돌지 않았다.
- 테스트하지 않은 것: `bootstrap.sh`가 타이머를 까는 것(002의 E10에서 확인), `alert.tf`의 권한과 일정(실제로 만들어 돌림), Caddy가 `/status.json`만 인증 없이 여는 것(실제 서버에서 확인), `deploy/drills/`의 실험 도구.

### 일부러 깨뜨려 본 결과

저장소의 복사본에서 한 줄씩 바꿨다. 바꾸지 않은 복사본은 모두 통과했다.

| 약속 | 깨뜨린 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 전달: Slack이 실패하면 다시 보낸다 | `run`에서 `send`의 결과를 보지 않음 | `test_message_that_slack_did_not_take_is_sent_again_until_it_does` 등 3개 | 예 |
| 절대: 고장마다 한 번만 보낸다 | `decide`의 `"told" not in state` 삭제 | `test_failure_is_told_once_and_its_end_once` 등 6개 | 예 |
| 절대: 같은 약속, 고장 중에 한 번 정상 | 다시 고장일 때 `fine`을 지우지 않음 | `test_one_good_look_in_the_middle_is_neither_an_end_nor_a_new_failure` | 예 |
| 절대: 한 번뿐인 실패에는 보내지 않는다 | `SEEN_IN_A_ROW`를 1로 | `test_failure_seen_only_once_is_never_told_however_often` 등 8개 | 예 |
| 자동: 점검이 멈추면 한 번 만에 알린다 | `at_once=True` 삭제, 120초를 180초로 | `test_check_that_stopped_is_told_at_the_first_look` 등 2개(둘 다) | 예 |
| 자동: 점검 결과를 읽을 수 없으면 알린다 | 읽을 수 없을 때 정상으로 봄 | `test_status_that_cannot_be_read_is_a_problem_and_not_all_well` 등 11개 | 예 |
| 보안: Slack 주소는 로그에 없다 | `send`에서 오류의 글 전체를 적음 | `test_slack_address_is_never_in_the_log` | 예 |
| 자동: Redis가 쓰기를 거절하면 `fail` | `SET` 대신 `PING` | `test_check_names_only_what_failed_...`의 Redis 경우 2개 | 예 |
| 자동: 답이 없는 확인은 제한 시간 뒤 `fail` | 밖의 `timeout` 삭제 | `test_check_that_gets_no_answer_fails_after_the_limit_...` | 예 |
| 컨테이너 안에 핑이 쌓이지 않는다 | 안의 `timeout` 삭제 | `test_check_all_well_writes_a_time_and_five_names_and_nothing_else` 등 15개 | 예 |
| 자동: 도중에 죽은 확인은 `fail` | `ok`가 없을 때가 아니라 `fail`이 있을 때만 실패로 봄 | `test_check_that_dies_without_a_word_counts_as_failed` | 아니오(이 테스트를 더한 뒤 잡음) |
| 멈춘 컨테이너가 다른 워커를 고장으로 보이게 하지 않는다 | `shop`에서만 핑 | `test_check_pings_from_a_container_that_is_up` | 예 |
| 남은 점검 파일이 가득 찬 디스크를 감추지 않는다 | 먼저 지우는 줄 삭제 | `test_check_removes_a_file_left_behind_before_it_tries_the_disk` | 예 |
| 보안: Slack 주소가 아닌 값은 넣지 않는다 | 아무 값이나 받음 | `test_webhook_refuses_what_is_not_a_slack_address_...` | 예 |
| 내린 뒤 Slack 주소가 남지 않는다 | `delete`에서 알림 경로를 뺌 | `test_names_and_delete_cover_both_paths_...` 등 2개 | 예 |
| `delete`는 Terraform의 상태 값을 건드리지 않는다 | SecureString 거르기 삭제 | `test_names_and_delete_cover_both_paths_but_not_terraforms_state` | 예 |
| `put`은 Slack 주소가 있어도 된다 | 두 경로를 모두 봄 | `test_put_is_stopped_by_the_servers_secrets_but_not_by_the_slack_address` | 예 |
| 새 서버에서 스크립트가 실행된다 | git에서 `check.sh`의 실행 권한을 뺌 | `test_every_deploy_script_can_be_executed_after_a_checkout` | 예 |

`/verify`에서 고친 것(2026-12-23). 새 테스트는 고치기 전 코드에서 모두 실패했다.

| 약속 | 깨뜨린 코드 | 실패한 테스트 | 처음부터 잡음 |
|---|---|---|---|
| 전달: Slack이 실패한 사이 고장이 끝나도 메시지가 온다 | `due`가 있어도 정상이면 상태를 비움 | `test_message_that_slack_did_not_take_still_comes_when_the_failure_is_over` 등 3개 | 아니오(이 테스트를 더한 뒤 잡음) |
| 전달: 보내지 못한 고장의 이름이 다음 고장에 덮이지 않는다 | `due`를 새 이름으로 바꿈 | `test_failure_that_slack_did_not_take_is_still_named_after_another_one` | 아니오(같음) |
| 전달: 보내지 못한 복구가 다음 고장에 사라지지 않는다 | `fine`이 2인 상태를 먼저 보지 않음 | `test_end_that_slack_did_not_take_still_comes_and_then_the_next_failure` | 아니오(같음) |
| 자동: 확인 하나는 30초를 넘기지 않는다 | 핑에서 앞서 쓴 시간을 빼지 않음, `fallocate`의 제한 삭제 | `test_check_that_gets_no_answer_fails_after_the_limit_...`의 `docker`, `disk` | 아니오(같음) |

자동 테스트로 깨뜨리지 못한 것: 디스크가 차도 결과를 쓴다(`check.sh`가 결과를 임시 파일로 모으게 함). 서버의 디스크를 실제로 채운 실험으로만 확인했다.

## 구현 기록

2026-12-23. 구현 순서 1~5를 했다. 6(새 서버와 삭제)은 002의 8단계에서 한다. 결과는 [서버 실험](../drills/SERVER.md)의 "서버 고장 알림(003)".

- 고장 7가지에서 모두 5분 안에 이름이 맞는 메시지가 왔다(78~148초). 고장마다 고장 1건, 복구 1건이다.
- D1, D9: Terraform이 9개를 만들었고 켜져 있던 서버는 바뀌지 않았다(`plan`의 변경 0, 삭제 0).
- D2: 핑은 쇼핑몰 코드가 있는 컨테이너(`shop`, `worker`, `worker_external`) 가운데 떠 있는 곳에서 보낸다. 한 곳으로 정하면 그곳이 멈출 때 다른 워커까지 고장으로 나온다. Celery의 기본 대기 1초는 5초로 늘렸다.
- D2: 시간 제한은 컨테이너 안에서 25초, 밖에서 30초다. 밖에서만 끊으면 안에 남은 핑이 1분마다 쌓인다. Redis를 얼려(`SIGSTOP`) 돌려 보니 26초에 끝났고 남은 프로세스는 없었다(로컬).
- D2: Redis가 멈추면 워커 둘도 `fail`이다. 워커는 Redis로 답한다. 메시지에 셋이 함께 적힌다.
- D3: 데모 화면은 `/healthz`가 502이거나 답이 없으면 `web`으로 적는다. 설계의 표에 없던 이름이다.
- D7: `secrets.sh delete`는 비밀값(SecureString)만 지운다. 알림의 상태 값은 Terraform이 지운다.
- 서버에는 바뀐 파일을 SSM으로 덮어썼다(push 전). 덮어쓴 파일은 모두 이전 커밋과 같았다.
- 대상 파일에 없던 것: 시간을 재는 `deploy/drills/server_alerts.py`, 로컬 상태 폴더를 `.env`에 쓰는 `deploy/drills/local_setup.sh`.
- 처음에 `check.sh`가 실행 권한 없이 커밋되어 서버 설치가 실패했다. 새 서버(E10)에서도 실패했을 것이다. 고쳤고, 테스트 계획에 넣었다.
- Slack 주소는 git 기록, Terraform 상태 파일, 함수의 압축 파일과 설정, 로그에서 0건이다.
- 아무 일 없는 1시간 동안 보낸 메시지는 0건이고 함수는 60번 돌았다.

## 확인 기록

2026-12-23 `/verify`. 고친 것:

- `handler.py`(D5): Slack이 실패한 뒤 고장이 풀리거나 다른 고장이 겹치면 메시지가 사라졌다. 보내지 못한 이름을 상태의 `due`에 두고, Slack이 받을 때까지 다시 보낸다.
- `handler.py`: 오류 응답의 본문이 도중에 끊기면 그 실행이 오류로 끝났다. 답이 없는 것으로 본다.
- `check.sh`(D2): Docker가 느리면 워커 확인이 60초까지 걸릴 수 있었고 디스크 확인에는 제한이 없었다. 이제 확인 하나의 제한이 모두 합쳐 30초다.
- `compose.yml`: Redis 컨테이너에 점검마다 끝난 `timeout` 프로세스가 하나씩 남았다(로컬에서 10번에 10개). `init: true`를 더한 뒤 0개다. PostgreSQL 컨테이너에는 남지 않는다.

반례 가운데 고치지 않은 것: 고장 도중 다른 것이 더 고장 나도 알리지 않는 것은 "위험" 표에 있는 선택이다. "2번 이어서"는 이름이 달라도 센다(D4). Slack이 받았는데 답이 늦으면 같은 메시지가 두 번 올 수 있다(D5).

## 벗어남

| # | 문서 문장(위치) | 코드가 대신 하는 것 | 이유(근거 파일:줄) | 승인 |
|---|---|---|---|---|
| 1 | "`/status.json`의 시각이 120초보다 오래되면"(D4) | `/status.json`을 읽을 수 없을 때도(404, 이상한 내용) 2번 이어서 보면 "서버 안 점검 결과를 읽을 수 없음"으로 알린다 | 문서가 정하지 않은 경우이고, 정상으로 보면 고장을 놓친다(`infra/alert/handler.py`의 `broken_by_status`) | 사용자, 2026-12-23 |
| 2 | "Redis를 얼려(`SIGSTOP`) 돌려 보니 26초에 끝났고 남은 프로세스는 없었다(로컬)"(구현 기록) | 끝난 `timeout` 프로세스가 Redis 컨테이너에 남았다. `init: true`로 고쳤다 | Alpine의 `timeout`이 만든 프로세스를 1번 프로세스인 Redis가 거두지 않는다(`deploy/compose.yml`의 `redis`) | 해당 없음, 동작 변화 없음 |
