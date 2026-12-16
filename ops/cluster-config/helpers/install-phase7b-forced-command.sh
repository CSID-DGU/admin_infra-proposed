#!/bin/bash
# Install one LAB Phase 7-B forced-command boundary without touching Docker,
# mounts, systemd, sshd_config, or any running workload.
set -euo pipefail
umask 077

ROLE=''
ACCOUNT=''
PUBLIC_KEY_FILE=''
STORAGE_ROOT=''
IDMAP_DOMAIN=''
REALM=''
HOME_ROOT_TEMPLATE=''
NAS_HOST=''
NAS_EXPORT=''
NAS_NETWORK=''
KDC_HOST=''
KDC_NETWORK=''
POD_MOUNT_ROOT=''
MOUNT_OPTIONS='rw,hard,vers=4.0,sec=krb5,proto=tcp,rsize=131072,wsize=131072,timeo=600,retrans=2,nconnect=1'
PREFIX="${PHASE7B_INSTALL_ROOT:-}"
STORAGE_GSS_HELPER_SHA256='f10a58410db9adf851bf028c48977a0a17518328385c6be5d7c89fe3c718cca7'

usage() {
  echo "usage: $0 --role node|directory|storage --account USER --public-key-file FILE [role-specific LAB options]" >&2
  exit 64
}

validate_account_home() {
  local metadata
  [[ -d "$account_home" && ! -L "$account_home" ]] \
    || { echo 'dedicated helper account home must be a non-symlink directory' >&2; return 1; }
  metadata="$(stat -c '%U:%G:%a' -- "$account_home")" \
    || { echo 'cannot inspect dedicated helper account home metadata' >&2; return 1; }
  [[ "$metadata" == 'root:root:755' ]] \
    || { echo 'dedicated helper account home must be owned by root:root with mode 0755' >&2; return 1; }
}

validate_config_root() {
  local metadata
  [[ -d "$config_root" && ! -L "$config_root" ]] \
    || { echo 'Phase 7-B config root must be a non-symlink directory' >&2; return 1; }
  metadata="$(stat -c '%U:%G:%a' -- "$config_root")" \
    || { echo 'cannot inspect Phase 7-B config root metadata' >&2; return 1; }
  [[ "$metadata" == 'root:root:755' ]] \
    || { echo 'Phase 7-B config root must be owned by root:root with mode 0755' >&2; return 1; }
}

while (($#)); do
  case "$1" in
    --role) ROLE="${2:-}"; shift 2 ;;
    --account) ACCOUNT="${2:-}"; shift 2 ;;
    --public-key-file) PUBLIC_KEY_FILE="${2:-}"; shift 2 ;;
    --storage-root) STORAGE_ROOT="${2:-}"; shift 2 ;;
    --idmap-domain) IDMAP_DOMAIN="${2:-}"; shift 2 ;;
    --realm) REALM="${2:-}"; shift 2 ;;
    --home-root-template) HOME_ROOT_TEMPLATE="${2:-}"; shift 2 ;;
    --nas-host) NAS_HOST="${2:-}"; shift 2 ;;
    --nas-export) NAS_EXPORT="${2:-}"; shift 2 ;;
    --nas-network) NAS_NETWORK="${2:-}"; shift 2 ;;
    --kdc-host) KDC_HOST="${2:-}"; shift 2 ;;
    --kdc-network) KDC_NETWORK="${2:-}"; shift 2 ;;
    --pod-mount-root) POD_MOUNT_ROOT="${2:-}"; shift 2 ;;
    --mount-options) MOUNT_OPTIONS="${2:-}"; shift 2 ;;
    *) usage ;;
  esac
done

[[ "${EUID}" -eq 0 ]] || { echo 'root is required' >&2; exit 1; }
[[ "$ROLE" =~ ^(node|directory|storage)$ ]] || usage
[[ "$ACCOUNT" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || usage
[[ -f "$PUBLIC_KEY_FILE" && ! -L "$PUBLIC_KEY_FILE" ]] || { echo 'unsafe public key file' >&2; exit 1; }

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
source_dispatch="$script_dir/provi-phase7b-${ROLE}-dispatch"
[[ -f "$source_dispatch" && ! -L "$source_dispatch" ]] || { echo 'dispatcher source is missing or unsafe' >&2; exit 1; }

if [[ -n "$PREFIX" ]]; then
  [[ "$PREFIX" == /* && "$PREFIX" != / ]] || { echo 'unsafe PHASE7B_INSTALL_ROOT' >&2; exit 1; }
  account_home="$PREFIX/home/$ACCOUNT"
  passwd_uid=1000
  passwd_gid=1000
else
  passwd_line="$(getent passwd "$ACCOUNT")" || { echo 'dedicated helper account does not exist; this installer never creates accounts' >&2; exit 1; }
  [[ "$(printf '%s\n' "$passwd_line" | wc -l)" -eq 1 ]] \
    || { echo 'dedicated helper account lookup is ambiguous' >&2; exit 1; }
  IFS=: read -r passwd_name _ passwd_uid passwd_gid _ account_home passwd_shell <<< "$passwd_line"
  [[ "$passwd_name" == "$ACCOUNT" && "$passwd_uid" =~ ^[0-9]+$ && "$passwd_gid" =~ ^[0-9]+$ \
     && "$passwd_uid" -ge 1000 && "$passwd_uid" -lt 60000 && "$passwd_uid" -ne 65534 ]] \
    || { echo 'dedicated helper account identity is unsafe' >&2; exit 1; }
  [[ "$passwd_shell" == /bin/bash ]] \
    || { echo 'dedicated helper account shell must be /bin/bash for the SSH forced command' >&2; exit 1; }
  [[ "$account_home" == "/var/lib/provi-phase7b-helper/accounts/${ROLE}/${ACCOUNT}" ]] \
    || { echo 'dedicated helper account home is outside the reviewed role-specific path' >&2; exit 1; }
  shadow_line="$(getent shadow "$ACCOUNT")" \
    || { echo 'dedicated helper account shadow entry is absent' >&2; exit 1; }
  [[ "$(printf '%s\n' "$shadow_line" | wc -l)" -eq 1 ]] \
    || { echo 'dedicated helper account shadow lookup is ambiguous' >&2; exit 1; }
  IFS=: read -r shadow_name shadow_hash _ <<< "$shadow_line"
  [[ "$shadow_name" == "$ACCOUNT" && ( "$shadow_hash" == '!'* || "$shadow_hash" == '*'* ) ]] \
    || { echo 'dedicated helper account must have a locked non-password credential' >&2; exit 1; }
  mapfile -t primary_gid_users < <(getent passwd | awk -F: -v gid="$passwd_gid" '$4 == gid { print $1 }')
  [[ "${#primary_gid_users[@]}" -eq 1 && "${primary_gid_users[0]}" == "$ACCOUNT" ]] \
    || { echo 'dedicated helper account primary group is shared' >&2; exit 1; }
  group_line="$(getent group "$passwd_gid")" \
    || { echo 'dedicated helper account primary group is absent' >&2; exit 1; }
  IFS=: read -r group_name _ group_gid group_members <<< "$group_line"
  [[ "$group_name" == "$ACCOUNT" && "$group_gid" == "$passwd_gid" && -z "$group_members" ]] \
    || { echo 'dedicated helper account requires an exclusive private primary group' >&2; exit 1; }
  [[ "$(id -G "$ACCOUNT")" == "$passwd_gid" ]] \
    || { echo 'dedicated helper account must not have supplementary groups' >&2; exit 1; }
fi

validate_account_home

if [[ -z "$PREFIX" ]]; then
  short_host="$(hostname -s | tr '[:upper:]' '[:lower:]')"
  case "$ROLE:$short_host" in
    node:lab1|node:lab2|node:lab3|node:lab4|node:lab5|node:lab6|node:lab7|node:lab8|node:lab9|node:lab10) ;;
    node:*) echo "unreviewed LAB node identity: $short_host" >&2; exit 1 ;;
    directory:lab-ad1|directory:lab-ad2) ;;
    directory:*) echo "LAB directory helper is restricted to lab-ad1 or lab-ad2" >&2; exit 1 ;;
    storage:*) ;;
  esac
fi

read -r key_type key_body key_extra < "$PUBLIC_KEY_FILE" || { echo 'cannot read public key' >&2; exit 1; }
[[ "$key_type" == 'ssh-ed25519' && "$key_body" =~ ^[A-Za-z0-9+/]+={0,2}$ ]] \
  || { echo 'only one ssh-ed25519 public key is accepted' >&2; exit 1; }
[[ "$(wc -l < "$PUBLIC_KEY_FILE")" -eq 1 ]] || { echo 'public key file must contain exactly one line' >&2; exit 1; }

if [[ "$ROLE" == storage ]]; then
  [[ "$STORAGE_ROOT" == /294t/dcloud/share/user-share ]] \
    || { echo 'exact LAB --storage-root /294t/dcloud/share/user-share is required' >&2; exit 1; }
  [[ "$IDMAP_DOMAIN" == lab ]] \
    || { echo 'exact lowercase LAB --idmap-domain lab is required' >&2; exit 1; }
  for command in id python3 stat sudo; do
    command -v "$command" >/dev/null 2>&1 || { echo "required storage helper command is absent: $command" >&2; exit 1; }
  done
  storage_gss_source="$script_dir/delegates/decs-nfs-flush-gss"
  [[ -f "$storage_gss_source" && ! -L "$storage_gss_source" ]] \
    || { echo 'storage GSS flush helper source is missing or unsafe' >&2; exit 1; }
  [[ "$(sha256sum "$storage_gss_source" | awk '{print $1}')" == "$STORAGE_GSS_HELPER_SHA256" ]] \
    || { echo 'storage GSS flush helper source digest is not canonical' >&2; exit 1; }
else
  [[ -z "$STORAGE_ROOT" ]] || { echo 'storage root is storage-role only' >&2; exit 1; }
fi

if [[ "$ROLE" == node || "$ROLE" == directory ]]; then
  [[ "$REALM" =~ ^[A-Z0-9][A-Z0-9.-]{1,126}$ ]] || { echo 'safe --realm is required' >&2; exit 1; }
  [[ "$IDMAP_DOMAIN" == lab ]] || { echo 'exact lowercase LAB --idmap-domain lab is required' >&2; exit 1; }
fi
if [[ "$ROLE" == node ]]; then
  [[ "$HOME_ROOT_TEMPLATE" == '/home/tako{index}/share/user-share' \
     && "$NAS_HOST" == lab-storage.lab.decs.internal ]] \
    || { echo 'Phase 6 home template and canonical NFS mount FQDN in legacy --nas-host are required' >&2; exit 1; }
  [[ "$NAS_EXPORT" == /294t/dcloud/share/user-share \
     && "$POD_MOUNT_ROOT" =~ ^/run/provi/lab-[A-Za-z0-9_./-]+$ \
     && "$POD_MOUNT_ROOT" != *'/../'* && "$POD_MOUNT_ROOT" != /run/provi/nfs ]] \
    || { echo 'safe LAB Storage NFS export and pod mount root are required' >&2; exit 1; }
  [[ "$NAS_NETWORK" == 100.100.100.0/24 \
     && "$KDC_HOST" == 192.168.1.197 \
     && "$KDC_NETWORK" == 192.168.1.197/32 \
     && "$MOUNT_OPTIONS" =~ ^[A-Za-z0-9=,._-]+$ && ",${MOUNT_OPTIONS}," == *,sec=krb5,* ]] \
    || { echo 'safe NFS/KDC networks and Kerberos mount options are required' >&2; exit 1; }
  for command in base64 flock getent ip iptables kinit klist mount nc nsenter rpc.gssd \
    ss systemctl systemd-run timeout umount unshare; do
    command -v "$command" >/dev/null 2>&1 || { echo "required node helper command is absent: $command" >&2; exit 1; }
  done
elif [[ "$ROLE" == directory ]]; then
  for command in base64 dig python3 samba-tool; do
    command -v "$command" >/dev/null 2>&1 || { echo "required directory helper command is absent: $command" >&2; exit 1; }
  done
elif [[ "$ROLE" != directory ]]; then
  [[ -z "$REALM$HOME_ROOT_TEMPLATE$NAS_HOST$NAS_EXPORT$NAS_NETWORK$KDC_HOST$KDC_NETWORK$POD_MOUNT_ROOT" ]] \
    || { echo 'node/directory options used for wrong role' >&2; exit 1; }
fi

dispatcher="$PREFIX/usr/local/sbin/provi-phase7b-${ROLE}-dispatch"
state_dir="$PREFIX/var/lib/provi-phase7b-helper"
receipt="$state_dir/${ROLE}.receipt"
ssh_dir="$account_home/.ssh"
authorized_keys="$ssh_dir/authorized_keys"
marker="provi-phase7b-${ROLE}"
forced_path="/usr/local/sbin/provi-phase7b-${ROLE}-dispatch"
if [[ "$ROLE" == directory ]]; then
  managed_line="restrict,from=\"10.240.0.0/16\",command=\"sudo -n ${forced_path}\" ${key_type} ${key_body} ${marker}"
else
  managed_line="restrict,command=\"sudo -n ${forced_path}\" ${key_type} ${key_body} ${marker}"
fi
sudoers="$PREFIX/etc/sudoers.d/provi-phase7b-${ROLE}-${ACCOUNT}"
config_root="$PREFIX/etc/provi"

[[ ! -e "$receipt" ]] || { echo "receipt already exists: $receipt" >&2; exit 1; }
for path in "$dispatcher" "$authorized_keys" "$sudoers"; do
  [[ ! -L "$path" ]] || { echo "refusing symlink: $path" >&2; exit 1; }
done
if [[ -e "$ssh_dir" || -L "$ssh_dir" ]]; then
  [[ -d "$ssh_dir" && ! -L "$ssh_dir" ]] \
    || { echo 'pre-existing .ssh must be a non-symlink directory' >&2; exit 1; }
  [[ "$(stat -c '%U:%G:%a' -- "$ssh_dir")" == 'root:root:711' ]] \
    || { echo 'pre-existing .ssh must be root:root 0711' >&2; exit 1; }
fi
[[ ! -e "$dispatcher" ]] || { echo "dispatcher already exists: $dispatcher" >&2; exit 1; }
[[ ! -e "$sudoers" ]] || { echo 'dedicated dispatcher sudoers rule already exists' >&2; exit 1; }
if [[ -e "$authorized_keys" ]] && grep -qE "[[:space:]]${marker}$" "$authorized_keys"; then
  echo 'managed authorized_keys entry already exists without a receipt' >&2
  exit 1
fi

# An existing common config root is part of the no-clobber boundary.  Reject
# symlinks and unexpected metadata before the first write.  An absent path is
# created only after the rollback trap is armed below.
if [[ -e "$config_root" || -L "$config_root" ]]; then
  validate_config_root
fi

# Complete the no-clobber preflight before the first write.
if [[ "$ROLE" == storage ]]; then
  config="$PREFIX/etc/provi/phase7b-storage-helper.json"
  storage_gss_helper="$PREFIX/usr/local/sbin/decs-nfs-flush-gss"
  [[ ! -e "$config" && ! -L "$config" ]] || { echo 'storage helper config already exists' >&2; exit 1; }
  [[ ! -e "$storage_gss_helper" && ! -L "$storage_gss_helper" ]] \
    || { echo 'storage GSS flush helper already exists' >&2; exit 1; }
fi
if [[ "$ROLE" == node || "$ROLE" == directory ]]; then
  delegate_source="$script_dir/delegates/provi-phase7b-lab-${ROLE/node/node}-admin"
  delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-${ROLE/node/node}-admin"
  if [[ "$ROLE" == directory ]]; then
    delegate_source="$script_dir/delegates/provi-phase7b-lab-directory-admin"
    delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-directory-admin"
  fi
  [[ -f "$delegate_source" && ! -L "$delegate_source" ]] || { echo 'LAB delegate source is missing' >&2; exit 1; }
  [[ ! -e "$delegate" ]] || { echo 'LAB delegate already exists' >&2; exit 1; }
  helper_env="$PREFIX/etc/provi/phase7b-lab-${ROLE}.env"
  [[ ! -e "$helper_env" && ! -L "$helper_env" ]] || { echo 'LAB helper environment already exists' >&2; exit 1; }
  if [[ "$ROLE" == node ]]; then
    pod_source="$script_dir/delegates/provi-phase7b-lab-pod-nfs"
    pod_delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-pod-nfs"
    pod_config="$PREFIX/etc/provi/phase7b-lab-pod-nfs.json"
    [[ -f "$pod_source" && ! -L "$pod_source" && ! -e "$pod_delegate" && ! -e "$pod_config" ]] \
      || { echo 'LAB pod NFS artifacts are missing or would clobber existing files' >&2; exit 1; }
  fi
fi

# From this point every publication is transactional.  On any exit before the
# success flag, restore the exact pre-existing authorized_keys and remove only
# paths created by this invocation.  Runtime services/mounts/containers are not
# part of this transaction and are never touched.
SUCCESS=no
CREATED_PATHS=()
AUTH_BACKUP="$(mktemp)"
AUTH_EXISTED=no
SSH_DIR_EXISTED=no
CONFIG_ROOT_CREATED=no
[[ -d "$ssh_dir" ]] && SSH_DIR_EXISTED=yes
if [[ -e "$authorized_keys" ]]; then
  [[ "$(stat -c '%U:%G:%a:%h' "$authorized_keys")" == 'root:root:644:1' ]] \
    || { echo 'pre-existing authorized_keys must be root:root 0644 with one link' >&2; exit 1; }
  cp -p -- "$authorized_keys" "$AUTH_BACKUP"
  AUTH_EXISTED=yes
fi
cleanup_failed_install() {
  local index
  if [[ "$SUCCESS" != yes ]]; then
    for ((index=${#CREATED_PATHS[@]}-1; index>=0; index--)); do
      rm -f -- "${CREATED_PATHS[index]}"
    done
    if [[ "$AUTH_EXISTED" == yes ]]; then
      cp -p -- "$AUTH_BACKUP" "$authorized_keys"
    else
      rm -f -- "$authorized_keys"
    fi
    if [[ "$SSH_DIR_EXISTED" == no ]]; then
      rmdir -- "$ssh_dir" 2>/dev/null || true
    fi
    if [[ "$CONFIG_ROOT_CREATED" == yes ]]; then
      rmdir -- "$config_root" 2>/dev/null || true
    fi
  fi
  rm -f -- "$AUTH_BACKUP"
}
trap cleanup_failed_install EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ ! -e "$config_root" && ! -L "$config_root" ]]; then
  mkdir -m 0755 -- "$config_root"
  CONFIG_ROOT_CREATED=yes
  chown root:root -- "$config_root"
  chmod 0755 -- "$config_root"
fi
validate_config_root

install -d -o root -g root -m 0755 "$(dirname "$dispatcher")" "$state_dir"
install -o root -g root -m 0755 "$source_dispatch" "$dispatcher"
CREATED_PATHS+=("$dispatcher")
install -d -o root -g root -m 0755 "$(dirname "$sudoers")"
tmp="$(mktemp)"
printf 'Defaults:%s env_keep += "SSH_ORIGINAL_COMMAND"\n' "$ACCOUNT" > "$tmp"
printf '%s ALL=(root) NOPASSWD: %s\n' "$ACCOUNT" "$forced_path" >> "$tmp"
if [[ -z "$PREFIX" ]]; then
  visudo -cf "$tmp" >/dev/null
fi
install -o root -g root -m 0440 "$tmp" "$sudoers"
CREATED_PATHS+=("$sudoers")
rm -f "$tmp"
install -d -o root -g root -m 0711 "$ssh_dir"
touch "$authorized_keys"
chown root:root "$authorized_keys"
chmod 0644 "$authorized_keys"
printf '%s\n' "$managed_line" >> "$authorized_keys"

config_sha='none'
storage_gss_helper='none'
storage_gss_helper_sha='none'
sudoers_sha="$(sha256sum "$sudoers" | awk '{print $1}')"
if [[ "$ROLE" == storage ]]; then
  config="$PREFIX/etc/provi/phase7b-storage-helper.json"
  storage_gss_helper="$PREFIX/usr/local/sbin/decs-nfs-flush-gss"
  [[ ! -e "$config" && ! -L "$config" ]] || { echo 'storage helper config already exists' >&2; exit 1; }
  tmp="$(mktemp)"
  printf '{"root":"%s","idmapDomain":"%s"}\n' "$STORAGE_ROOT" "$IDMAP_DOMAIN" > "$tmp"
  install -o root -g root -m 0644 "$tmp" "$config"
  CREATED_PATHS+=("$config")
  rm -f "$tmp"
  config_sha="$(sha256sum "$config" | awk '{print $1}')"

  # Publication is deliberately inert: the helper is installed and receipted,
  # but only the later, allowlisted storage-dispatch request may execute it.
  install -o root -g root -m 0755 "$storage_gss_source" "$storage_gss_helper"
  CREATED_PATHS+=("$storage_gss_helper")
  storage_gss_helper_sha="$(sha256sum "$storage_gss_helper" | awk '{print $1}')"
  [[ "$storage_gss_helper_sha" == "$STORAGE_GSS_HELPER_SHA256" ]] \
    || { echo 'installed storage GSS flush helper digest changed' >&2; exit 1; }
fi


delegate_sha='none'
pod_delegate_sha='none'
helper_env_sha='none'
pod_config_sha='none'
if [[ "$ROLE" == node || "$ROLE" == directory ]]; then
  delegate_source="$script_dir/delegates/provi-phase7b-lab-${ROLE/node/node}-admin"
  if [[ "$ROLE" == directory ]]; then
    delegate_source="$script_dir/delegates/provi-phase7b-lab-directory-admin"
  fi
  delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-${ROLE/node/node}-admin"
  if [[ "$ROLE" == directory ]]; then
    delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-directory-admin"
  fi
  [[ -f "$delegate_source" && ! -L "$delegate_source" ]] || { echo 'LAB delegate source is missing' >&2; exit 1; }
  [[ ! -e "$delegate" ]] || { echo 'LAB delegate already exists; refusing to claim any pre-existing file' >&2; exit 1; }
  install -o root -g root -m 0755 "$delegate_source" "$delegate"
  CREATED_PATHS+=("$delegate")
  delegate_sha="$(sha256sum "$delegate" | awk '{print $1}')"

  helper_env="$PREFIX/etc/provi/phase7b-lab-${ROLE}.env"
  [[ ! -e "$helper_env" ]] || { echo 'LAB helper environment already exists' >&2; exit 1; }
  tmp="$(mktemp)"
  printf "LAB_KRB5_REALM='%s'\nLAB_NIS_DOMAIN='%s'\n" "$REALM" "$IDMAP_DOMAIN" > "$tmp"
  if [[ "$ROLE" == node ]]; then
    printf "LAB_NODE_HOME_ROOT_TEMPLATE='%s'\n" "$HOME_ROOT_TEMPLATE" >> "$tmp"
  else
    printf "LAB_NODE_HOME_ROOT_TEMPLATE='/unused/{index}'\n" >> "$tmp"
  fi
  install -o root -g root -m 0644 "$tmp" "$helper_env"
  CREATED_PATHS+=("$helper_env")
  rm -f "$tmp"
  helper_env_sha="$(sha256sum "$helper_env" | awk '{print $1}')"

  if [[ "$ROLE" == node ]]; then
    pod_source="$script_dir/delegates/provi-phase7b-lab-pod-nfs"
    pod_delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-pod-nfs"
    install -o root -g root -m 0755 "$pod_source" "$pod_delegate"
    CREATED_PATHS+=("$pod_delegate")
    pod_delegate_sha="$(sha256sum "$pod_delegate" | awk '{print $1}')"
    pod_config="$PREFIX/etc/provi/phase7b-lab-pod-nfs.json"
    [[ ! -e "$pod_config" ]] || { echo 'LAB pod NFS config already exists' >&2; exit 1; }
    tmp="$(mktemp)"
    printf '{"runRoot":"%s","nasHost":"%s","nasExport":"%s","nasNetwork":"%s","kdcHost":"%s","kdcNetwork":"%s","mountOptions":"%s"}\n' \
      "$POD_MOUNT_ROOT" "$NAS_HOST" "$NAS_EXPORT" "$NAS_NETWORK" \
      "$KDC_HOST" "$KDC_NETWORK" "$MOUNT_OPTIONS" > "$tmp"
    install -o root -g root -m 0644 "$tmp" "$pod_config"
    CREATED_PATHS+=("$pod_config")
    rm -f "$tmp"
    pod_config_sha="$(sha256sum "$pod_config" | awk '{print $1}')"
  fi
fi

dispatcher_sha="$(sha256sum "$dispatcher" | awk '{print $1}')"
key_sha="$(printf '%s %s\n' "$key_type" "$key_body" | sha256sum | awk '{print $1}')"
tmp="$(mktemp)"
{
  printf 'role=%s\naccount=%s\n' "$ROLE" "$ACCOUNT"
  printf 'dispatcher=%s\ndispatcher_sha256=%s\n' "$dispatcher" "$dispatcher_sha"
  printf 'authorized_keys=%s\nmarker=%s\npublic_key_sha256=%s\n' "$authorized_keys" "$marker" "$key_sha"
  printf 'sudoers=%s\nsudoers_sha256=%s\n' "$sudoers" "$sudoers_sha"
  printf 'storage_config_sha256=%s\n' "$config_sha"
  printf 'storage_gss_helper=%s\nstorage_gss_helper_sha256=%s\n' \
    "$storage_gss_helper" "$storage_gss_helper_sha"
  printf 'delegate_sha256=%s\npod_delegate_sha256=%s\n' "$delegate_sha" "$pod_delegate_sha"
  printf 'helper_env_sha256=%s\npod_config_sha256=%s\n' "$helper_env_sha" "$pod_config_sha"
} > "$tmp"
install -o root -g root -m 0600 "$tmp" "$receipt"
CREATED_PATHS+=("$receipt")
rm -f "$tmp"

SUCCESS=yes

printf 'PHASE7B_HELPER_INSTALL=success\nrole=%s\naccount=%s\ndispatcher_sha256=%s\n' \
  "$ROLE" "$ACCOUNT" "$dispatcher_sha"
printf 'docker_mutation_performed=no\nmount_mutation_performed=no\nsystemd_mutation_performed=no\n'
