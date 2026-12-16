# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Mint one long-lived workshop JWT per user. Runs as a one-off Job in the agent-api namespace.

Users sign in once here with a throwaway password; only the tokens are written back,
to a Secret this Job's service account may patch. Only user names are logged.
"""

import base64
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

SA = "/var/run/secrets/kubernetes.io/serviceaccount"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def mint(conf, user, password):
    body = urllib.parse.urlencode({
        "grant_type": "password", "client_id": conf["client_id"], "username": user,
        "password": password, "scope": "openid offline_access"}).encode()
    try:
        with OPENER.open(conf["token_url"], body, timeout=30) as resp:  # nosec B310
            token = json.loads(resp.read())["access_token"]
    except urllib.error.HTTPError as err:
        return None, err.code
    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
    return {"user": user, "mode": "jwt", "credential": token, "expires": int(claims["exp"])}, 200


def write_secret(namespace, name, tokens):
    with open(f"{SA}/token", encoding="utf-8") as fh:
        sa_token = fh.read().strip()
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    patch = {"data": {"tokens.json": base64.b64encode(json.dumps(tokens).encode()).decode()}}
    req = urllib.request.Request(
        f"https://{host}:{port}/api/v1/namespaces/{namespace}/secrets/{name}", method="PATCH",
        data=json.dumps(patch).encode(),
        headers={"Authorization": f"Bearer {sa_token}", "Content-Type": "application/merge-patch+json"})
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
    with opener.open(req, timeout=30) as resp:  # nosec B310
        return resp.status


def main():
    with open("/creds/users.json", encoding="utf-8") as fh:
        users = json.load(fh)
    with open("/app/settings.json", encoding="utf-8") as fh:
        conf = json.load(fh)
    tokens, failed = [], 0
    for u in users:
        entry, status = mint(conf, u["user"], u["password"])
        if entry:
            tokens.append(entry)
        failed += entry is None
        print(f"{u['user']}: {'ok' if entry else f'HTTP {status}'}")
    print(f"write {len(tokens)} tokens: HTTP {write_secret(conf['namespace'], conf['secret'], tokens)}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
