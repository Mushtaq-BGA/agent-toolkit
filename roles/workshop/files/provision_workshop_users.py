#!/usr/bin/env python3
"""Provision 50 isolated workshop users across Keycloak, LiteLLM, pgvector, and Redis."""

import argparse
import base64
import csv
import json
import os
import secrets
import ssl
import string
import subprocess
import urllib.error
import urllib.parse
import urllib.request


def run(cmd: list[str], input_text: str | None = None) -> str:
    res = subprocess.run(cmd, input=input_text, text=True, capture_output=True, check=True)
    return res.stdout.strip()


def k8s_secret_field(namespace: str, name: str, key: str) -> str:
    b64 = run(["kubectl", "get", "secret", name, "-n", namespace, "-o", f"jsonpath={{.data.{key}}}"])
    return base64.b64decode(b64).decode()


def gen_password(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def http_json(
    url: str,
    method: str = "GET",
    data: dict | list | None = None,
    form: dict | None = None,
    headers: dict | None = None,
    verify_tls: bool = False,
) -> tuple[int, dict | list | str]:
    hdrs = dict(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdrs.setdefault("Content-Type", "application/json")
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")

    ctx = None if verify_tls else ssl._create_unverified_context()
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, raw


def ensure_keycloak_client(kc_url: str, token: str, realm: str, client_id: str) -> None:
    hdrs = {"Authorization": f"Bearer {token}"}
    status, clients = http_json(f"{kc_url}/admin/realms/{realm}/clients?clientId={client_id}", headers=hdrs)
    if status == 200 and isinstance(clients, list) and clients:
        return
    payload = {
        "clientId": client_id,
        "enabled": True,
        "publicClient": True,
        "directAccessGrantsEnabled": True,
        "standardFlowEnabled": True,
        "protocol": "openid-connect",
        "protocolMappers": [
            {
                "name": f"audience-{client_id}",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "config": {
                    "included.client.audience": client_id,
                    "access.token.claim": "true",
                    "id.token.claim": "false",
                },
            }
        ],
    }
    code, resp = http_json(f"{kc_url}/admin/realms/{realm}/clients", method="POST", data=payload, headers=hdrs)
    if code not in (201, 409):
        raise RuntimeError(f"Failed creating Keycloak client {client_id}: {code} {resp}")


def ensure_keycloak_user(kc_url: str, token: str, realm: str, username: str, password: str) -> str:
    hdrs = {"Authorization": f"Bearer {token}"}
    status, users = http_json(f"{kc_url}/admin/realms/{realm}/users?username={username}&exact=true", headers=hdrs)
    if status == 200 and isinstance(users, list) and users:
        uid = users[0]["id"]
    else:
        payload = {
            "username": username,
            "enabled": True,
            "emailVerified": True,
            "email": f"{username}@workshop.local",
            "firstName": "Workshop",
            "lastName": username,
        }
        code, resp = http_json(f"{kc_url}/admin/realms/{realm}/users", method="POST", data=payload, headers=hdrs)
        if code not in (201, 409):
            raise RuntimeError(f"Failed creating user {username}: {code} {resp}")
        _, users = http_json(f"{kc_url}/admin/realms/{realm}/users?username={username}&exact=true", headers=hdrs)
        uid = users[0]["id"]

    cred = {"type": "password", "value": password, "temporary": False}
    code, resp = http_json(
        f"{kc_url}/admin/realms/{realm}/users/{uid}/reset-password", method="PUT", data=cred, headers=hdrs
    )
    if code not in (200, 204):
        raise RuntimeError(f"Failed setting password for {username}: {code} {resp}")
    return uid


def ensure_keycloak_group_member(kc_url: str, token: str, realm: str, user_id: str, group_name: str) -> None:
    hdrs = {"Authorization": f"Bearer {token}"}
    status, groups = http_json(f"{kc_url}/admin/realms/{realm}/groups?search={group_name}", headers=hdrs)
    if status != 200 or not isinstance(groups, list):
        raise RuntimeError(f"Failed listing groups in {realm}: {status} {groups}")
    match = [g for g in groups if g.get("name") == group_name]
    if not match:
        raise RuntimeError(f"Group '{group_name}' not found in realm '{realm}'")
    gid = match[0]["id"]
    code, resp = http_json(f"{kc_url}/admin/realms/{realm}/users/{user_id}/groups/{gid}", method="PUT", headers=hdrs)
    if code not in (200, 204):
        raise RuntimeError(f"Failed adding user {user_id} to {group_name}: {code} {resp}")


def generate_litellm_key(litellm_url: str, master_key: str, username: str, rpm_limit: int, max_budget: float) -> str:
    hdrs = {"Authorization": f"Bearer {master_key}"}
    alias = f"workshop-{username}"
    payload = {
        "user_id": username,
        "key_alias": alias,
        "rpm_limit": rpm_limit,
        "max_budget": max_budget,
    }
    code, resp = http_json(f"{litellm_url}/key/generate", method="POST", data=payload, headers=hdrs)
    if code == 400 and "already exists" in str(resp):
        http_json(f"{litellm_url}/key/delete", method="POST", data={"key_aliases": [alias]}, headers=hdrs)
        code, resp = http_json(f"{litellm_url}/key/generate", method="POST", data=payload, headers=hdrs)
    if code != 200 or "key" not in resp:
        raise RuntimeError(f"Failed generating LiteLLM key for {username}: {code} {resp}")
    return resp["key"]


def provision_pgvector_user(pg_pod: str, pg_admin_user: str, pg_admin_pw: str, username: str, password: str) -> str:
    db_name = f"db_{username}"
    sql = f"""
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'workshop_users') THEN
    CREATE ROLE workshop_users NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{username}') THEN
    CREATE ROLE {username} LOGIN PASSWORD '{password}' NOSUPERUSER NOCREATEDB NOCREATEROLE;
  ELSE
    ALTER ROLE {username} WITH PASSWORD '{password}';
  END IF;
  GRANT workshop_users TO {username};
END $$;
"""
    run(["kubectl", "exec", "-i", "-n", "pgvector", pg_pod, "--", "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1"], input_text=sql)

    exists = run(["kubectl", "exec", "-n", "pgvector", pg_pod, "--", "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", "postgres", "-tAc", f"SELECT 1 FROM pg_database WHERE datname='{db_name}'"])
    if exists != "1":
        run(["kubectl", "exec", "-n", "pgvector", pg_pod, "--", "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", "postgres", "-c", f"CREATE DATABASE {db_name} OWNER {username};"])

    db_sql = f"""
REVOKE CONNECT ON DATABASE {db_name} FROM PUBLIC;
GRANT CONNECT ON DATABASE {db_name} TO {username};
CREATE EXTENSION IF NOT EXISTS vector;
"""
    run(["kubectl", "exec", "-i", "-n", "pgvector", pg_pod, "--", "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", db_name, "-v", "ON_ERROR_STOP=1"], input_text=db_sql)
    return db_name


def harden_pgvector(pg_pod: str, pg_admin_user: str, pg_admin_pw: str) -> None:
    """Restrict default DBs and reject non-TLS connections from workshop_users."""
    run([
        "kubectl", "exec", "-i", "-n", "pgvector", pg_pod, "--",
        "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1",
    ], input_text="REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;\nREVOKE CONNECT ON DATABASE agentdb FROM PUBLIC;\n")
    hba_script = (
        "hba=/var/lib/postgresql/data/pg_hba.conf; "
        "grep -q 'hostnossl all +workshop_users all reject' \"$hba\" || "
        "sed -i '/^host all all all/i hostnossl all +workshop_users all reject' \"$hba\""
    )
    run(["kubectl", "exec", "-n", "pgvector", pg_pod, "--", "sh", "-c", hba_script])
    run(["kubectl", "exec", "-n", "pgvector", pg_pod, "--", "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", "postgres", "-c", "SELECT pg_reload_conf();"])


def provision_redis_user(redis_pod: str, redis_admin_pw: str, username: str, password: str) -> None:
    cmd = [
        "kubectl", "exec", "-n", "redis", redis_pod, "--",
        "redis-cli", "-a", redis_admin_pw, "--no-auth-warning",
        "ACL", "SETUSER", username, "on", f">{password}",
        f"~{username}:*", "+@read", "+@write", "+@search", "+@connection",
        "-KEYS", "-SCAN", "-CLIENT", "-FLUSHALL", "-FLUSHDB", "-CONFIG", "-SHUTDOWN", "-ACL",
    ]
    run(cmd)


def apply_sandbox_acl_policy(sandbox_map: dict[str, str], namespace: str = "agent-sandbox-system") -> None:
    """Bind each authenticated Keycloak user to their pre-claimed SANDBOX_ID in SecurityPolicy."""
    rules = []
    for user, sb_id in sorted(sandbox_map.items()):
        rules.append({
            "name": f"allow-{user}",
            "action": "Allow",
            "principal": {
                "headers": [{"name": "x-sandbox-id", "values": [sb_id]}],
                "jwt": {
                    "provider": "keycloak",
                    "claims": [{"name": "preferred_username", "values": [user]}],
                },
            },
        })
    patch = json.dumps({"spec": {"authorization": {"defaultAction": "Deny", "rules": rules}}})
    run(["kubectl", "patch", "securitypolicy", "sandbox-jwt-auth", "-n", namespace, "--type=merge", "-p", patch])


def teardown_workshop_users(args: argparse.Namespace) -> None:
    """Remove per-user DBs/roles, Redis keys/ACLs, LiteLLM keys, and Keycloak users."""
    kc_url = f"https://keycloak.{args.domain}"
    litellm_url = f"https://{args.litellm_host}.{args.domain}"

    pg_pod = run(["kubectl", "get", "pod", "-n", "pgvector", "-l", "app.kubernetes.io/name=pgvector", "-o", "jsonpath={.items[0].metadata.name}"])
    pg_admin_user = k8s_secret_field("pgvector", "pgvector-credentials", "POSTGRES_USER")
    pg_admin_pw = k8s_secret_field("pgvector", "pgvector-credentials", "POSTGRES_PASSWORD")
    redis_pod = "redis-stack-server-0"
    redis_admin_pw = k8s_secret_field("redis", "redis-stack-server-credentials", "REDIS_PASSWORD")

    # 1. PostgreSQL: drop per-user DBs, roles, workshop_users group, and pg_hba rule
    drop_sql = ""
    for i in range(1, args.count + 1):
        u = f"user{i:02d}"
        drop_sql += f"DROP DATABASE IF EXISTS db_{u} WITH (FORCE);\nDROP ROLE IF EXISTS {u};\n"
    drop_sql += "DROP ROLE IF EXISTS workshop_users;\n"
    run(["kubectl", "exec", "-i", "-n", "pgvector", pg_pod, "--", "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", "postgres"], input_text=drop_sql)
    run(["kubectl", "exec", "-n", "pgvector", pg_pod, "--", "sh", "-c", "sed -i '/hostnossl all +workshop_users all reject/d' /var/lib/postgresql/data/pg_hba.conf"])
    run(["kubectl", "exec", "-n", "pgvector", pg_pod, "--", "env", f"PGPASSWORD={pg_admin_pw}", "psql", "-U", pg_admin_user, "-d", "postgres", "-c", "SELECT pg_reload_conf();"])

    # 2. Redis: unlink userNN:* keys, delete ACL users, and save ACL
    lua_del = "local c=0 for _,k in ipairs(redis.call('KEYS', ARGV[1])) do redis.call('UNLINK', k) c=c+1 end return c"
    for i in range(1, args.count + 1):
        u = f"user{i:02d}"
        run(["kubectl", "exec", "-n", "redis", redis_pod, "--", "redis-cli", "-a", redis_admin_pw, "--no-auth-warning", "EVAL", lua_del, "0", f"{u}:*"])
        run(["kubectl", "exec", "-n", "redis", redis_pod, "--", "redis-cli", "-a", redis_admin_pw, "--no-auth-warning", "ACL", "DELUSER", u])
    run(["kubectl", "exec", "-n", "redis", redis_pod, "--", "redis-cli", "-a", redis_admin_pw, "--no-auth-warning", "ACL", "SAVE"])

    # 3. LiteLLM: delete per-user virtual keys and users
    if args.auth_mode == "litellm":
        master_key = k8s_secret_field("litellm", "litellm-master-key", "master_key")
        hdrs = {"Authorization": f"Bearer {master_key}"}
        aliases = [f"workshop-user{i:02d}" for i in range(1, args.count + 1)]
        http_json(f"{litellm_url}/key/delete", method="POST", data={"key_aliases": aliases}, headers=hdrs)
        user_ids = [f"user{i:02d}" for i in range(1, args.count + 1)] + ["workshop-viewer"]
        http_json(f"{litellm_url}/user/delete", method="POST", data={"user_ids": user_ids}, headers=hdrs)

    # 4. Keycloak: delete workshop users in agent-toolkit and platform realms
    kc_admin_user = k8s_secret_field("keycloak", "keycloak-admin-secret", "username")
    kc_admin_pw = k8s_secret_field("keycloak", "keycloak-admin-secret", "password")
    status, tok_resp = http_json(
        f"{kc_url}/realms/master/protocol/openid-connect/token",
        method="POST",
        form={"client_id": "admin-cli", "grant_type": "password", "username": kc_admin_user, "password": kc_admin_pw},
    )
    if status == 200 and "access_token" in tok_resp:
        kc_token = tok_resp["access_token"]
        realms = [args.realm] + ([] if args.skip_platform_realm else ["platform"])
        for i in range(1, args.count + 1):
            if i % 20 == 1 and i > 1:
                _, tok_resp = http_json(
                    f"{kc_url}/realms/master/protocol/openid-connect/token",
                    method="POST",
                    form={"client_id": "admin-cli", "grant_type": "password", "username": kc_admin_user, "password": kc_admin_pw},
                )
                kc_token = tok_resp["access_token"]
            u = f"user{i:02d}"
            for rlm in realms:
                st, users = http_json(f"{kc_url}/admin/realms/{rlm}/users?username={u}&exact=true", headers={"Authorization": f"Bearer {kc_token}"})
                if st == 200 and isinstance(users, list) and users:
                    http_json(f"{kc_url}/admin/realms/{rlm}/users/{users[0]['id']}", method="DELETE", headers={"Authorization": f"Bearer {kc_token}"})
    print(f"Teardown complete for user01..user{args.count:02d} across Postgres, Redis, LiteLLM, and Keycloak.")


def preclaim_sandbox(username: str, namespace: str = "agent-sandbox-system", warmpool: str = "python-pool") -> str:
    """Create a persistent per-user SandboxClaim from the warmpool and return its Sandbox ID."""
    import time

    claim_name = f"workshop-{username}"
    manifest = json.dumps({
        "apiVersion": "extensions.agents.x-k8s.io/v1beta1",
        "kind": "SandboxClaim",
        "metadata": {
            "name": claim_name,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/managed-by": "workshop", "workshop-user": username},
        },
        "spec": {"warmPoolRef": {"name": warmpool}},
    })
    run(["kubectl", "apply", "-f", "-"], input_text=manifest)
    deadline = time.time() + 120
    while time.time() < deadline:
        raw = run(["kubectl", "get", "sandboxclaim", claim_name, "-n", namespace, "-o", "json"])
        st = json.loads(raw).get("status") or {}
        conds = st.get("conditions") or []
        if any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds):
            sb = st.get("sandbox") or {}
            return sb.get("name") or sb.get("Name") or claim_name
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for SandboxClaim {claim_name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision isolated workshop users.")
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--domain", default="example.com")
    parser.add_argument("--auth-mode", choices=["litellm", "keycloak"], default="litellm")
    parser.add_argument("--litellm-host", default="agents")
    parser.add_argument("--inference-host", default="inference")
    parser.add_argument("--realm", default="agent-toolkit")
    parser.add_argument("--client-id", default="agent-toolkit-client")
    parser.add_argument("--rpm-limit", type=int, default=15)
    parser.add_argument("--max-budget", type=float, default=20.0)
    parser.add_argument("--skip-platform-realm", action="store_true", help="Do not sync users to platform realm (disables Langfuse UI SSO)")
    parser.add_argument("--headlamp-viewer", action="store_true", help="Add users to platform-viewers group for read-only Headlamp access")
    parser.add_argument("--preclaim-sandboxes", action="store_true", help="Pre-claim one dedicated SandboxClaim per user from python-pool")
    parser.add_argument("--teardown", action="store_true", help="Delete provisioned user DBs, Redis ACLs/keys, LiteLLM keys, and Keycloak users")
    parser.add_argument("--output-dir", default="/home/sysadmin/workshop-users")
    args = parser.parse_args()

    if args.teardown:
        teardown_workshop_users(args)
        return

    os.makedirs(args.output_dir, mode=0o700, exist_ok=True)
    os.chmod(args.output_dir, 0o700)
    kc_url = f"https://keycloak.{args.domain}"
    litellm_url = f"https://{args.litellm_host}.{args.domain}"
    api_base_url = f"{litellm_url}/v1" if args.auth_mode == "litellm" else f"https://{args.inference_host}.{args.domain}/v1"

    kc_admin_user = k8s_secret_field("keycloak", "keycloak-admin-secret", "username")
    kc_admin_pw = k8s_secret_field("keycloak", "keycloak-admin-secret", "password")
    litellm_master_key = (
        k8s_secret_field("litellm", "litellm-master-key", "master_key")
        if args.auth_mode == "litellm"
        else ""
    )
    pg_admin_user = k8s_secret_field("pgvector", "pgvector-credentials", "POSTGRES_USER")
    pg_admin_pw = k8s_secret_field("pgvector", "pgvector-credentials", "POSTGRES_PASSWORD")
    redis_admin_pw = k8s_secret_field("redis", "redis-stack-server-credentials", "REDIS_PASSWORD")

    pg_pod = run(["kubectl", "get", "pod", "-n", "pgvector", "-l", "app.kubernetes.io/name=pgvector", "-o", "jsonpath={.items[0].metadata.name}"])
    redis_pod = "redis-stack-server-0"

    status, tok_resp = http_json(
        f"{kc_url}/realms/master/protocol/openid-connect/token",
        method="POST",
        form={"client_id": "admin-cli", "grant_type": "password", "username": kc_admin_user, "password": kc_admin_pw},
    )
    if status != 200 or "access_token" not in tok_resp:
        raise RuntimeError(f"Keycloak admin login failed: {status} {tok_resp}")
    kc_token = tok_resp["access_token"]
    ensure_keycloak_client(kc_url, kc_token, args.realm, args.client_id)

    if args.auth_mode == "litellm":
        # Create a shared read-only LiteLLM viewer user (idempotent)
        http_json(
            f"{litellm_url}/user/new",
            method="POST",
            data={"user_id": "workshop-viewer", "user_email": "viewer@workshop.local", "user_role": "proxy_admin_viewer", "auto_create_key": True},
            headers={"Authorization": f"Bearer {litellm_master_key}"},
        )

    rows = []
    sandbox_map: dict[str, str] = {}
    for i in range(1, args.count + 1):
        if i % 20 == 1 and i > 1:
            _, tok_resp = http_json(
                f"{kc_url}/realms/master/protocol/openid-connect/token",
                method="POST",
                form={"client_id": "admin-cli", "grant_type": "password", "username": kc_admin_user, "password": kc_admin_pw},
            )
            kc_token = tok_resp["access_token"]
        username = f"user{i:02d}"
        kc_pw = gen_password()
        db_pw = gen_password()
        redis_pw = gen_password()

        ensure_keycloak_user(kc_url, kc_token, args.realm, username, kc_pw)
        if not args.skip_platform_realm:
            # Also provision into `platform` realm for read-only Langfuse UI VIEWER SSO
            plat_uid = ensure_keycloak_user(kc_url, kc_token, "platform", username, kc_pw)
            if args.headlamp_viewer:
                ensure_keycloak_group_member(kc_url, kc_token, "platform", plat_uid, "platform-viewers")
        vkey = (
            generate_litellm_key(litellm_url, litellm_master_key, username, args.rpm_limit, args.max_budget)
            if args.auth_mode == "litellm"
            else "use-keycloak-jwt"
        )
        db_name = provision_pgvector_user(pg_pod, pg_admin_user, pg_admin_pw, username, db_pw)
        provision_redis_user(redis_pod, redis_admin_pw, username, redis_pw)
        sandbox_id = preclaim_sandbox(username) if args.preclaim_sandboxes else ""

        env_lines = [
            f"WORKSHOP_USER={username}",
            f"AUTH_MODE={args.auth_mode}",
            f"OPENAI_API_BASE={api_base_url}",
            f"OPENAI_API_KEY={vkey}",
            f"KEYCLOAK_TOKEN_URL={kc_url}/realms/{args.realm}/protocol/openid-connect/token",
            f"KEYCLOAK_CLIENT_ID={args.client_id}",
            f"KEYCLOAK_USERNAME={username}",
            f"KEYCLOAK_PASSWORD={kc_pw}",
            f"SANDBOX_URL=https://sandbox.{args.domain}",
            f"DATABASE_URL=postgresql://{username}:{db_pw}@pg.{args.domain}:5432/{db_name}?sslmode=require",
            f"REDIS_URL=rediss://{username}:{redis_pw}@redis.{args.domain}:6379",
            f"REDIS_PREFIX={username}:",
            f"LANGFUSE_URL=https://langfuse.{args.domain}",
            f"HEADLAMP_URL=https://headlamp.{args.domain}",
            f"LITELLM_UI_URL=https://litellm-ui.{args.domain}",
        ]
        if sandbox_id:
            sandbox_map[username] = sandbox_id
            env_lines.extend([f"SANDBOX_ID={sandbox_id}", "SANDBOX_NAMESPACE=agent-sandbox-system"])
        env_content = "\n".join(env_lines) + "\n"
        env_path = os.path.join(args.output_dir, f"{username}.env")
        with open(env_path, "w", encoding="utf-8") as fh:
            fh.write(env_content)
        os.chmod(env_path, 0o600)

        rows.append([username, kc_pw, vkey, db_name, db_pw, redis_pw])
        print(f"[{i}/{args.count}] Provisioned {username}")

    harden_pgvector(pg_pod, pg_admin_user, pg_admin_pw)
    if sandbox_map:
        apply_sandbox_acl_policy(sandbox_map)
    run(["kubectl", "exec", "-n", "redis", redis_pod, "--", "redis-cli", "-a", redis_admin_pw, "--no-auth-warning", "ACL", "SAVE"])

    csv_path = os.path.join(args.output_dir, "summary.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["username", "keycloak_password", "litellm_vkey", "pg_database", "pg_password", "redis_password"])
        writer.writerows(rows)
    os.chmod(csv_path, 0o600)
    print(f"Done. Per-user .env files and summary written to {args.output_dir}")


if __name__ == "__main__":
    main()
