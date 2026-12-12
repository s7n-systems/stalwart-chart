#!/usr/bin/env python3
"""Checks that a WebUI bundle loads on the Stalwart version the chart ships (Chart.yaml
appVersion). Stalwart refuses a bundle whose manifest (stalwart-app.json) has another id, a major
version other than the one it supports, or a minServerVersion above its own version
(crates/common/src/manager/application.rs, verify_manifest).

Usage: python3 -I scripts/webui_compat.py <webui.zip> <Chart.yaml> [expected version]
"""
import json
import re
import sys
import zipfile

# WebUI major version each Stalwart major version loads. Extend it when Stalwart changes it.
WEBUI_MAJOR = {1: 2}


def version(text):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", text.strip())
    if not match:
        raise ValueError(f"not a version: {text!r}")
    return tuple(int(part) for part in match.groups())


def check(manifest, app_version, expected=None):
    """Problems as a list of strings; empty when the bundle loads."""
    problems = []
    server = version(app_version)
    if manifest.get("id") != "webui":
        problems.append(f"bundle id is {manifest.get('id')!r}, not 'webui'")
    try:
        bundle = version(manifest.get("version", ""))
    except ValueError as e:
        return problems + [f"bundle {e}"]
    major = WEBUI_MAJOR.get(server[0])
    if major is None:
        problems.append(f"no known WebUI major version for Stalwart {app_version}; extend WEBUI_MAJOR")
    elif bundle[0] != major:
        problems.append(f"Stalwart {app_version} loads WebUI {major}.x, the bundle is {manifest['version']}")
    if manifest.get("minServerVersion"):
        try:
            if version(manifest["minServerVersion"]) > server:
                problems.append(f"the bundle needs Stalwart {manifest['minServerVersion']}, the chart ships {app_version}")
        except ValueError as e:
            problems.append(f"minServerVersion {e}")
    if expected and version(expected) != bundle:
        problems.append(f"the bundle is {manifest['version']}, the chart pins {expected}")
    return problems


def main():
    if len(sys.argv) not in (3, 4):
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    manifest = json.loads(zipfile.ZipFile(sys.argv[1]).read("stalwart-app.json"))
    chart = open(sys.argv[2], encoding="utf-8").read()
    app_version = re.search(r'^appVersion:\s*"?([^"\s]+)"?\s*$', chart, re.M).group(1)
    problems = check(manifest, app_version, sys.argv[3] if len(sys.argv) == 4 else None)
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    if problems:
        sys.exit(1)
    print(f"OK: WebUI {manifest['version']} loads on Stalwart {app_version}")


if __name__ == "__main__":
    main()
