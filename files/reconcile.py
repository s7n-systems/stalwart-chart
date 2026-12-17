"""Finishes each install and upgrade after the provisioning Job: restarts Stalwart when its
settings changed, then publishes the app passwords of the system accounts to Secrets.

Restart: Stalwart reads its settings and binds its listeners at startup. A ReloadSettings
action would also validate the OIDC directory against the identity provider, which may not
be reachable yet; a restart does not. The pods roll when the hash of the settings plan differs
from the one on the StatefulSet's pod template, or from a marker kept in Stalwart's own
database (a role without permissions, described "managed:<release>/settings <state> <stamp>"):
after a database reset the provisioning Job writes the settings again, but the running pods
only read them after a restart. Before patching, the marker records the rollout as "pending"
with its stamp (hash@time); once the pods are ready, as "done". A retry that finds a pending
rollout of the current plan patches the same stamp again, which is a no-op, and only waits.

System accounts: Stalwart generates an app password's secret and returns it once, so the
Secret is the only copy. A new app password is created only when the one recorded in the
Secret is gone from Stalwart (first run, database reset, revoked), never because a login
failed. Stalwart reuses the ids of deleted app passwords, so a credential is identified by a
random reference in its description ("managed:<release>/<id> #<reference>"), which the Secret
records in an annotation. Credentials that carry the marker but are not recorded, left by a
run that died after creating one, are revoked. A lock annotation on the Secret, written with
optimistic concurrency, serializes runs of different Jobs; a run that finds nothing to change
leaves the Secret untouched. Applications that read the Secret pick up a new password when
they restart.

Administrator account (adminAccount, `reconcile.py bootstrap`, a Job before the provisioning
Job): the Jobs log in with an app password of a Stalwart account with the Admin role, accepted
only from 127.0.0.1 and ::1, so only through the gateway in the Stalwart pod. Nothing is done
while the recorded password works. Otherwise (first run, database reset, revoked password) the
Job writes a random recovery administrator (STALWART_RECOVERY_ADMIN) into the account's Secret,
restarts Stalwart, creates the account and its app password with it, removes the recovery
administrator again and restarts once more. The regular run then publishes further app
passwords of the account (adminAccount.clients), like those of the system accounts.

WebUI (webui.pinned, `reconcile.py webui`, a Job after this one that also runs on rollback):
Stalwart keeps one WebUI resourceUrl for the whole cluster, and every pod must be able to read
the file it names when it loads the bundle. Pinned, the Job first checks that the bundle's
manifest has the version of webui.image.tag, which names the file (a tag changed without its
digest would label the old bundle with the new version), then waits until the StatefulSet's
template carries this release's WebUI init image and that template has rolled out to every
ready replica, and only then points the WebUI application at the bundle's versioned file name
and runs UpdateApps (a new URL alone only drops Stalwart's stored bundle). Stalwart reports
success even when a pod cannot read the file, so the Job then checks each pod's /admin and
/account for the assets of the bundle it got from the same image, rereading the replica count
between checks, as an autoscaler may change it meanwhile. A template with another image
(a later upgrade or rollback is under way) is never written for. Not pinned, it sets Stalwart's
upstream URL again, but only over the chart's own file:// URL, and otherwise changes nothing.
The pods no longer mount the bundle then; Stalwart keeps serving the copy it stored. Stalwart
reports UpdateApps as done even when it could not download the upstream bundle, so the Job
downloads it too and waits until every pod serves its assets. Until then the URL carries a
fragment, which HTTP clients do not send: a retry finds the restore unfinished and runs
UpdateApps again. Restoring is the only step that reaches GitHub, as Stalwart's own default does.

Errors fail the run, which the Job retries; every step can resume. Standard library only.
Configuration: the JSON file in $CONFIG_FILE; the Stalwart administrator in $STALWART_USER /
$STALWART_PASSWORD (not used by the bootstrap); the Kubernetes API through the projected service
account token.
"""
import base64
import io
import ipaddress
import json
import os
import re
import secrets
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
import zipfile

PREFIX = "stalwart.s7n.systems/"
SETTINGS = PREFIX + "settings"
CREDENTIAL = PREFIX + "credential"
LOCK = PREFIX + "lock"
BOOTSTRAP = PREFIX + "admin-bootstrap"
RECOVERY_KEY = "STALWART_RECOVERY_ADMIN"
JMAP_USING = ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"]


class Failure(Exception):
    """An error that fails the run; the Job retries it."""


def log(scope, message):
    print(f"[{scope}] {message}", flush=True)


# --- Kubernetes ---------------------------------------------------------------------------

class Kubernetes:
    def __init__(self):
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if ":" in host:  # an IPv6 service address goes in brackets
            host = f"[{host}]"
        self.base = os.environ.get("KUBERNETES_API") or f"https://{host}:{port}"
        self.token_file = os.environ.get("KUBERNETES_TOKEN_FILE", "/var/run/secrets/stalwart/token")
        self.context = ssl.create_default_context(cafile=os.environ.get("KUBERNETES_CA_FILE", "/var/run/secrets/stalwart/ca.crt"))

    def request(self, method, path, body=None, content_type="application/json"):
        with open(self.token_file) as f:
            token = f.read().strip()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, context=self.context, timeout=30) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")
        except OSError as e:
            raise Failure(f"Kubernetes API {method} {path}: {e}")

    def get_secret(self, namespace, name):
        status, body = self.request("GET", f"/api/v1/namespaces/{namespace}/secrets/{name}")
        if status == 404:
            raise Failure(f"Secret {namespace}/{name} does not exist; create it (secret.create) or pre-create it")
        if status != 200:
            raise Failure(f"reading Secret {namespace}/{name}: HTTP {status} {body.get('message', '')}")
        return body

    def replace_secret(self, secret):
        """PUT with the read resourceVersion: a concurrent change makes it fail (409)."""
        meta = secret["metadata"]
        status, body = self.request("PUT", f"/api/v1/namespaces/{meta['namespace']}/secrets/{meta['name']}", secret)
        if status == 409:
            raise Failure(f"Secret {meta['namespace']}/{meta['name']} changed concurrently; retrying in the next attempt")
        if status != 200:
            raise Failure(f"writing Secret {meta['namespace']}/{meta['name']}: HTTP {status} {body.get('message', '')}")
        return body

    def get_statefulset(self, namespace, name):
        status, body = self.request("GET", f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{name}")
        if status != 200:
            raise Failure(f"reading StatefulSet {namespace}/{name}: HTTP {status} {body.get('message', '')}")
        return body

    def patch_statefulset(self, namespace, name, patch):
        status, body = self.request("PATCH", f"/apis/apps/v1/namespaces/{namespace}/statefulsets/{name}", patch, "application/merge-patch+json")
        if status != 200:
            raise Failure(f"patching StatefulSet {namespace}/{name}: HTTP {status} {body.get('message', '')}")


def rolled_out(statefulset):
    spec, status = statefulset.get("spec", {}), statefulset.get("status", {})
    replicas = spec.get("replicas", 1)
    return (status.get("observedGeneration", 0) >= statefulset["metadata"].get("generation", 0)
            and status.get("updatedReplicas", 0) == replicas and status.get("readyReplicas", 0) == replicas
            and status.get("currentRevision") == status.get("updateRevision"))


# --- Stalwart -----------------------------------------------------------------------------

class Stalwart:
    def __init__(self, url, user, password):
        self.url = url.rstrip("/") + "/jmap/"
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    def call(self, method, args):
        body = json.dumps({"using": JMAP_USING, "methodCalls": [[method, args, "c"]]}).encode()
        req = urllib.request.Request(self.url, data=body, method="POST")
        req.add_header("Authorization", self.auth)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                name, result, _ = json.load(resp)["methodResponses"][0]
        except (OSError, ValueError, KeyError) as e:
            raise Failure(f"Stalwart {method}: {e}")
        if name == "error":
            raise Failure(f"Stalwart {method}: {result.get('type')} {result.get('description', '')}")
        return result

    def account_id(self, name, address):
        ids = self.call("x:Account/query", {"filter": {"name": name}})["ids"]
        if ids:
            for account in self.call("x:Account/get", {"ids": ids, "properties": ["emailAddress"]})["list"]:
                if account.get("emailAddress", "").lower() == address.lower():
                    return account["id"]
        raise Failure(f"account {address} not found in Stalwart; the provisioning Job creates it")

    def app_passwords(self, account_id):
        return self.call("x:AppPassword/get", {"accountId": account_id})["list"]

    def create_app_password(self, account_id, value):
        result = self.call("x:AppPassword/set", {"accountId": account_id, "create": {"new": value}})
        if "new" not in result.get("created", {}):
            error = result.get("notCreated", {}).get("new", {})
            raise Failure(f"creating the app password: {error.get('type')} {error.get('description', '')} {error.get('properties', '')}")
        return result["created"]["new"]["id"], result["created"]["new"]["secret"]

    def update_app_password(self, account_id, stalwart_id, value):
        result = self.call("x:AppPassword/set", {"accountId": account_id, "update": {stalwart_id: value}})
        if stalwart_id not in result.get("updated", {}):
            error = result.get("notUpdated", {}).get(stalwart_id, {})
            raise Failure(f"updating the app password: {error.get('type')} {error.get('description', '')} {error.get('properties', '')}")

    def settings_marker(self, release):
        """(role id, state, stamp) of the settings marker, or (None, None, None)."""
        prefix = f"managed:{release}/settings "
        for role in self.call("x:Role/get", {"properties": ["description"]})["list"]:
            if (role.get("description") or "").startswith(prefix):
                state, _, stamp = role["description"][len(prefix):].partition(" ")
                return role["id"], state, stamp
        return None, None, None

    def set_settings_marker(self, release, role_id, state, stamp):
        """Creates or updates the marker; returns its role id."""
        value = {"description": f"managed:{release}/settings {state} {stamp}"}
        if role_id:
            result = self.call("x:Role/set", {"update": {role_id: value}})
            if role_id in result.get("updated", {}):
                return role_id
        else:
            result = self.call("x:Role/set", {"create": {"marker": value}})
            if "marker" in result.get("created", {}):
                return result["created"]["marker"]["id"]
        raise Failure(f"writing the settings marker: {result}")

    def ensure_admin_account(self, release, name, domain):
        """Creates the administrator account and its domain, or restores the Admin role."""
        ids = self.call("x:Domain/query", {"filter": {"name": domain}})["ids"]
        if ids:
            domain_id = ids[0]
        else:
            result = self.call("x:Domain/set", {"create": {"d": {"name": domain}}})
            if "d" not in result.get("created", {}):
                raise Failure(f"creating the domain {domain}: {result.get('notCreated')}")
            domain_id = result["created"]["d"]["id"]
        value = {"description": f"managed:{release}/admin", "roles": {"@type": "Admin"}}
        address = f"{name}@{domain}"
        for account in self._accounts(name):
            if account.get("emailAddress", "").lower() == address.lower():
                result = self.call("x:Account/set", {"update": {account["id"]: value}})
                if account["id"] not in result.get("updated", {}):
                    raise Failure(f"updating the account {address}: {result.get('notUpdated')}")
                return account["id"]
        result = self.call("x:Account/set", {"create": {"a": {"@type": "User", "name": name, "domainId": domain_id, **value}}})
        if "a" not in result.get("created", {}):
            raise Failure(f"creating the account {address}: {result.get('notCreated')}")
        log("admin", f"account {address} created")
        return result["created"]["a"]["id"]

    def _accounts(self, name):
        ids = self.call("x:Account/query", {"filter": {"name": name}})["ids"]
        return self.call("x:Account/get", {"ids": ids, "properties": ["emailAddress"]})["list"] if ids else []

    def destroy_app_passwords(self, account_id, ids):
        if not ids:
            return
        result = self.call("x:AppPassword/set", {"accountId": account_id, "destroy": list(ids)})
        failed = {k: v for k, v in result.get("notDestroyed", {}).items() if v.get("type") != "notFound"}
        if failed:
            raise Failure(f"revoking app passwords: {failed}")


def smtp_check(check, address, password, attempts=3, wait=3):
    """SMTP AUTH on the listener the consumers use. A failure fails the run, never rotates.
    Retried briefly: Stalwart may refuse a login for a moment after app passwords changed."""
    for attempt in range(1, attempts + 1):
        try:
            with smtplib.SMTP(check["host"], check["port"], timeout=20) as smtp:
                smtp.ehlo("stalwart-reconcile.invalid")
                if check.get("startTls"):
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.ehlo("stalwart-reconcile.invalid")
                smtp.login(address, password)
            return
        except (smtplib.SMTPException, OSError) as e:
            if attempt == attempts:
                raise Failure(f"SMTP AUTH as {address} at {check['host']}:{check['port']} failed: {e}")
            time.sleep(wait)


# --- Restart ------------------------------------------------------------------------------

def restart(config, kube, stalwart):
    """Rolls the StatefulSet when the pods may not run the current settings plan, waits until it
    is ready, then records the plan in Stalwart's database."""
    r, wanted = config["restart"], config["restart"]["settingsHash"]
    statefulset = kube.get_statefulset(r["namespace"], r["statefulset"])
    applied = statefulset["spec"]["template"]["metadata"].get("annotations", {}).get(SETTINGS, "")
    role_id, state, stamp = stalwart.settings_marker(config["release"])
    marked = (stamp or "").split("@")[0] == wanted
    if state == "done" and marked and applied.split("@")[0] == wanted:
        log("restart", "settings unchanged, no restart")
        return
    if state == "pending" and marked:
        # An earlier run patched (or was about to patch) this stamp: resume, do not roll again.
        log("restart", f"resuming the rollout {stamp} of an earlier run")
    else:
        if applied.split("@")[0] != wanted:
            reason = "settings changed"
        else:
            reason = "settings not yet loaded from Stalwart's database (reset?)"
        log("restart", f"{reason}; restarting StatefulSet {r['statefulset']}")
        # The time makes the pod template change even when only the marker was missing.
        stamp = f"{wanted}@{int(time.time())}"
        role_id = stalwart.set_settings_marker(config["release"], role_id, "pending", stamp)
    if applied != stamp:
        kube.patch_statefulset(r["namespace"], r["statefulset"], {"spec": {"template": {"metadata": {"annotations": {SETTINGS: stamp}}}}})
    wait_rollout(config, kube)
    stalwart.set_settings_marker(config["release"], role_id, "done", stamp)
    log("restart", "settings applied")


# --- WebUI --------------------------------------------------------------------------------

WEBUI_DESCRIPTION = "Stalwart Web Interface"
WEBUI_FILE_PREFIX = "file:///opt/stalwart/webui/"
# Stalwart's own default (crates/common/src/manager/defaults.rs).
WEBUI_UPSTREAM_URL = "https://github.com/stalwartlabs/webui/releases/download/v2/webui.zip"
# The upstream URL while a restore has not yet run UpdateApps. Not sent: same download.
WEBUI_RESTORING_URL = WEBUI_UPSTREAM_URL + "#restoring"
WEBUI_PREFIXES = {"/admin": True, "/account": True}


def webui_init_image(statefulset):
    """The image of the StatefulSet template's webui init container, or None."""
    containers = statefulset.get("spec", {}).get("template", {}).get("spec", {}).get("initContainers") or []
    return next((c.get("image") for c in containers if c.get("name") == "webui"), None)


def chart_url(url):
    """True for a URL only the chart sets: its file:// bundle, or the marker of an unfinished
    restore (so a renamed application is found again on a retry)."""
    return (url or "").startswith(WEBUI_FILE_PREFIX) or url == WEBUI_RESTORING_URL


def webui_application(stalwart, pinning):
    """The WebUI application. Pinning: Stalwart's default one, or one carrying a URL of the chart.
    Restoring: only one carrying a URL of the chart, so that a server the chart never pinned is
    left alone whatever applications it has."""
    found = [a for a in stalwart.call("x:Application/get", {}).get("list", [])
             if chart_url(a.get("resourceUrl")) or (pinning and a.get("description") == WEBUI_DESCRIPTION)]
    if len(found) > 1:
        raise Failure(f"{len(found)} applications look like the WebUI ({', '.join(a['id'] for a in found)}); keep one")
    return found[0] if found else None


def set_application(stalwart, app_id, value):
    if app_id:
        result = stalwart.call("x:Application/set", {"update": {app_id: value}})
        if app_id in result.get("updated", {}):
            return
        error = result.get("notUpdated", {}).get(app_id, {})
    else:
        result = stalwart.call("x:Application/set", {"create": {"webui": value}})
        if "webui" in result.get("created", {}):
            return
        error = result.get("notCreated", {}).get("webui", {})
    raise Failure(f"WebUI application: {error.get('type')} {error.get('description', '')}")


def bundle_assets(bundle, name=None):
    """The asset paths the bundle's index.html loads (e.g. assets/index-<hash>.js): unique to
    a build, so a page that references all of them comes from this bundle. Stalwart rewrites
    the prefix for the mount path, but keeps the file names. bundle: a path or a file object."""
    name = name or bundle
    try:
        with zipfile.ZipFile(bundle) as archive:
            html = archive.read("index.html").decode()
    except (zipfile.BadZipFile, KeyError) as e:
        raise Failure(f"{name}: not a WebUI bundle ({e})")
    assets = sorted(set(re.findall(r"assets/[A-Za-z0-9._-]+\.(?:js|css)", html)))
    if not assets:
        raise Failure(f"{name}: index.html references no assets/ files; cannot tell which bundle a pod serves")
    return assets


def bundle_version(bundle):
    """The version in the bundle's manifest (stalwart-app.json), without a leading v."""
    try:
        with zipfile.ZipFile(bundle) as archive:
            manifest = json.loads(archive.read("stalwart-app.json"))
    except (zipfile.BadZipFile, KeyError, ValueError) as e:
        raise Failure(f"{bundle}: no readable stalwart-app.json ({e})")
    return str(manifest.get("version", "")).removeprefix("v")


def replica_count(kube, ss):
    """The StatefulSet's replicas now: an autoscaler may change them while the Job waits."""
    return kube.get_statefulset(ss["namespace"], ss["name"])["spec"].get("replicas", 1)


WEBUI_MAX_BUNDLE = 64 << 20


def fetch_bundle(url):
    """The bundle at url, for the restore to know what Stalwart should load from it."""
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            data = resp.read(WEBUI_MAX_BUNDLE + 1)
    except (OSError, ValueError) as e:
        raise Failure(f"cannot download {url} to check the pods against ({e}); restoring needs egress to "
                      "GitHub for this Job and for Stalwart. Without it, keep webui.pinned: true")
    if len(data) > WEBUI_MAX_BUNDLE:
        raise Failure(f"{url}: larger than {WEBUI_MAX_BUNDLE >> 20} MiB")
    return data


def fetch_page(url):
    """The page at url, or "" when it cannot be fetched."""
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.read().decode(errors="replace")
    except (OSError, ValueError):
        return ""


def stale_replicas(w, replicas, assets):
    """Pods whose /admin or /account does not serve the bundle, as "<pod> <path>"."""
    stale = []
    for i in range(replicas):
        base = w["replicaUrl"].format(ordinal=i)
        for prefix in ("/admin/", "/account/"):
            page = fetch_page(base + prefix)
            if not all(asset in page for asset in assets):
                stale.append(f"{w['podName'].format(ordinal=i)}{prefix}")
    return stale


def update_apps(stalwart):
    """Makes Stalwart load the WebUI from resourceUrl again: on the node that takes the call
    from the URL, on the others from the bundle it stored. Changing resourceUrl alone only drops
    the stored bundle; running pods keep serving the one they unpacked."""
    result = stalwart.call("x:Action/set", {"create": {"webui": {"@type": "UpdateApps"}}})
    if "webui" not in result.get("created", {}):
        error = result.get("notCreated", {}).get("webui", {})
        raise Failure(f"UpdateApps: {error.get('type')} {error.get('description', '')}")


def webui(config, kube, stalwart):
    w, ss = config["webui"], config["statefulset"]
    app = webui_application(stalwart, w["mode"] == "pin")
    current = (app or {}).get("resourceUrl") or ""

    if w["mode"] == "restore":
        # file:// -> upstream#restoring -> UpdateApps -> every pod serves upstream -> upstream.
        # The marker stays until the last step, so a retry after any failure runs UpdateApps again.
        if not current.startswith(WEBUI_FILE_PREFIX) and current != WEBUI_RESTORING_URL:
            log("webui", "not pinned by the chart; nothing to restore")
            return
        # Before any write: without the upstream bundle there is nothing to check the pods against.
        assets = bundle_assets(io.BytesIO(fetch_bundle(WEBUI_UPSTREAM_URL)), WEBUI_UPSTREAM_URL)
        replicas = replica_count(kube, ss)
        if current.startswith(WEBUI_FILE_PREFIX):
            set_application(stalwart, app["id"], {"resourceUrl": WEBUI_RESTORING_URL})
        update_apps(stalwart)
        deadline = time.time() + ss["timeoutSeconds"]
        # Stalwart reports success even when its download failed: check what each pod serves.
        while True:
            stale = stale_replicas(w, replicas, assets)
            if not stale:
                break
            replicas = replica_count(kube, ss)
            if time.time() > deadline:
                raise Failure(f"not serving the upstream WebUI after UpdateApps: {', '.join(stale)}; can Stalwart reach "
                              "GitHub? The URL keeps its #restoring marker, so the next run tries again")
            time.sleep(3)
        # Changing the URL once more drops the stored bundle again, which running pods keep
        # serving; a pod that starts later downloads it, as Stalwart does without the chart.
        set_application(stalwart, app["id"], {"resourceUrl": WEBUI_UPSTREAM_URL})
        log("webui", "every pod serves the upstream WebUI; restored Stalwart's upstream URL"
            + (f" in place of {current}" if current != WEBUI_RESTORING_URL else " (resumed)"))
        return

    assets = bundle_assets(w["bundle"])
    # The pods name the file after webui.image.tag but get the bundle of webui.image.digest:
    # a tag changed without its digest would put the old bundle under the new version's name.
    version = bundle_version(w["bundle"])
    if version != w["version"].removeprefix("v"):
        raise Failure(f"webui.image.tag is {w['version']}, but the image ({w['image']}) holds WebUI {version}: "
                      "set webui.image.digest to the digest of that tag; not switching the WebUI")
    deadline = time.time() + ss["timeoutSeconds"]
    # Every serving pod must have the file before the shared URL names it.
    while True:
        statefulset = kube.get_statefulset(ss["namespace"], ss["name"])
        image = webui_init_image(statefulset)
        if image == w["image"] and rolled_out(statefulset):
            break
        if time.time() > deadline:
            if image != w["image"]:
                raise Failure(f"StatefulSet {ss['name']} has WebUI image {image}, this release expects {w['image']} "
                              "(another upgrade or rollback under way?); not switching the WebUI")
            raise Failure(f"StatefulSet {ss['name']} did not roll out within {ss['timeoutSeconds']}s; not switching the WebUI")
        time.sleep(5)
    replicas = statefulset["spec"].get("replicas", 1)

    if app and current == w["resourceUrl"] and app.get("enable", True) and not stale_replicas(w, replicas, assets):
        log("webui", f"every pod serves {current}")
        return
    if app:
        if current != w["resourceUrl"] or not app.get("enable", True):
            set_application(stalwart, app["id"], {"resourceUrl": w["resourceUrl"], "enable": True})
    else:
        set_application(stalwart, None, {"description": WEBUI_DESCRIPTION, "enable": True,
                                         "resourceUrl": w["resourceUrl"], "urlPrefix": WEBUI_PREFIXES})
    update_apps(stalwart)
    # Stalwart reports success even when a pod cannot read the file: check what each one serves.
    while True:
        stale = stale_replicas(w, replicas, assets)
        if not stale:
            break
        replicas = replica_count(kube, ss)
        if time.time() > deadline:
            raise Failure(f"not serving {w['resourceUrl']} after UpdateApps: {', '.join(stale)}")
        time.sleep(3)
    log("webui", f"every pod serves {w['resourceUrl']}" + (f" (was {current})" if current and current != w["resourceUrl"] else ""))


# --- System accounts ----------------------------------------------------------------------

def normalized_networks(networks):
    """Networks as Stalwart stores them: a single address without its prefix length."""
    result = set()
    for network in networks:
        net = ipaddress.ip_network(network, strict=False)
        result.add(str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net))
    return result


def managed_app_passwords(stalwart, account_id, marker, current):
    """(reference -> app password, ids to revoke) of the account's app passwords that carry
    the marker. One without a reference, or with one the Secret does not record, is an orphan."""
    managed, orphans = {}, []
    for p in stalwart.app_passwords(account_id):
        description = p.get("description") or ""
        if description == marker:
            orphans.append(p["id"])
        elif description.startswith(marker + " #"):
            managed[description[len(marker) + 2:]] = p
    orphans += [p["id"] for ref, p in managed.items() if ref != current]
    return managed, orphans


def restrictions_match(existing, wanted):
    return (normalized_networks(existing.get("allowedIps") or {}) == normalized_networks(wanted["allowedIps"])
            and existing.get("permissions") == wanted["permissions"])


def reconcile_account(config, account, kube, stalwart):
    name, address = account["id"], account["address"]
    marker = f"managed:{config['release']}/{account['id']}"
    ns, secret_name = account["secret"]["namespace"], account["secret"]["name"]
    keys = account["secret"]["keys"]
    # The lock belongs to the Job, so its retried pods continue where a failed one stopped.
    owner = os.environ.get("JOB_UID") or os.environ.get("HOSTNAME", "job")
    holder = f"{owner}@{int(time.time())}"

    secret = kube.get_secret(ns, secret_name)
    annotations = secret["metadata"].setdefault("annotations", {})
    held = annotations.get(LOCK, "")
    if held:
        held_by, _, held_since = held.rpartition("@")
        if held_by != owner and int(held_since) > time.time() - config["lockTimeoutSeconds"]:
            raise Failure(f"Secret {ns}/{secret_name} is locked by another run ({held})")

    account_id = stalwart.account_id(account["name"], address)
    if not held:
        # Nothing to change (the usual case): skip the lock, which costs two Secret writes.
        current = annotations.get(CREDENTIAL, "")
        managed, orphans = managed_app_passwords(stalwart, account_id, marker, current)
        values = {(secret.get("data") or {}).get(k) for k in keys}
        if (current in managed and not orphans and len(values) == 1 and None not in values and "" not in values
                and restrictions_match(managed[current], account["appPassword"])):
            if config.get("smtpCheck"):
                smtp_check(config["smtpCheck"], address, base64.b64decode(values.pop()).decode())
            log(name, f"credential {current} in place")
            return

    annotations[LOCK] = holder
    secret = kube.replace_secret(secret)

    try:
        current = secret["metadata"]["annotations"].get(CREDENTIAL, "")
        # Read again under the lock: another run may have changed them meanwhile.
        managed, orphans = managed_app_passwords(stalwart, account_id, marker, current)
        # Credentials of a run that died before recording them can never be used: revoke them.
        if orphans:
            log(name, f"revoking {len(orphans)} unrecorded credential(s) of interrupted runs")
            stalwart.destroy_app_passwords(account_id, orphans)

        data = secret.get("data") or {}
        stored = next((data[k] for k in keys if data.get(k)), None)
        if current in managed and not stored:
            # The Secret lost the password; Stalwart cannot show it again.
            log(name, f"Secret {ns}/{secret_name} holds no password for credential {current}; replacing it")
            stalwart.destroy_app_passwords(account_id, [managed.pop(current)["id"]])
        if current and current in managed:
            # Restrictions follow the values: changed networks or permissions are applied to the
            # existing app password, which keeps its secret.
            existing = managed[current]
            wanted = account["appPassword"]
            if not restrictions_match(existing, wanted):
                stalwart.update_app_password(account_id, existing["id"], {
                    "allowedIps": {ip: True for ip in wanted["allowedIps"]}, "permissions": wanted["permissions"]})
                log(name, f"restrictions of credential {current} updated")
            password = base64.b64decode(stored).decode()
            encoded = stored
            if any(data.get(k) != encoded for k in keys):
                secret["data"] = {**data, **{k: encoded for k in keys}}
                secret = kube.replace_secret(secret)
                log(name, f"keys {', '.join(keys)} updated with the recorded credential {current}")
            if config.get("smtpCheck"):
                smtp_check(config["smtpCheck"], address, password)
            log(name, f"credential {current} in place")
            return

        log(name, "creating an app password" if not current else f"credential {current} no longer exists in Stalwart; creating a new one")
        reference = secrets.token_hex(8)
        value = {"description": f"{marker} #{reference}", "allowedIps": {ip: True for ip in account["appPassword"]["allowedIps"]},
                 "permissions": account["appPassword"]["permissions"]}
        new_id, password = stalwart.create_app_password(account_id, value)
        if config.get("smtpCheck"):
            try:
                smtp_check(config["smtpCheck"], address, password)
            except Failure:
                stalwart.destroy_app_passwords(account_id, [new_id])
                raise
        encoded = base64.b64encode(password.encode()).decode()
        secret["data"] = {**data, **{k: encoded for k in keys}}
        secret["metadata"]["annotations"][CREDENTIAL] = reference
        secret = kube.replace_secret(secret)
        log(name, f"published credential {reference} to Secret {ns}/{secret_name}; applications pick it up when they restart")
    finally:
        try:
            latest = kube.get_secret(ns, secret_name)
            if latest["metadata"].get("annotations", {}).get(LOCK) == holder:
                latest["metadata"]["annotations"].pop(LOCK)
                kube.replace_secret(latest)
        except Failure as e:
            log(name, f"could not release the lock (it expires after {config['lockTimeoutSeconds']}s): {e}")


# --- Administrator account ----------------------------------------------------------------

def login_accepted(url, user, password, attempts=5, wait=3):
    """True when Stalwart accepts the login, False when it refuses it. Connection errors are
    retried: right after a restart the Service may not route to the new pods yet."""
    req = urllib.request.Request(url.rstrip("/") + "/jmap/session")
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=20):
                return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return False
            error = f"HTTP {e.code}"
        except OSError as e:
            error = str(e)
        if attempt < attempts:
            time.sleep(wait)
    raise Failure(f"Stalwart at {url}: {error}")


def roll(config, kube, stamp):
    """Restarts Stalwart, so it reads STALWART_RECOVERY_ADMIN again, and waits until it is ready.
    The stamp stays on the pod template: "recovery@..." while the pods may run with the recovery
    administrator, "done@..." once a rollout without it was requested."""
    r = config["restart"]
    kube.patch_statefulset(r["namespace"], r["statefulset"], {"spec": {"template": {"metadata": {"annotations": {BOOTSTRAP: stamp}}}}})
    wait_rollout(config, kube)


def wait_rollout(config, kube):
    r = config["restart"]
    deadline = time.time() + r["timeoutSeconds"]
    while not rolled_out(kube.get_statefulset(r["namespace"], r["statefulset"])):
        if time.time() > deadline:
            raise Failure(f"StatefulSet {r['statefulset']} did not become ready within {r['timeoutSeconds']}s")
        time.sleep(5)


def admin_credential(admin):
    """The Jobs' app password as a system account entry, for reconcile_account."""
    return {"id": "admin", "name": admin["name"], "address": admin["address"],
            "secret": {**admin["secret"], "keys": ["password"]},
            "appPassword": {"allowedIps": admin["allowedIps"], "permissions": {"@type": "Inherit"}}}


def decoded(data, key):
    return base64.b64decode(data[key]).decode() if data.get(key) else ""


def bootstrap(config, kube):
    admin = config["adminAccount"]
    url, ns, name = config["stalwartUrl"], admin["secret"]["namespace"], admin["secret"]["name"]
    data = kube.get_secret(ns, name).get("data") or {}
    password = decoded(data, "password")
    if password and login_accepted(url, admin["address"], password):
        r = config["restart"]
        statefulset = kube.get_statefulset(r["namespace"], r["statefulset"])
        stamp = statefulset["spec"]["template"]["metadata"].get("annotations", {}).get(BOOTSTRAP, "")
        if data.get(RECOVERY_KEY) or stamp.startswith("recovery@"):
            # An earlier run stopped before the pods restarted without the recovery
            # administrator (or one was added for an emergency): the pods may still have it.
            remove_recovery_admin(config, kube)
        elif not rolled_out(statefulset):
            # The rollout without it was requested, but may not have finished.
            log("admin", "waiting for the rollout without the recovery administrator")
            wait_rollout(config, kube)
        log("admin", f"account {admin['address']} in place")
        return

    log("admin", "no working password recorded (first run, database reset or revoked); bootstrapping"
        if not password else "the recorded password no longer works; bootstrapping")
    recovery = decoded(data, RECOVERY_KEY)
    if not recovery:
        # Random and only in this Secret: used by this Job, removed again below.
        recovery = f"bootstrap-{secrets.token_hex(4)}:{secrets.token_urlsafe(32)}"
        secret = kube.get_secret(ns, name)
        secret["data"] = {**(secret.get("data") or {}), RECOVERY_KEY: base64.b64encode(recovery.encode()).decode()}
        kube.replace_secret(secret)
    user, _, recovery_password = recovery.partition(":")
    if not login_accepted(url, user, recovery_password):
        log("admin", "restarting Stalwart with a temporary recovery administrator")
        roll(config, kube, f"recovery@{int(time.time())}")
        if not login_accepted(url, user, recovery_password):
            raise Failure("Stalwart does not accept the temporary recovery administrator after the restart")

    stalwart = Stalwart(url, user, recovery_password)
    stalwart.ensure_admin_account(config["release"], admin["name"], admin["domain"])
    if password:
        # A password Stalwart refuses but still knows (e.g. restricted otherwise): replace it.
        secret = kube.get_secret(ns, name)
        secret["data"] = {k: v for k, v in (secret.get("data") or {}).items() if k != "password"}
        kube.replace_secret(secret)
    reconcile_account({**config, "smtpCheck": None}, admin_credential(admin), kube, stalwart)
    password = decoded(kube.get_secret(ns, name).get("data") or {}, "password")
    if not login_accepted(url, admin["address"], password):
        raise Failure(f"Stalwart refuses the new app password of {admin['address']}")
    remove_recovery_admin(config, kube)
    if login_accepted(url, user, recovery_password):
        raise Failure("Stalwart still accepts the temporary recovery administrator after the restart")
    log("admin", f"account {admin['address']} in place; recovery administrator removed")


def remove_recovery_admin(config, kube):
    admin = config["adminAccount"]
    secret = kube.get_secret(admin["secret"]["namespace"], admin["secret"]["name"])
    secret["data"] = {k: v for k, v in (secret.get("data") or {}).items() if k != RECOVERY_KEY}
    kube.replace_secret(secret)
    log("admin", "restarting Stalwart without the temporary recovery administrator")
    roll(config, kube, f"done@{int(time.time())}")


def main():
    with open(os.environ.get("CONFIG_FILE", "/config/config.json")) as f:
        config = json.load(f)
    kube = Kubernetes()
    if sys.argv[1:] == ["bootstrap"]:
        try:
            bootstrap(config, kube)
        except Failure as e:
            log("admin", f"FAILED: {e}")
            sys.exit(1)
        sys.exit(0)
    stalwart = Stalwart(config["stalwartUrl"], os.environ["STALWART_USER"], os.environ["STALWART_PASSWORD"])
    if sys.argv[1:] == ["webui"]:
        try:
            webui(config, kube, stalwart)
        except Failure as e:
            log("webui", f"FAILED: {e}")
            sys.exit(1)
        sys.exit(0)
    try:
        if config.get("restart"):
            restart(config, kube, stalwart)
    except Failure as e:
        log("restart", f"FAILED: {e}")
        sys.exit(1)
    failed = False
    # App passwords of the administrator account for other clients: no SMTP check, they do not send.
    clients = (config.get("adminAccount") or {}).get("clients", [])
    for account, account_config in [(a, config) for a in config["accounts"]] + [(c, {**config, "smtpCheck": None}) for c in clients]:
        try:
            reconcile_account(account_config, account, kube, stalwart)
        except Failure as e:
            log(account["id"], f"FAILED: {e}")
            failed = True
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
