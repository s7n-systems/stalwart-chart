{{/* Delegate shared chart conventions to Bitnami Common. */}}
{{- define "stalwart.name" -}}
{{- include "common.names.name" . -}}
{{- end -}}

{{- define "stalwart.fullname" -}}
{{- include "common.names.fullname" . -}}
{{- end -}}

{{- define "stalwart.labels" -}}
{{- include "common.labels.standard" (dict "customLabels" (omit .Values.additionalLabels "app.kubernetes.io/name" "app.kubernetes.io/instance") "context" .) -}}
{{- end -}}

{{- define "stalwart.selectorLabels" -}}
{{- include "common.labels.matchLabels" . -}}
{{- end -}}

{{/* Selects only the Stalwart server pods (StatefulSet, Services, anti-affinity). The plain
     selectorLabels also match the Bulwark webmail pods. */}}
{{- define "stalwart.serverSelectorLabels" -}}
{{ include "stalwart.selectorLabels" . }}
app.kubernetes.io/component: server
{{- end -}}

{{- define "stalwart.image" -}}
{{- include "common.images.image" (dict "imageRoot" .Values.image "global" .Values.global "chart" .Chart) -}}
{{- end -}}

{{- define "stalwart.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "stalwart.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* Secret with the certificate mounted at /etc/stalwart/tls. */}}
{{- define "stalwart.tlsSecretName" -}}
{{- .Values.tls.secretName | default (printf "%s-tls" (include "stalwart.fullname" .)) -}}
{{- end -}}

{{/* The certificate reload CronJob runs when asked for, and always with tls.enabled. */}}
{{- define "stalwart.certificateReloadEnabled" -}}
{{- if or .Values.certificateReload.enabled .Values.tls.enabled -}}
true
{{- end -}}
{{- end -}}

{{/* The `helm test` pod, allowed in wherever a NetworkPolicy restricts sources. */}}
{{- define "stalwart.testPeer" -}}
{{- if .Values.tests.enabled -}}
- podSelector:
    matchLabels:
      app.kubernetes.io/instance: {{ .Release.Name | quote }}
      app.kubernetes.io/component: test
{{- end -}}
{{- end -}}

{{/* "https" when an Ingress tls entry covers .host (exactly or by a *.wildcard), else "http". */}}
{{- define "stalwart.ingressScheme" -}}
{{- $scheme := "http" -}}
{{- range .tls -}}
{{- range .hosts -}}
{{- if or (eq . $.host) (and (hasPrefix "*." .) (hasSuffix (trimPrefix "*" .) $.host) (not (contains "." (trimSuffix (trimPrefix "*" .) $.host)))) -}}
{{- $scheme = "https" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $scheme -}}
{{- end -}}

{{/* Utilization targets are relative to the requests of every container that runs in the pod:
     the main container, sidecars and native sidecars (init containers with restartPolicy Always).
     Without one, the HPA cannot compute the utilization and does not scale. A limit without a
     request counts, since Kubernetes then sets the request to the limit. Raw metrics replace the
     targets and are not checked. */}}
{{- define "stalwart.validateAutoscalingRequests" -}}
{{- $a := .autoscaling -}}
{{- if and $a.enabled (not $a.metrics) -}}
{{- $containers := list (dict "name" (printf "%sresources" .prefix) "resources" .resources) -}}
{{- range .sidecars -}}
{{- $containers = append $containers (dict "name" (printf "%ssidecars %s" $.prefix (toString .name)) "resources" .resources) -}}
{{- end -}}
{{- range .initContainers -}}
{{- if eq (toString .restartPolicy) "Always" -}}
{{- $containers = append $containers (dict "name" (printf "%sextraInitContainers %s (a native sidecar)" $.prefix (toString .name)) "resources" .resources) -}}
{{- end -}}
{{- end -}}
{{- range $resource, $target := dict "cpu" $a.targetCPUUtilizationPercentage "memory" $a.targetMemoryUtilizationPercentage -}}
{{- if $target -}}
{{- range $containers -}}
{{- $r := .resources | default dict -}}
{{- if not (or (dig "requests" $resource "" $r) (dig "limits" $resource "" $r)) -}}
{{- fail (printf "%sautoscaling scales on %s use relative to the requests of every container in the pod: set requests.%s (or limits.%s) for %s" $.prefix $resource $resource $resource .name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "stalwart.managementPort" -}}
{{- if .Values.recoveryMode.enabled -}}
{{- .Values.recoveryMode.port -}}
{{- else -}}
{{- .Values.management.port -}}
{{- end -}}
{{- end -}}

{{- define "stalwart.annotations" -}}
{{- merge (.specific | default dict) .context.Values.additionalAnnotations | toYaml -}}
{{- end -}}

{{/* ingress.hosts as configured, or a single mail.<domain> default
     derived from the top-level domain when left empty. */}}
{{- define "stalwart.ingressHosts" -}}
{{- if .Values.ingress.hosts -}}
{{- .Values.ingress.hosts | toYaml -}}
{{- else if .Values.domain -}}
{{- list (dict "host" (printf "mail.%s" .Values.domain) "paths" (list (dict "path" "/" "pathType" "Prefix" "portName" "https"))) | toYaml -}}
{{- else -}}
{{- fail "ingress.enabled requires ingress.hosts or a top-level domain" -}}
{{- end -}}
{{- end -}}

{{/* The largest replica count that can actually be running, whether from
     a static replicaCount or an enabled HPA's maxReplicas. */}}
{{- define "stalwart.effectiveMaxReplicas" -}}
{{- if .Values.autoscaling.enabled -}}
{{- .Values.autoscaling.maxReplicas -}}
{{- else -}}
{{- .Values.replicaCount -}}
{{- end -}}
{{- end -}}

{{/* PodDisruptionBudget limit from a pdb values block: minAvailable when set,
     otherwise maxUnavailable. "" counts as unset; 0 does not. */}}
{{- define "stalwart.pdbBudget" -}}
{{- if ne (toString .minAvailable) "" -}}
minAvailable: {{ .minAvailable }}
{{- else -}}
maxUnavailable: {{ .maxUnavailable }}
{{- end -}}
{{- end -}}

{{- define "stalwart.validateValues" -}}
{{- if not (has .Values.ingress.backend (list "mail" "management")) -}}
{{- fail "ingress.backend must be mail or management" -}}
{{- end -}}
{{- $httpRouteToMail := and .Values.gatewayAPI.httpRoute.enabled (ne .Values.gatewayAPI.httpRoute.backend "management") -}}
{{- if or $httpRouteToMail .Values.gatewayAPI.tcpRoutes -}}
{{- if not .Values.service.enabled -}}
{{- fail "Gateway API routes require service.enabled" -}}
{{- end -}}
{{- end -}}
{{- if .Values.gatewayAPI.httpRoute.enabled -}}
{{- if not .Values.gatewayAPI.httpRoute.parentRefs -}}
{{- fail "gatewayAPI.httpRoute.parentRefs must reference an existing Gateway" -}}
{{- end -}}
{{- if and $httpRouteToMail (not (hasKey .Values.service.ports .Values.gatewayAPI.httpRoute.backendPortName)) -}}
{{- fail "gatewayAPI.httpRoute.backendPortName must reference a service.ports entry" -}}
{{- end -}}
{{- end -}}
{{- range $name, $route := .Values.gatewayAPI.tcpRoutes -}}
{{- if not (hasKey $.Values.service.ports $name) -}}
{{- fail (printf "gatewayAPI.tcpRoutes.%s must reference a service.ports entry" $name) -}}
{{- end -}}
{{- end -}}

{{- if and (gt (len .Values.service.ipFamilies) 1) (not (has .Values.service.ipFamilyPolicy (list "PreferDualStack" "RequireDualStack"))) -}}
{{- fail "service.ipFamilies with two entries requires service.ipFamilyPolicy PreferDualStack or RequireDualStack" -}}
{{- end -}}
{{- if hasKey .Values.service.ports "mgmt" -}}
{{- fail "service.ports.mgmt is reserved; use management settings instead" -}}
{{- end -}}
{{- if and (gt (int (include "stalwart.effectiveMaxReplicas" .)) 1) (has (index (include "stalwart.dataStoreConfig" . | fromJson) "@type") (list "RocksDb" "Sqlite")) -}}
{{- fail "Multiple replicas require a shared external DataStore" -}}
{{- end -}}
{{- if and (gt (int (include "stalwart.effectiveMaxReplicas" .)) 1) (not .Values.coordinator.type) (not .Values.coordinator.externallyManaged) -}}
{{- fail "Multiple replicas require cluster coordination: set coordinator.type, or coordinator.externallyManaged=true if the Coordinator is configured outside Helm" -}}
{{- end -}}
{{- if and .Values.coordinator.type .Values.coordinator.externallyManaged -}}
{{- fail "coordinator.externallyManaged applies only when coordinator.type is empty" -}}
{{- end -}}
{{- if and .Values.pdb.create (eq (toString .Values.pdb.minAvailable) "") (eq (toString .Values.pdb.maxUnavailable) "") -}}
{{- fail "pdb.create requires pdb.maxUnavailable or pdb.minAvailable" -}}
{{- end -}}
{{- if and .Values.autoscaling.enabled (gt (int .Values.autoscaling.minReplicas) (int .Values.autoscaling.maxReplicas)) -}}
{{- fail "autoscaling.minReplicas must not be greater than autoscaling.maxReplicas" -}}
{{- end -}}
{{- if and .Values.autoscaling.enabled (not .Values.autoscaling.metrics) (not .Values.autoscaling.targetCPUUtilizationPercentage) (not .Values.autoscaling.targetMemoryUtilizationPercentage) -}}
{{- fail "autoscaling.enabled requires targetCPUUtilizationPercentage, targetMemoryUtilizationPercentage, or metrics" -}}
{{- end -}}
{{- $sidecars := .Values.sidecars | default list -}}
{{- if .Values.adminAccount.enabled -}}
{{- $sidecars = append $sidecars (dict "name" "admin-gateway" "resources" .Values.adminAccount.gateway.resources) -}}
{{- end -}}
{{- include "stalwart.validateAutoscalingRequests" (dict "prefix" "" "autoscaling" .Values.autoscaling "resources" .Values.resources "sidecars" $sidecars "initContainers" .Values.extraInitContainers) -}}
{{- if and .Values.ingress.enabled (ne .Values.ingress.backend "management") (not .Values.service.enabled) -}}
{{- fail "ingress.enabled requires service.enabled, or ingress.backend management" -}}
{{- end -}}
{{- if and (or .Values.metrics.auth.existingSecret .Values.metrics.auth.password) (not .Values.metrics.auth.username) -}}
{{- fail "metrics.auth.username is required when metrics.auth.existingSecret or metrics.auth.password is set" -}}
{{- end -}}
{{- if and .Values.metrics.serviceMonitor.enabled (not .Values.metrics.enabled) -}}
{{- fail "metrics.serviceMonitor.enabled requires metrics.enabled" -}}
{{- end -}}
{{- if and (not .Values.config) (eq .Values.dataStore.backend "postgresql") (not (default .Values.existingSecret .Values.dataStore.postgresql.existingSecret)) (not .Values.dataStore.postgresql.password) -}}
{{- fail "PostgreSQL requires dataStore.postgresql.existingSecret, existingSecret, or dataStore.postgresql.password" -}}
{{- end -}}
{{- if and (eq .Values.blobStore.backend "s3") (not .Values.blobStore.s3.existingSecret) (or (not .Values.blobStore.s3.accessKeyId) (not .Values.blobStore.s3.secretKey)) -}}
{{- fail "blobStore.s3 requires existingSecret, or both accessKeyId and secretKey" -}}
{{- end -}}
{{- if and .Values.enterprise.apiKey.existingSecret .Values.enterprise.licenseKey.existingSecret -}}
{{- fail "enterprise.apiKey and enterprise.licenseKey are exclusive: with the API key Stalwart renews and stores the license itself, which a fixed licenseKey would overwrite on every upgrade" -}}
{{- end -}}
{{- if and (eq (include "stalwart.cliCredentialsNeeded" .) "true") (not .Values.adminAccount.enabled) (not .Values.provisioning.existingSecret) (not .Values.provisioning.password) -}}
{{- fail "provisioning.existingSecret or provisioning.password is required when S3 blob-store, metrics, encryption, blob compression, enterprise, OIDC or extra provisioning, console logging, certificateReload or tls is enabled" -}}
{{- end -}}
{{- if and (eq .Values.coordinator.type "nats") (not .Values.coordinator.nats.hosts) -}}
{{- fail "coordinator.nats.hosts is required when coordinator.type=nats" -}}
{{- end -}}
{{- if and (eq .Values.coordinator.type "redis") (not .Values.coordinator.redis.url) -}}
{{- fail "coordinator.redis.url is required when coordinator.type=redis" -}}
{{- end -}}
{{- if and (eq .Values.coordinator.type "kafka") (or (not .Values.coordinator.kafka.hosts) (not .Values.coordinator.kafka.groupId)) -}}
{{- fail "coordinator.kafka.hosts and coordinator.kafka.groupId are required when coordinator.type=kafka" -}}
{{- end -}}
{{- if and .Values.coordinator.type (ne .Values.inMemoryStore.type "redis") -}}
{{- fail "coordinator.type requires inMemoryStore.type=redis: Stalwart refuses a coordinator while the in-memory store is the local, single-node one" -}}
{{- end -}}
{{- if and (eq .Values.inMemoryStore.type "redis") (not .Values.inMemoryStore.redis.url) -}}
{{- fail "inMemoryStore.redis.url is required when inMemoryStore.type=redis" -}}
{{- end -}}
{{- if and (eq .Values.coordinator.type "zenoh") (not .Values.coordinator.zenoh.config) -}}
{{- fail "coordinator.zenoh.config is required when coordinator.type=zenoh" -}}
{{- end -}}
{{- if and .Values.hostname (not (.Values.mailDomain | default .Values.domain)) -}}
{{- fail "hostname requires mailDomain (or domain): Stalwart needs a default domain with the hostname" -}}
{{- end -}}
{{- if and .Values.persistence.enabled .Values.persistence.existingClaim (gt (int (include "stalwart.effectiveMaxReplicas" .)) 1) -}}
{{- fail "persistence.existingClaim supports one replica only: every pod would mount the same claim. Use the claim template for several replicas" -}}
{{- end -}}
{{- if and .Values.tls.enabled (not .Values.hostname) -}}
{{- fail "tls.enabled requires hostname: Stalwart only accepts a default certificate together with its default hostname" -}}
{{- end -}}
{{- if and .Values.tls.certManager.enabled (not .Values.tls.enabled) -}}
{{- fail "tls.certManager.enabled requires tls.enabled" -}}
{{- end -}}
{{- if and .Values.tls.certManager.enabled (not .Values.tls.certManager.issuerRef.name) -}}
{{- fail "tls.certManager.issuerRef.name is required: name the cert-manager Issuer or ClusterIssuer to request the certificate from" -}}
{{- end -}}
{{- if and .Values.oidc.activate (not .Values.oidc.enabled) -}}
{{- fail "oidc.activate requires oidc.enabled" -}}
{{- end -}}
{{- if and .Values.oidc.enabled (not .Values.oidc.issuerUrl) -}}
{{- fail "oidc.issuerUrl is required when oidc.enabled=true" -}}
{{- end -}}
{{- include "stalwart.validateWebmail" . -}}
{{- include "stalwart.validateSystemAccounts" . -}}
{{- include "stalwart.validateAdminAccount" . -}}
{{- end -}}

{{/* True when a chart-managed credentials Secret is needed for any plain-value fallback. */}}
{{- define "stalwart.needsManagedSecret" -}}
{{- if or
  (and .Values.recoveryAdmin.enabled (not .Values.recoveryAdmin.existingSecret))
  .Values.extraSecretEnv
  (and (not .Values.config) (eq .Values.dataStore.backend "postgresql") (not (default .Values.existingSecret .Values.dataStore.postgresql.existingSecret)) .Values.dataStore.postgresql.password)
  (and (eq .Values.blobStore.backend "s3") (not .Values.blobStore.s3.existingSecret) .Values.blobStore.s3.accessKeyId .Values.blobStore.s3.secretKey)
  (and (eq (include "stalwart.cliCredentialsNeeded" .) "true") (not .Values.adminAccount.enabled) (not .Values.provisioning.existingSecret) .Values.provisioning.password)
  (and .Values.metrics.enabled (not .Values.metrics.auth.existingSecret) .Values.metrics.auth.password)
  (and (eq .Values.coordinator.type "nats") (not .Values.coordinator.nats.existingSecret) .Values.coordinator.nats.password)
-}}
true
{{- end -}}
{{- end -}}

{{/* Raw config takes precedence for compatibility and unsupported backends. */}}
{{- define "stalwart.dataStoreConfig" -}}
{{- if .Values.config -}}
{{- .Values.config | toJson -}}
{{- else if eq .Values.dataStore.backend "postgresql" -}}
{{- $pg := .Values.dataStore.postgresql -}}
{{- dict "@type" "PostgreSql" "host" (required "dataStore.postgresql.host is required" $pg.host) "port" $pg.port "database" $pg.database "authUsername" $pg.username "authSecret" (dict "@type" "EnvironmentVariable" "variableName" "STALWART_DB_PASSWORD") "useTls" $pg.useTls "allowInvalidCerts" $pg.allowInvalidCerts "poolMaxConnections" $pg.poolMaxConnections | toJson -}}
{{- else -}}
{{- dict "@type" "RocksDb" "path" .Values.dataStore.rocksdb.path | toJson -}}
{{- end -}}
{{- end -}}

{{- define "stalwart.blobStorePlan" -}}
{{- $s3 := .Values.blobStore.s3 -}}
{{- $region := dict "@type" $s3.region -}}
{{- if $s3.custom.url -}}
{{- $region = dict "@type" "Custom" "url" $s3.custom.url "region" $s3.custom.region -}}
{{- end -}}
{{- $blob := dict "@type" "S3" "bucket" (required "blobStore.s3.bucket is required" $s3.bucket) "region" $region "accessKeyId" (dict "@type" "EnvironmentVariable" "variableName" "STALWART_S3_ACCESS_KEY_ID") "secretKey" (dict "@type" "EnvironmentVariable" "variableName" "STALWART_S3_SECRET_KEY") "sessionToken" (dict "@type" "None") "profile" nil "keyPrefix" ($s3.keyPrefix | default nil) "allowInvalidCerts" $s3.allowInvalidCerts "verifyAfterWrite" $s3.verifyAfterWrite -}}
{{- dict "@type" "update" "object" "BlobStore" "value" $blob | toJson -}}
{{- end -}}

{{/* Enables the Prometheus exporter singleton. authUsername is a plain field in
     Stalwart's schema; only authSecret supports EnvironmentVariable indirection. */}}
{{- define "stalwart.metricsPlan" -}}
{{- $auth := .Values.metrics.auth -}}
{{- $prometheus := dict "@type" "Enabled" -}}
{{- if or $auth.existingSecret $auth.password -}}
{{- $prometheus = merge $prometheus (dict "authUsername" $auth.username "authSecret" (dict "@type" "EnvironmentVariable" "variableName" "STALWART_METRICS_PASSWORD")) -}}
{{- end -}}
{{- dict "@type" "update" "object" "Metrics" "value" (dict "prometheus" $prometheus) | toJson -}}
{{- end -}}

{{/* The server-wide encryption-at-rest switch of the Encryption singleton
     (Stalwart 1.0.2; it replaced Email.encryptAtRest). */}}
{{- define "stalwart.encryptionPlan" -}}
{{- dict "@type" "update" "object" "Encryption" "value" (dict "atRestEnable" .Values.encryption.atRestEnable) | toJson -}}
{{- end -}}

{{/* Description that identifies the chart's SymmetricKey (encryption.blobKey). */}}
{{- define "stalwart.blobKeyDescription" -}}
Helm chart blob key
{{- end -}}

{{/* Blob compression and server-side blob encryption (Stalwart 1.0.3). The SymmetricKey reads
     its secret from STALWART_BLOB_KEY, so the key never enters the plan; it is matched by its
     description, and Email and FileStorage refer to it as #blob-key (resolved since Stalwart
     1.2.3). With the key managed here, email or fileStorage false clears that setting. Part of
     the settings plan, so a change restarts Stalwart, which loads keys at startup. */}}
{{- define "stalwart.blobPlan" -}}
{{- $k := .Values.encryption.blobKey -}}
{{- $lines := list -}}
{{- if $k.existingSecret -}}
{{- $key := dict "description" (include "stalwart.blobKeyDescription" .) "cipher" $k.cipher "key" (dict "@type" "EnvironmentVariable" "variableName" "STALWART_BLOB_KEY") -}}
{{- $lines = append $lines (dict "@type" "upsert" "object" "SymmetricKey" "matchOn" (list "description") "value" (dict "blob-key" $key) | toJson) -}}
{{- end -}}
{{- range $object, $enabled := dict "Email" $k.email "FileStorage" $k.fileStorage -}}
{{- $value := dict -}}
{{- with $.Values.blobStore.compression -}}
{{- $_ := set $value "compressionAlgorithm" . -}}
{{- end -}}
{{- if $k.existingSecret -}}
{{- $_ := set $value "blobEncryptionKey" (ternary "#blob-key" nil $enabled) -}}
{{- end -}}
{{- if $value -}}
{{- $lines = append $lines (dict "@type" "update" "object" $object "value" $value | toJson) -}}
{{- end -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/* Enterprise edition settings (they need a license). The keys reach Stalwart through the
     environment, never the plan; only the values that are set are written, so a license that
     Stalwart renewed from its API key is not overwritten. */}}
{{- define "stalwart.enterprisePlan" -}}
{{- $e := .Values.enterprise -}}
{{- $value := dict -}}
{{- if $e.licenseKey.existingSecret -}}
{{- $_ := set $value "licenseKey" (dict "@type" "EnvironmentVariable" "variableName" "STALWART_LICENSE_KEY") -}}
{{- end -}}
{{- if $e.apiKey.existingSecret -}}
{{- $_ := set $value "apiKey" (dict "@type" "EnvironmentVariable" "variableName" "STALWART_ENTERPRISE_API_KEY") -}}
{{- end -}}
{{- if $value -}}
{{- dict "@type" "update" "object" "Enterprise" "value" $value | toJson -}}
{{- end -}}
{{- end -}}

{{/* True when the Jobs have credentials for Stalwart. */}}
{{- define "stalwart.jobsCredentialsSet" -}}
{{- if or .Values.adminAccount.enabled .Values.provisioning.existingSecret .Values.provisioning.password -}}
true
{{- end -}}
{{- end -}}

{{/* What the WebUI Job does: "pin" (webui.pinned) points Stalwart at the bundle in webui.image;
     "restore" gives back Stalwart's upstream URL if the chart pinned it before, and otherwise
     changes nothing. Empty without credentials, when nothing can talk to Stalwart. */}}
{{- define "stalwart.webuiMode" -}}
{{- if include "stalwart.jobsCredentialsSet" . -}}
{{- ternary "pin" "restore" .Values.webui.pinned -}}
{{- end -}}
{{- end -}}

{{/* True when the pods get the bundle: only while pinned. */}}
{{- define "stalwart.webuiMounted" -}}
{{- if eq (include "stalwart.webuiMode" .) "pin" -}}
true
{{- end -}}
{{- end -}}

{{/* The bundle's path in the pod. The version is in the file name: Stalwart deletes its cached
     bundle when resourceUrl changes and loads the new file on every pod. */}}
{{- define "stalwart.webuiPath" -}}
{{- printf "/opt/stalwart/webui/webui-%s.zip" .Values.webui.image.tag -}}
{{- end -}}

{{- define "stalwart.webuiImage" -}}
{{- include "common.images.image" (dict "imageRoot" .Values.webui.image "global" .Values.global) -}}
{{- end -}}

{{/* Exchange protocols (Stalwart 1.2). Only the values that are set are written: with
     exchange.enabled left at null the chart leaves the switch to the WebUI. maxHeartbeat is a
     Duration, which the API takes in milliseconds. */}}
{{- define "stalwart.exchangePlan" -}}
{{- $x := .Values.exchange -}}
{{- $value := dict -}}
{{- if not (kindIs "invalid" $x.enabled) -}}
{{- $_ := set $value "enable" $x.enabled -}}
{{- end -}}
{{- with $x.maxHeartbeatSeconds -}}
{{- $_ := set $value "maxHeartbeat" (mul (int .) 1000) -}}
{{- end -}}
{{- with $x.maxDevices -}}
{{- $_ := set $value "maxDevices" (int .) -}}
{{- end -}}
{{- if $value -}}
{{- dict "@type" "update" "object" "Exchange" "value" $value | toJson -}}
{{- end -}}
{{- end -}}

{{/* Stalwart serializes Set<T> fields as objects of value->true (e.g.
     acceptedAudiences {"stalwart": true}), not arrays, so the list in values is
     converted here. Declares an OIDC Directory object (matched by its shared "description"
     field) for delegating authentication to a third-party provider like
     Keycloak. Inert on its own until oidc.activate references it. */}}
{{- define "stalwart.oidcDirectoryPlan" -}}
{{- $o := .Values.oidc -}}
{{- $audiences := dict -}}
{{- range $o.acceptedAudiences -}}
{{- $_ := set $audiences . true -}}
{{- end -}}
{{- $value := dict "@type" "Oidc" "description" $o.name "issuerUrl" $o.issuerUrl "acceptedAudiences" $audiences "unscopedTokens" $o.unscopedTokens "claimUsername" $o.claimUsername "claimName" $o.claimName -}}
{{- if $o.usernameDomain -}}
{{- $value = merge $value (dict "usernameDomain" $o.usernameDomain) -}}
{{- end -}}
{{- if $o.claimGroups -}}
{{- $value = merge $value (dict "claimGroups" $o.claimGroups) -}}
{{- end -}}
{{- dict "@type" "upsert" "object" "Directory" "matchOn" (list "description") "value" (dict (printf "#%s" $o.name) $value) | toJson -}}
{{- end -}}

{{/* Activates the OIDC directory server-wide via Authentication.directoryId,
     cross-referencing the Directory declared above by its client-assigned id.
     See oidc.activate's comment in values.yaml for the risk this carries. */}}
{{- define "stalwart.oidcActivatePlan" -}}
{{- dict "@type" "update" "object" "Authentication" "value" (dict "directoryId" (printf "#%s" .Values.oidc.name)) | toJson -}}
{{- end -}}

{{/* Set<T> fields (hosts) are objects of value->true on the wire.
     credentials is required by the NATS variant even when unused. */}}
{{- define "stalwart.coordinatorPlan" -}}
{{- $c := .Values.coordinator -}}
{{- $value := dict -}}
{{- if eq $c.type "nats" -}}
{{- $hosts := dict -}}
{{- range $c.nats.hosts -}}
{{- $_ := set $hosts . true -}}
{{- end -}}
{{- $secret := dict "@type" "None" -}}
{{- if or $c.nats.existingSecret $c.nats.password -}}
{{- $secret = dict "@type" "EnvironmentVariable" "variableName" "STALWART_NATS_PASSWORD" -}}
{{- end -}}
{{- $value = dict "@type" "Nats" "hosts" $hosts "useTls" $c.nats.useTls "authUsername" $c.nats.authUsername "authSecret" $secret "credentials" (dict "@type" "None") -}}
{{- else if eq $c.type "redis" -}}
{{- $value = dict "@type" "Redis" "url" $c.redis.url -}}
{{- else if eq $c.type "kafka" -}}
{{- $hosts := dict -}}
{{- range $c.kafka.hosts -}}
{{- $_ := set $hosts . true -}}
{{- end -}}
{{- $value = dict "@type" "Kafka" "hosts" $hosts "groupId" $c.kafka.groupId -}}
{{- else if eq $c.type "zenoh" -}}
{{- $value = dict "@type" "Zenoh" "config" $c.zenoh.config -}}
{{- end -}}
{{- dict "@type" "update" "object" "Coordinator" "value" $value | toJson -}}
{{- end -}}

{{/* System accounts (systemAccounts.accounts) with defaults applied, as JSON:
     {"accounts": [...]}. Shared by the provisioning plan, the RBAC and the reconcile Job. */}}
{{- define "stalwart.systemAccounts" -}}
{{- $accounts := list -}}
{{- range .Values.systemAccounts.accounts -}}
{{- $domain := .domain | default $.Values.mailDomain | default $.Values.domain -}}
{{- $passwordPermissions := dict "@type" "Inherit" -}}
{{- with (dig "appPassword" "permissions" list .) -}}
{{- $set := dict -}}
{{- range . }}{{ $_ := set $set . true }}{{ end -}}
{{- $passwordPermissions = dict "@type" "Replace" "permissions" $set -}}
{{- end -}}
{{- $accounts = append $accounts (dict
  "id" .id
  "name" .name
  "domain" $domain
  "address" (printf "%s@%s" .name $domain)
  "aliases" (.aliases | default list)
  "permissions" (ternary .permissions (list "authenticate" "emailSend") (hasKey . "permissions"))
  "appPassword" (dict "allowedIps" (dig "appPassword" "allowedIps" list .) "permissions" $passwordPermissions)
  "secret" (dict "create" (dig "secret" "create" true .) "name" .secret.name "namespace" (dig "secret" "namespace" "" . | default $.Release.Namespace) "keys" (dig "secret" "keys" list . | default (list "password")))
) -}}
{{- end -}}
{{- dict "accounts" $accounts | toJson -}}
{{- end -}}

{{/* Plan lines creating the system accounts: their domains (matched by name, so existing ones
     are reused), then the accounts with aliases and permissions. Credentials are left to the
     system accounts job. */}}
{{- define "stalwart.systemAccountsPlan" -}}
{{- $lines := list -}}
{{- $domains := dict -}}
{{- range (include "stalwart.systemAccounts" . | fromJson).accounts -}}
{{- if not (hasKey $domains .domain) -}}
{{- $ref := printf "system-domain-%d" (len $domains) -}}
{{- $_ := set $domains .domain $ref -}}
{{- $lines = append $lines (dict "@type" "upsert" "object" "Domain" "matchOn" (list "name") "value" (dict $ref (dict "name" .domain)) | toJson) -}}
{{- end -}}
{{- $domainId := printf "#%s" (index $domains .domain) -}}
{{- $aliases := dict -}}
{{- range $i, $alias := .aliases -}}
{{- $_ := set $aliases (toString $i) (dict "name" $alias "domainId" $domainId "enable" true) -}}
{{- end -}}
{{- $permissions := dict -}}
{{- range .permissions }}{{ $_ := set $permissions . true }}{{ end -}}
{{- /* The description marks the account as managed by this chart, so that other tools (such as
       a provisioning connector adopting accounts without externalId) leave it alone. */}}
{{- $account := dict "@type" "User" "name" .name "domainId" $domainId "description" (printf "managed:%s/%s" $.Release.Name .id) "aliases" $aliases "permissions" (dict "@type" "Replace" "enabledPermissions" $permissions) -}}
{{- $lines = append $lines (dict "@type" "upsert" "object" "Account" "matchOn" (list "name") "value" (dict (printf "system-%s" .id) $account) | toJson) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/* Namespaces with the Secrets the reconcile Job writes (system accounts, the administrator
     account and its clients): {"<namespace>": ["<secret>", ...]}. */}}
{{- define "stalwart.systemAccountSecrets" -}}
{{- $scopes := dict -}}
{{- $admin := include "stalwart.adminAccount" . | fromJson -}}
{{- $accounts := concat (include "stalwart.systemAccounts" . | fromJson).accounts ($admin.clients | default list) -}}
{{- if .Values.adminAccount.enabled -}}
{{- $accounts = append $accounts $admin -}}
{{- end -}}
{{- range $accounts -}}
{{- $_ := set $scopes .secret.namespace (append (get $scopes .secret.namespace | default list) .secret.name | uniq) -}}
{{- end -}}
{{- $scopes | toJson -}}
{{- end -}}

{{/* Administrator account (adminAccount) as JSON, for the RBAC and the reconcile Job: the
     account, the Secret of the Jobs' app password, and the clients as system account entries
     of the same account. Its app passwords are accepted from the loopback addresses only. */}}
{{- define "stalwart.adminAccount" -}}
{{- $a := .Values.adminAccount -}}
{{- $loopback := list "127.0.0.1" "::1" -}}
{{- $address := printf "%s@%s" $a.name $a.domain -}}
{{- $clients := list -}}
{{- range $a.clients -}}
{{- $clients = append $clients (dict
  "id" (printf "admin-%s" .id)
  "name" $a.name
  "address" $address
  "appPassword" (dict "allowedIps" $loopback "permissions" (dict "@type" "Inherit"))
  "secret" (dict "create" (dig "secret" "create" true .) "name" .secret.name "namespace" (dig "secret" "namespace" "" . | default $.Release.Namespace) "keys" (dig "secret" "keys" list . | default (list "password")))
) -}}
{{- end -}}
{{- dict
  "name" $a.name
  "domain" $a.domain
  "address" $address
  "allowedIps" $loopback
  "secret" (dict "name" (include "stalwart.adminSecretName" .) "namespace" .Release.Namespace)
  "clients" $clients
  | toJson -}}
{{- end -}}

{{- define "stalwart.adminSecretName" -}}
{{- printf "%s-admin-account" (include "stalwart.fullname" .) -}}
{{- end -}}

{{/* URL of Stalwart for the chart's Jobs: the administrator account's gateway, else the
     management Service. */}}
{{- define "stalwart.jobsUrl" -}}
{{- if .Values.adminAccount.enabled -}}
{{- printf "http://%s-admin:%v" (include "stalwart.fullname" .) .Values.adminAccount.gateway.port -}}
{{- else -}}
{{- printf "http://%s-management:%v" (include "stalwart.fullname" .) .Values.management.servicePort -}}
{{- end -}}
{{- end -}}

{{/* STALWART_USER and STALWART_PASSWORD of the chart's Jobs. */}}
{{- define "stalwart.jobsCredentials" -}}
{{- if .Values.adminAccount.enabled -}}
- name: STALWART_USER
  value: {{ printf "%s@%s" .Values.adminAccount.name .Values.adminAccount.domain | quote }}
- name: STALWART_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "stalwart.adminSecretName" . | quote }}
      key: password
{{- else -}}
- name: STALWART_USER
  value: {{ .Values.provisioning.username | quote }}
- name: STALWART_PASSWORD
  valueFrom:
    secretKeyRef:
      {{- if .Values.provisioning.existingSecret }}
      name: {{ .Values.provisioning.existingSecret | quote }}
      key: {{ .Values.provisioning.passwordSecretKey | quote }}
      {{- else }}
      name: {{ include "stalwart.fullname" . }}-env
      key: provisioningPassword
      {{- end }}
{{- end -}}
{{- end -}}

{{- define "stalwart.validateAdminAccount" -}}
{{- $a := .Values.adminAccount -}}
{{- if $a.enabled -}}
{{- if .Values.recoveryAdmin.enabled -}}
{{- fail "adminAccount and recoveryAdmin are exclusive: the administrator account replaces the static recovery administrator (its bootstrap starts Stalwart with a temporary one)" -}}
{{- end -}}
{{- if not (and $a.name $a.domain) -}}
{{- fail "adminAccount.name and adminAccount.domain are required" -}}
{{- end -}}
{{- if has $a.domain (list .Values.mailDomain .Values.domain) -}}
{{- fail "adminAccount.domain must not be a mail domain: users of the directory (OIDC) could then map to the account" -}}
{{- end -}}
{{- if eq (toString $a.gateway.port) (toString (include "stalwart.managementPort" .)) -}}
{{- fail "adminAccount.gateway.port must differ from the management port" -}}
{{- end -}}
{{- range .Values.systemAccounts.accounts -}}
{{- if eq .name $a.name -}}
{{- fail (printf "adminAccount.name %q is also a system account" $a.name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $ids := list -}}
{{- $secrets := list -}}
{{- range .Values.systemAccounts.accounts -}}
{{- $secrets = append $secrets (printf "%s/%s" (dig "secret" "namespace" "" . | default $.Release.Namespace) .secret.name) -}}
{{- end -}}
{{- if $a.enabled -}}
{{- $secrets = append $secrets (printf "%s/%s" .Release.Namespace (include "stalwart.adminSecretName" .)) -}}
{{- end -}}
{{- range $a.clients -}}
{{- if not $a.enabled -}}
{{- fail "adminAccount.clients requires adminAccount.enabled" -}}
{{- end -}}
{{- if has .id $ids -}}
{{- fail (printf "adminAccount.clients: id %q is used twice" .id) -}}
{{- end -}}
{{- $ids = append $ids .id -}}
{{- if not (dig "secret" "name" "" .) -}}
{{- fail (printf "adminAccount.clients[%s].secret.name is required" .id) -}}
{{- end -}}
{{- $secret := printf "%s/%s" (dig "secret" "namespace" "" . | default $.Release.Namespace) .secret.name -}}
{{- if has $secret $secrets -}}
{{- fail (printf "adminAccount.clients[%s]: Secret %s is used by another account" .id $secret) -}}
{{- end -}}
{{- $secrets = append $secrets $secret -}}
{{- end -}}
{{- end -}}

{{- define "stalwart.validateSystemAccounts" -}}
{{- if eq (include "stalwart.rolloutAwaited" .) "true" -}}
{{- if eq .Values.updateStrategy.type "OnDelete" -}}
{{- fail "updateStrategy.type OnDelete: the reconcile Job applies settings, and the WebUI Job a new WebUI, only after a rolling update of the StatefulSet, which OnDelete never performs; use RollingUpdate (or webui.pinned: false without other provisioned settings)" -}}
{{- end -}}
{{- if gt (int (dig "rollingUpdate" "partition" 0 .Values.updateStrategy)) 0 -}}
{{- fail "updateStrategy.rollingUpdate.partition above 0: the reconcile and WebUI Jobs wait until every pod runs the current template, which a partition prevents" -}}
{{- end -}}
{{- end -}}
{{- if and .Values.systemAccounts.smtpCheck.enabled (not .Values.systemAccounts.smtpCheck.host) -}}
{{- fail "systemAccounts.smtpCheck.host is required when smtpCheck is enabled" -}}
{{- end -}}
{{- $ids := list -}}
{{- $names := list -}}
{{- $secrets := list -}}
{{- range .Values.systemAccounts.accounts -}}
{{- if has .id $ids -}}
{{- fail (printf "systemAccounts.accounts: id %q is used twice" .id) -}}
{{- end -}}
{{- $ids = append $ids .id -}}
{{- if has .name $names -}}
{{- fail (printf "systemAccounts.accounts: account name %q is used twice (Stalwart matches accounts by name)" .name) -}}
{{- end -}}
{{- $names = append $names .name -}}
{{- if not (.domain | default $.Values.mailDomain | default $.Values.domain) -}}
{{- fail (printf "systemAccounts.accounts[%s] needs a domain: set its domain, mailDomain or domain" .id) -}}
{{- end -}}
{{- $secret := printf "%s/%s" (dig "secret" "namespace" "" . | default $.Release.Namespace) .secret.name -}}
{{- if has $secret $secrets -}}
{{- fail (printf "systemAccounts.accounts[%s]: Secret %s is used by another account" .id $secret) -}}
{{- end -}}
{{- $secrets = append $secrets $secret -}}
{{- end -}}
{{- end -}}

{{/* True when the reconcile Job and its RBAC are rendered: with provisioning, or for the
     administrator account's bootstrap. */}}
{{- define "stalwart.reconcileEnabled" -}}
{{- if or (eq (include "stalwart.settingsRestart" .) "true") (include "stalwart.webuiMode" .) -}}
true
{{- end -}}
{{- end -}}

{{/* True when the reconcile Job's main run is needed: it restarts Stalwart for new settings,
     publishes app passwords and keeps the administrator account. */}}
{{- define "stalwart.settingsRestart" -}}
{{- if or (eq (include "stalwart.settingsProvisioned" .) "true") .Values.adminAccount.enabled -}}
true
{{- end -}}
{{- end -}}

{{/* True when a Job waits for rollouts of the StatefulSet: the reconcile Job's restarts, and the
     WebUI Job before it names a new bundle. */}}
{{- define "stalwart.rolloutAwaited" -}}
{{- if or (eq (include "stalwart.settingsRestart" .) "true") (eq (include "stalwart.webuiMode" .) "pin") -}}
true
{{- end -}}
{{- end -}}

{{/* True when the CLI apply Job has at least one plan line to run. */}}
{{- define "stalwart.provisioningEnabled" -}}
{{- if eq (include "stalwart.settingsProvisioned" .) "true" -}}
true
{{- end -}}
{{- end -}}

{{/* True when the plan has settings or system accounts. */}}
{{- define "stalwart.settingsProvisioned" -}}
{{- if or (eq .Values.blobStore.backend "s3") (and .Values.metrics.enabled .Values.metrics.provision) .Values.encryption.provision .Values.encryption.blobKey.existingSecret .Values.blobStore.compression (include "stalwart.enterprisePlan" .) (include "stalwart.exchangePlan" .) .Values.oidc.enabled .Values.inMemoryStore.type .Values.coordinator.type .Values.systemAccounts.accounts .Values.provisioning.extraPlan .Values.logging.console.enabled .Values.hostname .Values.tls.enabled -}}
true
{{- end -}}
{{- end -}}

{{/* Console (stdout) tracer for `kubectl logs`, and the default file tracer switched off: the
     root file system is read-only, so its /var/log/stalwart output would go nowhere. Tracers
     have no name, so both are matched by their variant. */}}
{{- define "stalwart.loggingPlan" -}}
{{- $console := .Values.logging.console -}}
{{- $common := dict "ansi" false "lossy" false "multiline" false "eventsPolicy" "exclude" "events" dict -}}
{{- dict "@type" "upsert" "object" "Tracer" "matchOn" (list "@type") "value" (dict "console" (merge (dict "@type" "Stdout" "enable" true "level" $console.level "buffered" false) $common)) | toJson }}
{{ dict "@type" "upsert" "object" "Tracer" "matchOn" (list "@type") "value" (dict "file" (merge (dict "@type" "Log" "enable" false "level" $console.level "path" "/var/log/stalwart" "prefix" "stalwart.log" "rotate" "daily") $common)) | toJson -}}
{{- end -}}

{{/* True when a stalwart-cli workload (provisioning Job or certificate reload CronJob)
     needs the provisioning credentials. */}}
{{- define "stalwart.cliCredentialsNeeded" -}}
{{- if or (eq (include "stalwart.provisioningEnabled" .) "true") (include "stalwart.certificateReloadEnabled" .) -}}
true
{{- end -}}
{{- end -}}

{{/* The chart's own server settings. Stalwart reads them at startup, so the reconcile Job
     restarts it when they (or extraPlan) changed. */}}
{{- define "stalwart.chartSettingsPlan" -}}
{{- $lines := list -}}
{{- if eq .Values.blobStore.backend "s3" -}}
{{- $lines = append $lines (include "stalwart.blobStorePlan" .) -}}
{{- end -}}
{{- if and .Values.metrics.enabled .Values.metrics.provision -}}
{{- $lines = append $lines (include "stalwart.metricsPlan" .) -}}
{{- end -}}
{{- if .Values.encryption.provision -}}
{{- $lines = append $lines (include "stalwart.encryptionPlan" .) -}}
{{- end -}}
{{- with include "stalwart.blobPlan" . -}}
{{- $lines = concat $lines (splitList "\n" .) -}}
{{- end -}}
{{- with include "stalwart.enterprisePlan" . -}}
{{- $lines = append $lines . -}}
{{- end -}}
{{- with include "stalwart.exchangePlan" . -}}
{{- $lines = append $lines . -}}
{{- end -}}
{{- if .Values.inMemoryStore.type -}}
{{- $lines = append $lines (dict "@type" "update" "object" "InMemoryStore" "value" (dict "@type" "Redis" "url" .Values.inMemoryStore.redis.url) | toJson) -}}
{{- end -}}
{{- if .Values.coordinator.type -}}
{{- $lines = append $lines (include "stalwart.coordinatorPlan" .) -}}
{{- end -}}
{{- if .Values.oidc.enabled -}}
{{- $lines = append $lines (include "stalwart.oidcDirectoryPlan" .) -}}
{{- if .Values.oidc.activate -}}
{{- $lines = append $lines (include "stalwart.oidcActivatePlan" .) -}}
{{- end -}}
{{- end -}}
{{- if .Values.logging.console.enabled -}}
{{- $lines = concat $lines (splitList "\n" (include "stalwart.loggingPlan" .)) -}}
{{- end -}}
{{- if .Values.hostname -}}
{{/* Stalwart requires a default domain with the hostname; the domain is matched by name, so an
     existing one is reused. */}}
{{- $lines = append $lines (dict "@type" "upsert" "object" "Domain" "matchOn" (list "name") "value" (dict "default-domain" (dict "name" (.Values.mailDomain | default .Values.domain))) | toJson) -}}
{{- $settings := dict "defaultHostname" .Values.hostname "defaultDomainId" "#default-domain" -}}
{{- if .Values.tls.enabled -}}
{{/* Matched by its certificate source, the file path, so an upgrade updates the same object.
     Stalwart reads the names from the file. It only accepts defaultCertificateId in the same
     update as the hostname and domain on a new server. */}}
{{- $files := dict "certificate" (dict "@type" "File" "filePath" "/etc/stalwart/tls/tls.crt") "privateKey" (dict "@type" "File" "filePath" "/etc/stalwart/tls/tls.key") -}}
{{- $lines = append $lines (dict "@type" "upsert" "object" "Certificate" "matchOn" (list "certificate") "value" (dict "chart-tls" $files) | toJson) -}}
{{- $_ := set $settings "defaultCertificateId" "#chart-tls" -}}
{{- end -}}
{{- $lines = append $lines (dict "@type" "update" "object" "SystemSettings" "value" $settings | toJson) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/* provisioning.extraPlan, one JSON line per entry, after the chart's own lines. */}}
{{- define "stalwart.extraPlan" -}}
{{- $lines := list -}}
{{- range .Values.provisioning.extraPlan -}}
{{- $lines = append $lines (toJson .) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/* The settings Stalwart reads at startup: the chart's and extraPlan. The reconcile Job hashes
     this to decide on a restart. */}}
{{- define "stalwart.settingsPlan" -}}
{{- $lines := list -}}
{{- with include "stalwart.chartSettingsPlan" . }}{{ $lines = append $lines . }}{{ end -}}
{{- with include "stalwart.extraPlan" . }}{{ $lines = append $lines . }}{{ end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/* The provisioning Job's plan: the chart's settings, extraPlan, then the system accounts. */}}
{{- define "stalwart.provisioningPlan" -}}
{{- $lines := list -}}
{{- with include "stalwart.chartSettingsPlan" . }}{{ $lines = append $lines . }}{{ end -}}
{{- with include "stalwart.extraPlan" . }}{{ $lines = append $lines . }}{{ end -}}
{{- if .Values.systemAccounts.accounts -}}
{{- $lines = append $lines (include "stalwart.systemAccountsPlan" .) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}
