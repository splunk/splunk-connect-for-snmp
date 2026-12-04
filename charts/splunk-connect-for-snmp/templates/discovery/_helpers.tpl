{{/*
Expand the name of the chart.
*/}}
{{- define "splunk-connect-for-snmp.discovery.name" -}}
{{- default (printf "%s-%s" .Chart.Name "discovery")  .Values.discovery.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "splunk-connect-for-snmp.discovery.fullname" -}}
{{- if .Values.discovery.fullnameOverride }}
{{- .Values.discovery.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default (printf "%s-%s" .Chart.Name "discovery") .Values.discovery.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Not using it anywhere
*/}}
{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "splunk-connect-for-snmp.discovery.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "splunk-connect-for-snmp.discovery.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/component: discovery
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "splunk-connect-for-snmp.discovery.labels" -}}
{{ include "splunk-connect-for-snmp.discovery.selectorLabels" . }}
{{ include "splunk-connect-for-snmp.labels" . }}
{{- end }}


{{/* Both Helm and the Discovery UI use this Job template. */}}
{{- define "splunk-connect-for-snmp.discovery-job-config" -}}
apiVersion: batch/v1
kind: Job
metadata:
  name: {{ include "splunk-connect-for-snmp.discovery.fullname" . }}
  namespace: {{ .Release.Namespace | quote }}
  labels:
    {{- include "splunk-connect-for-snmp.discovery.labels" . | nindent 4 }}
spec:
  ttlSecondsAfterFinished: 300
  template:
    metadata:
      annotations:
        {{- include "splunk-connect-for-snmp.redis-annotations" . | nindent 8 }}
        {{- with .Values.inventory.podAnnotations }}
          {{- toYaml . | nindent 8 }}
        {{- end }}
      labels:
        {{- include "splunk-connect-for-snmp.discovery.selectorLabels" . | nindent 8 }}
    spec:
      {{- with .Values.imagePullSecrets }}
      imagePullSecrets:
        {{- toYaml . | nindent 8 }}
      {{- end }}
      securityContext:
        fsGroup: 10001
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: {{ .Chart.Name }}-discovery
          securityContext:
            allowPrivilegeEscalation: false
            capabilities:
              drop:
                - ALL
            readOnlyRootFilesystem: true
            runAsNonRoot: true
            runAsUser: 10001
            runAsGroup: 10001
          image: "{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}"
          imagePullPolicy: {{ .Values.image.pullPolicy }}
          args:
              ["discovery"]
          env:
          {{- include "splunk-connect-for-snmp.redis-env" . | nindent 10 }}
          {{- include "splunk-connect-for-snmp.mongodb-env" . | nindent 10 }}
          - name: DISCOVERY_CONFIG_PATH
            value: /app/discovery/discovery-config.yaml
          - name: LOG_LEVEL
            value: {{ .Values.discovery.logLevel | default "INFO" }}
          - name: CHAIN_OF_TASKS_EXPIRY_TIME
            value: {{ .Values.scheduler.tasksExpiryTime | quote }}
          - name: CONFIG_FROM_MONGO
            value: {{ quote .Values.UI.enable | default "false" }}
          volumeMounts:
            - name: discovery-config
              mountPath: "/app/discovery"
              readOnly: true
            - name: tmp
              mountPath: "/tmp/"
              readOnly: false

      volumes:
        # # You set volumes at the Pod level, then mount them into containers inside that Pod
        - name: discovery-config
          configMap:
            name: {{ include "splunk-connect-for-snmp.name" . }}-discovery-config
            items:
              - key: "discovery-config.yaml"
                path: "discovery-config.yaml"
        - name: tmp
          emptyDir: {}
      restartPolicy: OnFailure
{{- end }}
