{{- define "provi-master-admin.name" -}}
master-admin
{{- end -}}

{{- define "provi-master-admin.namespace" -}}
provi-admin
{{- end -}}

{{- define "provi-master-admin.commonLabels" -}}
app.kubernetes.io/name: {{ include "provi-master-admin.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: provi-master
provi.dgu.ac.kr/plane: management
{{- end -}}

{{- define "provi-master-admin.selectorLabels" -}}
app.kubernetes.io/name: {{ include "provi-master-admin.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "provi-master-admin.componentLabels" -}}
{{ include "provi-master-admin.selectorLabels" .root }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "provi-master-admin.nodeSelector" -}}
provi.dgu.ac.kr/role: master-management
{{- end -}}

{{- define "provi-master-admin.podSecurityContext" -}}
runAsNonRoot: true
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "provi-master-admin.containerSecurityContext" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
{{- end -}}

{{- define "provi-master-admin.requireSha" -}}
{{- $label := index . 0 -}}
{{- $value := index . 1 -}}
{{- if not (regexMatch "^[0-9a-f]{40}$" $value) -}}
{{- fail (printf "%s must be an exact lowercase 40-hex commit SHA" $label) -}}
{{- end -}}
{{- $value -}}
{{- end -}}

{{- define "provi-master-admin.requireDigest" -}}
{{- $label := index . 0 -}}
{{- $repository := index . 1 -}}
{{- $digest := index . 2 -}}
{{- if or (not (kindIs "string" $repository)) (eq (trim $repository) "") -}}
{{- fail (printf "%s.repository is required" $label) -}}
{{- end -}}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" $digest) -}}
{{- fail (printf "%s.digest must be an exact sha256 digest" $label) -}}
{{- end -}}
{{- printf "%s@%s" $repository $digest -}}
{{- end -}}

{{- define "provi-master-admin.backendImage" -}}
{{ include "provi-master-admin.requireDigest" (list "adminBackend.image" .Values.adminBackend.image.repository .Values.adminBackend.image.digest) }}
{{- end -}}

{{- define "provi-master-admin.frontendImage" -}}
{{ include "provi-master-admin.requireDigest" (list "adminFrontend.image" .Values.adminFrontend.image.repository .Values.adminFrontend.image.digest) }}
{{- end -}}

{{- define "provi-master-admin.mysqlImage" -}}
{{ include "provi-master-admin.requireDigest" (list "mysql.image" .Values.mysql.image.repository .Values.mysql.image.digest) }}
{{- end -}}

{{- define "provi-master-admin.redisImage" -}}
{{ include "provi-master-admin.requireDigest" (list "redis.image" .Values.redis.image.repository .Values.redis.image.digest) }}
{{- end -}}

{{- define "provi-master-admin.wikiImage" -}}
{{ include "provi-master-admin.requireDigest" (list "wiki.image" .Values.wiki.image.repository .Values.wiki.image.digest) }}
{{- end -}}

{{- define "provi-master-admin.wikiWebImage" -}}
{{ include "provi-master-admin.requireDigest" (list "wiki.webImage" .Values.wiki.webImage.repository .Values.wiki.webImage.digest) }}
{{- end -}}

{{- define "provi-master-admin.validate" -}}
{{- if ne .Release.Name "master-admin" -}}
{{- fail "release name must be master-admin" -}}
{{- end -}}
{{- if ne .Release.Namespace (include "provi-master-admin.namespace" .) -}}
{{- fail "release namespace must be provi-admin" -}}
{{- end -}}
{{- if not (has .Values.runtimeMode (list "SHADOW" "ACTIVE")) -}}
{{- fail "runtimeMode must be SHADOW or ACTIVE" -}}
{{- end -}}
{{- if not (has .Values.dataMode (list "RESTORE" "SHADOW" "ACTIVE")) -}}
{{- fail "dataMode must be RESTORE, SHADOW, or ACTIVE" -}}
{{- end -}}
{{- $infraSha := include "provi-master-admin.requireSha" (list "provenance.infraSha" .Values.provenance.infraSha) -}}
{{- $datastoreInfraSha := default .Values.provenance.infraSha .Values.provenance.datastoreInfraSha -}}
{{- $validatedDatastoreInfraSha := include "provi-master-admin.requireSha" (list "provenance.datastoreInfraSha" $datastoreInfraSha) -}}
{{- $backendSha := include "provi-master-admin.requireSha" (list "provenance.backendSha" .Values.provenance.backendSha) -}}
{{- $frontendSha := include "provi-master-admin.requireSha" (list "provenance.frontendSha" .Values.provenance.frontendSha) -}}
{{- $backendImage := include "provi-master-admin.backendImage" . -}}
{{- $frontendImage := include "provi-master-admin.frontendImage" . -}}
{{- $mysqlImage := include "provi-master-admin.mysqlImage" . -}}
{{- $redisImage := include "provi-master-admin.redisImage" . -}}
{{- if or (not (kindIs "string" .Values.adminBackend.applicationSecretName)) (eq (trim .Values.adminBackend.applicationSecretName) "") -}}
{{- fail "adminBackend.applicationSecretName is required" -}}
{{- end -}}
{{- if ne .Values.adminBackend.prometheusBaseUrl "http://master-monitoring-prometheus.provi-monitoring.svc.cluster.local:9090" -}}
{{- fail "adminBackend.prometheusBaseUrl is fixed at the dedicated Master Prometheus service" -}}
{{- end -}}
{{- if .Values.adminBackend.farmReadOnlyCredential.enabled -}}
{{- if or (eq (trim .Values.adminBackend.farmReadOnlyCredential.secretName) "") (eq (trim .Values.adminBackend.farmReadOnlyCredential.key) "") -}}
{{- fail "enabled farmReadOnlyCredential requires secretName and key" -}}
{{- end -}}
{{- if ne .Values.adminBackend.farmReadOnlyCredential.mountPath "/etc/provi/kubeconfigs/farm-readonly.yaml" -}}
{{- fail "farmReadOnlyCredential.mountPath is fixed at /etc/provi/kubeconfigs/farm-readonly.yaml" -}}
{{- end -}}
{{- end -}}
{{- if .Values.adminBackend.labReadOnlyCredential.enabled -}}
{{- if or (eq (trim .Values.adminBackend.labReadOnlyCredential.secretName) "") (eq (trim .Values.adminBackend.labReadOnlyCredential.key) "") -}}
{{- fail "enabled labReadOnlyCredential requires secretName and key" -}}
{{- end -}}
{{- if ne .Values.adminBackend.labReadOnlyCredential.mountPath "/etc/provi/kubeconfigs/lab-readonly.yaml" -}}
{{- fail "labReadOnlyCredential.mountPath is fixed at /etc/provi/kubeconfigs/lab-readonly.yaml" -}}
{{- end -}}
{{- end -}}
{{- if and .Values.adminBackend.farmReadOnlyCredential.enabled .Values.adminBackend.labReadOnlyCredential.enabled (eq .Values.adminBackend.farmReadOnlyCredential.secretName .Values.adminBackend.labReadOnlyCredential.secretName) -}}
{{- fail "farmReadOnlyCredential and labReadOnlyCredential must use distinct Secrets" -}}
{{- end -}}
{{- if or (not (kindIs "string" .Values.database.secretName)) (eq (trim .Values.database.secretName) "") -}}
{{- fail "database.secretName is required" -}}
{{- end -}}
{{- if ne .Values.database.name "web_admin" -}}
{{- fail "database.name is fixed at the Admin-only web_admin schema" -}}
{{- end -}}
{{- range $label, $key := .Values.database.keys -}}
{{- if or (not (kindIs "string" $key)) (eq (trim $key) "") -}}
{{- fail (printf "database.keys.%s is required" $label) -}}
{{- end -}}
{{- end -}}
{{- range $label, $replicas := dict "adminBackend.replicas" .Values.adminBackend.replicas "adminFrontend.replicas" .Values.adminFrontend.replicas -}}
{{- if or (lt (int $replicas) 0) (gt (int $replicas) 1) -}}
{{- fail (printf "%s must be 0 or 1" $label) -}}
{{- end -}}
{{- end -}}
{{- if ne .Values.networkPolicy.enabled true -}}
{{- fail "networkPolicy.enabled must remain true" -}}
{{- end -}}
{{- if not (has .Values.adminBackend.service.type (list "ClusterIP" "NodePort")) -}}
{{- fail "adminBackend.service.type must be ClusterIP or NodePort" -}}
{{- end -}}
{{- if eq .Values.adminBackend.service.type "NodePort" -}}
{{- if ne .Values.dataMode "ACTIVE" -}}
{{- fail "Admin Backend NodePort is allowed only in ACTIVE" -}}
{{- end -}}
{{- if ne (int .Values.adminBackend.service.nodePort) 31083 -}}
{{- fail "Admin Backend internal NodePort is fixed at 31083" -}}
{{- end -}}
{{- if ne .Values.adminBackend.service.externalTrafficPolicy "Local" -}}
{{- fail "Admin Backend NodePort requires externalTrafficPolicy=Local" -}}
{{- end -}}
{{- if ne .Values.networkPolicy.backendLabIngress.enabled true -}}
{{- fail "Admin Backend NodePort requires the LAB ingress policy" -}}
{{- end -}}
{{- else -}}
{{- if or (not (empty .Values.adminBackend.service.nodePort)) (ne .Values.adminBackend.service.externalTrafficPolicy "") -}}
{{- fail "ClusterIP Admin Backend must not define NodePort settings" -}}
{{- end -}}
{{- if .Values.networkPolicy.backendLabIngress.enabled -}}
{{- fail "LAB ingress policy requires the Admin Backend NodePort" -}}
{{- end -}}
{{- end -}}
{{- if not (kindIs "bool" .Values.networkPolicy.allowFarmConfigCallback) -}}
{{- fail "allowFarmConfigCallback must be a boolean" -}}
{{- end -}}
{{- if and .Values.networkPolicy.allowFarmConfigCallback (ne .Values.adminBackend.service.type "NodePort") -}}
{{- fail "FARM callback ingress requires the ACTIVE Admin Backend NodePort" -}}
{{- end -}}
{{- if ne (toJson .Values.networkPolicy.backendLabIngress.cidrs) (toJson (list "10.240.0.0/16" "192.168.1.198/32" "192.168.1.199/32")) -}}
{{- fail "LAB ingress policy source CIDRs changed" -}}
{{- end -}}
{{- range $entry := .Values.networkPolicy.backendExtraEgress -}}
{{- if not (regexMatch "^(?:[0-9]{1,3}\\.){3}[0-9]{1,3}/32$" $entry.cidr) -}}
{{- fail "networkPolicy.backendExtraEgress requires exact IPv4 /32 destinations" -}}
{{- end -}}
{{- if eq (len $entry.ports) 0 -}}
{{- fail "networkPolicy.backendExtraEgress entries require at least one port" -}}
{{- end -}}
{{- range $port := $entry.ports -}}
{{- if or (lt (int $port) 1) (gt (int $port) 65535) -}}
{{- fail "networkPolicy.backendExtraEgress ports must be between 1 and 65535" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if .Values.networkPolicy.backendMonitoringEgress.enabled -}}
{{- if ne .Values.networkPolicy.backendMonitoringEgress.namespace "provi-monitoring" -}}
{{- fail "networkPolicy.backendMonitoringEgress.namespace is fixed at provi-monitoring" -}}
{{- end -}}
{{- if ne .Values.networkPolicy.backendMonitoringEgress.prometheusLabel "master-monitoring-prometheus" -}}
{{- fail "networkPolicy.backendMonitoringEgress.prometheusLabel is fixed at the dedicated Master Prometheus" -}}
{{- end -}}
{{- if ne (int .Values.networkPolicy.backendMonitoringEgress.port) 9090 -}}
{{- fail "networkPolicy.backendMonitoringEgress.port is fixed at 9090" -}}
{{- end -}}
{{- end -}}
{{- if .Values.networkPolicy.backendExternalEgress.enabled -}}
{{- if ne .Values.dataMode "ACTIVE" -}}
{{- fail "networkPolicy.backendExternalEgress is allowed only in ACTIVE" -}}
{{- end -}}
{{- if ne .Values.networkPolicy.backendExternalEgress.cidr "0.0.0.0/0" -}}
{{- fail "networkPolicy.backendExternalEgress.cidr is fixed at 0.0.0.0/0" -}}
{{- end -}}
{{- if ne (toJson .Values.networkPolicy.backendExternalEgress.except) (toJson (list "10.0.0.0/8" "100.64.0.0/10" "169.254.0.0/16" "172.16.0.0/12" "192.168.0.0/16")) -}}
{{- fail "networkPolicy.backendExternalEgress.except must exclude the exact private and link-local ranges" -}}
{{- end -}}
{{- if ne (toJson .Values.networkPolicy.backendExternalEgress.ports) (toJson (list 443 587)) -}}
{{- fail "networkPolicy.backendExternalEgress.ports is fixed at TCP 443 and 587" -}}
{{- end -}}
{{- end -}}
{{- if (and .Values.wiki.editor .Values.wiki.editor.enabled) -}}
{{- if or (not .Values.wiki.enabled) (not .Values.wiki.deployKey.enabled) (not .Values.networkPolicy.backendExternalEgress.enabled) -}}
{{- fail "wiki.editor requires the private wiki and backend egress" -}}
{{- end -}}
{{- if or (ne .Values.wiki.repository "CSID-DGU/admin_wiki") (ne .Values.wiki.editor.secretName "master-admin-wiki-writer") (eq .Values.wiki.editor.secretName .Values.wiki.deployKey.secretName) -}}
{{- fail "wiki.editor requires the dedicated wiki writer key and repository" -}}
{{- end -}}
{{- end -}}
{{- if .Values.wiki.enabled -}}
{{- if ne .Values.dataMode "ACTIVE" -}}
{{- fail "wiki is allowed only in ACTIVE" -}}
{{- end -}}
{{- if not (regexMatch "^https://[^/]+/wiki/$" .Values.wiki.siteUrl) -}}
{{- fail "wiki.siteUrl must be the public https address ending in /wiki/" -}}
{{- end -}}
{{- if and .Values.wiki.deployKey.enabled (or (eq (trim .Values.wiki.deployKey.secretName) "") (eq (trim .Values.wiki.deployKey.key) "")) -}}
{{- fail "enabled wiki.deployKey requires secretName and key" -}}
{{- end -}}
{{- end -}}
{{- if and .Values.ingress.allowHostless (ne .Values.dataMode "ACTIVE") -}}
{{- fail "ingress.allowHostless is allowed only in ACTIVE" -}}
{{- end -}}
{{- if eq .Values.dataMode "RESTORE" -}}
{{- if ne .Values.runtimeMode "SHADOW" -}}
{{- fail "RESTORE requires runtimeMode=SHADOW" -}}
{{- end -}}
{{- if .Values.ingress.enabled -}}
{{- fail "RESTORE requires ingress.enabled=false" -}}
{{- end -}}
{{- if or (ne (int .Values.adminBackend.replicas) 0) (ne (int .Values.adminFrontend.replicas) 0) -}}
{{- fail "RESTORE requires Admin Backend and Frontend replicas=0" -}}
{{- end -}}
{{- if or .Values.mysql.readOnly .Values.redis.readOnly -}}
{{- fail "RESTORE requires writable MySQL and Redis for offline data loading" -}}
{{- end -}}
{{- if .Values.activation.confirmSingleWriter -}}
{{- fail "RESTORE must not set activation.confirmSingleWriter" -}}
{{- end -}}
{{- else if eq .Values.dataMode "SHADOW" -}}
{{- if ne .Values.runtimeMode "SHADOW" -}}
{{- fail "SHADOW dataMode requires runtimeMode=SHADOW" -}}
{{- end -}}
{{- if .Values.ingress.enabled -}}
{{- fail "SHADOW requires ingress.enabled=false" -}}
{{- end -}}
{{- if ne .Values.mysql.readOnly true -}}
{{- fail "SHADOW requires mysql.readOnly=true" -}}
{{- end -}}
{{- if ne .Values.redis.readOnly true -}}
{{- fail "SHADOW requires redis.readOnly=true" -}}
{{- end -}}
{{- if .Values.activation.confirmSingleWriter -}}
{{- fail "SHADOW must not set activation.confirmSingleWriter" -}}
{{- end -}}
{{- else -}}
{{- if ne .Values.runtimeMode "ACTIVE" -}}
{{- fail "ACTIVE dataMode requires runtimeMode=ACTIVE" -}}
{{- end -}}
{{- if ne .Values.activation.confirmSingleWriter true -}}
{{- fail "ACTIVE requires activation.confirmSingleWriter=true" -}}
{{- end -}}
{{- if ne .Values.mysql.readOnly false -}}
{{- fail "ACTIVE requires mysql.readOnly=false" -}}
{{- end -}}
{{- if ne .Values.redis.readOnly false -}}
{{- fail "ACTIVE requires redis.readOnly=false" -}}
{{- end -}}
{{- if and .Values.ingress.enabled (eq (trim .Values.ingress.host) "") (not .Values.ingress.allowHostless) -}}
{{- fail "enabled hostless ingress requires ingress.allowHostless=true" -}}
{{- end -}}
{{- if and .Values.ingress.allowHostless (not .Values.ingress.enabled) -}}
{{- fail "ingress.allowHostless requires ingress.enabled=true" -}}
{{- end -}}
{{- end -}}
{{- if ne .Values.dataMode "RESTORE" -}}
{{- if not (regexMatch "^[0-9a-f]{64}$" .Values.mysql.expectedReceiptSha256) -}}
{{- fail "mysql.expectedReceiptSha256 must be an exact lowercase 64-hex artifact SHA in SHADOW/ACTIVE" -}}
{{- end -}}
{{- if not (regexMatch "^[0-9a-f]{64}$" .Values.redis.expectedReceiptSha256) -}}
{{- fail "redis.expectedReceiptSha256 must be an exact lowercase 64-hex artifact SHA in SHADOW/ACTIVE" -}}
{{- end -}}
{{- else -}}
{{- if and (ne .Values.mysql.expectedReceiptSha256 "") (not (regexMatch "^[0-9a-f]{64}$" .Values.mysql.expectedReceiptSha256)) -}}
{{- fail "mysql.expectedReceiptSha256 is either empty or exact lowercase 64-hex in RESTORE" -}}
{{- end -}}
{{- if and (ne .Values.redis.expectedReceiptSha256 "") (not (regexMatch "^[0-9a-f]{64}$" .Values.redis.expectedReceiptSha256)) -}}
{{- fail "redis.expectedReceiptSha256 is either empty or exact lowercase 64-hex in RESTORE" -}}
{{- end -}}
{{- end -}}
{{- end -}}
