{{/*
Base chart name, respecting nameOverride.
*/}}
{{- define "hydra.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Fully qualified app name: "<release>-hydra", or just the release name if it
already contains "hydra", or fullnameOverride if set.
*/}}
{{- define "hydra.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Chart name + version, for the helm.sh/chart label.
*/}}
{{- define "hydra.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Common labels applied to every resource.
*/}}
{{- define "hydra.labels" -}}
helm.sh/chart: {{ include "hydra.chart" . }}
{{ include "hydra.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- with .Values.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/*
Selector labels shared by a resource and its pod template. Must stay stable
across upgrades (no chart version here) — matchLabels is immutable.
*/}}
{{- define "hydra.selectorLabels" -}}
app.kubernetes.io/name: {{ include "hydra.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/*
Per-component labels/selector: pass (dict "root" $ "component" "scheduler").
*/}}
{{- define "hydra.componentSelectorLabels" -}}
{{ include "hydra.selectorLabels" .root }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "hydra.componentLabels" -}}
{{ include "hydra.labels" .root }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/*
Image reference helper: pass a dict with "repository" and "tag".
*/}}
{{- define "hydra.image" -}}
{{- .repository -}}:{{- .tag | default "latest" -}}
{{- end -}}

{{/*
Name of the shared secret holding ADMIN_TOKEN, CREDENTIAL_ENCRYPTION_KEY, and
the default-domain seed token/password.
*/}}
{{- define "hydra.secretName" -}}
{{- .Values.secrets.existingSecret | default (printf "%s-secrets" (include "hydra.fullname" .)) -}}
{{- end -}}

{{/*
Name of the shared ConfigMap holding non-secret env vars (REDIS_URL, etc).
*/}}
{{- define "hydra.configMapName" -}}
{{ include "hydra.fullname" . }}-config
{{- end -}}

{{/*
Service (and StatefulSet) name for Redis.
*/}}
{{- define "hydra.redis.fullname" -}}
{{ include "hydra.fullname" . }}-redis
{{- end -}}

{{/*
Service (and StatefulSet) name for MongoDB.
*/}}
{{- define "hydra.mongodb.fullname" -}}
{{ include "hydra.fullname" . }}-mongodb
{{- end -}}

{{/*
Service (and Deployment) name for the scheduler.
*/}}
{{- define "hydra.scheduler.fullname" -}}
{{ include "hydra.fullname" . }}-scheduler
{{- end -}}

{{/*
Deployment name for the standalone orchestrator (scheduler.mode: separated).
*/}}
{{- define "hydra.orchestrator.fullname" -}}
{{ include "hydra.fullname" . }}-orchestrator
{{- end -}}

{{/*
Service (and Deployment) name for the UI.
*/}}
{{- define "hydra.ui.fullname" -}}
{{ include "hydra.fullname" . }}-ui
{{- end -}}

{{/*
Redis connection URL: the in-cluster StatefulSet, or externalRedis.url when
redis.enabled is false. Never carries a password (that is REDIS_PASSWORD).
*/}}
{{- define "hydra.redis.url" -}}
{{- if .Values.redis.enabled -}}
redis://{{ include "hydra.redis.fullname" . }}:6379/0
{{- else -}}
{{- required "externalRedis.url is required when redis.enabled is false" .Values.externalRedis.url -}}
{{- end -}}
{{- end -}}

{{/*
MongoDB connection URL without credentials (in-cluster StatefulSet).
*/}}
{{- define "hydra.mongodb.url" -}}
mongodb://{{ include "hydra.mongodb.fullname" . }}:27017
{{- end -}}

{{/*
env entries the scheduler and orchestrator need for external datastores whose
credentials live in a Secret the user manages. They override the same names
from the chart Secret's envFrom. Renders nothing for the in-cluster defaults.
*/}}
{{- define "hydra.datastoreEnv" -}}
{{- if and (not .Values.redis.enabled) .Values.externalRedis.existingSecret }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalRedis.existingSecret }}
      key: {{ .Values.externalRedis.existingSecretPasswordKey }}
{{- end }}
{{- if and .Values.mongodb.enabled .Values.mongodb.auth.appUriSecret }}
- name: MONGO_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.mongodb.auth.appUriSecret | quote }}
      key: {{ .Values.mongodb.auth.appUriSecretKey | quote }}
{{- else if and (not .Values.mongodb.enabled) .Values.externalMongodb.existingSecret }}
- name: MONGO_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalMongodb.existingSecret }}
      key: {{ .Values.externalMongodb.existingSecretUrlKey }}
{{- end }}
{{- end -}}

{{/*
Deployment/Service name for a worker pool: pass (dict "root" $ "pool" $poolEntry).
*/}}
{{- define "hydra.worker.fullname" -}}
{{ include "hydra.fullname" .root }}-worker-{{ .pool.name }}
{{- end -}}

{{/*
oauth2-proxy Deployment/Service name (authProxy.enabled).
*/}}
{{- define "hydra.authProxy.fullname" -}}
{{ include "hydra.fullname" . }}-auth-proxy
{{- end -}}

{{/*
Header the login proxy sends with the signed-in user's email; the scheduler logs it as the user on changes.
*/}}
{{- define "hydra.authProxy.userHeader" -}}
X-Forwarded-Email
{{- end -}}

{{/*
Where the browser reaches the API: ui.apiBaseUrl, or "/api" on the UI host when the login proxy is on.
*/}}
{{- define "hydra.ui.apiBaseUrl" -}}
{{- if .Values.ui.apiBaseUrl -}}
{{- .Values.ui.apiBaseUrl -}}
{{- else if .Values.authProxy.enabled -}}
/api
{{- end -}}
{{- end -}}

{{/*
oauth2-proxy alpha config (authProxy.enabled); see templates/auth-proxy.yaml.
*/}}
{{- define "hydra.authProxy.alphaConfig" -}}
server:
  BindAddress: 0.0.0.0:4180
upstreamConfig:
  upstreams:
    # /api/<path> -> the scheduler's /<path>
    - id: api
      path: ^/api/(.*)$
      rewriteTarget: /$1
      uri: http://{{ include "hydra.scheduler.fullname" . }}:{{ .Values.scheduler.service.port }}
      flushInterval: 1s
    - id: ui
      path: /
      uri: http://{{ include "hydra.ui.fullname" . }}:{{ .Values.ui.service.port }}
injectRequestHeaders:
  # Always the signed-in user: a value the browser sends is dropped (preserveRequestValue defaults to false).
  - name: {{ include "hydra.authProxy.userHeader" . }}
    values:
      - claim: email
  - name: X-Forwarded-User
    values:
      - claim: user
providers:
  - id: oidc
    provider: oidc
    clientID: {{ .Values.authProxy.clientId | quote }}
    clientSecretFile: /etc/oauth2-proxy/client-secret
    scope: {{ .Values.authProxy.scopes | quote }}
    {{- with .Values.authProxy.allowedGroups }}
    allowedGroups:
      {{- toYaml . | nindent 6 }}
    {{- end }}
    oidcConfig:
      issuerURL: {{ .Values.authProxy.issuerUrl | quote }}
      emailClaim: email
      userIDClaim: email
      groupsClaim: groups
      audienceClaims: ["aud"]
      insecureSkipNonce: true
{{- end -}}

{{/*
Service account the Hydra pods run as. Nothing in Hydra calls the Kubernetes API (the domain seed job has its own
account), so its token is not mounted.
*/}}
{{- define "hydra.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "hydra.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/*
Pod-level settings for Hydra's own pods (scheduler, orchestrator, workers, domain seed): non-root, seccomp
RuntimeDefault, and no service account token unless "token" is true.
Usage: include "hydra.podSecurity" (dict "root" $ "token" false)
*/}}
{{- define "hydra.podSecurity" -}}
{{- $root := .root -}}
{{- if not .token }}
serviceAccountName: {{ include "hydra.serviceAccountName" $root }}
automountServiceAccountToken: {{ $root.Values.serviceAccount.automountServiceAccountToken }}
{{- end }}
{{- with $root.Values.podSecurityContext }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
Container-level settings for Hydra's own containers: no privilege escalation, all capabilities dropped.
*/}}
{{- define "hydra.containerSecurity" -}}
{{- with .Values.containerSecurityContext }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
