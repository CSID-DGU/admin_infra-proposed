# config-server 디렉토리

ContainerSSH가 사용자별 GPU Pod를 만들고 지우는 데 필요한 Flask 기반 설정 서버이다. 동일 이미지를 FARM/LAB에 각각 배포하며, 필수 `CLUSTER_ID`와 릴리스별 Helm 리소스로 두 클러스터를 구분한다. Kubernetes Pod/PVC/Service 생성, NodePort 할당, Linux 계정 파일 관리, 사용자 이미지 저장/로드 상태 기록을 담당한다.

LAB의 Storage/Kerberos/NFS/Admin BE 쓰기 연동 전 API bootstrap은
`CONFIG_API_READ_ONLY=true`로 실행한다. 이 모드에서는 인증 이후의 HTTP 쓰기 메서드를
`CONFIG_API_READ_ONLY` 오류로 거절하고 `/health`의 `read_only=true`로 상태를 노출한다.
FARM controlled upgrade 검증 중에는 별도 `CONFIG_API_MAINTENANCE=true`가 같은 쓰기 메서드를 503으로
막고 `/health`의 `maintenance=true`로 상태를 노출한다. 이때 controller와 CronJob도 Helm 값으로 정지한다.
차트는 동시에 Kubernetes 쓰기 RBAC와 controller/CronJob을 닫는다. 환경변수가 없으면
`false`이므로 기존 FARM 동작은 유지된다.

## 파일 구성

| 파일 | 역할 | 주요 입력 | 주요 출력/효과 |
| --- | --- | --- | --- |
| `main.py` | 운영용 Flask API 서버이다. 작업 등록·조회(`/operations/*`), Pod 삭제·마이그레이션·진행 상태, 그룹 추가, Swagger 문서를 제공한다. 계정·Pod 생성과 회수는 작업 경로로만 한다. | HTTP JSON 요청, WAS 사용자 설정, Prometheus metrics, MySQL, Kubernetes API, NFS 계정 파일 | JSON API 응답, Kubernetes Pod/Service/PVC 변경, MySQL NodePort allocation 변경, NFS 계정 파일 변경 |
| `request_models.py` | HTTP 요청 본문 모델(pydantic)과 검증 데코레이터이다. 경로 함수는 검증이 끝난 모델만 받고, 검증 실패는 한 가지 형식의 400으로 응답한다. Swagger 요청 스키마도 이 모델에서 만든다. | HTTP JSON 본문 | 검증된 모델 또는 400 `{error: INVALID_REQUEST, errors: [...]}` |
| `utils.py` | `main.py`가 사용하는 Kubernetes, MySQL, Docker image, 계정 파일, NFS 디렉토리 보조 함수 모음이다. | 환경변수, Flask `current_app.config`, Kubernetes API, NFS 파일, Docker CLI | DB connection, Pod/Service 조작, 파일 읽기/쓰기, 이미지 저장/로드 metadata, PVC 디렉토리 권한 변경 |
| `bg_img_redis.py` | 사용자 이미지 저장/로드 상태를 Redis에 기록하고 조회한다. | `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, username, 상태값 | Redis key `img:<username>`의 JSON metadata |
| `Dockerfile` | config-server 운영 이미지를 빌드한다. | 현재 디렉토리 소스, `requirements.txt` | Python 3.10 slim 기반 gunicorn 이미지 |
| `requirements.txt` | Python 런타임 의존성 목록이다. | pip | Flask, Kubernetes client, PyMySQL, Redis, requests, flasgger, gunicorn 설치 |
| `Makefile` | Helm 배포 shortcut을 둔 파일이다. | `make deploy`, Helm chart 경로 | config-server Helm upgrade/install 실행 |
| `base_etc/` | NFS 계정 파일이 비어 있을 때 seed로 쓰는 기본 passwd/group/shadow/bash 파일이다. | 기본 Linux 계정 템플릿 | `/kube_share` 하위 계정 파일 초기값 |
| `Chart/` | config-server 배포용 Helm chart이다. | Helm values | Deployment, Service, RBAC, ServiceAccount 리소스 |

## `main.py` API와 함수

| 이름 | 종류 | 역할 | 입력 | 출력/효과 |
| --- | --- | --- | --- | --- |
| `health` | route `GET /health` | 서버 상태와 배포 클러스터·읽기 전용 여부 확인 | 없음 | `status`, `run_mode`, `cluster_id`, `read_only`, HTTP 200 |
| `load_k8s` | function | in-cluster config를 우선 로드하고 실패 시 kubeconfig를 로드한다. | 없음 | Kubernetes client 설정 |
| `reconcile_nodeport_allocations` | function | MySQL의 `nodeport_allocations`와 실제 Kubernetes NodePort Service 상태를 동기화한다. | namespace | 삭제한 stale DB row 수 |
| `allocate_nodeports` | function | 요청된 내부 포트마다 사용 가능한 NodePort를 DB row lock으로 할당한다. | username, pod_name, node_name, port dict list | `internal_port`, `external_port`, `usage_purpose` 목록 |
| `release_nodeports` | function | 특정 Pod의 NodePort 할당 row를 삭제한다. | pod_name | DB row 삭제 |
| `_normalize_gid_list` | function | 단일 gid 또는 gid 목록을 int 목록으로 정규화한다. | raw gid 값 | `List[int]` |
| `_resolve_primary_group` | function | passwd/group 파일에서 사용자의 primary gid와 group name을 찾는다. | username, gid list | `(primary_gid, primary_group_name)` |
| `_get_sudo_allowed_commands` | function | 앱 설정의 sudo 허용 명령 목록을 가져온다. | 없음 | command string list |
| `_build_sudoers_policy` | function | 사용자별 sudoers 정책 라인을 생성한다. | username | 정책 문자열 또는 `None` |
| `_get_account_file_subpaths` | function | Pod에 mount할 계정 파일 subPath 목록을 만든다. | 없음 | subPath 문자열 목록 |
| `build_pod_spec` | function | ContainerSSH가 생성할 Kubernetes Pod spec과 NodePort 할당 결과를 만든다. | username, user_info, target_node, pod_name | ContainerSSH config wrapper dict, allocated ports |
| `delete_pod` | route `POST /delete-pod` | Pod, NodePort Service, NodePort DB row를 정리한다. | JSON `{"pod_name": ...}` | JSON `{status:"deleted"}` |
| `_migrate_internal` | function | 현재 Pod와 후보 노드 GPU 점수를 비교하고 더 좋은 노드로 이동한다. | request data dict | Flask JSON response |
| `migrate` | route `POST /migrate` | 사용자 Pod GPU 노드 마이그레이션을 lock으로 감싸 실행한다. | JSON `{"username":..., "nodes":[...], "min_improvement_ratio":...}` | migrated/skipped/error JSON |
| `create_or_resize_pvc` | route `POST /pvc` | 사용자/그룹 PVC를 생성하거나 기존 PVC 용량을 확장한다. | JSON `{"pvcs":[{"name","type","storage","pvc_name?"}]}` 또는 legacy username/storage | JSON `{results:[...]}` |
| `delete_pvc` | route `DELETE /pvc` | PVC와 연결 NFS 디렉토리를 삭제한다. | JSON `{"pvcs":[{"name","type","pvc_name?"}]}` 또는 legacy username/type | JSON `{results:[...]}` |
| `register_group_change` | route `POST /operations/group` | 공용 그룹 작업(op=create 생성, add 멤버 추가, remove 멤버 제거)을 등록하고 바로 202를 돌려준다. 제어기가 AD·계정 원장(group)·떠 있는 Pod를 차례로 맞춘다(`lifecycle_steps/group.py`). 이미 맞춰진 조각은 그대로 두므로 실패한 작업은 다시 등록하면 이어서 끝난다. 이름 충돌·없는 사용자나 그룹은 등록하지 않고 바로 거절한다. | JSON `request_id`, `op`, op별 `username`·`name`·`gid`·`members`·`groups` | 202 JSON `{request_id, job_id, status}`. 결과는 `GET /operations/group/<request_id>`(create는 `result.gid`) |
| `step_resolve_new_groups` | step (`lifecycle_steps/group.py`) | 생성 작업(`POST /operations/provision`)의 보조 그룹 중 `gid` 없이 온 것(admin_be가 "새로 만들기"로 DB에만 만든 승인 대기 그룹)에 gid를 정한다. 이름 검사(계정명 충돌 `GROUP_NAME_CONFLICTS_USER`, 이미지 예약 이름 `GROUP_NAME_RESERVED`) 뒤, 원장에 같은 이름의 공용 대역 줄이 있으면 그 gid를 이어받고(앞선 시도·같은 그룹을 고른 다른 신청이 남긴 줄), 없으면 공용 대역에서 발급해 멤버 없는 줄을 쓴다. 공용 대역 밖의 같은 이름은 `GROUP_NAME_EXISTS`로 실패. 새 그룹이 있을 때만 작업 맨 앞에 붙고, 이어하기 때도 매번 다시 돈다(`ALWAYS_RERUN`). 설정 조회의 null gid는 `step_fetch_user_config`가 이 값으로 채우고, 못 채우면 `GROUP_GID_UNRESOLVED`로 실패한다 | ctx `supp_groups`(`[{name, gid?}]`) | `supp_groups`의 gid 채움, 원장 group 줄·gid 발급 기록. 작업 결과 `result.groups`(`[{name, gid}]`, 보조 그룹 전부)로 admin_be에 돌려준다 |
| `step_await_nas_groups` | step (`lifecycle_steps/provision.py`) | 새 계정 생성 단계(`ACCOUNT_CREATE_STEPS`)의 마지막 단계다. 계정을 AD 그룹에 넣은 뒤, NAS 가 그 계정의 보조 그룹을 답할 때까지 기다리고 나서 컨테이너 단계로 넘어간다(#279). NAS 는 계정의 GSS 컨텍스트를 만들 때 그룹 목록을 한 번 정하고 GSS 컨텍스트 캐시를 지울 때까지 다시 조회하지 않으므로, NAS 가 새 멤버십을 답하기 전에 컨테이너가 뜨면 `id` 에는 그룹이 나와도 `group-dir-share` 가 거절된다. 기다리기 전에 진행 문구를 "NAS 공유 그룹 반영 확인 중"으로 바꾼다(stage 는 `started` 그대로) — 승인 화면의 "현재 단계"가 "요청 접수"에 머물러 멈춘 것처럼 보이지 않게 한다. `_wait_nas_groups` 가 첫 조회 전에 `NAS_GROUP_SETTLE_SEC`(기본 10초, AD 복제 시간)를 기다리고, NAS 에서 `id -G` 를 `NAS_GROUP_POLL_SEC`(기본 20초)마다 조회하며 `NAS_GROUP_WAIT_SEC`(기본 420초, NAS 가 조회 결과를 유지하는 300초보다 길게)까지 기다린다. 보조 그룹이 없는 신청과 AD 를 쓰지 않는 환경에서는 건너뛴다. 읽기만 하므로 다시 돌려도 된다(`RERUN_SAFE`). | ctx(`name`, `supp_groups`) | 없음. NAS 가 답하면 `operation_log` 에 `resource_type=nas_groups` SUCCESS 행(`error_detail` 에 조회 횟수)을 남긴다. 한도 안에 답하지 않거나 NAS 조회가 실패해도 작업을 실패시키지 않는다 — `NAS_GROUPS_UNCONFIRMED` FAIL 행을 남기고 NAS GSS 캐시 온디맨드 flush(`trigger_nas_gss_flush_ondemand`)를 띄운 뒤 다음 단계로 넘어간다 |
| `_attach_pod_nfs` | function | Pod 별 독립 NFS client. Kerberos 를 쓰는 환경이면 새로 만드는 사용자 Pod 는 항상 이것을 쓴다(`pod_nfs_enabled`, 배포 설정으로 끄는 값은 없다). `build_pod_spec` 이 Kerberos 배포(`_deploy_krb5_to_farm`) 바로 뒤에 부른다. 노드의 `ailab-krb5-admin nfs-attach <계정> <uid> <네임스페이스> <Pod>` 를 실행해 그 Pod 전용 NFS client 로 Storage 서버를 마운트하게 하고, Pod 는 노드가 마운트해 둔 것(`/home/tako<N>/share/user`) 대신 그 마운트(`/run/provi/nfs/<네임스페이스>/<Pod>`)를 `/home` 으로 받는다(hostPath `type: Directory` — 경로가 없으면 컨테이너가 시작되지 않는다). LAB mount source는 NFS 서비스 SPN과 같은 `lab-storage.lab.decs.internal`이고 실제 연결 주소는 `100.100.100.100`이다. Pod netns는 Storage 대역뿐 아니라 KDC `192.168.1.197/32`에도 별도 route/SNAT/FORWARD를 가져야 rpc.gssd가 서비스 티켓을 받을 수 있다. 노드가 Pod 마다 NFS client 와 TCP 연결을 따로 가지므로 한 Pod 의 대량 쓰기가 다른 Pod 의 요청을 늦추지 않는다. 같은 Pod 이름으로 다시 부르면 노드가 이미 만든 것을 그대로 답한다. 부르기 전에 진행 문구를 "홈 디렉터리 NFS 연결 중 (node=…)"으로 바꾸고(stage 는 화면이 아는 `deploying_krb5` 그대로), 실패하면 실패 문구를 "pod spec 생성 실패" 대신 "홈 디렉터리 NFS 연결 실패"로 남긴다 — 승인 화면이 이 문구를 "현재 단계"와 실패 원인으로 보여 준다. Kerberos 를 쓰지 않는 환경에서는 부르지 않는다. 노드 스크립트는 admin_infra_server `kerberos-nfs/script/farm/provi-pod-nfs` 다. | username, uid, node_name, pod_name | 노드 경로. `operation_log` 에 `ATTACH_POD_NFS`(`resource_type=pod_nfs`) 행. 노드가 실패를 답하면 `PodNfsError`(이유는 노드가 답한 것) → `POD_NFS_ATTACH_FAILED` 행을 남기고 Pod 를 만들지 않는다 |
| `release_pod_nfs` · `step_detach_pod_nfs` | function · step (`lifecycle_steps/revoke.py`) | Pod 삭제를 요청한 뒤 그 Pod 전용 NFS client 를 노드에서 지운다(`nfs-detach <네임스페이스> <Pod>`). 부르는 곳은 세 군데다 — 회수(`POD_DELETE_STEPS` 에서 Pod 삭제 뒤, keytab 정리 앞), 재시작·노드 이동의 기존 Pod 정리(`step_migrate_cleanup_old`), 생성 실패 정리(`_cleanup_create_failure`). 지울지는 지우는 Pod 가 `/home` 을 어디서 받았는지로 정한다(`pod_uses_nfs_client`) — 이 기능을 넣기 전에 노드의 NFS client 마운트로 만든 Pod 는 노드에서 정리할 것이 없다. 컨테이너가 끝나기 전에는 노드가 `busy` 로 답하고 아무것도 지우지 않으므로 `POD_NFS_DETACH_WAIT_SEC`(기본 60초) 동안 `POD_NFS_DETACH_POLL_SEC`(기본 3초)마다 다시 부른다. 재시작·노드 이동에서는 그동안 진행 문구를 "기존 컨테이너의 NFS 연결 정리 중"으로 둔다(새 컨테이너는 이미 쓸 수 있으므로 stage 는 `ready` 그대로). | node_name, pod_name, request_id, username | `removed`·`absent`·`busy`·`failed`. 예외를 올리지 않는다 — 지우지 못해도 호출한 작업은 계속하고 `DETACH_POD_NFS` FAIL 행(`POD_NFS_BUSY` 또는 `POD_NFS_DETACH_FAILED`)만 남긴다. 남은 것은 `reconcile_pod_nfs` 가 지운다 |
| `reconcile_pod_nfs` | function (`reconcile_krb5.py`, CronJob `krb5-reconcile`) | 노드마다 `nfs-list` 를 읽어 이 스택의 네임스페이스로 만든 것 중 Pod 가 없는 것을 `nfs-detach <네임스페이스> <Pod> 600` 으로 지운다. 삭제 때 `busy`·접속 실패로 남은 것, 작업이 도중에 죽어 남은 것, 이 서버를 거치지 않고 지워진 Pod 의 것을 치운다. 마지막 `nfs-attach` 뒤 600초가 지나지 않은 것은 노드가 지우지 않는다 — `nfs-attach` 는 Pod 를 만들기 직전에 불리므로 그 사이에 지우면 곧 생길 Pod 가 없는 경로를 받는다. Pod 목록을 조회하지 못하면 아무것도 지우지 않는다. Kerberos 가 꺼져 있으면 돌지 않는다. | 없음 | 없음(로그 `[POD NFS RECONCILE]`) |
| `register_password_change` | route `POST /operations/password` | 로그인 비밀번호 교체 작업을 등록하고 바로 202를 돌려준다. 제어기가 계정 원장(shadow)·모든 계정 Secret·떠 있는 Pod의 해시를 바꾸고(`lifecycle_steps/password.py`), 중간에 실패하면 옛 해시로 되돌린 뒤 작업을 실패로 끝낸다(`rolled_back`). 해시는 Pod에 표준입력으로 넘긴다. 결과는 `GET /operations/password/<request_id>`. | JSON `request_id`(비밀번호 재설정 신청 번호), `username`, `passwd_hash`(SHA-512 crypt) | 202 JSON `{request_id,job_id,status}` |

## `utils.py` 클래스와 함수

| 이름 | 종류 | 역할 | 입력 | 출력/효과 |
| --- | --- | --- | --- | --- |
| `LockedFile` | class | NFS 파일을 조작할 때 `/tmp` lock 파일로 shared/exclusive lock을 잡는 context manager이다. | path, mode | open file object, 종료 시 unlock |
| `get_db_connection` | function | PyMySQL connection을 생성한다. | `DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | transaction mode DB connection |
| `load_k8s`, `resolve_k8s_node_name`, `is_pod_ready`, `get_existing_pod`, `generate_pod_name`, `delete_pod_util` | function group | Kubernetes 설정 로드, 노드명 정규화, Pod readiness/존재 확인, Pod 이름 생성/삭제를 수행한다. | namespace, username, pod object/name, node candidate | 정규화된 노드명, Pod명, bool, Kubernetes API 변경 |
| `create_nodeport_services`, `delete_nodeport_services` | function | 사용자 Pod별 NodePort Service를 생성/삭제한다. | username, namespace, pod_name, port mapping list | Kubernetes Service 생성/삭제 |
| `load_user_image`, `commit_and_save_user_image` | function | 저장된 사용자 tar 이미지를 로드하거나 Pod 내부 `save_image.sh`를 실행해 이미지를 저장한다. | username, base image, pod_name, namespace | 사용할 image name, Redis metadata, tar 이미지 저장 |
| `_local_lockfile_path` | function | NFS 경로에 대응하는 로컬 lock 파일 경로를 만든다. | NFS path | `/tmp/cssh_lock...` path |
| `ensure_dir`, `ensure_file`, `ensure_seeded_file`, `ensure_etc_layout`, `ensure_sudoers_dir` | function group | 계정 파일 디렉토리와 seed 파일을 준비한다. | path, template name | 디렉토리/파일 생성 또는 초기 내용 복사 |
| `read_passwd_lines`, `write_passwd_lines`, `parse_passwd_line`, `format_passwd_entry` | function group | passwd 파일을 읽고 쓰며 행과 dict를 상호 변환한다. | passwd lines 또는 entry dict | passwd line list 또는 formatted line |
| `read_group_lines`, `write_group_lines`, `parse_group_line`, `format_group_entry` | function group | group 파일을 읽고 쓰며 멤버 목록을 dict로 변환한다. | group lines 또는 entry dict | group line list 또는 formatted line |
| `read_shadow_lines`, `write_shadow_lines`, `parse_shadow_line`, `format_shadow_entry` | function group | shadow 파일을 읽고 쓰며 패스워드 aging 필드를 변환한다. | shadow lines 또는 entry dict | shadow line list 또는 formatted line |
| `create_directory_with_permissions`, `delete_directory_if_exists` | function | CSI 서브디렉터리(`NFS_SHARE_ROOT`/user/ 또는 …/group-volumes/)에 대해 권한을 맞추거나 삭제한다. | PVC 이름·타입·lookup 이름 | 디렉터리 생성(chown/chmod) 또는 삭제 |
| `get_node_gpu_score`, `select_best_node_from_prometheus` | function | Prometheus query로 GPU 노드 부하 점수를 계산하고 최적 노드를 고른다. | node list, Prometheus URL, timeout | score float 또는 best node |

## `bg_img_redis.py` 함수

| 함수 | 역할 | 입력 | 출력/효과 |
| --- | --- | --- | --- |
| `save_image_metadata` | 사용자 이미지 상태를 Redis에 저장한다. | username, status, size_mb, version, path | 저장된 dict |
| `get_image_metadata` | 특정 사용자 이미지 metadata를 조회한다. | username | dict 또는 `None` |
| `get_all_images` | `img:*` key 전체를 사용자명 기준 dict로 반환한다. | 없음 | `{username: metadata}` |
| `delete_image_metadata` | 특정 사용자 이미지 metadata를 삭제한다. | username | Redis key 삭제 |

## `main.py` 주요 함수 동작 상세

아래 함수들은 config-server의 핵심 실행 경로이다. 위의 표는 그대로 함수 목록을 빠르게 보는 용도이고, 이 섹션은 실제로 어떤 순서로 동작하는지 이해하기 위한 설명이다.

### `create_pod`

`POST /create-pod` 요청을 받아 사용자 작업용 Kubernetes Pod를 실제로 생성하는 가장 중요한 API이다. 입력은 JSON body의 `username`이고, 정상 처리되면 새 Pod 이름, 배치된 노드, 할당된 NodePort 목록을 반환한다.

동작 순서는 다음과 같다.

1. 요청 body에서 `username`을 읽고 없으면 400을 반환한다.
2. `WAS_URL_TEMPLATE`에 username을 넣어 외부 WAS에서 사용자 설정을 조회한다. 여기에는 사용할 이미지, UID/GID, 접근 가능한 GPU 노드 목록, 자원 제한, 추가 포트 등이 들어온다고 가정한다.
3. `generate_pod_name()`으로 `containerssh-<username>-<random>` 형식의 Pod 이름을 만든다.
4. Kubernetes API로 같은 이름의 Pod가 이미 있는지 확인한다. 충돌하면 409를 반환한다.
5. WAS에서 받은 `gpu_nodes`를 후보 노드 목록으로 만들고, `select_best_node_from_prometheus()`로 GPU 사용량 점수가 가장 낮은 노드를 고른다.
6. `build_pod_spec()`를 호출해 Kubernetes Pod spec과 NodePort 할당 결과를 만든다. 이 단계 안에서 계정 파일 준비, 이미지 선택, PVC mount, GPU device mount, NodePort DB 할당이 함께 처리된다.
7. Kubernetes에 Pod를 생성하고 최대 60초 동안 Ready 상태를 기다린다.
8. Pod가 Ready가 되면 `create_nodeport_services()`로 SSH/Jupyter/추가 포트용 NodePort Service를 생성한다.
9. 성공하면 `{status, node, pod_name, ports}`를 201로 반환한다.

실패 처리도 중요하다. Pod 생성, Ready 대기, Service 생성 중 문제가 생기면 `release_nodeports()`로 DB에 잡아둔 포트를 해제하고, 생성된 Pod가 있으면 삭제를 시도한다. 즉, `create_pod()`는 Pod와 NodePort DB 상태가 어긋나지 않도록 `progress` 성격의 정리를 포함한다.

### `build_pod_spec`

`create_pod()`와 `migrate()`가 공통으로 사용하는 Pod spec 생성 함수이다. 입력은 username, WAS에서 받은 `user_info`, target node, pod name이다. 출력은 ContainerSSH가 이해하는 config wrapper와 실제 할당된 port 목록이다.

주요 처리 흐름은 다음과 같다.

1. `ensure_etc_layout()`로 `/kube_share` 계정 파일 구조를 준비한다. 비어 있는 passwd/group/shadow/bash 파일은 `base_etc/` 템플릿으로 채운다.
2. `resolve_k8s_node_name()`으로 target node가 실제 cluster node와 매칭되는지 확인하고 소문자 기준 이름으로 정규화한다.
3. `load_user_image()`로 `/image-store/images/user-<username>.tar`가 있으면 사용자 저장 이미지를 로드하고, 없거나 실패하면 WAS가 준 base image를 사용한다.
4. passwd/group 파일을 읽어 사용자의 primary gid와 group name을 결정한다.
5. 기본 포트 22(ssh), 8888(jupyter)에 WAS의 `additional_ports`를 더한 뒤 `allocate_nodeports()`로 외부 NodePort를 선점한다.
6. 선택된 GPU 노드 정보에서 CPU, memory, GPU 개수를 읽고 resource limit과 GPU device hostPath mount를 구성한다.
7. 사용자 홈 PVC, image-store PVC, 계정 파일(passwd/group/shadow/bashrc/bash_logout/sudoers)을 volume과 volumeMount로 추가한다.
8. 최종 Pod metadata, container env, resource, volume spec을 dict로 만들어 반환한다.

이 함수에서 NodePort 할당이 이미 일어나므로, spec 생성 후 예외가 발생하면 `release_nodeports()`를 호출해 DB allocation을 되돌린다. 따라서 이 함수는 단순 dict builder가 아니라 "Pod 생성 전에 필요한 외부 상태를 일부 선점하는 함수"로 이해하는 편이 정확하다.

### `allocate_nodeports`

사용자 Pod 내부 포트와 외부 NodePort를 연결하기 위해 MySQL `nodeport_allocations` table에 포트 점유 정보를 저장한다. 입력은 username, pod name, node name, 내부 포트 목록이다.

처음에는 `reconcile_nodeport_allocations()`를 호출해 MySQL에는 남아 있지만 Kubernetes에는 Service가 없는 stale allocation을 정리한다. 이 reconcile은 5분 throttle이 걸려 있어 매 요청마다 Kubernetes와 DB를 과하게 스캔하지 않는다. Service보다 행이 먼저 들어가므로, 생성 중인 Pod의 행을 지우지 않도록 가장 최근 행이 15분(`_NODEPORT_STALE_GRACE_SEC`)보다 오래된 Pod만 정리한다.

그 다음 MySQL transaction에서 `SELECT node_port FROM nodeport_allocations FOR UPDATE`를 실행해 현재 사용 중인 포트를 row lock으로 잡는다. 사용 가능한 범위는 30000부터 32767까지이고, 요청 포트 수만큼 비어 있는 포트를 골라 insert한다. 모든 insert가 끝나면 commit하고, 실패하면 rollback한다.

이 함수의 반환값은 다음 형태의 list이다.

```json
[
  {"internal_port": 22, "external_port": 30001, "usage_purpose": "ssh"},
  {"internal_port": 8888, "external_port": 30002, "usage_purpose": "jupyter"}
]
```

### `delete_pod`

`POST /delete-pod` 요청을 받아 사용자 Pod와 연결 리소스를 정리한다. 입력은 JSON body의 `pod_name`이다.

처리 순서는 NodePort Service 삭제, NodePort DB allocation 해제, Kubernetes Pod 삭제이다. Pod 이름은 `containerssh-`로 시작해야 하며, 이름 형식이 맞지 않으면 400을 반환한다. Pod 이름에서 username을 파싱하지만, 현재 삭제 동작의 핵심 key는 username이 아니라 pod_name이다.

응답의 `progress`는 실제 rollback 수행 결과가 아니라 처리 단계 완료 여부를 담는다. `podDeleteRequested`는 삭제 요청이 K8s에 수락됐는지, `podDeleted`는 watch로 실제 삭제 완료를 확인했는지, `already_absent`는 대상이 원래 없던 경우인지 구분한다. timeout이면 `POD_DELETE_TIMEOUT`으로 응답하고 `podDeleted`는 `false`로 남긴다.

이 함수는 `create_pod()`의 반대 방향 정리 함수이다. 운영 중 수동 삭제가 필요할 때는 Pod만 직접 삭제하기보다 이 API를 통해 Service와 DB allocation까지 같이 정리하는 것이 안전하다.

### `migrate`와 `_migrate_internal`

`POST /migrate`는 실행 중인 사용자 Pod를 더 나은 GPU 노드로 옮기는 API이다. `migrate()` 자체는 username 기준 lock 파일(`/tmp/migrate-<username>.lock`)을 잡아 같은 사용자의 migration이 동시에 실행되지 않게 하고, 실제 로직은 `_migrate_internal()`이 처리한다.

`_migrate_internal()`은 먼저 현재 실행 중인 Pod를 찾고, 요청으로 받은 후보 노드 목록을 실제 Kubernetes node 이름으로 정규화한다. 현재 노드가 후보 목록에 없으면 잘못된 요청으로 보고, 후보가 현재 노드뿐이면 skip한다.

그 다음 Prometheus GPU score를 현재 노드와 다른 후보 노드들에 대해 계산한다. 가장 좋은 후보 노드의 점수가 현재 노드보다 `min_improvement_ratio`만큼 충분히 좋아야 migration을 진행한다. 개선 폭이 부족하면 Pod를 건드리지 않고 skip 응답을 반환한다.

실제 migration이 진행되면 기존 Pod 안에서 `commit_and_save_user_image()`를 실행해 사용자 상태를 image-store에 저장하고, 새 Pod 이름을 만든 뒤 `build_pod_spec()`와 Kubernetes API로 새 Pod를 생성한다. 새 Pod가 Ready가 되고 NodePort Service 생성까지 성공하면 기존 Pod의 Service, DB allocation, Pod를 삭제한다. 새 Pod 생성이나 Service 생성이 실패하면 새 Pod와 새 NodePort allocation을 정리하고 오류를 반환한다.

### `create_or_resize_pvc`

`POST /pvc`는 사용자 또는 그룹 PVC를 생성하거나 기존 PVC 용량을 확장한다. 표준 입력은 `pvcs` 배열이고, 예전 호출 방식인 `username`/`storage`도 user PVC 요청으로 변환해 처리한다.

각 PVC 요청마다 `name`, `type`, `storage`, optional `pvc_name`을 읽는다. `type`은 `user` 또는 `group`만 허용한다. PVC 이름은 직접 받은 `pvc_name`이 있으면 그것을 쓰고, 없으면 user는 `pvc-<name>-share`, group은 `pvc-<name>-group-share`로 만든다.

이미 PVC가 있으면 Kubernetes patch API로 storage request를 수정해 resize한다. 없으면 새 PVC를 만들고 최대 30초 동안 Bound 상태와 PV 이름을 기다린다. Bound 후 `create_directory_with_permissions(pvc_name, type, name)`로 `/kube_share` 마운트 아래 CSI 경로(`user/<pvc>` 또는 `group-volumes/<pvc>`)의 소유권을 맞춘다. 여러 PVC를 한 요청에서 처리하므로 응답은 항상 `results` 배열 중심이다.

모든 항목이 성공하면 HTTP 200을 반환한다. 요청 자체가 비어 있으면 HTTP 400을 반환하고, batch 처리 결과 중 `error`가 하나라도 있으면 HTTP 500을 반환한다. 실패 항목은 BE가 매핑할 수 있도록 `step`, `error`, `detail`, `progress`, `name`, `type` 필드를 포함한다. Kubernetes API 예외인 경우 `k8s_status`, `k8s_reason`도 함께 포함한다.

### `create_user`

`PUT /accounts/users`는 Pod 안에 mount될 Linux 계정 파일을 갱신하는 API이다. 실제 OS의 `/etc/passwd`를 직접 수정하는 것이 아니라, config-server가 관리하는 NFS 계정 파일(`/kube_share/passwd`, `/kube_share/group`, `/kube_share/shadow`, 선택적으로 `/kube_share/sudoers.d/<user>`)을 수정한다.

필수 입력은 `name`, `uid`, `gid`, `passwd_sha512`이다. 먼저 passwd에 같은 사용자가 있는지 확인하고, 없으면 passwd entry를 추가한다. 그 다음 primary group name과 gid를 기준으로 group entry가 없으면 새로 만든다. shadow에는 전달받은 SHA-512 crypt 패스워드와 password aging 기본값을 넣는다.

`SUDO_ALLOWED_COMMANDS` 설정이 있으면 `_build_sudoers_policy()`가 password-protected sudo whitelist 정책을 만들고, 사용자별 sudoers 파일을 `0440` 권한으로 생성한다. 이 API로 만든 계정 정보는 이후 `build_pod_spec()`에서 Pod에 read-only subPath mount되어 컨테이너 내부의 `/etc/passwd`, `/etc/group`, `/etc/shadow`처럼 보이게 된다.

#### 제어기 작업에서 계정 단계 도중 중단됐을 때 (#210)

제어기가 실행하는 생성 작업(NoProbe·Full)에서 계정 단계(`step_create_account`)는 이 이름의 계정이 없음을 잠금 안에서 확인하고 uid를 정한 직후, 계정 파일에 쓰기 **전에** 그 작업의 진행 기록(`job_control.saved_ctx`)에 쓰기 시작 표시 `account_write_started`(= 정한 uid)를 남긴다. 계정 단계 도중 제어기가 죽으면 이어받은 제어기는 계정 단계를 다시 실행하기 전에 `_judge_interrupted_account`(`application/jobs.py`)로 판정한다.

| 이어받을 때 본 상태 | 처리 |
| --- | --- |
| 표시 없음 | 이 작업은 계정 파일에 쓰지 않았다. 계정 단계를 그대로 실행한다(같은 이름 계정은 예전 신청이 만든 것이므로 지금처럼 `USER_ALREADY_EXISTS`) |
| 표시 있음, 계정 없음 | 쓰기 전에 죽었다. 계정 단계를 그대로 실행한다 |
| 표시 있음, 이름·uid 일치, passwd·group(개인·보조)·shadow·sudoers 모두 있음 | 이 작업이 끝까지 쓴 계정이다. `CREATE_ACCOUNT SUCCESS`(error_detail에 `resumed`)를 남기고 다음 단계로 간다 |
| 표시 있음, 이름·uid 일치, 일부 빠짐 | 이 작업이 쓰다 만 계정이다. `_rollback_user(name, primary_gid=…)`로 치우고(개인 그룹 이름이 사용자명과 달라도 그 gid의 빈 개인 그룹까지) 계정 단계를 다시 실행한다 |
| 표시 있음, 이름은 있는데 uid가 다름 | 이 작업은 쓰지 못했고 같은 사람의 다른 신청이 그 사이 만든 계정이다(admin_be는 같은 사람의 신청을 동시에 승인할 수 있다). 표시 없음과 같이 그대로 실행해 계정을 건드리지 않고 `USER_ALREADY_EXISTS`로 실패한다 → admin_be가 신청을 PENDING으로 되돌리고 재승인 때 재사용한다 |
| 계정 파일을 읽지 못함 | 판정하지 않고 `DEGRADED`(`reason=OBSERVE_FAILED`)로 넘긴다 — 결과 불명 관찰 실패와 같은 규칙 |

- 판정과 치우기는 계정 파일 잠금(`ledger_lock`) 안에서 한다. lease가 넘어간 뒤에도 옛 소유자가 아직 쓰는 중일 수 있다.
- 표시는 계정 파일 잠금을 쥔 채 로그 DB에 기록하므로 이 기록(`record_step(..., timeouts=CHECKPOINT_DB_TIMEOUTS)`)에만 시간 제한을 둔다(`JOB_CONTROL_DB_CONNECT_TIMEOUT_SEC` 기본 5초, `JOB_CONTROL_DB_RW_TIMEOUT_SEC` 기본 10초). 기록이 실패하면 아무것도 쓰지 않은 채 `CHECKPOINT_FAILED`로 남기고 재시도한다. 소유권을 잃었으면(`LeaseLost`) 쓰지 않고 물러난다.
- MySQL은 값이 바뀌지 않은 UPDATE를 0행으로 돌려준다(FOUND_ROWS 미사용). `record_step`은 0행이면 소유자를 다시 읽어, 같은 값을 다시 기록한 소유자를 `LeaseLost`로 오판하지 않는다.

- 알려진 한계: 예전에 계정이 있던 사람은 동시에 승인된 두 신청이 같은 uid(`expected_uid`)를 되돌려 받을 수 있다. 표시만 남기고 죽은 작업이 다른 신청이 쓴 계정을 자기 것으로 보고 이어갈 수 있으며, 그 작업이 Kerberos 단계 뒤에 실패하면 보상이 그 계정을 지우려 할 수 있다(다른 컨테이너가 떠 있으면 `ACCOUNT_IN_USE`로 보류). uid만으로는 가릴 수 없어, 계정 생성 작업이 도는 동안 같은 사람의 승인을 막는 것은 admin_be 몫이다.

baseline은 운영의 "죽으면 끝"을 재현해야 하므로 표시를 남기지 않고 판정도 하지 않는다.

#### 계정 회수에서 계정이 이미 없을 때 (#213)

회수 작업(`POST /operations/revoke`)은 요청 값에 따라 **컨테이너 회수**(`pod_name`, `delete_account=false`: 그 Pod·Service·포트·그 노드 keytab만, 계정은 그대로)와 **계정 회수**(`username`·`node_name`, `delete_account=true`: 회수 가능 확인 → 계정 삭제 → Kerberos 정리)로 나뉜다. admin_be는 컨테이너 회수가 모두 끝난 뒤 사용자가 쓴 노드마다 계정 회수를 하나씩 등록한다(admin_be #600). 계정 파일은 스택에 하나라, 두 번째 노드부터는 계정이 이미 없다.

NoProbe·Full에서 계정 삭제(`step_delete_account`)는 계정 파일에 사용자가 없고 **지운 증거**가 있으면 목표 도달로 보고 성공으로 넘긴다. passwd만 지워지고 남은 shadow 줄·개인 그룹 줄·그룹 멤버십은 치운다(`_remove_account_leftovers`, 공용 그룹 줄은 남김). 작업 기록은 `DELETE_ACCOUNT SUCCESS`에 error_detail `{"already_absent": true, "deleted_by": {...}, "leftovers_removed": [...]}`로 실제 삭제와 구분한다. 뒤의 Kerberos 정리(그 노드 keytab)와 Full의 회수 확인까지 진행한다. 회수 가능 확인(`ACCOUNT_IN_USE`·`ACCOUNT_NODE_UNKNOWN` 보류)은 그대로다.

지운 증거(`_account_deletion_evidence`): 계정 파일에 없다는 사실만으로는 믿지 않는다 — 계정 파일이 비었거나 잘못 읽혔거나, 없던 사용자를 회수하라는 요청일 수 있다. 계정 파일과 다른 정보원인 작업 기록에서, 이 사용자의 마지막 계정 생성(`CREATE_ACCOUNT SUCCESS`, 없으면 처음부터) 이후 계정 파일을 실제로 고친 삭제 — `DELETE_ACCOUNT SUCCESS`(이미 없음으로 넘긴 것 제외) 또는 쓰기 도중 실패 `ACCOUNT_FILE_WRITE_FAILED` — 가 있어야 한다. 계정 파일을 쓴 뒤 기록을 남기기 전에 제어기가 죽은 삭제는 증거가 없어 실패로 남는다.

조회 자체(로그 DB 연결·쿼리)가 실패하면 "증거 없음"으로 확정하지 않는다 — `_EvidenceLookupFailed`를 던져 503으로 올리고, 이 단계의 일반 재시도(`STEP_MAX_ATTEMPTS`)를 그대로 태운다. 다 써도 안 되면 자원을 임의로 결론짓지 않고 DEGRADED로 관리자에게 넘긴다. 증거를 못 찾았을 때(조회는 됐지만 기록이 없음)는 NoProbe·Full에서 baseline과 다른 코드 `ACCOUNT_ABSENT_UNVERIFIED`(404)로 실패한다 — baseline과 같은 `USER_NOT_FOUND`를 쓰면 admin_be(`OperationJobService.isAccountAlreadyAbsent`)가 이것도 회수 완료로 읽어 이 구분이 무력해지기 때문이다.

성공 기록(`DELETE_ACCOUNT SUCCESS`)은 계정 파일 잠금을 쥔 채 남기므로(#213, 동시 실행 시 다음 노드의 증거로 쓰기 위해) `log_operation`에 `CHECKPOINT_DB_TIMEOUTS`를 준다 — 로그 DB가 멈춰도 잠금을 무한정 쥐고 있지 않는다(그 외 대부분의 `log_operation` 호출은 잠금 밖이라 시간 제한이 없다).

baseline과 생성 실패 보상 경로는 운영처럼 `USER_NOT_FOUND`(404)로 돌려준다(admin_be는 이를 "이미 삭제됨"으로 처리한다).

#### 홈 삭제 시 크기 기록 — NAS 스크립트

홈 준비에는 NAS의 `/usr/local/sbin/decs-prepare-home`(`config-server/nas/decs-prepare-home`, root:root 0755)이 필요하다. FARM의 NAS SSH 계정은 해당 명령의 `provi` 프로필만 sudo로 실행한다. LAB은 동일 파일을 스토리지의 같은 경로에 두고 forced-command dispatcher를 통해 호출한다. uidctl은 `uidctl` 프로필을 사용한다. 기본 export와 다른 경로는 root가 관리하는 `/etc/decs/home-roots`에 한 줄씩 기재한다. NAS에서 Linux renameat2(RENAME_NOREPLACE)를 지원해야 한다. helper가 없거나 export가 보이지 않으면 요청은 실패한다.

LAB/FARM AD의 `prepare` 명령은 기존 계정의 UID/GID가 일치하면 그룹을 변경하지 않고 keytab을 내보낸다. Config Server와 함께 사용하는 LAB dispatcher/delegate와 FARM의 `admin_infra_server/kerberos-nfs/script/ad/decs-ad-admin`도 이 명령을 지원해야 한다.

기존 Docker 사용자 이전을 등록할 때는 `POST /operations/provision/existing-home`에 `home_must_exist: true`, `account.expected_uid`, `account.expected_gid` 및 기존 기본 그룹 이름(`account.primary_group_name`)을 보낸다. 이 전용 URL이 없는 구버전은 요청을 거부한다. `account_must_exist: true`를 함께 보내면 원장에 계정이 없는 경우도 거부한다. UID/GID는 관리 개인 계정 범위 안이어야 하고, 두 번호가 다르면 해당 명령을 지원하는 LAB 노드 helper가 먼저 설치되어야 한다. 기존 원장 계정은 일치 여부를 확인하고 비밀번호를 다시 쓰지 않는다. 새 원장 항목은 소유권이 불명확한 기존 그룹에 가입하지 않도록 충돌 시 중단한다. 홈의 소유 GID는 기본 그룹과 독립적으로 보존한다.

같은 신청 번호와 승인 내용으로 기존 홈 승인을 재전송하면 최초 작업 번호를 반환한다. 결과는 `GET /operations/provision/<신청 번호>`에서 `job_id`, `approval_identity`, `phase`를 함께 확인한다. 성공 자원 정보는 해당 작업의 MySQL 완료 행에 보관한다. 기존 홈 승인에 쓰인 신청 번호로 다른 승인 내용을 보내면 `409 APPROVAL_IDENTITY_CONFLICT`를 반환한다. 비밀번호 변경은 별도 계정 API에서 처리한다.

관리자가 1만 번대 기존 계정 검증을 다시 승인할 때는 직전 결과가 `FAIL`, `approval_retry_safe: true`인 경우에만 그 작업 번호를 `retry_after_job_id`로 보낸다. 같은 사용자의 숫자 ID와 그룹을 교정할 수 있다. 새 승인을 재전송할 때도 같은 `retry_after_job_id`를 유지한다. 사용자 원장 쓰기나 Pod 작업이 진행된 실패와 결과 불명 작업은 별도 확인이 필요하다. 사용 중인 Pod를 의도적으로 다시 만들 때는 기존 `/operations/migrate`의 `recreate: true` 경로를 사용한다.


LAB의 레거시 UID·GID 10000–19999는 두 번호와 실제 Unix 기본 그룹 이름을 기존 홈 전용 URL로 함께 보낸다. API는 NAS 홈이 해당 UID 소유인지, AD의 이름·UID·기본 GID와 그룹의 gidNumber가 정확히 일치하는지 확인한다. 홈 자체의 소유 그룹은 그대로 둔다. 두 번호를 다른 계정이 UID나 기본 GID로 사용하는 경우와 이전 요청에 팀 그룹 변경이 포함된 경우에는 중단한다. uidctl이 남긴 사용자의 전용 `<사용자>_gid` 그룹은 그대로 둘 수 있다. 신규 LAB 계정은 계속 20000 이상에서 발급한다. 이 경로에는 `verify-existing`과 `export-existing`을 지원하는 LAB 디렉터리 helper, 숫자 두 개와 실제 홈 소유자를 확인하는 노드 helper가 필요하다.

기존 홈을 반드시 연결할 때는 `POST /operations/provision`에 `"home_must_exist": true`를 보낸다. 계정을 함께 등록하는 경우 기존 `account.expected_uid`를 포함한다. 기존 홈의 UID를 확인하고 그룹, mode, ACL을 보존한다. 새 홈은 Provi에서 0711, uidctl에서 0750으로 한 번만 초기화한다. 스토리지에 게시된 홈은 이후 단계 실패 시에도 보존한다. Pod의 실제 NFS 주소 표기가 `nfs.server:nfs.userSharePath`와 다르면 `nfs.homeMountSource`에 노드가 사용하는 export 이름을 지정한다.

홈 삭제 작업은 지우기 직전 NAS의 전용 스크립트 `decs-home-size`(`config-server/nas/decs-home-size`)로 홈 크기를 재서 결과(`size_bytes`)에 싣는다. 스크립트는 사용자 이름 하나만 받아 그 홈의 `du -sb`만 하며, NAS에 설치하고 NOPASSWD로 열어 두어야 한다. 정확한 설치 절차와 sudoers 규칙은 비공개 운영 문서를 따른다.

스크립트가 없거나 실패하면 크기는 null이고 삭제는 그대로 진행되며 알림에 "확보 용량 미확인"으로 나온다. 스크립트의 `ROOT`는 차트 `NFS_USER_SHARE_PATH`와 같아야 하고(NAS마다 경로가 다르면 설치할 때 그 줄을 고친다), `du`는 `nice -n 19`(`ionice`가 있으면 `-c3`도)로 돌며 타임아웃은 `NAS_SSH_SIZE_TIMEOUT_SEC`(기본 600초)다.
