{{/*
Copyright (C) 2025-2026 Intel Corporation
SPDX-License-Identifier: Apache-2.0
*/}}

{{/* Resource name shared by the Service, StatefulSet and NetworkPolicy. */}}
{{- define "redis.fullname" -}}
{{- .Values.name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* Secret holding REDIS_PASSWORD and REDIS_URL. */}}
{{- define "redis.secretName" -}}
{{- printf "%s-credentials" (include "redis.fullname" .) }}
{{- end }}

{{/*
Selector labels. The StatefulSet selector is immutable, so this stays the single
`app` label that existing installs were created with.
*/}}
{{- define "redis.selectorLabels" -}}
app: {{ include "redis.fullname" . | quote }}
{{- end }}

{{/* Labels for every object. */}}
{{- define "redis.labels" -}}
{{ include "redis.selectorLabels" . }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}
