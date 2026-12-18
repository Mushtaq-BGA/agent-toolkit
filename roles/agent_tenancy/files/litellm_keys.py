# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Register or revoke workshop keys in LiteLLM. Runs as a one-off Job next to LiteLLM.

Keys are chosen by Ansible and mounted from a Secret; only user names are logged.
"""

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("LITELLM_URL", "http://litellm:4000").rstrip("/")
MASTER = os.environ["LITELLM_MASTER_KEY"]
ACTION = os.environ.get("ACTION", "register")


def call(method, path, body=None):
    req = urllib.request.Request(BASE + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {MASTER}", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=30) as resp:  # nosec B310
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as err:
        return err.code, None


def alias(user):
    return f"agent-tenancy-{user['user']}"


def main():
    with open("/creds/users.json", encoding="utf-8") as fh:
        users = json.load(fh)
    with open("/app/settings.json", encoding="utf-8") as fh:
        conf = json.load(fh)
    flag = conf["metadata_flag"]
    settings = {"max_budget": conf["max_budget"], "rpm_limit": conf["rpm_limit"], "models": conf["models"]}
    failed = 0
    if ACTION == "revoke":
        # By alias, one user at a time: also removes keys the stored credentials lost track of.
        for u in users:
            status, _ = call("POST", "/key/delete", {"key_aliases": [alias(u)]})
            failed += status not in (200, 404)
            print(f"revoke {u['user']}: HTTP {status}")
        sys.exit(1 if failed else 0)
    for u in users:
        meta = {flag: True, "tenant": u["user"], "managed_by": "agent_tenancy"}
        status, _ = call("GET", f"/key/info?key={u['credential']}")
        if status == 200:
            # Existing key: refresh limits; its expiry stays as first issued.
            status, _ = call("POST", "/key/update", {"key": u["credential"], "metadata": meta, **settings})
        else:
            # A stale key may still hold the alias, and aliases must be unique.
            call("POST", "/key/delete", {"key_aliases": [alias(u)]})
            status, _ = call("POST", "/key/generate", {
                "key": u["credential"], "user_id": u["user"], "key_alias": alias(u),
                "duration": conf["duration"], "metadata": meta, **settings})
        ok = status == 200
        failed += not ok
        print(f"{u['user']}: {'ok' if ok else f'HTTP {status}'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
