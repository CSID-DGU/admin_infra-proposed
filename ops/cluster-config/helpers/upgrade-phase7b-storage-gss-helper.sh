#!/bin/bash
# Add only the reviewed LAB storage GSS cache helper to an existing Phase 7-B
# storage forced-command installation.  The helper is never executed here.
set -euo pipefail
umask 077

PREFIX="${PHASE7B_INSTALL_ROOT:-}"
EXPECTED_HELPER_SHA256='f10a58410db9adf851bf028c48977a0a17518328385c6be5d7c89fe3c718cca7'

[[ "${EUID}" -eq 0 ]] || { echo 'root is required' >&2; exit 1; }
[[ -z "$PREFIX" || ( "$PREFIX" == /* && "$PREFIX" != / ) ]] \
  || { echo 'unsafe PHASE7B_INSTALL_ROOT' >&2; exit 1; }

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
source_helper="$script_dir/delegates/decs-nfs-flush-gss"
state_dir="$PREFIX/var/lib/provi-phase7b-helper"
base_receipt="$state_dir/storage.receipt"
upgrade_receipt="$state_dir/storage-gss-helper.receipt"
dispatcher="$PREFIX/usr/local/sbin/provi-phase7b-storage-dispatch"
config="$PREFIX/etc/provi/phase7b-storage-helper.json"
helper="$PREFIX/usr/local/sbin/decs-nfs-flush-gss"

[[ -f "$source_helper" && ! -L "$source_helper" \
   && "$(sha256sum "$source_helper" | awk '{print $1}')" == "$EXPECTED_HELPER_SHA256" ]] \
  || { echo 'canonical storage GSS flush helper source is absent or changed' >&2; exit 1; }
[[ -f "$base_receipt" && ! -L "$base_receipt" \
   && "$(stat -c '%U:%G:%a:%h' "$base_receipt")" == 'root:root:600:1' ]] \
  || { echo 'existing storage receipt is absent or unsafe' >&2; exit 1; }
[[ -d "$state_dir" && ! -L "$state_dir" \
   && "$(stat -c '%U:%G:%a' "$state_dir")" == 'root:root:755' ]] \
  || { echo 'existing Phase 7-B state directory is unsafe' >&2; exit 1; }
[[ -d "$(dirname -- "$helper")" && ! -L "$(dirname -- "$helper")" \
   && "$(stat -c '%U:%G:%a' "$(dirname -- "$helper")")" == 'root:root:755' ]] \
  || { echo 'existing local sbin directory is unsafe' >&2; exit 1; }

declare -A rec=()
while IFS='=' read -r key value; do
  [[ "$key" =~ ^[a-z_][a-z0-9_]*$ && ! -v "rec[$key]" ]] \
    || { echo 'existing storage receipt schema is unsafe' >&2; exit 1; }
  rec["$key"]="$value"
done < "$base_receipt"
[[ "${rec[role]:-}" == storage && "${rec[marker]:-}" == provi-phase7b-storage ]] \
  || { echo 'existing storage receipt identity changed' >&2; exit 1; }
[[ "${rec[dispatcher]:-}" == "$dispatcher" \
   && -f "$dispatcher" && ! -L "$dispatcher" \
   && "$(stat -c '%U:%G:%a:%h' "$dispatcher")" == 'root:root:755:1' \
   && "$(sha256sum "$dispatcher" | awk '{print $1}')" == "${rec[dispatcher_sha256]:-}" ]] \
  || { echo 'existing storage dispatcher changed' >&2; exit 1; }
[[ -f "$config" && ! -L "$config" \
   && "$(stat -c '%U:%G:%a:%h' "$config")" == 'root:root:644:1' \
   && "$(sha256sum "$config" | awk '{print $1}')" == "${rec[storage_config_sha256]:-}" ]] \
  || { echo 'existing storage configuration changed' >&2; exit 1; }

# This upgrade is only for the historical installation that lacks this helper.
# A fresh receipt already owns the helper and must not be reclassified here.
[[ "${rec[storage_gss_helper]:-none}" == none \
   && "${rec[storage_gss_helper_sha256]:-none}" == none ]] \
  || { echo 'base storage receipt already owns a GSS helper' >&2; exit 1; }
[[ ! -e "$helper" && ! -L "$helper" ]] \
  || { echo 'storage GSS flush helper target already exists' >&2; exit 1; }
[[ ! -e "$upgrade_receipt" && ! -L "$upgrade_receipt" ]] \
  || { echo 'storage GSS helper upgrade receipt already exists' >&2; exit 1; }

helper_tmp=''
receipt_tmp=''
helper_published=no
receipt_published=no
SUCCESS=no
cleanup() {
  if [[ "$SUCCESS" != yes ]]; then
    [[ "$receipt_published" == no ]] || rm -f -- "$upgrade_receipt"
    [[ "$helper_published" == no ]] || rm -f -- "$helper"
  fi
  [[ -z "$receipt_tmp" ]] || rm -f -- "$receipt_tmp"
  [[ -z "$helper_tmp" ]] || rm -f -- "$helper_tmp"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Publish through same-directory hard links: ln(2) provides an atomic
# no-clobber boundary, and removing the temporary name returns nlink to one.
helper_tmp="$(mktemp "$(dirname -- "$helper")/.decs-nfs-flush-gss.XXXXXX")"
install -o root -g root -m 0755 "$source_helper" "$helper_tmp"
[[ "$(sha256sum "$helper_tmp" | awk '{print $1}')" == "$EXPECTED_HELPER_SHA256" ]] \
  || { echo 'staged storage GSS flush helper digest changed' >&2; exit 1; }
ln -- "$helper_tmp" "$helper"
helper_published=yes
rm -- "$helper_tmp"
helper_tmp=''
[[ "$(stat -c '%U:%G:%a:%h' "$helper")" == 'root:root:755:1' ]] \
  || { echo 'published storage GSS flush helper metadata changed' >&2; exit 1; }

base_receipt_sha="$(sha256sum "$base_receipt" | awk '{print $1}')"
receipt_tmp="$(mktemp "$state_dir/.storage-gss-helper.receipt.XXXXXX")"
{
  printf 'phase=PHASE7B_STORAGE_GSS_HELPER_UPGRADE\n'
  printf 'base_receipt=%s\nbase_receipt_sha256=%s\n' "$base_receipt" "$base_receipt_sha"
  printf 'dispatcher=%s\ndispatcher_sha256=%s\n' "$dispatcher" "${rec[dispatcher_sha256]}"
  printf 'storage_config=%s\nstorage_config_sha256=%s\n' "$config" "${rec[storage_config_sha256]}"
  printf 'storage_gss_helper=%s\nstorage_gss_helper_sha256=%s\n' \
    "$helper" "$EXPECTED_HELPER_SHA256"
  printf 'helper_execution_performed=no\n'
} > "$receipt_tmp"
chown root:root -- "$receipt_tmp"
chmod 0400 -- "$receipt_tmp"
ln -- "$receipt_tmp" "$upgrade_receipt"
receipt_published=yes
rm -- "$receipt_tmp"
receipt_tmp=''
[[ "$(stat -c '%U:%G:%a:%h' "$upgrade_receipt")" == 'root:root:400:1' ]] \
  || { echo 'published storage GSS helper upgrade receipt metadata changed' >&2; exit 1; }

SUCCESS=yes
printf 'PHASE7B_STORAGE_GSS_HELPER_UPGRADE=success\n'
printf 'storage_gss_helper_sha256=%s\n' "$EXPECTED_HELPER_SHA256"
printf 'helper_execution_performed=no\n'
