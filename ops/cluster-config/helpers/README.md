# Phase 7-B LAB forced-command helpers

이 디렉터리는 LAB Config Server가 사용하는 세 SSH 키의 원격 권한 경계다. 세
dispatcher는 `SSH_ORIGINAL_COMMAND`의 프로필과 현재 Config Server가 실제로 보내는
명령 문법만 허용한다.

- `provi-phase7b-node-dispatch`: `lab-node-v1`; canonical worker LAB1–LAB10만
  허용한다. 설치기에 포함된 LAB 전용 `provi-phase7b-lab-node-admin`과
  `provi-phase7b-lab-pod-nfs`만 호출한다.
- `provi-phase7b-directory-dispatch`: `lab-directory-v1`; 설치기에 포함된 LAB 전용
  `provi-phase7b-lab-directory-admin`의 계정·그룹 명령 중 현재 호출 집합만 전달한다.
  Config Server 정본은 `lab-directory-helper@192.168.1.197:22` 단일 endpoint이며,
  이 endpoint는 LAB2 worker helper `192.168.1.12:8082`와 별개다.
- `provi-phase7b-storage-dispatch`: `lab-storage-v1`; Config Server의 홈 조회·생성·
  권한 설정·GSS flush·크기 조회·삭제·id 그룹 조회만 셸 평가 없이 실행한다.
  root mutation은 storage root를 구성요소별 `O_NOFOLLOW`로 연 directory fd에
  상대적으로 수행하므로 검사 뒤 pathname/symlink 교체로 root 밖을 건드릴 수 없다.
  LAB storage 설치기는 함께 검토된 `decs-nfs-flush-gss`의 정확한 SHA-256을
  확인해 root:root 0755로 배포하고 영수증에 고정한다. 설치 과정에서는 이 파일을
  실행하지 않으며, 재조정이 Storage 서버의 winbind 반영을 확인한 후의 허용된
  dispatcher 요청만 전역 GSS cache flush를 실행할 수 있다.

설치기는 계정을 만들거나 기존 delegate를 인수하지 않는다. 각 역할의 전용 계정은
설치 전 외부 입력으로 준비되어 있어야 하며 다음 계약을 모두 만족하지 않으면 설치가
중단된다.

- UID 1000–59999(65534 제외), 계정명과 같은 단독 private primary group, supplementary
  group 없음
- 잠긴 password/shadow credential과 `/bin/bash` shell. 이 shell은 SSH forced-command
  실행에만 필요하며 password 로그인은 허용하지 않는다.
- home은 `/var/lib/provi-phase7b-helper/accounts/<role>/<account>`이고 root:root 0755,
  symlink가 아닌 단일 link 디렉터리

공개키 파일은 한 줄짜리 ED25519 공개키여야 한다. 전용 계정의 `.ssh`는
`root:root 0711`, `authorized_keys`는 `root:root 0644`다. 따라서 전용 계정은
키 파일 경로를 통과하고 공개키를 읽을 수 있지만 디렉터리 목록을 보거나 어느 경로도
쓸 수 없다. 공개키는 비밀 자료가 아니며, 변경 권한은 root에만 있다. 키의 forced-command는
`sudo -n /usr/local/sbin/provi-phase7b-*-dispatch` 하나뿐이다. 설치기는 이 dispatcher
하나만 NOPASSWD로 허용하는 root 소유 sudoers 조각을 함께 설치하므로 계정 자신이
forced-command나 root 권한 경계를 우회할 수 없다.

역할별 설치 입력은 아래 계약을 따른다. LAB idmap short domain은 대문자 `LAB`가 아닌
정확히 소문자 `lab`이고, Storage user root와 node NFS export는 모두
`/294t/dcloud/share/user-share`다. Kerberos NFS mount source는 서비스 SPN과 같은
`lab-storage.lab.decs.internal`이어야 한다. 실제 NFS 연결은 이 이름이 가리키는
`100.100.100.100`으로 나가며, KDC `192.168.1.197`은 별도 management 대역이므로
Pod netns에 `/32` route와 독립 SNAT/FORWARD 경계를 만든다. 두 대역을 하나로
간주하거나 mount source를 literal IP로 바꾸면 안 된다.
기존 설치 인터페이스와 영수증 호환 때문에 옵션/JSON의 `--nas-*`, `nasHost`,
`nasExport`, `nasNetwork` legacy schema token은 유지하지만, 이 값들이 가리키는
대상은 위 Storage/NFS 서버다.

```bash
sudo ./install-phase7b-forced-command.sh \
  --role node --account lab-node-helper --public-key-file /root/lab-node-helper.pub \
  --realm '<REVIEWED_LAB_REALM>' --idmap-domain lab \
  --home-root-template '/home/tako{index}/share/user-share' \
  --nas-host lab-storage.lab.decs.internal \
  --nas-export /294t/dcloud/share/user-share \
  --nas-network 100.100.100.0/24 \
  --kdc-host 192.168.1.197 --kdc-network 192.168.1.197/32 \
  --pod-mount-root /run/provi/lab-nfs

sudo ./install-phase7b-forced-command.sh \
  --role directory --account lab-directory-helper --public-key-file /root/lab-directory-helper.pub \
  --realm '<REVIEWED_LAB_REALM>' --idmap-domain lab

sudo ./install-phase7b-forced-command.sh \
  --role storage --account lab-storage-helper --public-key-file /root/lab-storage-helper.pub \
  --storage-root /294t/dcloud/share/user-share --idmap-domain lab
```

이미 storage 영수증이 있지만 이전 설치 계약이라 `decs-nfs-flush-gss`만 없는
LAB storage 서버에서는 전체 설치기를 재실행하지 않는다. 대신 기존 storage 영수증·
dispatcher·config 해시가 정확할 때만 helper 파일 하나를 no-clobber로 공개하는
다음 전용 업그레이드를 사용한다. 이 명령도 GSS cache를 flush하지 않는다.

```bash
sudo ./upgrade-phase7b-storage-gss-helper.sh
```

롤백은 설치 영수증, dispatcher 해시, storage 설정·GSS helper 해시, 관리된 키 줄 수가 모두
일치할 때만 실행된다. 관리된 키 줄을 제거한 뒤에도 `.ssh`는 `0711`, 빈 또는 기존
`authorized_keys`는 `0644`로 유지해 같은 입력의 재설치가 권한 변경 없이 가능하다.

```bash
sudo ./rollback-phase7b-forced-command.sh node
```

설치와 롤백은 Docker, mount, systemd, `sshd_config`를 변경하지 않는다. 노드의
`audit-runtime`도 Docker identity, 관련 mount와 unit 상태를 읽어 digest만 출력한다.
실제 lifecycle 명령은 이 디렉터리에 포함되어 함께 설치되는 LAB 전용 delegate만
수행한다. 기존 FARM delegate, `decs-lab-nfs-client`, Docker 컨테이너, mount, systemd
unit은 설치·롤백 과정에서 변경하지 않는다.

설치기는 실제 delegate가 사용하지 않는 `ldbsearch`를 directory role의 사전 조건으로
요구하지 않는다. Node role도 설치 시 `testparm`을 요구하거나 대체 명령을 만들지 않는다.
`idmap-group-sync` 실행 시 `/etc/samba/smb.conf`가 없으면 Samba의 canonical default인
`winbind use default domain = No`로 판단해 쓰기 없이 건너뛴다. 설정 파일이 존재하는
노드에서는 그 시점에 실제 `testparm` 실행 파일과 정확한 `Yes`/`No` 결과를 요구하며,
명령이 없거나 파싱 실패·다른 출력이면 `/etc/idmapd.conf`를 변경하기 전에 실패한다.
