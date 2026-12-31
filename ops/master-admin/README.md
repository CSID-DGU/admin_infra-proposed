# provi-master Admin 차트

`ops/master-admin/Chart`는 `provi-master` 단일 노드 관리 클러스터에 **Admin FE/BE와
Admin 전용 MySQL·Redis만** 배포한다. FARM/LAB Config Server의 DB, Redis, 사용자 Pod
자원은 만들지 않는다.

## 고정 경계

- Helm release: `master-admin`
- namespace: `provi-admin`
- node label: `provi.dgu.ac.kr/role=master-management`
- local PV: `/var/lib/provi/master-admin/{mysql,redis,backup}`
- 모든 PV의 reclaim policy: `Retain`
- 모든 PV/PVC와 StorageClass: `helm.sh/resource-policy: keep`
- Admin BE ServiceAccount token: 자동 마운트 금지
- 이미지: tag가 아닌 `repository@sha256:digest`만 허용
- Admin FE: Service는 80을 유지하지만 비루트 nginx Pod는 8080을 사용한다. initContainer가
  이미지의 `default.conf`에서 정확히 한 개의 `listen 80;`만 8080으로 바꾸고, 본체와
  initContainer 모두 추가 capability 없이 `drop: [ALL]`을 유지한다.
- Admin BE: 기본은 `ClusterIP`다. ACTIVE에서만 내부 `NodePort 31083`과
  `externalTrafficPolicy=Local`을 함께 열 수 있다. 기존 LAB-facing `30083`은 Master의
  전용 socket proxy가 이 내부 포트로 전달한다. NetworkPolicy는 LAB Pod CIDR,
  LAB-MGMT `192.168.1.198/32`, 해당 로컬 proxy 주소만 backend 8080에 허용한다.

Helm은 비밀번호나 애플리케이션 설정 Secret을 만들지 않는다. 아래 Secret은 배포 전에
별도 root-only 절차로 만들며, 값은 Git·values·Helm release history에 넣지 않는다.

| Secret | 계약 |
| --- | --- |
| `master-admin-database` | `mysql-root-password`, `mysql-username`, `mysql-password`, `redis-password` |
| `master-admin-be-config` | 비밀값을 제거·치환한 Admin BE 설정 및 필요한 환경변수 |
| `master-admin-farm-readonly` | 선택 사항. `kubeconfig` 키 하나인 FARM namespace 한정 읽기 전용 kubeconfig |
| `master-admin-lab-readonly` | 선택 사항. `kubeconfig` 키 하나인 LAB namespace 한정 읽기 전용 kubeconfig |
| `master-admin-wiki-deploy-key` | 선택 사항. `ssh-privatekey` 키 하나인 `admin_wiki` 저장소 읽기 전용 GitHub deploy key |

ACTIVE에서 LAB lifecycle 조회를 사용할 때는 `adminBackend.labReadOnlyCredential.enabled=true`를
명시한다. 이 경우 Secret은 `/etc/provi/kubeconfigs/lab-readonly.yaml`에 read-only로 마운트된다.
차트는 Secret 값을 만들거나 출력하지 않고 이름·key·고정 경로만 선언한다.

Frontend Service port는 80이지만 비루트 nginx container port는 8080이다. 따라서 Ingress
controller와 내부 probe를 허용하는 NetworkPolicy도 Pod의 실제 수신 포트인 TCP/8080을
연다. 별도의 수동 8080 허용 정책을 추가하지 않는다.

애플리케이션 chart 변경은 `provenance.infraSha`에 기록한다. MySQL/Redis Pod template은
`provenance.datastoreInfraSha`를 별도로 사용하므로, 애플리케이션 정본을 맞추는 작업만으로
데이터스토어가 롤링되지 않는다. ACTIVE 갱신에서는 현재 데이터스토어 annotation 값을
명시적으로 전달하고, 이미지·restore receipt·스토리지와 함께 변경되지 않았음을 검증한다.

## 관리자 위키

`wiki.enabled=true`(ACTIVE 전용)이면 `master-admin-wiki` Pod이 GitHub의 `admin_wiki` 문서를 1분마다 확인해 사이트로 만들고
`/wiki/`에서 제공한다. 문서만 바뀌면 다시 배포하지 않는다. `wiki.image`는 `admin_wiki` 저장소의 `Dockerfile`로 만든
image이고, `Dockerfile`이나 `docker/` 스크립트가 바뀔 때만 새로 배포한다.

- 접근: 이 Pod에는 인증이 없다. NetworkPolicy로 Admin FE에서 오는 요청만 받고, Admin FE nginx가 요청마다 Admin BE의
  `/api/auth/wiki-session`에 물어 서버 관리자만 통과시킨다. NodePort나 Ingress를 따로 만들지 않는다.
- 순서: 이 기능이 있는 Admin BE와 FE가 함께 있어야 열린다. 위키가 꺼져 있거나 멈춰도 Provi의 다른 화면은 그대로 동작한다.
- 저장소가 비공개면 `wiki.deployKey.enabled=true`로 켜고 위 Secret을 먼저 만든다. GitHub에는 TCP 443으로만 나간다.
- 만든 사이트는 `emptyDir`에 둔다. Pod이 새로 뜨면 문서를 다시 받아 만들며(약 2분), 배포 중에는 옛 Pod이 계속 응답한다.
- 지금 보이는 문서의 commit은 `/wiki/.source-revision`에서 확인한다.

## 데이터 보존 원칙

이 차트는 DB/Redis를 복사하거나 복구하지 않는다. 먼저 원본의 일관된 백업과 해시를
확보하고, `dataMode=RESTORE`에서 offline restore helper로 Retain PV 경로에 복구한다.
RESTORE는 FE/BE가 0대이고 Ingress가 없을 때만 렌더되며, MySQL/Redis를 데이터 적재에만
쓸 수 있게 연다. Redis RDB는 AOF가 켜진 빈 대상에 파일만 복사하면 로드되지 않으므로,
격리된 RESTORE 창에서 같은 digest의 Redis를 AOF 비활성 상태로 기동해 RDB와 값 지문을
검증하고, 메모리의 검증된 데이터로 AOF를 만든 뒤 일반 AOF 설정으로 두 번 재시작해
다시 검증해야 한다. 복구용 Pod를 만들기 전에 각 local PV 루트는 `999:999:0700`으로
미리 준비한다. MySQL/Redis Pod에는 `fsGroup`을 설정하지 않는다. kubelet의 재귀 소유권
변경이 복구 영수증을 바꾸지 못하게 하기 위해서다. Redis 설정 파일은 retained `/data`가
아니라 memory `emptyDir`인 `/run/redis`에
생성한다. 전용 initContainer가 이 tmpfs 하나만 `999:999:0700`으로 준비하며, Redis 본체는
UID/GID 999로 실행된다. 현재 모드의 `user default` ACL은 `reset on`으로 기존 기본 권한과
`nopass` 상태를 먼저 제거한 뒤 정확히 한 번만 생성한다.
따라서 tmpfs 쓰기 권한을 맞추기 위해 retained 데이터 볼륨이나 복구 영수증의 소유권을
변경하지 않는다. 복구가 끝나면 임시 파일을 먼저
검증한 뒤 각 PV 루트에 아래 `root:root:0444` 영수증을 원자적으로 설치한다. 시각은 UTC
RFC3339 초 단위다.

```text
artifact_sha256=<백업 아티팩트의 소문자 64-hex SHA-256>
verified_at=2026-11-28T12:34:56Z
```

SHADOW/ACTIVE의 datastore initContainer는 정확히 두 줄인지, 일반 파일이면서 심볼릭 링크가
아닌지, 링크 수가 1이고 `root:root:444`인지,
`expectedReceiptSha256`와 같은지 모두 확인한다. 하나라도 다르면 MySQL/Redis 본체가 시작되지
않는다. 복구 절차는 RESTORE Pod를 한 번 재기동한 뒤에도 이 메타데이터와 데이터 지문이
그대로인지 확인해야 한다. SHADOW의 MySQL은 `read_only`와 `super_read_only`, Redis는
read-only ACL로 다시 쓰기를 막는다.
Admin BE도 `PROVI_RUNTIME_MODE=SHADOW`, Flyway 비활성화, Hibernate `validate`, Hikari
read-only로 뜨며 Ingress를 만들 수 없다.

SHADOW Admin BE의 외부 egress는 FARM API/Config Server의 명시적 `/32` 주소와
`provi-monitoring` namespace 안의 전용 Prometheus Pod(9090)로만 연다. Monitoring 경로는
namespace selector와 정확한 Prometheus label을 함께 사용하므로 다른 namespace나 Pod로
확장되지 않는다.

ACTIVE Admin BE는 Master-local Prometheus 주소를 명령행에서 고정하며, SHADOW에서만
발급시트와 Slack membership 검사를 강제로 끈다. ACTIVE에서 FARM과 동일한 Google/Slack
HTTPS 및 SMTP submission 기능을 사용하려면 `backendExternalEgress.enabled=true`를 명시해야
한다. 이 egress는 private/link-local CIDR을 제외한 TCP 443·587만 허용한다. 공인 IP
`https://<ip>:30081`처럼 Host header가 고정되지 않는 기존 진입점을 넘길 때는 ACTIVE에서만
`ingress.allowHostless=true`를 명시할 수 있다.

`helm uninstall`은 데이터 삭제 절차가 아니다. keep annotation과 Retain policy로 PV/PVC를
남기지만, 운영에서는 uninstall 대신 검증된 이전 revision으로 rollback한다. PV 디렉터리를
지우거나 초기화하는 명령은 이 경로에 두지 않는다.

## 전환 순서

1. RESTORE: FE/BE 없이 일관된 MySQL/Redis 백업을 적재하고 영수증을 설치한다.
2. SHADOW: 원본은 writer로 유지하고, 영수증과 일치하는 clone을 read-only로 검증한다.
3. old writer를 정지하고 최종 MySQL dump/Redis snapshot을 만든 뒤 해시와 row/keyspace
   계약을 확인해 Master에 한 번 더 복구한다.
4. ACTIVE stage 1: `activation.confirmSingleWriter=true`, MySQL/Redis write 허용,
   `adminBackend.replicas=0`, `adminFrontend.replicas=0`, `ingress.enabled=false`로 DB만 검증한다.
5. ACTIVE stage 2: 같은 source SHA와 image digest를 유지한 채 FE/BE를 1대로 올린다.
6. 내부 probe가 끝난 뒤에만 Ingress를 켜고 기존 `30081` 경로를 넘긴다.

ACTIVE는 `activation.confirmSingleWriter=true`, `mysql.readOnly=false`,
`redis.readOnly=false`가 모두 아니면 렌더 단계에서 실패한다. source SHA와 이미지 digest는
Pod template annotation과 release contract ConfigMap에 기록되어 SHADOW와 ACTIVE 사이의
코드 drift를 검사할 수 있다.

## 로컬 검증

```bash
helm lint ops/master-admin/Chart \
  --namespace provi-admin \
  -f ops/master-admin/Chart/fixtures/values-shadow-test.yaml

helm template master-admin ops/master-admin/Chart \
  --namespace provi-admin \
  -f ops/master-admin/Chart/fixtures/values-shadow-test.yaml

pytest -q ops/master-admin/Chart/tests
```

fixture의 digest는 렌더 계약 검사용이며 실제 배포 image 선택을 대신하지 않는다. 특히
Admin BE는 `PROVI_RUNTIME_MODE` 안전장치를 포함한 새 commit으로 다시 build한 digest를 쓴다.
  FARM Config Server가 Master에서 신청 설정을 읽으려면 ACTIVE에서 `networkPolicy.allowFarmConfigCallback=true`를 설정한다. FARM 관리 노드의 SNAT 주소 `192.168.2.198/32`만 BE의 TCP/8080으로 허용하며 호출자는 FARM 클러스터 ID와 내부 토큰으로 인증한다.

## 위키 본문 편집

`wiki.editor.enabled=true`는 비공개 위키와 외부 HTTPS 통신을 사용하는 ACTIVE 환경에서만 켠다.
`wiki.editor.image`는 위키 저장소의 `editor/Dockerfile`로 만든 이미지의 저장소와 digest를 지정한다.
편집기는 Admin BE Pod의 루프백에만 바인딩하며 Provi가 확인한 관리자 정보만 전달받는다.
DB 설정과 Kubernetes 자격 증명은 마운트하지 않는다. GitHub의 해당 위키 전용 쓰기 키는
`master-admin-wiki-writer` Secret의 `ssh-privatekey`로 따로 설치한다. 기존 위키 동기화 키는 읽기 전용으로 유지한다.
