# FARM/LAB Config Server 배포 경계

기존에 설치된 FARM 또는 LAB Config Server Helm release만 읽기 전용으로 점검하거나, 같은 보호된 소스
커밋의 chart와 digest 고정 이미지를 함께 적용한다.
Admin FE/BE, MySQL, Redis, Secret, PVC와 사용자 Pod는 이 경로의 배포 대상이 아니다.

```bash
export KUBECONFIG=/etc/kubernetes/ci-deployer.conf

# Kubernetes 쓰기 없음
bash ops/cluster-config/deploy.sh --target farm --action probe
bash ops/cluster-config/deploy.sh --target lab --action probe

# 보호된 tag의 정확한 chart와 digest-pinned 이미지를 기존 release에 적용
bash ops/cluster-config/deploy.sh --target farm --action upgrade \
  --image-tag 0123456789abcdef0123456789abcdef01234567 \
  --image-digest sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
bash ops/cluster-config/deploy.sh --target lab --action upgrade \
  --image-tag 0123456789abcdef0123456789abcdef01234567 \
  --image-digest sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa

# Phase 7-B: writer=0 probe -> 1회 canary -> 전체 writer를 한 run에서 전환
bash ops/cluster-config/deploy.sh --target lab --action activate \
  --image-tag 0123456789abcdef0123456789abcdef01234567 \
  --image-digest sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --profile-sha256 bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --excluded-baseline-sha256 cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
```

FARM 명령은 `farm-mgmt`의 `svmanager`, LAB 명령은 `lab-mgmt`의 `svmanager`에서만 실행된다. 두 호스트 모두
root 소유, `svmanager` 그룹, mode `0640`인 `/etc/kubernetes/ci-deployer.conf`를 사용한다.

LAB은 Phase 7-B 전 API bootstrap 계약을 강제한다. `api.readOnly=true`와
`lab.lifecycleDependenciesReady=false`를 함께 저장해 HTTP 쓰기 메서드와 lifecycle dependency
활성화를 닫고 `/health.read_only=true`를 확인한다. 렌더링한 kind/name 목록도 API Deployment,
Service, ServiceAccount, 읽기 전용 RBAC와 Kerberos 빈 ConfigMap으로 제한한다.
`lab-config-ledger`·`lab-config-image-store` PVC를 사용하고,
LAB 전용 MySQL·Redis가 Ready인지를 확인하며, controller와 GPU/Kerberos CronJob, NFS, Kerberos, NAS, AD SSH,
사용자 홈 경로와 Admin BE callback은 비활성 상태여야 한다.
이 조건 중 하나라도 달라지면 probe와 upgrade 모두 중단한다.
같은 계약은 Helm chart의 `lab.lifecycleDependenciesReady=false` latch에도 결속되어 있다.
따라서 이 배포 스크립트를 우회해 Helm을 직접 실행하더라도 Storage/Kerberos/NFS나 lifecycle
writer 하나만 열린 혼합 values는 렌더 단계에서 거절된다. Phase 7-B가 끝나기 전에는 latch를
`true`로 바꾸지 않는다.

## Phase 7-B 전체 운영 전환

`activate`는 LAB 전용이며 다음 세 Helm revision을 한 workflow action에서 순서대로 소유한다.

1. `writer=0`: LAB Storage/Kerberos/NFS/helper profile을 모두 넣되 API는 read-only,
   controller와 두 CronJob은 0개다. 이 상태에서 dependency와 known_hosts를 먼저 검증한다.
2. `canary`: 일반 Admin BE API token에 더해 `X-Activation-Canary-Token`이 일치하는 쓰기만
   받고 controller는 정확히 1개, CronJob은 0개다. `lab-canary-phase7b` 예약 계정을
   root-owned profile이 지정한 cleanup node로 한 번만 생성하고, 실제 keytab 배포와 Pod별
   NFS attach/readiness/detach까지 통과한 뒤 회수한다.
3. `active`: canary가 완전히 회수된 뒤 canary gate를 제거하고 controller 1개와 두 CronJob을
   함께 활성화한다.

LAB1~4와 LAB6~9에만 `lab-node-v1 audit-runtime` 읽기 전용 helper 요청을 보낸다. helper 응답의 digest는
Docker container identity, `decs-lab-nfs-client`, 관련 mount와 systemd unit 상태를 포함해야 하며,
전환 전후 어느 관리 대상 노드의 digest라도 다르면 중단한다. LAB5/LAB10은 Config Server endpoint
inventory와 helper 설치/호출에서 완전히 제외한다. 두 노드는 운영자가 별도로 수집한 root-owned read-only
baseline의 digest만 activation 전에 검증하므로 기존 Docker workload, `decs-lab-nfs-client`, mount,
systemd state를 Config Server가 건드리지 않는다. activation 경로에는 `docker`, `systemctl`, `mount`, `umount`,
재부팅 또는 node drain 명령이 없으며 기존 LAB 비-Config Pod의 UID/node/restart count도 보존한다.

FARM의 `nas.farm`, `FARM\\user`, `/run/provi/nfs` 계약은 LAB에 재사용하지 않는다. LAB values는
각각 `lab-node-v1`, `lab-directory-v1`, `lab-storage-v1` forced-command profile, LAB 전용
idmap domain, `/run/provi/lab-*` mount root를 명시해야 한다. NFS data endpoint는 worker 전용
`100.100.100.100`, Storage management SSH는 Config Pod가 도달 가능한 `192.168.1.20:6953`으로
분리한다. 실측된 user storage root는 `/294t/dcloud/share/user-share`, NAS idmap short
domain은 lowercase `lab`이다. `/volume1/share`, `/294t/lab/users`와 FARM endpoint는 거절한다.
Config Server 원장은 Phase 7-A의 `lab-config-ledger` PVC를 계속 사용하므로
`nfs.kubeSharePath`는 비워 둔다. 관리 노드의 사용자 홈 mount 경로는 Phase 6에서 실측한
`/home/tako{index}/share/user-share`만 허용한다.
`known_hosts`는 optional이 아니며
`[192.168.1.20]:6953`의 ED25519 key가 물리 콘솔 확인 fingerprint
`SHA256:GX1HNVCCsmWDzMwqzTytn/odmctgfbTyOc5aKhAJfyM`과 일치해야 한다.
Config Server의 directory helper와 Kerberos KDC/admin 정본은 복원된 `lab-ad1`
`192.168.1.197` 하나다. directory SSH는 `lab-directory-helper@192.168.1.197:22`만
허용하고, `known_hosts`의 ED25519 fingerprint가 복원 시 확인한
`SHA256:5HJgoxV8ky7/JRombtK3fla+QXlfzS2AA6a4fo9u6jY`와 일치해야 한다. 여덟 managed
worker의 `lab-node-v1 probe`도 KDC `192.168.1.197:88`과 NFS
`100.100.100.100:2049` 도달성을 검증한다. `192.168.1.12:8082`는 LAB2 worker helper
inventory에만 남으며 directory/KDC endpoint로 재사용하지 않는다.

### 배포 전에 운영자가 별도로 제공할 입력

소스 저장소나 workflow 로그에는 실제 key, token, password, host fingerprint를 넣지 않는다.

- LAB-MGMT의 `/etc/provi/lab-config-server/phase7b-values.yaml`
  - metadata: `root:svmanager:0640`
  - endpoint/사용자/PVC/Secret 이름만 포함
  - GitHub workflow에는 비밀값이 아닌 SHA-256만 repository variable
    `LAB_PHASE7B_PROFILE_SHA256`로 전달
- LAB-MGMT의 `/etc/provi/lab-config-server/lab5-lab10-runtime-baseline`
  - metadata: `root:svmanager:0640`
  - LAB5/LAB10에서 운영자가 별도로 수집한 두 read-only digest만 포함
  - SHA-256은 repository variable `LAB_PHASE7B_EXCLUDED_BASELINE_SHA256`로 전달
- `provi.dgu.ac.kr/phase7b-ready=true` annotation과 정확한 key를 가진 Kubernetes Secret
  - `lab-config-server-infra-ssh/id_ed25519`
  - `lab-config-server-infra-ad-ssh/id_ed25519`
  - `lab-config-server-nas-ssh/id_ed25519`
  - `lab-config-server-ssh-known-hosts/known_hosts`
  - `lab-config-server-phase7b-canary-gate/token`
- 각 대상 호스트에 전용 locked/non-interactive helper account를 먼저 만들고,
  `ops/cluster-config/helpers/install-phase7b-forced-command.sh`를 role별로 실행해 LAB
  dispatcher·delegate·parameter profile을 no-clobber로 설치한다. account는 installer가
  생성하지 않으며 사전 검증에 실패하면 중단한다. rollback은
  `rollback-phase7b-forced-command.sh <role>`이 hash-bound 영수증으로 이번 설치 산출물만 회수한다.
  - `lab-node-v1`: `probe`, `audit-runtime`, `check-identity`, `deploy`, `remove`, `list`,
    `nfs-attach`, `nfs-detach`, `nfs-list`, `idmap-group-sync` exact allowlist
  - `lab-directory-v1`: `probe`, `create`, `await-replicated`, `delete`, `group-create`,
    `group-addmember`, `group-removemember` exact allowlist
  - `lab-storage-v1`: `probe`와 Config Server의 home stat/create/chown/chmod/delete,
    idmap group 조회, GSS flush, home-size exact allowlist
  - LAB5/LAB10에는 node helper를 설치하지 않는다. 설치/rollback은 기존
    `decs-lab-nfs-client`, Docker container, mount, systemd unit을 변경하지 않는다.

따라서 GitHub repository **Secret 추가는 필요 없다**. `admin_infra`의 LAB workflow에는
`activate` choice, image build 조건(`upgrade || activate`), 위 두 repository variable 전달만 별도 PR로
추가해야 한다. 이 저장소 변경은 해당 workflow를 임의로 수정하거나 실제 배포를 시작하지 않는다.

외부 포트 전달 구간도 클러스터별로 분리한다. FARM 사용자 Service는 `30000~30079`, LAB 사용자
Service는 `30130~32767`만 사용하고 `30080~30129`는 FARM 관리·인프라·Master 예외용으로 남긴다. LAB upgrade는
기존 Phase 7-A의 `nodeport.min=30000`을 입력값으로 한 번만 허용하지만, 렌더링과 적용에는
`nodeport.min=30130`, `nodeport.max=32767`을 강제하고 적용 직후 같은 값을 다시 확인한다. LAB probe는
처음부터 새 구간이 저장되어 있지 않으면 실패한다.

정적 chart 검사만 신뢰하지 않는다. probe와 upgrade 후에는 정확한
`system:serviceaccount:ailab-operation:lab-config-server` 권한을 API에 질의한다. 이 계정은 LAB namespace의
Pod·Pod log·Service·PVC·Event와 cluster Node, 전체 namespace Service에 대해 get/list/watch가 모두
가능해야 한다. 동시에 `pods/exec`의 get/create, Pod의 mutation, Secret·ConfigMap의
get/list/watch와 mutation은 모두 거부되어야 한다. chart 소유 Role·RoleBinding·두 ClusterRole·두
ClusterRoleBinding의 rules, subject, roleRef도 정확히 비교한다. 권한 질의가 오류 또는 빈 응답을
반환해도 검증은 실패한다.

기존 Phase 7-A release는 `api.readOnly`가 도입되기 전 이미지이므로 예외를 제한한다.
`probe`는 현재 Helm values의 `api.readOnly=true`와 현재 `/health.read_only=true`를 모두 요구해
구 bootstrap을 안전하다고 오판하지 않는다. `upgrade`만 legacy 또는 missing-latch release의 복구
bridge로 기존 latch 부재를 허용한다. 렌더링과 Helm 적용에는 `api.readOnly=true`와
`lab.lifecycleDependenciesReady=false`를 강제하고, 적용 직후에는 latch가 명시적인 `false`인지
엄격하게 다시 검증한다.

또한 Phase 7-A foundation이 이름만 남고 내용이 바뀐 상태를 허용하지 않는다.
`lab-config-local` StorageClass, 두 Retain PV/PVC의 정확한 volumeName·hostPath·용량·LAB-MGMT
affinity, MySQL `8.0.36`과 Redis `7.4-alpine`의 Recreate Deployment·hostPath·관리 노드 배치,
각 Service selector를 upgrade 전후에 모두 검증한다. Phase 7-A foundation에 포함된
`lab-config-mysql-ingress`와 `lab-config-redis-ingress` NetworkPolicy도 selector, 허용 source,
TCP port까지 정확히 비교한다.

이 진입점은 다음 작업을 하지 않는다.

- Helm release 신규 설치 또는 삭제
- 전체 proposed stack 실행
- 애플리케이션 Secret 생성·복사·교체(Helm 자체 release 이력 Secret은 기존 release upgrade/rollback 과정에서 갱신됨)
- DB·Redis·PVC 생성 또는 schema 변경
- `probe`/`upgrade`에서 Storage/Kerberos/NFS 연동 활성화(`activate`만 별도 단계 계약으로 수행)
- FARM과 LAB 간 설정 복사

`upgrade`는 기존 release의 계산된 values 전체를 rootless 임시 디렉터리에 mode `0600`으로 저장하고, 보호된
tag의 chart에 다시 주입하면서 image tag와 registry digest를 같은 source commit의 산출물로 고정한다. 즉 chart
변경도 명시적으로 적용되는 경로다. Helm 적용 중 실패하면 `--rollback-on-failure`를 사용하고, 적용 후의
health·values·writer gate·보호 Pod 검증이 실패해도 시작 직전 revision으로 명시적으로 rollback한다.

FARM은 새 작업과 CronJob 경쟁 조건을 막기 위해 Helm revision을 두 번 사용한다. 첫 revision이
`api.maintenance=true`, controller `replicas=0`, 두 CronJob `spec.suspend=true`를 함께 소유한 상태로
chart·image를 적용한다. API health와 조회는 유지하지만 새 HTTP 쓰기는 503으로 거절하며, 이 닫힌 구간에서
작업 원장·배치·사용자 workload 불변성을 검증한다. 모든 검증이 끝난 뒤 두 번째 revision이 동일한
chart·image에서 maintenance를 해제하고 controller 1개와 두 CronJob을 함께 복구한다. 이 최종 Helm 명령이
성공한 순간부터 새 사용자 작업이 접수될 수 있으므로 이후의 관찰 실패는 시작 전 revision으로 rollback하지
않는다. 재개 직후에는 missed schedule도 정상 실행될 수 있어 작업 idle이나 사용자 workload snapshot을 다시
실패 조건으로 삼지 않고 최종 values·배치 상태·관리 노드 배치·health만 확인한다.
FARM의 기존 immutable Deployment selector는 `legacy`, 신규 LAB release는 `release`로 각각 고정 검증한다.

`[CHANGE]`가 출력된 뒤에는 GitHub Actions run을 수동 취소하지 않는다. 스크립트는 오류·`INT`·`TERM`에서
직전 revision rollback과 API/controller/CronJob 복구를 시도하지만, runner 프로세스를 강제로 종료하면 그
trap을 완료할 수 없다. 이 경우 `/tmp/provi-cluster-config.*`의 mode `0700` 임시 디렉터리가 남을 수 있으므로
해당 run이 완전히 끝난 뒤 소유자·내용을 확인하고 별도로 정리한다. workflow 제한 시간은 정상 실패 경로의
drain·rollback·recovery를 포함하도록 120분이다.
