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

for command in awk base64 cmp date flock git grep helm hostname id jq kubectl mktemp python3 rm \
  sha256sum sort ssh-keygen stat sudo tee wc; do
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
EVIDENCE_DIR="/var/backups/provi/$EVIDENCE_ID"
PREVIOUS_REVISION=
CHANGE_STARTED=no
CANARY_DISPATCHED=no
CANARY_CLEANUP_CONFIRMED=no
ACTIVE_ATTEMPTED=no
COMMITTED=no
persist_evidence() {
  local result=$1 file
  printf 'result=%s\nsource_sha=%s\nprofile_sha256=%s\nexcluded_baseline_sha256=%s\n' \
    "$result" "$IMAGE_TAG" "$PROFILE_SHA256" "$EXCLUDED_BASELINE_SHA256" >"$WORK_DIR/result.txt"
  sudo -n install -d -o root -g root -m 0700 "$EVIDENCE_DIR" || return 1
  for file in result.txt runtime-before.txt runtime-after-canary.txt runtime-final.txt \
    probe-before.txt probe-after-canary.txt probe-final.txt canary-result.txt; do
    [[ -f "$WORK_DIR/$file" ]] || continue
    sudo -n install -o root -g root -m 0600 "$WORK_DIR/$file" "$EVIDENCE_DIR/$file" || return 1
  done
}
cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  set +e
  if (( rc != 0 )) && [[ "$CHANGE_STARTED" == yes && "$COMMITTED" != yes ]]; then
    if [[ "$ACTIVE_ATTEMPTED" == yes || "$CANARY_CLEANUP_CONFIRMED" == yes ]]; then
      printf '%s\n' '[SAFE STATE] Restoring the full dependency profile with writer=0.' >&2
      apply_stage writer-zero \
        || printf '%s\n' '[CRITICAL] writer=0 recovery failed; inspect the live Helm release immediately.' >&2
    elif [[ "$CANARY_DISPATCHED" == yes ]]; then
      printf '%s\n' '[ISOLATED] Canary was dispatched. The canary-only revision is intentionally retained.' >&2
      printf '%s\n' '[ISOLATED] Do not enable CronJobs or rerun until the reserved account and evidence are reviewed.' >&2
    else
      printf '[ROLLBACK] Restoring pre-activation Helm revision %s.\n' "$PREVIOUS_REVISION" >&2
      helm rollback "$RELEASE" "$PREVIOUS_REVISION" --namespace "$NAMESPACE" --wait --timeout 15m \
        || printf '%s\n' '[CRITICAL] Pre-activation revision rollback failed.' >&2
    fi
  fi
  if (( rc != 0 )); then
    persist_evidence failed || printf '[CRITICAL] Could not preserve root-owned failure evidence at %s.\n' "$EVIDENCE_DIR" >&2
  fi
  rm -f -- "$WORK_DIR"/*
  rmdir -- "$WORK_DIR" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

helm status "$RELEASE" -n "$NAMESPACE" -o json >"$WORK_DIR/status.json"
jq -e '.info.status == "deployed"' "$WORK_DIR/status.json" >/dev/null || fail 'LAB release is not deployed'
PREVIOUS_REVISION=$(jq -r '.version' "$WORK_DIR/status.json")
[[ "$PREVIOUS_REVISION" =~ ^[1-9][0-9]*$ ]] || fail 'invalid current Helm revision'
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
       ([.status.containerStatuses[]?.restartCount] | add // 0)] | @tsv
  ' | LC_ALL=C sort
}
snapshot_protected_pods >"$WORK_DIR/protected-before.tsv"

validate_secret() {
  local name=$1 key=$2
  kubectl -n "$NAMESPACE" get secret "$name" -o json >"$WORK_DIR/secret.json"
  jq -e --arg key "$key" '
    .metadata.annotations["provi.dgu.ac.kr/phase7b-ready"] == "true" and
    (.data[$key] | type == "string" and length > 0)
  ' "$WORK_DIR/secret.json" >/dev/null || fail "Secret contract is not ready: $name/$key"
}
validate_secret lab-config-server-infra-ssh id_ed25519
validate_secret lab-config-server-infra-ad-ssh id_ed25519
validate_secret lab-config-server-nas-ssh id_ed25519
validate_secret lab-config-server-ssh-known-hosts known_hosts
validate_secret lab-config-server-phase7b-canary-gate token
rm -f "$WORK_DIR/secret.json"

# Validate known_hosts without printing keys and bind the configured Storage endpoint to the
# ED25519 fingerprint independently confirmed at its physical console.
kubectl -n "$NAMESPACE" get secret lab-config-server-ssh-known-hosts -o jsonpath='{.data.known_hosts}' \
  | base64 -d >"$WORK_DIR/known_hosts"
[[ -s "$WORK_DIR/known_hosts" ]] || fail 'known_hosts is empty'
ssh-keygen -l -f "$WORK_DIR/known_hosts" >/dev/null || fail 'known_hosts contains no valid public key'
helm template "$RELEASE" "$CHART" -n "$NAMESPACE" -f "$PROFILE" \
  --set-string "image.tag=$IMAGE_TAG" --set-string "image.digest=$IMAGE_DIGEST" \
  --set api.readOnly=true --set api.canaryOnly=false --set controller.enabled=false \
  --set cronjobs.gpuCheck.enabled=false --set cronjobs.gpuCheck.suspend=true \
  --set cronjobs.krb5Reconcile.enabled=false --set cronjobs.krb5Reconcile.suspend=true \
  --show-only templates/phase7b-contract.yaml \
  | kubectl create --dry-run=client -f - -o json >"$WORK_DIR/contract.json"
STORAGE_HOST=$(jq -r '.data.storageHost' "$WORK_DIR/contract.json")
STORAGE_PORT=$(jq -r '.data.storagePort' "$WORK_DIR/contract.json")
[[ "$STORAGE_HOST" == 192.168.1.20 && "$STORAGE_PORT" == 6953 ]] || fail 'unexpected LAB Storage management SSH endpoint'
KNOWN_HOST_LOOKUP=$STORAGE_HOST
[[ "$STORAGE_PORT" == 22 ]] || KNOWN_HOST_LOOKUP="[$STORAGE_HOST]:$STORAGE_PORT"
ssh-keygen -F "$KNOWN_HOST_LOOKUP" -f "$WORK_DIR/known_hosts" | awk '!/^#/ {print}' >"$WORK_DIR/storage-known-hosts"
[[ -s "$WORK_DIR/storage-known-hosts" ]] || fail 'Storage endpoint is absent from known_hosts'
mapfile -t STORAGE_FINGERPRINTS < <(ssh-keygen -l -E sha256 -f "$WORK_DIR/storage-known-hosts" | awk '$4 == "(ED25519)" {print $2}' | sort -u)
[[ ${#STORAGE_FINGERPRINTS[@]} -eq 1 && ${STORAGE_FINGERPRINTS[0]} == 'SHA256:GX1HNVCCsmWDzMwqzTytn/odmctgfbTyOc5aKhAJfyM' ]] \
  || fail 'Storage known_hosts ED25519 fingerprint does not match the physical-console binding'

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

apply_stage() {
  local stage=$1
  local -a state=()
  mapfile -d '' -t state < <(stage_args "$stage")
  helm upgrade "$RELEASE" "$CHART" -n "$NAMESPACE" --reset-values -f "$PROFILE" \
    --set-string "image.tag=$IMAGE_TAG" --set-string "image.digest=$IMAGE_DIGEST" \
    "${state[@]}" --wait --timeout 15m --rollback-on-failure
  kubectl -n "$NAMESPACE" rollout status "deployment/$RELEASE" --timeout=10m >/dev/null
  if [[ "$stage" != writer-zero ]]; then
    kubectl -n "$NAMESPACE" rollout status "deployment/${RELEASE}-controller" --timeout=10m >/dev/null
  fi
}

api_pod() {
  kubectl -n "$NAMESPACE" get pod -l "app.kubernetes.io/instance=$RELEASE,component=api" -o json | jq -r '
    [.items[] | select(.status.phase == "Running")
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

printf '%s\n' '[1/6] Applying full dependencies with writer=0...'
CHANGE_STARTED=yes
apply_stage writer-zero
run_dependency_probe "$WORK_DIR/probe-before.txt"
grep -E '^lab(1|2|3|4|6|7|8|9)_runtime_sha256=' "$WORK_DIR/probe-before.txt" | LC_ALL=C sort \
  >"$WORK_DIR/runtime-before.txt"
[[ $(wc -l <"$WORK_DIR/runtime-before.txt") -eq 8 ]] || fail 'missing lifecycle-managed LAB runtime audit baseline'

printf '%s\n' '[2/6] Proving no unfinished Config Server operation exists...'
POD=$(api_pod)
UNFINISHED=$(kubectl -n "$NAMESPACE" exec "$POD" -- python -c \
  'import main; print(len(main.find_unfinished_jobs()))')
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
POD=$(api_pod)
UNFINISHED=$(kubectl -n "$NAMESPACE" exec "$POD" -- python -c \
  'import main; print(len(main.find_unfinished_jobs()))')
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
persist_evidence success || fail 'could not preserve root-owned activation evidence'
COMMITTED=yes

printf '%s\n' '[SUCCESS] LAB Config Server Phase 7-B full activation completed.'
printf 'SOURCE_SHA=%s\n' "$IMAGE_TAG"
printf 'IMAGE_DIGEST=%s\n' "$IMAGE_DIGEST"
printf 'PROFILE_SHA256=%s\n' "$PROFILE_SHA256"
printf 'EXCLUDED_BASELINE_SHA256=%s\n' "$EXCLUDED_BASELINE_SHA256"
printf 'EVIDENCE_DIR=%s\n' "$EVIDENCE_DIR"
printf '%s\n' 'CANARY_TRANSACTION_COUNT=1'
printf '%s\n' 'MANAGED_LAB_PROTECTED_RUNTIME_PRESERVED=yes'
printf '%s\n' 'EXCLUDED_NODE_BASELINE_DIGEST_PRESERVED=yes'
printf '%s\n' 'PREEXISTING_LAB_PODS_PRESERVED=yes'
printf '%s\n' 'EXISTING_DOCKER_CONTAINER_MUTATION_PERFORMED=no'
