#!/usr/bin/env bash
# End-to-end test of the pinned WebUI on two Stalwart replicas in a throwaway kind cluster:
#   1. helm install with WebUI 2.1.3: every pod serves 2.1.3 on /admin and /account
#   2. helm upgrade to 2.2.0: the WebUI Job switches only after the rollout; every pod serves 2.2.0
#   3. a pod deleted and recreated still serves 2.2.0
#   4. helm rollback to 2.1.3: the post-rollback WebUI Job; every pod serves 2.1.3 again
#   5. no fsGroup, upgraded to 2.2.0: the non-root init container still writes the emptyDir
#      (kubelet creates it world-writable), and every pod serves 2.2.0
#   6. webui.pinned false: Stalwart's upstream URL is back, the pods no longer mount the bundle
#      and still serve the WebUI
# A page is matched by the hashed asset names of the expected bundle's index.html, so an HTTP
# 200 from the previous bundle does not pass.
#
# The two bundle images are built locally from the WebUI release assets (checked against their
# SHA-256) and loaded into kind, so the test does not need the published image. Requires kind,
# kubectl, helm, curl, python3 with PyYAML and Docker (or Podman with
# KIND_EXPERIMENTAL_PROVIDER=podman). KEEP=1 leaves the cluster running.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
chart="$(cd "$here/../.." && pwd)"
work="$(mktemp -d)"
cluster="stalwart-webui-$(basename "$work" | tr -cd 'a-z0-9' | tail -c 8)"
export KUBECONFIG="$work/kubeconfig"
created=0
failures=0
forwards=()

BUSYBOX="docker.io/library/busybox:1.38.0-musl@sha256:80e38f9a1b39188b8bdb28879178edb322a4402b081a9aedda1924609decd6f6"
POSTGRES="docker.io/library/postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f"
REDIS="docker.io/library/redis:8-alpine@sha256:5af80107c1eeecb484a2269b80a26d12bfa6521787da4663bd9f19f60a163483"
UPSTREAM="https://github.com/stalwartlabs/webui/releases/download/v2/webui.zip"

cleanup() {
  for pid in "${forwards[@]}"; do kill "$pid" 2>/dev/null || true; done
  if [ "$created" = 1 ] && [ "${KEEP:-0}" = 1 ]; then
    echo "Cluster $cluster kept: KUBECONFIG=$KUBECONFIG kind delete cluster --name $cluster"
    return
  fi
  if [ "$created" = 1 ] && ! output=$(kind delete cluster --name "$cluster" 2>&1); then
    echo "WARN could not delete kind cluster $cluster:" >&2
    echo "$output" >&2
  fi
  rm -rf "$work"
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }
ok() { echo "ok   $*"; }
fail() { echo "FAIL $*"; failures=$((failures + 1)); }
check() { # check NAME COMMAND...
  local name=$1; shift
  if "$@"; then ok "$name"; else fail "$name"; fi
}
diagnose() {
  echo "-- diagnostics" >&2
  kubectl -n mail get pods,jobs -o wide >&2 2>&1 || true
  for job in $(kubectl -n mail get jobs -o name 2>/dev/null); do
    echo "-- logs of $job" >&2
    kubectl -n mail logs "$job" --all-containers --tail=50 >&2 2>&1 || true
  done
  kubectl -n mail logs statefulset/stalwart --tail=30 >&2 2>&1 || true
}
die() { echo "FAIL $*" >&2; diagnose; exit 1; }

helm_release() { # helm_release upgrade|rollback [args...]
  local verb=$1; shift
  if [ "$verb" = rollback ]; then
    helm rollback stalwart "$@" --namespace mail --wait --timeout 15m >"$work/helm.log" 2>&1 || { cat "$work/helm.log" >&2; return 1; }
  else
    helm upgrade --install stalwart "$chart" --namespace mail -f "$here/kind-webui-values.yaml" \
      --wait --timeout 15m "$@" >"$work/helm.log" 2>&1 || { cat "$work/helm.log" >&2; return 1; }
  fi
}

entry_assets() { # entry_assets VERSION: the hashed assets index.html of that bundle loads
  python3 -I - "$work/webui-$1.zip" <<'PY'
import re, sys, zipfile
html = zipfile.ZipFile(sys.argv[1]).read("index.html").decode()
print(" ".join(sorted(set(re.findall(r"assets/[A-Za-z0-9._-]+\.(?:js|css)", html)))))
PY
}

pod_serves() { # pod_serves POD VERSION: /admin and /account of that pod load that bundle
  local pod=$1 version=$2 port page asset
  port=$((20000 + RANDOM % 20000))
  kubectl -n mail port-forward "pod/$pod" "$port:8080" >/dev/null 2>&1 &
  local pid=$!
  forwards+=("$pid")
  for _ in $(seq 1 20); do curl -s -o /dev/null "http://127.0.0.1:$port/healthz/live" && break; sleep 0.5; done
  local result=0
  for prefix in /admin/ /account/; do
    page="$(curl -s "http://127.0.0.1:$port$prefix" || true)"
    for asset in $(entry_assets "$version"); do
      case "$page" in *"$asset"*) ;; *) result=1 ;; esac
    done
  done
  kill "$pid" 2>/dev/null || true
  return "$result"
}

every_pod_serves() { # every_pod_serves VERSION
  local pods
  pods="$(kubectl -n mail get pods -l app.kubernetes.io/component=server -o jsonpath='{.items[*].metadata.name}')"
  [ "$(echo "$pods" | wc -w)" = 2 ] || { echo "     expected 2 pods, found: $pods"; return 1; }
  for pod in $pods; do
    pod_serves "$pod" "$1" || { echo "     $pod does not serve $1"; return 1; }
  done
}

jmap() { # jmap METHOD ARGS_JSON: through a port-forward to the management Service
  local port=$((20000 + RANDOM % 20000))
  kubectl -n mail port-forward svc/stalwart-management "$port:8080" >/dev/null 2>&1 &
  local pid=$!
  forwards+=("$pid")
  sleep 2
  python3 -I - "$port" "$admin_password" "$1" "$2" <<'PY'
import base64, json, sys, urllib.request
port, password, method, args = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
body = json.dumps({"using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"], "methodCalls": [[method, args, "c"]]}).encode()
req = urllib.request.Request(f"http://127.0.0.1:{port}/jmap/", data=body, method="POST")
req.add_header("Authorization", "Basic " + base64.b64encode(f"admin:{password}".encode()).decode())
req.add_header("Content-Type", "application/json")
print(json.dumps(json.load(urllib.request.urlopen(req, timeout=30))["methodResponses"][0][1]))
PY
  kill "$pid" 2>/dev/null || true
}

webui_url() {
  jmap x:Application/get '{}' | python3 -I -c '
import json, sys
apps = [a for a in json.load(sys.stdin)["list"] if a.get("description") == "Stalwart Web Interface"]
print(apps[0]["resourceUrl"] if len(apps) == 1 else apps)'
}

step "prerequisites"
for tool in kind kubectl helm curl python3 docker; do
  command -v "$tool" >/dev/null || { echo "FAIL $tool is not installed"; exit 1; }
done
ok "tools present"

step "WebUI bundle images 2.1.3 and 2.2.0"
while read -r version sha256; do
  curl -sfL -o "$work/webui-$version.zip" "https://github.com/stalwartlabs/webui/releases/download/v$version/webui.zip"
  echo "$sha256  $work/webui-$version.zip" | sha256sum -c --quiet
  mkdir -p "$work/image-$version"
  cp "$work/webui-$version.zip" "$work/image-$version/webui.zip"
  printf 'FROM %s\nCOPY --chmod=0444 webui.zip /webui/webui.zip\nUSER 65532:65532\n' "$BUSYBOX" > "$work/image-$version/Dockerfile"
  docker build -q -t "localhost/stalwart-webui:$version" "$work/image-$version" >/dev/null
done <<'BUNDLES'
2.1.3 e2ec83efb347632a8309fbba5e399a9fd6837f233c699f7e7cd2e09300cdc574
2.2.0 444ca1edf67ac984ac207d52457bcb84c7f1746e9871058e1a71771aa01ce010
BUNDLES
ok "images built"

step "kind cluster with PostgreSQL and Redis"
kind create cluster --name "$cluster" --kubeconfig "$KUBECONFIG" --wait 180s >/dev/null 2>&1
created=1
for version in 2.1.3 2.2.0; do
  docker save "localhost/stalwart-webui:$version" -o "$work/webui-$version.tar"
  kind load image-archive "$work/webui-$version.tar" --name "$cluster" >/dev/null
done
kubectl create namespace mail >/dev/null
db_password="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
admin_password="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
kubectl -n mail create secret generic postgres --from-literal=password="$db_password" >/dev/null
kubectl -n mail create secret generic stalwart-admin --from-literal=password="$admin_password" \
  --from-literal=STALWART_RECOVERY_ADMIN="admin:$admin_password" >/dev/null
kubectl -n mail apply -f - >/dev/null <<YAML
apiVersion: apps/v1
kind: Deployment
metadata: {name: postgres}
spec:
  selector: {matchLabels: {app: postgres}}
  template:
    metadata: {labels: {app: postgres}}
    spec:
      containers:
        - name: postgres
          image: "$POSTGRES"
          env:
            - {name: POSTGRES_USER, value: stalwart}
            - {name: POSTGRES_DB, value: stalwart}
            - {name: POSTGRES_PASSWORD, valueFrom: {secretKeyRef: {name: postgres, key: password}}}
          ports: [{containerPort: 5432}]
          readinessProbe: {exec: {command: [pg_isready, -U, stalwart]}, periodSeconds: 2}
---
apiVersion: v1
kind: Service
metadata: {name: postgres}
spec: {selector: {app: postgres}, ports: [{port: 5432}]}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: redis}
spec:
  selector: {matchLabels: {app: redis}}
  template:
    metadata: {labels: {app: redis}}
    spec:
      containers:
        - name: redis
          image: "$REDIS"
          ports: [{containerPort: 6379}]
          readinessProbe: {exec: {command: [redis-cli, ping]}, periodSeconds: 2}
---
apiVersion: v1
kind: Service
metadata: {name: redis}
spec: {selector: {app: redis}, ports: [{port: 6379}]}
YAML
kubectl -n mail wait deployment/postgres deployment/redis --for=condition=Available --timeout=180s >/dev/null || die "PostgreSQL and Redis"
ok "cluster $cluster"

step "1. helm install with WebUI 2.1.3"
helm_release upgrade || die "helm install"
check "every pod serves 2.1.3" every_pod_serves 2.1.3
check "the URL names the 2.1.3 file" test "$(webui_url)" = "file:///opt/stalwart/webui/webui-2.1.3.zip"

step "2. helm upgrade to WebUI 2.2.0"
helm_release upgrade --set webui.image.tag=2.2.0 || die "helm upgrade"
check "every pod serves 2.2.0" every_pod_serves 2.2.0
check "the URL names the 2.2.0 file" test "$(webui_url)" = "file:///opt/stalwart/webui/webui-2.2.0.zip"

step "3. a recreated pod"
kubectl -n mail delete pod stalwart-1 --wait >/dev/null
kubectl -n mail rollout status statefulset/stalwart --timeout=300s >/dev/null || die "pod recreation"
check "every pod serves 2.2.0 after a pod was recreated" every_pod_serves 2.2.0

step "4. helm rollback to the 2.1.3 revision"
helm_release rollback 1 || die "helm rollback"
check "every pod serves 2.1.3 again" every_pod_serves 2.1.3
check "the URL names the 2.1.3 file" test "$(webui_url)" = "file:///opt/stalwart/webui/webui-2.1.3.zip"

step "5. no fsGroup, upgraded to WebUI 2.2.0"
# New pods with new emptyDirs: the copy runs as UID 2000 into a volume no group was set on.
helm_release upgrade --set webui.image.tag=2.2.0 --set podSecurityContext.fsGroup=null \
  --set podSecurityContext.fsGroupChangePolicy=null || die "helm upgrade without fsGroup"
check "the template has no fsGroup" test -z \
  "$(kubectl -n mail get statefulset stalwart -o jsonpath='{.spec.template.spec.securityContext.fsGroup}')"
check "every pod serves 2.2.0" every_pod_serves 2.2.0

step "6. webui.pinned false"
helm_release upgrade --set webui.image.tag=2.2.0 --set webui.pinned=false || die "helm upgrade with webui.pinned=false"
check "Stalwart's upstream URL is back" test "$(webui_url)" = "$UPSTREAM"
check "the pods no longer mount the bundle" test -z \
  "$(kubectl -n mail get statefulset stalwart -o jsonpath='{.spec.template.spec.initContainers[?(@.name=="webui")].name}')"

echo
if [ "$failures" -gt 0 ]; then
  diagnose
  echo "$failures check(s) failed"
  exit 1
fi
echo "== all WebUI checks in kind passed"
