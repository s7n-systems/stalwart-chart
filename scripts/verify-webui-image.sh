#!/usr/bin/env bash
# Checks the WebUI image pinned in values.yaml before it can reach a cluster:
#   1. the exact digest is signed by the stalwart-webui repository's publishing workflow on main;
#   2. the bundle in it loads on the Stalwart version the chart ships (scripts/webui_compat.py).
# Verifies the digest, not the tag, so a Renovate PR that moves the digest is checked before it
# is merged. Nothing from the image runs: the bundle is copied out of a created container.
set -euo pipefail

chart="$(cd "$(dirname "$0")/.." && pwd)"
docker="${DOCKER:-docker}"
signer="${WEBUI_SIGNER:-https://github.com/s7n-systems/stalwart-webui/.github/workflows/build.yml@refs/heads/main}"

read -r ref tag < <(python3 -I -c '
import sys, yaml
image = yaml.safe_load(open(sys.argv[1]))["webui"]["image"]
if not image.get("digest"):
    sys.exit("webui.image.digest is empty: pin the published image by digest")
print("{registry}/{repository}@{digest}".format(**image), image["tag"])
' "$chart/values.yaml")

cosign verify "$ref" \
  --certificate-identity "$signer" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" > /dev/null
echo "OK: $ref is signed by $signer"

work="$(mktemp -d)"
container=""
cleanup() {
  [ -n "$container" ] && "$docker" rm "$container" > /dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT
"$docker" pull --quiet "$ref" > /dev/null
container="$("$docker" create "$ref")"
"$docker" cp "$container:/webui/webui.zip" "$work/webui.zip"
python3 -I "$chart/scripts/webui_compat.py" "$work/webui.zip" "$chart/Chart.yaml" "$tag"
