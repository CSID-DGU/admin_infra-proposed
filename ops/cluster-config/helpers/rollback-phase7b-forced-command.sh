#!/bin/bash
# Roll back only an exact installation recorded by install-phase7b-forced-command.sh.
set -euo pipefail
umask 077

ROLE="${1:-}"
PREFIX="${PHASE7B_INSTALL_ROOT:-}"
EXPECTED_STORAGE_GSS_HELPER_SHA256='f10a58410db9adf851bf028c48977a0a17518328385c6be5d7c89fe3c718cca7'
[[ "${EUID}" -eq 0 ]] || { echo 'root is required' >&2; exit 1; }
[[ "$ROLE" =~ ^(node|directory|storage)$ ]] || { echo "usage: $0 node|directory|storage" >&2; exit 64; }
[[ -z "$PREFIX" || ( "$PREFIX" == /* && "$PREFIX" != / ) ]] || { echo 'unsafe PHASE7B_INSTALL_ROOT' >&2; exit 1; }

receipt="$PREFIX/var/lib/provi-phase7b-helper/${ROLE}.receipt"
[[ -f "$receipt" && ! -L "$receipt" ]] || { echo 'exact install receipt is absent' >&2; exit 1; }
[[ "$(stat -c '%U:%G:%a:%h' "$receipt")" == 'root:root:600:1' ]] \
  || { echo 'receipt metadata is unsafe' >&2; exit 1; }

declare -A rec=()
while IFS='=' read -r key value; do rec["$key"]="$value"; done < "$receipt"
[[ "${rec[role]:-}" == "$ROLE" && "${rec[marker]:-}" == "provi-phase7b-${ROLE}" ]] \
  || { echo 'receipt identity mismatch' >&2; exit 1; }
dispatcher="${rec[dispatcher]:-}"
authorized_keys="${rec[authorized_keys]:-}"
sudoers="${rec[sudoers]:-}"
[[ "$dispatcher" == "$PREFIX/usr/local/sbin/provi-phase7b-${ROLE}-dispatch" ]] \
  || { echo 'receipt dispatcher path mismatch' >&2; exit 1; }
[[ -f "$dispatcher" && ! -L "$dispatcher" ]] || { echo 'dispatcher is absent or unsafe' >&2; exit 1; }
[[ "$(sha256sum "$dispatcher" | awk '{print $1}')" == "${rec[dispatcher_sha256]:-}" ]] \
  || { echo 'dispatcher changed after installation' >&2; exit 1; }
[[ -f "$authorized_keys" && ! -L "$authorized_keys" ]] || { echo 'authorized_keys is absent or unsafe' >&2; exit 1; }
ssh_dir="$(dirname -- "$authorized_keys")"
[[ -d "$ssh_dir" && ! -L "$ssh_dir" \
   && "$(stat -c '%U:%G:%a' -- "$ssh_dir")" == 'root:root:711' ]] \
  || { echo '.ssh metadata is unsafe' >&2; exit 1; }
[[ "$(stat -c '%U:%G:%a:%h' -- "$authorized_keys")" == 'root:root:644:1' ]] \
  || { echo 'authorized_keys metadata is unsafe' >&2; exit 1; }
[[ "$sudoers" == "$PREFIX/etc/sudoers.d/provi-phase7b-${ROLE}-${rec[account]:-}" ]] \
  || { echo 'sudoers path mismatch' >&2; exit 1; }
[[ -f "$sudoers" && ! -L "$sudoers" && "$(sha256sum "$sudoers" | awk '{print $1}')" == "${rec[sudoers_sha256]:-}" ]] \
  || { echo 'dispatcher sudoers rule changed after installation' >&2; exit 1; }

marker="${rec[marker]}"
[[ "$(grep -Ec "[[:space:]]${marker}$" "$authorized_keys")" -eq 1 ]] \
  || { echo 'managed authorized_keys entry count is not exactly one' >&2; exit 1; }
# Validate every role-specific artifact before removing the forced key line.
if [[ "$ROLE" == storage ]]; then
  config="$PREFIX/etc/provi/phase7b-storage-helper.json"
  [[ -f "$config" && ! -L "$config" && "$(sha256sum "$config" | awk '{print $1}')" == "${rec[storage_config_sha256]:-}" ]] \
    || { echo 'storage config changed after installation' >&2; exit 1; }
  storage_gss_helper="${rec[storage_gss_helper]:-none}"
  storage_gss_helper_sha="${rec[storage_gss_helper_sha256]:-none}"
  storage_gss_upgrade_receipt="$PREFIX/var/lib/provi-phase7b-helper/storage-gss-helper.receipt"
  storage_gss_upgraded=no
  if [[ "$storage_gss_helper" != none || "$storage_gss_helper_sha" != none ]]; then
    [[ "$storage_gss_helper" == "$PREFIX/usr/local/sbin/decs-nfs-flush-gss" \
       && "$storage_gss_helper_sha" == "$EXPECTED_STORAGE_GSS_HELPER_SHA256" \
       && -f "$storage_gss_helper" && ! -L "$storage_gss_helper" \
       && "$(stat -c '%U:%G:%a:%h' "$storage_gss_helper")" == 'root:root:755:1' \
       && "$(sha256sum "$storage_gss_helper" | awk '{print $1}')" == "$storage_gss_helper_sha" ]] \
      || { echo 'storage GSS flush helper changed after installation' >&2; exit 1; }
  elif [[ -e "$storage_gss_upgrade_receipt" || -L "$storage_gss_upgrade_receipt" ]]; then
    [[ -f "$storage_gss_upgrade_receipt" && ! -L "$storage_gss_upgrade_receipt" \
       && "$(stat -c '%U:%G:%a:%h' "$storage_gss_upgrade_receipt")" == 'root:root:400:1' ]] \
      || { echo 'storage GSS helper upgrade receipt is unsafe' >&2; exit 1; }
    declare -A upgrade=()
    while IFS='=' read -r key value; do
      [[ "$key" =~ ^[a-z_][a-z0-9_]*$ && ! -v "upgrade[$key]" ]] \
        || { echo 'storage GSS helper upgrade receipt schema is unsafe' >&2; exit 1; }
      upgrade["$key"]="$value"
    done < "$storage_gss_upgrade_receipt"
    storage_gss_helper="${upgrade[storage_gss_helper]:-}"
    storage_gss_helper_sha="${upgrade[storage_gss_helper_sha256]:-}"
    [[ "${upgrade[phase]:-}" == PHASE7B_STORAGE_GSS_HELPER_UPGRADE \
       && "${upgrade[base_receipt]:-}" == "$receipt" \
       && "${upgrade[base_receipt_sha256]:-}" == "$(sha256sum "$receipt" | awk '{print $1}')" \
       && "${upgrade[dispatcher]:-}" == "$dispatcher" \
       && "${upgrade[dispatcher_sha256]:-}" == "${rec[dispatcher_sha256]:-}" \
       && "${upgrade[storage_config]:-}" == "$config" \
       && "${upgrade[storage_config_sha256]:-}" == "${rec[storage_config_sha256]:-}" \
       && "${upgrade[helper_execution_performed]:-}" == no \
       && "$storage_gss_helper" == "$PREFIX/usr/local/sbin/decs-nfs-flush-gss" \
       && "$storage_gss_helper_sha" == "$EXPECTED_STORAGE_GSS_HELPER_SHA256" \
       && -f "$storage_gss_helper" && ! -L "$storage_gss_helper" \
       && "$(stat -c '%U:%G:%a:%h' "$storage_gss_helper")" == 'root:root:755:1' \
       && "$(sha256sum "$storage_gss_helper" | awk '{print $1}')" == "$storage_gss_helper_sha" ]] \
      || { echo 'storage GSS helper upgrade boundary changed after installation' >&2; exit 1; }
    storage_gss_upgraded=yes
  elif [[ -e "$PREFIX/usr/local/sbin/decs-nfs-flush-gss" \
       || -L "$PREFIX/usr/local/sbin/decs-nfs-flush-gss" ]]; then
    echo 'unreceipted storage GSS flush helper exists' >&2
    exit 1
  fi
fi
if [[ "$ROLE" == node || "$ROLE" == directory ]]; then
  delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-${ROLE/node/node}-admin"
  [[ "$ROLE" == directory ]] && delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-directory-admin"
  helper_env="$PREFIX/etc/provi/phase7b-lab-${ROLE}.env"
  [[ -f "$delegate" && ! -L "$delegate" && "$(sha256sum "$delegate" | awk '{print $1}')" == "${rec[delegate_sha256]:-}" ]] \
    || { echo 'LAB delegate changed after installation' >&2; exit 1; }
  [[ -f "$helper_env" && ! -L "$helper_env" && "$(sha256sum "$helper_env" | awk '{print $1}')" == "${rec[helper_env_sha256]:-}" ]] \
    || { echo 'LAB helper environment changed after installation' >&2; exit 1; }
  if [[ "$ROLE" == node ]]; then
    pod_delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-pod-nfs"
    pod_config="$PREFIX/etc/provi/phase7b-lab-pod-nfs.json"
    [[ -f "$pod_delegate" && ! -L "$pod_delegate" && "$(sha256sum "$pod_delegate" | awk '{print $1}')" == "${rec[pod_delegate_sha256]:-}" ]] \
      || { echo 'LAB pod NFS delegate changed after installation' >&2; exit 1; }
    [[ -f "$pod_config" && ! -L "$pod_config" && "$(sha256sum "$pod_config" | awk '{print $1}')" == "${rec[pod_config_sha256]:-}" ]] \
      || { echo 'LAB pod NFS config changed after installation' >&2; exit 1; }
  fi
fi
tmp="$(mktemp "$(dirname "$authorized_keys")/.authorized_keys.phase7b.XXXXXX")"
grep -Ev "[[:space:]]${marker}$" "$authorized_keys" > "$tmp" || true
install -o root -g root -m 0644 "$tmp" "$authorized_keys"
rm -f "$tmp"

if [[ "$ROLE" == storage ]]; then
  config="$PREFIX/etc/provi/phase7b-storage-helper.json"
  [[ -f "$config" && ! -L "$config" ]] || { echo 'storage config is absent or unsafe' >&2; exit 1; }
  [[ "$(sha256sum "$config" | awk '{print $1}')" == "${rec[storage_config_sha256]:-}" ]] \
    || { echo 'storage config changed after installation' >&2; exit 1; }
  if [[ "${rec[storage_gss_helper]:-none}" != none || "${storage_gss_upgraded:-no}" == yes ]]; then
    if [[ "${rec[storage_gss_helper]:-none}" != none ]]; then
      storage_gss_helper="${rec[storage_gss_helper]}"
      storage_gss_helper_sha="${rec[storage_gss_helper_sha256]:-}"
    fi
    [[ -f "$storage_gss_helper" && ! -L "$storage_gss_helper" \
       && "$(sha256sum "$storage_gss_helper" | awk '{print $1}')" == "$storage_gss_helper_sha" ]] \
      || { echo 'storage GSS flush helper changed after installation' >&2; exit 1; }
    rm -- "$storage_gss_helper"
    if [[ "${storage_gss_upgraded:-no}" == yes ]]; then
      rm -- "$storage_gss_upgrade_receipt"
    fi
  fi
  rm -- "$config"
fi
if [[ "$ROLE" == node || "$ROLE" == directory ]]; then
  delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-${ROLE/node/node}-admin"
  [[ "$ROLE" == directory ]] && delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-directory-admin"
  [[ -f "$delegate" && ! -L "$delegate" ]] || { echo 'LAB delegate is absent or unsafe' >&2; exit 1; }
  [[ "$(sha256sum "$delegate" | awk '{print $1}')" == "${rec[delegate_sha256]:-}" ]] \
    || { echo 'LAB delegate changed after installation' >&2; exit 1; }
  helper_env="$PREFIX/etc/provi/phase7b-lab-${ROLE}.env"
  [[ "$(sha256sum "$helper_env" | awk '{print $1}')" == "${rec[helper_env_sha256]:-}" ]] \
    || { echo 'LAB helper environment changed after installation' >&2; exit 1; }
  rm -- "$delegate" "$helper_env"
  if [[ "$ROLE" == node ]]; then
    pod_delegate="$PREFIX/usr/local/sbin/provi-phase7b-lab-pod-nfs"
    pod_config="$PREFIX/etc/provi/phase7b-lab-pod-nfs.json"
    [[ "$(sha256sum "$pod_delegate" | awk '{print $1}')" == "${rec[pod_delegate_sha256]:-}" ]] \
      || { echo 'LAB pod NFS delegate changed after installation' >&2; exit 1; }
    [[ "$(sha256sum "$pod_config" | awk '{print $1}')" == "${rec[pod_config_sha256]:-}" ]] \
      || { echo 'LAB pod NFS config changed after installation' >&2; exit 1; }
    rm -- "$pod_delegate" "$pod_config"
  fi
fi
rm -- "$dispatcher" "$sudoers" "$receipt"

printf 'PHASE7B_HELPER_ROLLBACK=success\nrole=%s\n' "$ROLE"
printf 'docker_mutation_performed=no\nmount_mutation_performed=no\nsystemd_mutation_performed=no\n'
