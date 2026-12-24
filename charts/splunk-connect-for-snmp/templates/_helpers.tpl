{{- define "splunk-connect-for-snmp.mongo_uri" -}}
{{- if eq .Values.mongodb.architecture "replication" }}
{{- printf "mongodb+srv://%s-mongodb-headless.%s.svc.%s/?tls=false&ssl=false&replicaSet=rs0" .Release.Name .Release.Namespace .Values.mongodb.clusterDomain}}
{{- else }}
{{- printf "mongodb://%s-mongodb:27017" .Release.Name }}
{{- end }}  
{{- end }}  

{{- define "splunk-connect-for-snmp.mongodbHost" -}}
{{- if .Values.mongodbHost }}
{{- .Values.mongodbHost | quote }}
{{- else }}
{{- printf "%s-mongodb.%s.svc.cluster.local" .Release.Name .Release.Namespace }}
{{- end }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "splunk-connect-for-snmp.fullname" -}}
{{- if .Values.worker.fullnameOverride }}
{{- .Values.worker.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default (printf "%s-%s" .Chart.Name "user") .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "splunk-connect-for-snmp.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "splunk-connect-for-snmp.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "splunk-connect-for-snmp.labels" -}}
helm.sh/chart: {{ include "splunk-connect-for-snmp.chart" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "splunk-connect-for-snmp.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "splunk-connect-for-snmp.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "splunk-connect-for-snmp.name" -}}
{{- default (printf "%s" .Chart.Name ) .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Name of the secret containing the Splunk HEC token. Uses tokenSecretRef.name
when set, otherwise the chart-created secret (requires splunk.token to be set).
*/}}
{{- define "splunk-connect-for-snmp.splunkHecTokenSecretName" -}}
{{- if .Values.splunk.tokenSecretRef.name -}}
{{- .Values.splunk.tokenSecretRef.name -}}
{{- else -}}
{{- printf "%s-splunk" (include "splunk-connect-for-snmp.name" .) -}}
{{- end -}}
{{- end }}

{{/*
Key within the secret for the Splunk HEC token. Uses tokenSecretRef.key when
tokenSecretRef.name is set, otherwise "hec_token".
*/}}
{{- define "splunk-connect-for-snmp.splunkHecTokenSecretKey" -}}
{{- if .Values.splunk.tokenSecretRef.name -}}
{{- .Values.splunk.tokenSecretRef.key | default "hec_token" -}}
{{- else -}}
hec_token
{{- end -}}
{{- end }}

{{/*
Whether the HEC token is provided via a file (tokenFilePath set).
When true, set SPLUNK_HEC_TOKEN_FILE and do not set SPLUNK_HEC_TOKEN from secretKeyRef.
*/}}
{{- define "splunk-connect-for-snmp.splunkHecTokenFromFile" -}}
{{- if .Values.splunk.tokenFilePath -}}
true
{{- end -}}
{{- end }}

{{/*
Whether enable traps
*/}}
{{- define "splunk-connect-for-snmp.traps.enable" -}}
{{- if or (and (eq .Values.traps.service.type "LoadBalancer") .Values.traps.loadBalancerIP ) (and (eq .Values.traps.service.type "NodePort") .Values.traps.service.nodePort ) ( not .Values.traps.service.usemetallb) }}
{{- printf "true" }}
{{- else }}
{{- printf "false" }}
{{- end -}}
{{- end }}

{{/*
Whether enable polling
*/}}
{{- define "splunk-connect-for-snmp.polling.enable" -}}
{{- if .Values.poller.inventory }}
{{- printf "true" }}
{{- else }}
{{- printf "false" }}
{{- end -}}
{{- end }}

{{/*
Whether enable discovery
*/}}
{{- define "splunk-connect-for-snmp.discovery.enable" -}}
{{- if .Values.discovery.enabled }}
{{- printf "true" }}
{{- else }}
{{- printf "false" }}
{{- end -}}
{{- end }}

{{/*
Whether enable scheduler (needed for polling or discovery)
*/}}
{{- define "splunk-connect-for-snmp.scheduler.enable" -}}
{{- if or .Values.poller.inventory .Values.discovery.enabled }}
{{- printf "true" }}
{{- else }}
{{- printf "false" }}
{{- end -}}
{{- end }}

{{- define "splunk-connect-for-snmp.polling-jitter-env" -}}
{{- $jitter := .Values.scheduler.pollingJitter -}}
- name: POLLING_JITTER_ENABLED
  value: {{ $jitter.enabled | default false | quote }}
- name: POLLING_JITTER_WINDOW_SECONDS
  value: {{ $jitter.windowSeconds | default 60 | quote }}
{{- with $jitter.walkWindowSeconds }}
- name: POLLING_JITTER_WALK_WINDOW_SECONDS
  value: {{ . | quote }}
{{- end }}
{{- with $jitter.pollWindowsByInterval }}
{{- range $interval, $window := . }}
{{- if kindIs "slice" $window }}
{{- $lower := int (index $window 0) }}
{{- $upper := int (index $window 1) }}
{{- /* Six digits are enough because range bounds are capped at 86400. */}}
{{- $intervalLimit := int (trunc 6 $interval) }}
{{- if or (gt $lower $upper) (ge $lower $intervalLimit) (gt $upper $intervalLimit) }}
{{- fail (printf "scheduler.pollingJitter.pollWindowsByInterval[%q] requires an ordered range with a lower bound below the interval and an upper bound at or below the interval" $interval) }}
{{- end }}
{{- end }}
{{- end }}
- name: POLLING_JITTER_POLL_WINDOWS_BY_INTERVAL
  value: {{ . | toJson | quote }}
{{- end }}
{{- with $jitter.postWalkRefreshSeconds }}
- name: POLLING_JITTER_POST_WALK_REFRESH_SECONDS
  value: {{ . | quote }}
{{- end }}
{{- end }}

{{- /*
Generate Redis environment variables for application pods
*/ -}}
{{- define "splunk-connect-for-snmp.redis-env" -}}
{{- if eq .Values.redis.architecture "replication" -}}
- name: REDIS_MODE
  value: "replication"
- name: REDIS_SENTINEL_SERVICE
  value: {{ .Release.Name }}-redis-sentinel
- name: REDIS_HEADLESS_SERVICE
  value: {{ .Release.Name }}-redis-headless
- name: NAMESPACE
  value: {{ .Release.Namespace }}
- name: REDIS_SENTINEL_REPLICAS
  value: {{ .Values.redis.sentinel.replicaCount | quote }}
- name: REDIS_SENTINEL_PORT
  value: "26379"
- name: REDIS_MASTER_NAME
  value: mymaster
{{- else -}}
- name: REDIS_MODE
  value: "standalone"
- name: REDIS_HOST
  value: {{ .Release.Name }}-redis
- name: REDIS_PORT
  value: "6379"
{{- end }}
- name: REDIS_DB
  value: "1"
- name: CELERY_DB
  value: "0"
{{- if .Values.redis.auth.enabled }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      {{- if .Values.redis.auth.existingSecret }}
      name: {{ .Values.redis.auth.existingSecret }}
      key: {{ .Values.redis.auth.existingSecretPasswordKey | default "password" }}
      {{- else }}
      name: {{ .Release.Name }}-redis-secret
      key: password
      {{- end }}
{{- end -}}
{{- end -}}

{{- /*
Generate Redis environment variables for application pods
*/ -}}
{{- define "splunk-connect-for-snmp.redis-annotations" -}}
{{- if eq .Values.redis.architecture "replication" -}}
checksum/redis-config: {{ include (print $.Template.BasePath "/redis/redis-ha-config.yaml") . | sha256sum }}
{{- else -}}
checksum/redis-config: {{ include (print $.Template.BasePath "/redis/redis-config.yaml") . | sha256sum }}
{{- end -}}
{{- if .Values.redis.auth.enabled }}
checksum/redis-secret: {{ include (print $.Template.BasePath "/redis/redis-secret.yaml") . | sha256sum }}
{{- end -}}
{{- end -}}


{{- define "splunk-connect-for-snmp.mongodb-auth" -}}
{{- if .Values.mongodb.auth.existingSecret }}
- name: MONGODB_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ .Values.mongodb.auth.existingSecret }}
      key: {{ .Values.mongodb.auth.rootUserKey | quote | default "root-user" }}
- name: MONGODB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.mongodb.auth.existingSecret }}
      key: {{ .Values.mongodb.auth.rootPasswordKey | quote | default "root-password" }}
{{- else -}}
- name: MONGODB_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ .Release.Name }}-mongodb-secret
      key: root-user
- name: MONGODB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Release.Name }}-mongodb-secret
      key: root-password
{{- end -}}
{{- end -}}


{{/*
MongoDB environment variables - one helper to rule them all
*/}}
{{- define "splunk-connect-for-snmp.mongodb-env" -}}
{{- if .Values.mongodb.auth.enabled }}
{{- include "splunk-connect-for-snmp.mongodb-auth" . -}}
{{- end }}
- name: MONGODB_MODE
  value: {{ .Values.mongodb.mode | default "standalone" | quote }}
- name: MONGODB_AUTH_SOURCE
  value: "admin"
- name: MONGODB_DATABASE
  value: {{ .Values.mongodb.database | default "sc4snmp" | quote }}
{{- if eq .Values.mongodb.mode "replication" }}
- name: MONGODB_HOST
  value: {{ include "splunk-connect-for-snmp.mongodb.replication.hosts" . | quote }}
- name: MONGODB_REPLICA_SET
  value: {{ .Values.mongodb.replicaSetName | default "rs0" | quote }}
{{- else }}
- name: MONGODB_HOST
  value: {{ .Release.Name }}-mongodb-0.{{ .Release.Name }}-mongodb
- name: MONGODB_PORT
  value: "27017"
{{- end -}}
{{- end -}}

{{/*
MongoDB replica set hosts (comma-separated)
*/}}
{{- define "splunk-connect-for-snmp.mongodb.replication.hosts" -}}
{{- $hosts := list -}}
{{- range $i := until (int (.Values.mongodb.replicaCount | default 3)) -}}
  {{- $hosts = append $hosts (printf "%s-mongodb-%d.%s-mongodb-headless.%s.svc.cluster.local:27017" $.Release.Name $i $.Release.Name $.Release.Namespace ) -}}
{{- end -}}
{{- join "," $hosts -}}
{{- end -}}

{{/*
Determine whether an existing replica set needs to start or resume an authentication transition. The MongoDB arguments identify a new transition,
while the StatefulSet annotation records an interrupted transition so the next Helm upgrade can resume from the correct phase.
*/}}
{{- define "splunk-connect-for-snmp.mongodb.replicationAuthTransitionPhase" -}}
{{- $phase := "none" -}}
{{- if and .Release.IsUpgrade .Values.mongodb.auth.enabled (eq .Values.mongodb.mode "replication") -}}
  {{- $statefulSetName := printf "%s-mongodb" .Release.Name -}}
  {{- $statefulSet := lookup "apps/v1" "StatefulSet" .Release.Namespace $statefulSetName -}}
  {{- if $statefulSet -}}
    {{- $marker := dig "metadata" "annotations" "sc4snmp.splunk.com/mongodb-auth-migration-phase" "" $statefulSet -}}
    {{- if has $marker (list "transition" "strict") -}}
      {{- $phase = $marker -}}
    {{- else -}}
      {{- $containers := dig "spec" "template" "spec" "containers" (list) $statefulSet -}}
      {{- range $container := $containers -}}
        {{- if eq (get $container "name") "mongodb" -}}
          {{- $args := get $container "args" | default (list) -}}
          {{- if and (has "--replSet" $args) (or (not (has "--keyFile" $args)) (has "--transitionToAuth" $args)) -}}
            {{- $phase = "transition" -}}
          {{- end -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- $phase -}}
{{- end -}}

{{/*
Shell helpers shared by the MongoDB authentication-transition Jobs.
*/}}
{{- define "splunk-connect-for-snmp.mongodb.replicationAuthTransitionShellHelpers" -}}
run_unauthenticated_mongosh() {
  target_pod=$1
  mongosh_script=$2
  kubectl exec "${target_pod}" -c mongodb -- \
    mongosh --quiet --eval "${mongosh_script}"
}

require_mongodb_credentials() {
  [ -n "${MONGODB_USERNAME}" ] || { echo "[ERROR] MongoDB administrator username is empty" >&2; return 1; }
  [ -n "${MONGODB_PASSWORD}" ] || { echo "[ERROR] MongoDB administrator password is empty" >&2; return 1; }
}
{{- end -}}

{{/*
Provide credentials to the pre-upgrade authentication-transition Job. Use an
existing Secret when configured. Otherwise, use the target Helm values because
the chart-managed credentials Secret is not applied until pre-upgrade hooks
finish.
*/}}
{{- define "splunk-connect-for-snmp.mongodb.replicationAuthTransitionCredentialsEnv" -}}
{{- if .Values.mongodb.auth.existingSecret }}
- name: MONGODB_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ .Values.mongodb.auth.existingSecret }}
      key: {{ .Values.mongodb.auth.rootUserKey | default "root-user" | quote }}
- name: MONGODB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.mongodb.auth.existingSecret }}
      key: {{ .Values.mongodb.auth.rootPasswordKey | default "root-password" | quote }}
{{- else }}
- name: MONGODB_USERNAME
  value: {{ .Values.mongodb.auth.rootUser | default "root" | quote }}
- name: MONGODB_PASSWORD
  value: {{ required "mongodb.auth.rootPassword must be non-empty when enabling MongoDB authentication" .Values.mongodb.auth.rootPassword | quote }}
{{- end }}
{{- end -}}
