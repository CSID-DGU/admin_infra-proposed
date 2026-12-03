#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

# One guarded action owns the complete Phase 7-B state machine:
#   writer=0 dependency probe -> exactly one canary transaction -> full writers.
# The runtime profile contains endpoints and Secret *names*, never secret data or host keys.

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
usage() {
  cat <<'EOF'
Usage: activate-lab.sh --image-tag <40-hex-source-sha> \
  --image-digest <sha256:64-hex> --profile-sha256 <64-hex> \
  --excluded-baseline-sha256 <64-hex>

The reviewed runtime profile must already exist at:
  /etc/provi/lab-config-server/phase7b-values.yaml (root:svmanager 0640)

The command never creates Secret values or known_hosts fingerprints. It refuses to
start until their separately provisioned Kubernetes objects pass the exact contract.
EOF
}

IMAGE_TAG=
IMAGE_DIGEST=
PROFILE_SHA256=
EXCLUDED_BASELINE_SHA256=
while (($#)); do
  case "$1" in
    --image-tag) (($# >= 2)) || fail '--image-tag requires a value'; IMAGE_TAG=$2; shift 2 ;;
    --image-digest) (($# >= 2)) || fail '--image-digest requires a value'; IMAGE_DIGEST=$2; shift 2 ;;
    --profile-sha256) (($# >= 2)) || fail '--profile-sha256 requires a value'; PROFILE_SHA256=$2; shift 2 ;;
    --excluded-baseline-sha256) (($# >= 2)) || fail '--excluded-baseline-sha256 requires a value'; EXCLUDED_BASELINE_SHA256=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) fail "unsupported argument: $1" ;;
  esac
done
[[ "$IMAGE_TAG" =~ ^[0-9a-f]{40}$ ]] || fail 'invalid image tag'
[[ "$IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'invalid image digest'
[[ "$PROFILE_SHA256" =~ ^[0-9a-f]{64}$ ]] || fail 'invalid profile SHA-256'
[[ "$EXCLUDED_BASELINE_SHA256" =~ ^[0-9a-f]{64}$ ]] || fail 'invalid excluded-node baseline SHA-256'

for command in awk base64 chmod cmp date flock getent git grep helm hostname id install jq kubectl \
  ln mkdir mktemp python3 rm rmdir sha256sum sort ssh-keygen stat tee wc; do
  command -v "$command" >/dev/null || fail "required command not found: $command"
done

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/../.." && pwd -P)
CHART="$REPO_ROOT/config-server/Chart"
CANARY="$SCRIPT_DIR/phase7b_canary.py"
PROBE="$SCRIPT_DIR/phase7b_dependency_probe.py"
PROFILE=/etc/provi/lab-config-server/phase7b-values.yaml
EXCLUDED_BASELINE=/etc/provi/lab-config-server/lab5-lab10-runtime-baseline
KUBECONFIG_EXPECTED=/etc/kubernetes/ci-deployer.conf
NAMESPACE=ailab-operation
RELEASE=lab-config-server

[[ $(hostname -s) == lab-mgmt ]] || fail 'run activation only on lab-mgmt'
[[ $(id -un) == svmanager ]] || fail 'run activation as svmanager'
[[ $(id -gn) == svmanager ]] || fail 'svmanager must use its reviewed private primary group'
SVMANAGER_GID=$(id -g)
mapfile -t SVMANAGER_PRIMARY_GID_USERS < <(getent passwd | awk -F: -v gid="$SVMANAGER_GID" '$4 == gid {print $1}' | LC_ALL=C sort)
[[ ${#SVMANAGER_PRIMARY_GID_USERS[@]} -eq 1 && ${SVMANAGER_PRIMARY_GID_USERS[0]} == svmanager ]] \
  || fail 'svmanager primary group is not exclusive'
SVMANAGER_GROUP_RECORD=$(getent group "$SVMANAGER_GID")
[[ -n "$SVMANAGER_GROUP_RECORD" && $(grep -c '^' <<<"$SVMANAGER_GROUP_RECORD") -eq 1 ]] \
  || fail 'svmanager primary group lookup is ambiguous'
SVMANAGER_EXPLICIT_MEMBERS=${SVMANAGER_GROUP_RECORD##*:}
[[ -z "$SVMANAGER_EXPLICIT_MEMBERS" || "$SVMANAGER_EXPLICIT_MEMBERS" == svmanager ]] \
  || fail 'svmanager primary group has another explicit member'
[[ ${KUBECONFIG:-} == "$KUBECONFIG_EXPECTED" ]] || fail "KUBECONFIG must be $KUBECONFIG_EXPECTED"
[[ $(stat -Lc '%U:%G:%a' "$KUBECONFIG") == root:svmanager:640 ]] || fail 'unexpected kubeconfig metadata'
[[ -f "$PROFILE" && ! -L "$PROFILE" ]] || fail 'reviewed Phase 7-B runtime profile is absent or symlinked'
[[ $(stat -Lc '%U:%G:%a' "$PROFILE") == root:svmanager:640 ]] || fail 'unexpected runtime profile metadata'
[[ $(sha256sum "$PROFILE" | awk '{print $1}') == "$PROFILE_SHA256" ]] || fail 'runtime profile digest mismatch'
[[ -f "$EXCLUDED_BASELINE" && ! -L "$EXCLUDED_BASELINE" ]] || fail 'LAB5/LAB10 operator baseline is absent or symlinked'
[[ $(stat -Lc '%U:%G:%a' "$EXCLUDED_BASELINE") == root:svmanager:640 ]] || fail 'unexpected excluded-node baseline metadata'
[[ $(sha256sum "$EXCLUDED_BASELINE" | awk '{print $1}') == "$EXCLUDED_BASELINE_SHA256" ]] || fail 'excluded-node baseline digest mismatch'
grep -Eq '^lab5_runtime_sha256=[0-9a-f]{64}$' "$EXCLUDED_BASELINE" || fail 'LAB5 baseline is invalid'
grep -Eq '^lab10_runtime_sha256=[0-9a-f]{64}$' "$EXCLUDED_BASELINE" || fail 'LAB10 baseline is invalid'
[[ $(grep -Ec '^lab(5|10)_runtime_sha256=[0-9a-f]{64}$' "$EXCLUDED_BASELINE") -eq 2 ]] || fail 'excluded-node baseline must contain exactly LAB5/LAB10'
exec 9>/run/lock/provi-phase7b-lab-activation.lock
flock -n 9 || fail 'another LAB Phase 7-B activation is already running on lab-mgmt'
for file in "$CHART/Chart.yaml" "$CANARY" "$PROBE"; do
  [[ -f "$file" && ! -L "$file" ]] || fail "required source file is absent or symlinked: $file"
done
[[ $(git -C "$REPO_ROOT" rev-parse --show-toplevel) == "$REPO_ROOT" ]] || fail 'unexpected repository root'
[[ -z $(git -C "$REPO_ROOT" status --porcelain=v1 --untracked-files=all -- .) ]] || fail 'source checkout is dirty'
[[ $(git -C "$REPO_ROOT" rev-parse HEAD) == "$IMAGE_TAG" ]] || fail 'image tag does not match checked-out source'
[[ $(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}') == https://192.168.1.198:6443 ]] \
  || fail 'unexpected LAB API endpoint'
[[ $(kubectl --request-timeout=20s get --raw=/readyz) == ok ]] || fail 'LAB API is not ready'
kubectl get nodes -o json | jq -e '
  (.items | length) > 0 and
  all(.items[]; any(.status.conditions[]?; .type == "Ready" and .status == "True"))
' >/dev/null || fail 'one or more LAB Nodes are not Ready'

WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/provi-phase7b.XXXXXXXX")
chmod 700 "$WORK_DIR"
EVIDENCE_ID="phase7b-lab-activation-$(date +%Y%m%d-%H%M%S)-$$"
EVIDENCE_ROOT=/home/svmanager/.local/state/provi/phase7b
EVIDENCE_DIR="$EVIDENCE_ROOT/$EVIDENCE_ID"
EVIDENCE_STARTED_AT=$(date --iso-8601=seconds)
PREVIOUS_REVISION=
FINAL_REVISION=
CHANGE_STARTED=no
CANARY_DISPATCHED=no
CANARY_CLEANUP_CONFIRMED=no
ACTIVE_ATTEMPTED=no
COMMITTED=no
EVIDENCE_PREPARED=no
RECOVERY_ACTION=not-required
RECOVERY_STATUS=not-attempted
RECOVERY_TARGET_REVISION=unavailable
RECOVERY_OBSERVED_REVISION=unavailable
RECOVERY_HELM_STATUS=unavailable
RECOVERY_WRITER_ZERO_VERIFIED=not-applicable
EVIDENCE_MANIFEST_SHA256=unavailable
EVIDENCE_RESULT_SHA256=unavailable

validate_private_directory() {
  local path=$1 expected_owner=$2 expected_group=$3 require_mode=${4:-}
  local owner group mode mode_value
  [[ -d "$path" && ! -L "$path" ]] || return 1
  IFS=: read -r owner group mode < <(stat -Lc '%U:%G:%a' "$path")
  [[ "$owner" == "$expected_owner" && "$group" == "$expected_group" ]] || return 1
  mode_value=$((8#$mode))
  (( (mode_value & 0022) == 0 )) || return 1
  [[ -z "$require_mode" || "$mode" == "$require_mode" ]] || return 1
}

validate_evidence_directory() {
  validate_private_directory "$EVIDENCE_DIR" svmanager svmanager 700 || return 1
}

publish_evidence_file() {
  local source=$1 target=$2 temporary=
  [[ -f "$source" && ! -L "$source" ]] || return 1
  validate_evidence_directory || return 1
  if [[ -e "$target" || -L "$target" ]]; then
    [[ -f "$target" && ! -L "$target" ]] || return 1
    [[ $(stat -Lc '%U:%G:%a:%h' "$target") == svmanager:svmanager:600:1 ]] || return 1
    cmp -s -- "$source" "$target"
    return
  fi
  temporary=$(mktemp "$EVIDENCE_DIR/.publish.XXXXXXXX") || return 1
  if ! install -m 0600 -- "$source" "$temporary" \
    || ! cmp -s -- "$source" "$temporary" \
    || [[ $(stat -Lc '%U:%G:%a:%h' "$temporary") != svmanager:svmanager:600:1 ]]; then
    rm -f -- "$temporary"
    return 1
  fi
  # The no-clobber hard link is the publication commit point. Every content and
  # metadata check is completed before it. Once the link succeeds, never report
  # failure and trigger live-state rollback while a terminal marker is visible.
  if ! ln -- "$temporary" "$target"; then
    rm -f -- "$temporary"
    return 1
  fi
  rm -f -- "$temporary" || :
  return 0
}

prepare_evidence_destination() {
  local path
  validate_private_directory /home root root || fail 'unsafe /home metadata for Phase 7-B evidence'
  validate_private_directory /home/svmanager svmanager svmanager \
    || fail 'unsafe svmanager home metadata for Phase 7-B evidence'
  for path in \
    /home/svmanager/.local \
    /home/svmanager/.local/state \
    /home/svmanager/.local/state/provi \
    "$EVIDENCE_ROOT"; do
    if [[ ! -e "$path" && ! -L "$path" ]]; then
      mkdir -m 0700 -- "$path" || fail "could not create Phase 7-B evidence path: $path"
    fi
    validate_private_directory "$path" svmanager svmanager \
      || fail "unsafe Phase 7-B evidence path metadata: $path"
  done
  [[ $(stat -Lc '%U:%G:%a' "$EVIDENCE_ROOT") == svmanager:svmanager:700 ]] \
    || fail 'Phase 7-B evidence root must be svmanager:svmanager 0700'
  [[ ! -e "$EVIDENCE_DIR" && ! -L "$EVIDENCE_DIR" ]] \
    || fail 'Phase 7-B evidence destination already exists'
  mkdir -m 0700 -- "$EVIDENCE_DIR" \
    || fail 'could not reserve the no-clobber Phase 7-B evidence destination'
  validate_evidence_directory \
    || fail 'reserved Phase 7-B evidence destination has unsafe metadata'
  printf 'prepared_at=%s\nhost=lab-mgmt\nuser=svmanager\nevidence_id=%s\nsource_sha=%s\nimage_digest=%s\nprofile_sha256=%s\nexcluded_baseline_sha256=%s\n' \
    "$EVIDENCE_STARTED_AT" "$EVIDENCE_ID" "$IMAGE_TAG" "$IMAGE_DIGEST" \
    "$PROFILE_SHA256" "$EXCLUDED_BASELINE_SHA256" >"$WORK_DIR/evidence-preflight.txt"
  publish_evidence_file "$WORK_DIR/evidence-preflight.txt" "$EVIDENCE_DIR/evidence-preflight.txt" \
    || fail 'could not publish the no-clobber Phase 7-B evidence preflight marker'
  EVIDENCE_PREPARED=yes
}

persist_evidence() {
  local result=$1 file digest
  local -a success_files=(
    release-before.txt release-final.txt secret-contract.tsv
    directory-known-host-fingerprint.txt storage-known-host-fingerprint.txt
    protected-before.tsv protected-after.tsv
    runtime-before.txt runtime-after-canary.txt runtime-final.txt
    probe-before.txt probe-after-canary.txt probe-final.txt canary-result.txt
  )
  local -a failure_optional_files=(recovery.txt)
  local -a evidence_files=()
  local -a manifest_files=(evidence-preflight.txt)
  [[ "$EVIDENCE_PREPARED" == yes ]] || return 1
  [[ "$result" == success || "$result" == failed ]] || return 1
  if [[ "$result" == success ]]; then
    evidence_files=("${success_files[@]}")
    for file in "${success_files[@]}"; do
      [[ -f "$WORK_DIR/$file" && ! -L "$WORK_DIR/$file" ]] || return 1
    done
  else
    evidence_files=("${success_files[@]}" "${failure_optional_files[@]}")
  fi
  printf 'result=%s\nrecorded_at=%s\nhost=lab-mgmt\nuser=svmanager\nnamespace=%s\nrelease=%s\nsource_sha=%s\nimage_digest=%s\nprofile_sha256=%s\nexcluded_baseline_sha256=%s\nprevious_revision=%s\nfinal_revision=%s\nchange_started=%s\ncanary_dispatched=%s\ncanary_cleanup_confirmed=%s\nactive_attempted=%s\nrecovery_action=%s\nrecovery_status=%s\nrecovery_target_revision=%s\nrecovery_observed_revision=%s\nrecovery_helm_status=%s\nrecovery_writer_zero_verified=%s\n' \
    "$result" "$(date --iso-8601=seconds)" "$NAMESPACE" "$RELEASE" "$IMAGE_TAG" \
    "$IMAGE_DIGEST" "$PROFILE_SHA256" "$EXCLUDED_BASELINE_SHA256" \
    "${PREVIOUS_REVISION:-unavailable}" "${FINAL_REVISION:-unavailable}" "$CHANGE_STARTED" \
    "$CANARY_DISPATCHED" "$CANARY_CLEANUP_CONFIRMED" "$ACTIVE_ATTEMPTED" \
    "$RECOVERY_ACTION" "$RECOVERY_STATUS" "$RECOVERY_TARGET_REVISION" \
    "$RECOVERY_OBSERVED_REVISION" "$RECOVERY_HELM_STATUS" "$RECOVERY_WRITER_ZERO_VERIFIED" \
    >"$WORK_DIR/result.txt" || return 1
  # Publish the terminal result last. If an earlier file publication fails, a
  # success marker can therefore never describe an incomplete evidence set.
  # Exact existing files are accepted by publish_evidence_file so the EXIT trap
  # can finish a partially published failure set without overwriting anything.
  for file in "${evidence_files[@]}"; do
    [[ -f "$WORK_DIR/$file" ]] || continue
    publish_evidence_file "$WORK_DIR/$file" "$EVIDENCE_DIR/$file" || return 1
  done
  if [[ "$result" == success ]]; then
    manifest_files+=("${success_files[@]}")
  else
    for file in "${evidence_files[@]}"; do
      [[ -f "$EVIDENCE_DIR/$file" && ! -L "$EVIDENCE_DIR/$file" ]] || continue
      manifest_files+=("$file")
    done
  fi
  : >"$WORK_DIR/evidence-manifest.unsorted" || return 1
  for file in "${manifest_files[@]}"; do
    [[ -f "$EVIDENCE_DIR/$file" && ! -L "$EVIDENCE_DIR/$file" ]] || return 1
    digest=$(sha256sum "$EVIDENCE_DIR/$file" | awk '{print $1}') || return 1
    [[ "$digest" =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s  %s\n' "$digest" "$file" >>"$WORK_DIR/evidence-manifest.unsorted" \
      || return 1
  done
  LC_ALL=C sort "$WORK_DIR/evidence-manifest.unsorted" \
    >"$WORK_DIR/evidence-manifest-$result.txt" || return 1
  [[ $(wc -l <"$WORK_DIR/evidence-manifest-$result.txt") -eq ${#manifest_files[@]} ]] \
    || return 1
  EVIDENCE_MANIFEST_SHA256=$(sha256sum "$WORK_DIR/evidence-manifest-$result.txt" | awk '{print $1}') \
    || return 1
  [[ "$EVIDENCE_MANIFEST_SHA256" =~ ^[0-9a-f]{64}$ ]] || return 1
  publish_evidence_file "$WORK_DIR/evidence-manifest-$result.txt" \
    "$EVIDENCE_DIR/evidence-manifest-$result.txt" || return 1
  EVIDENCE_RESULT_SHA256=$(sha256sum "$WORK_DIR/result.txt" | awk '{print $1}') || return 1
  [[ "$EVIDENCE_RESULT_SHA256" =~ ^[0-9a-f]{64}$ ]] || return 1
  # This is deliberately the final fallible command in the function.
  publish_evidence_file "$WORK_DIR/result.txt" "$EVIDENCE_DIR/result.txt"
}
cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  set +e
  if (( rc != 0 )) && [[ "$CHANGE_STARTED" == yes && "$COMMITTED" != yes ]]; then
    if [[ "$ACTIVE_ATTEMPTED" == yes || "$CANARY_CLEANUP_CONFIRMED" == yes ]]; then
      RECOVERY_ACTION=writer-zero
      printf '%s\n' '[SAFE STATE] Restoring the full dependency profile with writer=0.' >&2
      if apply_stage writer-zero; then
        RECOVERY_STATUS=success
        if verify_writer_zero_live_contract; then
          RECOVERY_WRITER_ZERO_VERIFIED=yes
        else
          RECOVERY_WRITER_ZERO_VERIFIED=no
          RECOVERY_STATUS=failed
          printf '%s\n' '[CRITICAL] writer=0 recovery values could not be verified.' >&2
        fi
      else
        RECOVERY_STATUS=failed
        RECOVERY_WRITER_ZERO_VERIFIED=no
        printf '%s\n' '[CRITICAL] writer=0 recovery failed; inspect the live Helm release immediately.' >&2
      fi
    elif [[ "$CANARY_DISPATCHED" == yes ]]; then
      RECOVERY_ACTION=retain-isolated-canary
      RECOVERY_STATUS=isolated
      printf '%s\n' '[ISOLATED] Canary was dispatched. The canary-only revision is intentionally retained.' >&2
      printf '%s\n' '[ISOLATED] Do not enable CronJobs or rerun until the reserved account and evidence are reviewed.' >&2
    else
      RECOVERY_ACTION=helm-rollback
      RECOVERY_TARGET_REVISION=$PREVIOUS_REVISION
      printf '[ROLLBACK] Restoring pre-activation Helm revision %s.\n' "$PREVIOUS_REVISION" >&2
      if helm rollback "$RELEASE" "$PREVIOUS_REVISION" --namespace "$NAMESPACE" --wait --timeout 15m; then
        RECOVERY_STATUS=success
      else
        RECOVERY_STATUS=failed
        printf '%s\n' '[CRITICAL] Pre-activation revision rollback failed.' >&2
      fi
    fi
    if helm status "$RELEASE" -n "$NAMESPACE" -o json >"$WORK_DIR/recovery-status.json" 2>/dev/null; then
      RECOVERY_OBSERVED_REVISION=$(jq -r '.version // "unavailable"' "$WORK_DIR/recovery-status.json" 2>/dev/null \
        || printf unavailable)
      RECOVERY_HELM_STATUS=$(jq -r '.info.status // "unavailable"' "$WORK_DIR/recovery-status.json" 2>/dev/null \
        || printf unavailable)
    fi
    [[ "$RECOVERY_OBSERVED_REVISION" =~ ^[1-9][0-9]*$ ]] || RECOVERY_OBSERVED_REVISION=unavailable
    [[ "$RECOVERY_HELM_STATUS" =~ ^[a-z-]+$ ]] || RECOVERY_HELM_STATUS=unavailable
    printf 'recovery_action=%s\nrecovery_status=%s\ntarget_revision=%s\nobserved_revision=%s\nlive_helm_status=%s\nwriter_zero_verified=%s\n' \
      "$RECOVERY_ACTION" "$RECOVERY_STATUS" "$RECOVERY_TARGET_REVISION" \
      "$RECOVERY_OBSERVED_REVISION" "$RECOVERY_HELM_STATUS" "$RECOVERY_WRITER_ZERO_VERIFIED" \
      >"$WORK_DIR/recovery.txt"
    rm -f -- "$WORK_DIR/recovery-status.json"
  fi
  if (( rc != 0 )) && [[ "$COMMITTED" != yes ]]; then
    persist_evidence failed || printf '[CRITICAL] Could not preserve svmanager-owned failure evidence at %s.\n' "$EVIDENCE_DIR" >&2
  fi
  rm -f -- "$WORK_DIR"/*
  rmdir -- "$WORK_DIR" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Reserve and validate the user-owned evidence destination before any Helm or
# Kubernetes mutation. This must remain before the first CHANGE_STARTED=yes.
prepare_evidence_destination

helm status "$RELEASE" -n "$NAMESPACE" -o json >"$WORK_DIR/status.json"
jq -e '.info.status == "deployed"' "$WORK_DIR/status.json" >/dev/null || fail 'LAB release is not deployed'
PREVIOUS_REVISION=$(jq -r '.version' "$WORK_DIR/status.json")
[[ "$PREVIOUS_REVISION" =~ ^[1-9][0-9]*$ ]] || fail 'invalid current Helm revision'
printf 'release=%s\nnamespace=%s\nrevision=%s\nstatus=deployed\nstage=phase7a-api-only\n' \
  "$RELEASE" "$NAMESPACE" "$PREVIOUS_REVISION" >"$WORK_DIR/release-before.txt"
helm get values "$RELEASE" -n "$NAMESPACE" --all -o json >"$WORK_DIR/current-values.json"
jq -e '
  .cluster.id == "lab" and
  .lab.lifecycleDependenciesReady == false and
  .api.readOnly == true and
  (.api.canaryOnly // false) == false and
  .controller.enabled == false and
  .cronjobs.gpuCheck.enabled == false and
  .cronjobs.krb5Reconcile.enabled == false and
  .nfs.kubeSharePath == "" and
  .kubeShare.claimName == "lab-config-ledger" and
  .imageStore.claimName == "lab-config-image-store"
' "$WORK_DIR/current-values.json" >/dev/null || fail 'current release is not the exact Phase 7-A API-only source state'

snapshot_protected_pods() {
  kubectl -n "$NAMESPACE" get pods -o json | jq -r --arg release "$RELEASE" '
    .items[]
    | select((.metadata.labels["app.kubernetes.io/instance"] // "") != $release)
    | select(((.metadata.ownerReferences // []) | any(.kind == "Job")) | not)
    | [.metadata.name,.metadata.uid,(.spec.nodeName // ""),(.status.phase // ""),
       (any(.status.conditions[]?; .type == "Ready" and .status == "True")),
       ([((.status.initContainerStatuses // []) + (.status.containerStatuses // []) +
          (.status.ephemeralContainerStatuses // []))[]
         | [.name,(.containerID // ""),(.ready // false),(.restartCount // 0)] | @csv]
        | sort | join(";"))] | @tsv
  ' | LC_ALL=C sort
}
snapshot_protected_pods >"$WORK_DIR/protected-before.tsv"

validate_secret() {
  local name=$1 key=$2
  kubectl -n "$NAMESPACE" get secret "$name" -o json | jq -e --arg key "$key" '
    .metadata.annotations["provi.dgu.ac.kr/phase7b-ready"] == "true" and
    (.data[$key] | type == "string" and length > 0)
  ' >/dev/null || fail "Secret contract is not ready: $name/$key"
  printf '%s\t%s\tready=true\n' "$name" "$key" >>"$WORK_DIR/secret-contract.tsv"
}
: >"$WORK_DIR/secret-contract.tsv"
validate_secret lab-config-server-infra-ssh id_ed25519
validate_secret lab-config-server-infra-ad-ssh id_ed25519
validate_secret lab-config-server-nas-ssh id_ed25519
validate_secret lab-config-server-ssh-known-hosts known_hosts
validate_secret lab-config-server-phase7b-canary-gate token

# Validate known_hosts without printing keys and bind the configured Storage endpoint to the
# ED25519 fingerprint independently confirmed at its physical console.
kubectl -n "$NAMESPACE" get secret lab-config-server-ssh-known-hosts -o jsonpath='{.data.known_hosts}' \
  | base64 -d >"$WORK_DIR/known_hosts"
[[ -s "$WORK_DIR/known_hosts" ]] || fail 'known_hosts is empty'
ssh-keygen -l -f "$WORK_DIR/known_hosts" >/dev/null || fail 'known_hosts contains no valid public key'

validate_exact_known_host() {
  local label=$1 host=$2 port=$3 expected_fingerprint=$4 evidence_file=$5
  local lookup=$host matched="$WORK_DIR/${label}-known-hosts"
  local host_field key_type key_data extra fingerprint
  [[ "$port" == 22 ]] || lookup="[$host]:$port"
  ssh-keygen -F "$lookup" -f "$WORK_DIR/known_hosts" | awk '!/^#/ {print}' >"$matched"
  [[ $(wc -l <"$matched") -eq 1 ]] \
    || fail "$label endpoint must match exactly one known_hosts line"
  read -r host_field key_type key_data extra <"$matched"
  [[ -n "$host_field" && "$key_type" == ssh-ed25519 && -n "$key_data" && -z "${extra:-}" ]] \
    || fail "$label endpoint must have exactly one unannotated ssh-ed25519 key"
  fingerprint=$(ssh-keygen -l -E sha256 -f "$matched" | awk 'NR == 1 {print $2}')
  [[ "$fingerprint" == "$expected_fingerprint" ]] \
    || fail "$label known_hosts ED25519 fingerprint does not match the reviewed binding"
  printf 'endpoint=%s:%s\nkey_type=ED25519\nfingerprint=%s\n' \
    "$host" "$port" "$fingerprint" >"$evidence_file"
}

helm template "$RELEASE" "$CHART" -n "$NAMESPACE" -f "$PROFILE" \
  --set-string "image.tag=$IMAGE_TAG" --set-string "image.digest=$IMAGE_DIGEST" \
  --set api.readOnly=true --set api.canaryOnly=false --set controller.enabled=false \
  --set cronjobs.gpuCheck.enabled=false --set cronjobs.gpuCheck.suspend=true \
  --set cronjobs.krb5Reconcile.enabled=false --set cronjobs.krb5Reconcile.suspend=true \
  --show-only templates/phase7b-contract.yaml \
  | kubectl create --dry-run=client -f - -o json >"$WORK_DIR/contract.json"
STORAGE_HOST=$(jq -r '.data.storageHost' "$WORK_DIR/contract.json")
STORAGE_PORT=$(jq -r '.data.storagePort' "$WORK_DIR/contract.json")
DIRECTORY_USER=$(jq -r '.data.directoryUser' "$WORK_DIR/contract.json")
DIRECTORY_NAME=$(jq -r '.data.directoryName' "$WORK_DIR/contract.json")
DIRECTORY_HOST=$(jq -r '.data.directoryHost' "$WORK_DIR/contract.json")
DIRECTORY_PORT=$(jq -r '.data.directoryPort' "$WORK_DIR/contract.json")
[[ "$DIRECTORY_USER" == lab-directory-helper && "$DIRECTORY_NAME" == lab-ad1 \
  && "$DIRECTORY_HOST" == 192.168.1.197 && "$DIRECTORY_PORT" == 22 ]] \
  || fail 'unexpected LAB directory SSH endpoint'
validate_exact_known_host directory "$DIRECTORY_HOST" "$DIRECTORY_PORT" \
  'SHA256:5HJgoxV8ky7/JRombtK3fla+QXlfzS2AA6a4fo9u6jY' \
  "$WORK_DIR/directory-known-host-fingerprint.txt"
printf 'name=%s\nuser=%s\n' "$DIRECTORY_NAME" "$DIRECTORY_USER" \
  >>"$WORK_DIR/directory-known-host-fingerprint.txt"
[[ "$STORAGE_HOST" == 192.168.1.20 && "$STORAGE_PORT" == 6953 ]] || fail 'unexpected LAB Storage management SSH endpoint'
validate_exact_known_host storage "$STORAGE_HOST" "$STORAGE_PORT" \
  'SHA256:GX1HNVCCsmWDzMwqzTytn/odmctgfbTyOc5aKhAJfyM' \
  "$WORK_DIR/storage-known-host-fingerprint.txt"

stage_args() {
  local stage=$1
  case "$stage" in
    writer-zero)
      printf '%s\0' \
        --set api.readOnly=true --set api.canaryOnly=false \
        --set controller.enabled=false \
        --set cronjobs.gpuCheck.enabled=false --set cronjobs.gpuCheck.suspend=true \
        --set cronjobs.krb5Reconcile.enabled=false --set cronjobs.krb5Reconcile.suspend=true
      ;;
    canary)
      printf '%s\0' \
        --set api.readOnly=false --set api.canaryOnly=true \
        --set controller.enabled=true --set controller.replicas=1 \
        --set cronjobs.gpuCheck.enabled=false --set cronjobs.gpuCheck.suspend=true \
        --set cronjobs.krb5Reconcile.enabled=false --set cronjobs.krb5Reconcile.suspend=true
      ;;
    active)
      printf '%s\0' \
        --set api.readOnly=false --set api.canaryOnly=false \
        --set controller.enabled=true --set controller.replicas=1 \
        --set cronjobs.gpuCheck.enabled=true --set cronjobs.gpuCheck.suspend=false \
        --set cronjobs.krb5Reconcile.enabled=true --set cronjobs.krb5Reconcile.suspend=false
      ;;
    *) fail "invalid internal stage: $stage" ;;
  esac
}

render_stage() {
  local stage=$1 output=$2
  local -a state=()
  mapfile -d '' -t state < <(stage_args "$stage")
  helm template "$RELEASE" "$CHART" -n "$NAMESPACE" -f "$PROFILE" \
    --set-string "image.tag=$IMAGE_TAG" --set-string "image.digest=$IMAGE_DIGEST" \
    "${state[@]}" >"$output"
  grep -q 'provi.dgu.ac.kr/cluster-id: "lab"' "$output" || fail "stage $stage did not render as LAB"
  ! grep -qE 'nas\.farm|/run/provi/nfs([^a-zA-Z0-9_-]|$)|FARM\\\\' "$output" \
    || fail "stage $stage rendered a FARM-only runtime contract"
}

for stage in writer-zero canary active; do
  render_stage "$stage" "$WORK_DIR/$stage.yaml"
  kubectl apply --dry-run=server -f "$WORK_DIR/$stage.yaml" >/dev/null \
    || fail "server-side dry-run failed for $stage"
done

revalidate_phase7a_source_state() {
  local revision
  revision=$(helm status "$RELEASE" -n "$NAMESPACE" -o json | jq -r '
    select(.info.status == "deployed") | .version
  ')
  [[ "$revision" == "$PREVIOUS_REVISION" ]] || return 1
  helm get values "$RELEASE" -n "$NAMESPACE" --all -o json | jq -e '
    .cluster.id == "lab" and
    .lab.lifecycleDependenciesReady == false and
    .api.readOnly == true and (.api.canaryOnly // false) == false and
    .controller.enabled == false and
    .cronjobs.gpuCheck.enabled == false and
    .cronjobs.krb5Reconcile.enabled == false and
    .nfs.kubeSharePath == "" and
    .kubeShare.claimName == "lab-config-ledger" and
    .imageStore.claimName == "lab-config-image-store"
  ' >/dev/null
}

apply_stage() {
  local stage=$1
  local -a state=()
  mapfile -d '' -t state < <(stage_args "$stage")
  helm upgrade "$RELEASE" "$CHART" -n "$NAMESPACE" --reset-values -f "$PROFILE" \
    --set-string "image.tag=$IMAGE_TAG" --set-string "image.digest=$IMAGE_DIGEST" \
    "${state[@]}" --wait --timeout 15m --rollback-on-failure || return 1
  kubectl -n "$NAMESPACE" rollout status "deployment/$RELEASE" --timeout=10m >/dev/null \
    || return 1
  if [[ "$stage" != writer-zero ]]; then
    kubectl -n "$NAMESPACE" rollout status "deployment/${RELEASE}-controller" --timeout=10m >/dev/null \
      || return 1
  fi
}

verify_writer_zero_live_contract() {
  helm get values "$RELEASE" -n "$NAMESPACE" --all -o json 2>/dev/null | jq -e '
    .lab.lifecycleDependenciesReady == true and
    .api.readOnly == true and .api.canaryOnly == false and
    .controller.enabled == false and
    .cronjobs.gpuCheck.enabled == false and .cronjobs.gpuCheck.suspend == true and
    .cronjobs.krb5Reconcile.enabled == false and .cronjobs.krb5Reconcile.suspend == true
  ' >/dev/null || return 1
  kubectl -n "$NAMESPACE" get deployment "$RELEASE" -o json | jq -e '
    (.spec.replicas // 0) == 1 and (.status.readyReplicas // 0) == 1 and
    (.status.availableReplicas // 0) == 1
  ' >/dev/null || return 1
  kubectl -n "$NAMESPACE" get deployments -o json | jq -e --arg name "${RELEASE}-controller" '
    [.items[] | select(.metadata.name == $name)]
    | all(.[]; (.spec.replicas // 0) == 0 and (.status.availableReplicas // 0) == 0)
  ' >/dev/null || return 1
  kubectl -n "$NAMESPACE" get cronjobs -o json | jq -e --arg gpu "${RELEASE}-gpu-check" \
    --arg krb "${RELEASE}-krb5-reconcile" '
    [.items[] | select(.metadata.name == $gpu or .metadata.name == $krb)]
    | all(.[]; .spec.suspend == true)
  ' >/dev/null
}

api_pod() {
  kubectl -n "$NAMESPACE" get pod \
    -l "app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=api" \
    -o json | jq -r '
    [.items[] | select(.metadata.deletionTimestamp == null)
      | select(.status.phase == "Running")
      | select(any(.status.conditions[]?; .type == "Ready" and .status == "True"))
      | .metadata.name] as $pods
    | if ($pods | length) == 1 then $pods[0] else empty end
  '
}

run_dependency_probe() {
  local output=$1 pod
  pod=$(api_pod)
  [[ -n "$pod" ]] || fail 'expected exactly one Ready LAB Config API Pod'
  kubectl -n "$NAMESPACE" exec -i "$pod" -- python - >"$output" <"$PROBE"
  grep -qx 'PHASE7B_DEPENDENCY_PROBE=success' "$output" || fail 'dependency probe result marker is absent'
}

unfinished_operation_count() {
  local pod output
  pod=$(api_pod)
  [[ -n "$pod" ]] || fail 'expected exactly one Ready LAB Config API Pod'
  output=$(kubectl -n "$NAMESPACE" exec "$pod" -- python -c '
import main
with main.app.app_context():
    print(len(main.find_unfinished_jobs()))
') || fail 'could not query unfinished Config Server operations'
  output=$(tail -n 1 <<<"$output")
  [[ "$output" =~ ^[0-9]+$ ]] || fail 'unfinished Config Server operation query returned a non-numeric result'
  printf '%s\n' "$output"
}

printf '%s\n' '[1/6] Applying full dependencies with writer=0...'
revalidate_phase7a_source_state \
  || fail 'LAB release changed after preflight; no Phase 7-B mutation was started'
CHANGE_STARTED=yes
apply_stage writer-zero
run_dependency_probe "$WORK_DIR/probe-before.txt"
grep -E '^lab(1|2|3|4|6|7|8|9)_runtime_sha256=' "$WORK_DIR/probe-before.txt" | LC_ALL=C sort \
  >"$WORK_DIR/runtime-before.txt"
[[ $(wc -l <"$WORK_DIR/runtime-before.txt") -eq 8 ]] || fail 'missing lifecycle-managed LAB runtime audit baseline'

printf '%s\n' '[2/6] Proving no unfinished Config Server operation exists...'
UNFINISHED=$(unfinished_operation_count)
[[ "$UNFINISHED" == 0 ]] || fail 'unfinished Config Server operations exist'

printf '%s\n' '[3/6] Opening only the canary writer and one controller...'
apply_stage canary
POD=$(api_pod)
CANARY_DISPATCHED=yes
REQUEST_ID=$(date +%s)
kubectl -n "$NAMESPACE" exec -i "$POD" -- env \
  "PHASE7B_CANARY_REQUEST_ID=$REQUEST_ID" python - <"$CANARY" \
  | tee "$WORK_DIR/canary-result.txt"
grep -qx 'PHASE7B_CANARY_RESULT=success' "$WORK_DIR/canary-result.txt" \
  || fail 'the one-time canary did not complete and clean up'
CANARY_CLEANUP_CONFIRMED=yes

printf '%s\n' '[4/6] Rechecking protected LAB Docker/mount/systemd digests before commit...'
run_dependency_probe "$WORK_DIR/probe-after-canary.txt"
grep -E '^lab(1|2|3|4|6|7|8|9)_runtime_sha256=' "$WORK_DIR/probe-after-canary.txt" | LC_ALL=C sort \
  >"$WORK_DIR/runtime-after-canary.txt"
cmp -s "$WORK_DIR/runtime-before.txt" "$WORK_DIR/runtime-after-canary.txt" \
  || fail 'a LAB node Docker, decs-lab-nfs-client, mount, or systemd state changed'

printf '%s\n' '[5/6] Enabling full API/controller/CronJob writers at the single commit point...'
UNFINISHED=$(unfinished_operation_count)
[[ "$UNFINISHED" == 0 ]] || fail 'unfinished Config Server operations appeared before active commit'
ACTIVE_ATTEMPTED=yes
apply_stage active

printf '%s\n' '[6/6] Running final dependency, workload, and protected-runtime checks...'
run_dependency_probe "$WORK_DIR/probe-final.txt"
grep -E '^lab(1|2|3|4|6|7|8|9)_runtime_sha256=' "$WORK_DIR/probe-final.txt" | LC_ALL=C sort \
  >"$WORK_DIR/runtime-final.txt"
cmp -s "$WORK_DIR/runtime-before.txt" "$WORK_DIR/runtime-final.txt" \
  || fail 'a LAB node protected runtime state changed after activation'
snapshot_protected_pods >"$WORK_DIR/protected-after.tsv"
cmp -s "$WORK_DIR/protected-before.tsv" "$WORK_DIR/protected-after.tsv" \
  || fail 'a pre-existing non-Config LAB Pod changed during activation'
[[ $(stat -Lc '%U:%G:%a' "$EXCLUDED_BASELINE") == root:svmanager:640 ]] \
  || fail 'LAB5/LAB10 operator baseline metadata changed during activation'
[[ $(sha256sum "$EXCLUDED_BASELINE" | awk '{print $1}') == "$EXCLUDED_BASELINE_SHA256" ]] \
  || fail 'LAB5/LAB10 operator baseline changed during activation'
[[ $(kubectl --request-timeout=20s get --raw=/readyz) == ok ]] \
  || fail 'LAB API is not ready after activation'
kubectl get nodes -o json | jq -e '
  (.items | length) > 0 and
  all(.items[]; any(.status.conditions[]?; .type == "Ready" and .status == "True"))
' >/dev/null || fail 'one or more LAB Nodes are not Ready after activation'

helm get values "$RELEASE" -n "$NAMESPACE" --all -o json | jq -e '
  .lab.lifecycleDependenciesReady == true and
  .api.readOnly == false and
  .api.canaryOnly == false and
  .controller.enabled == true and .controller.replicas == 1 and
  .cronjobs.gpuCheck.enabled == true and
  .cronjobs.gpuCheck.suspend == false and
  .cronjobs.krb5Reconcile.enabled == true and
  .cronjobs.krb5Reconcile.suspend == false and
  .nfs.kubeSharePath == "" and
  .kubeShare.claimName == "lab-config-ledger" and
  (.nfs.podMountRoot | startswith("/run/provi/lab-"))
' >/dev/null || fail 'final LAB writer state does not match the active contract'
for cronjob in "${RELEASE}-gpu-check" "${RELEASE}-krb5-reconcile"; do
  [[ $(kubectl -n "$NAMESPACE" get cronjob "$cronjob" -o jsonpath='{.spec.suspend}') == false ]] \
    || fail "CronJob remains suspended after active commit: $cronjob"
done
helm status "$RELEASE" -n "$NAMESPACE" -o json >"$WORK_DIR/final-status.json"
jq -e '.info.status == "deployed"' "$WORK_DIR/final-status.json" >/dev/null \
  || fail 'final LAB release status is not deployed'
FINAL_REVISION=$(jq -r '.version' "$WORK_DIR/final-status.json")
[[ "$FINAL_REVISION" =~ ^[1-9][0-9]*$ && "$FINAL_REVISION" -gt "$PREVIOUS_REVISION" ]] \
  || fail 'final LAB Helm revision did not advance'
printf 'release=%s\nnamespace=%s\nrevision=%s\nstatus=deployed\nstage=phase7b-active\n' \
  "$RELEASE" "$NAMESPACE" "$FINAL_REVISION" >"$WORK_DIR/release-final.txt"
# Ignore INT/TERM only across the terminal evidence marker and in-memory commit
# flag. Before this point cleanup recovers writer=0/rollback; after it both the
# live active state and the externally printed receipt are authoritative.
trap '' INT TERM
if ! persist_evidence success; then
  trap 'exit 130' INT
  trap 'exit 143' TERM
  fail 'could not preserve svmanager-owned activation evidence'
fi
COMMITTED=yes
trap 'exit 130' INT
trap 'exit 143' TERM

printf '%s\n' '[SUCCESS] LAB Config Server Phase 7-B full activation completed.'
printf 'SOURCE_SHA=%s\n' "$IMAGE_TAG"
printf 'IMAGE_DIGEST=%s\n' "$IMAGE_DIGEST"
printf 'PROFILE_SHA256=%s\n' "$PROFILE_SHA256"
printf 'EXCLUDED_BASELINE_SHA256=%s\n' "$EXCLUDED_BASELINE_SHA256"
printf 'EVIDENCE_DIR=%s\n' "$EVIDENCE_DIR"
printf 'EVIDENCE_MANIFEST_SHA256=%s\n' "$EVIDENCE_MANIFEST_SHA256"
printf 'EVIDENCE_RESULT_SHA256=%s\n' "$EVIDENCE_RESULT_SHA256"
printf '%s\n' 'CANARY_TRANSACTION_COUNT=1'
printf '%s\n' 'MANAGED_LAB_PROTECTED_RUNTIME_PRESERVED=yes'
printf '%s\n' 'EXCLUDED_NODE_BASELINE_DIGEST_PRESERVED=yes'
printf '%s\n' 'PREEXISTING_LAB_PODS_PRESERVED=yes'
printf '%s\n' 'EXISTING_DOCKER_CONTAINER_MUTATION_PERFORMED=no'
