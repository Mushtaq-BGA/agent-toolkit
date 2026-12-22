# Workshop Admin Guide (`roles/workshop`)

Automates secure, multi-tenant provisioning and teardown for `N` external laptop participants (`user01`..`userNN`) on a single Intel® Xeon® cluster.

---

## 1. Configuration (`config.yaml` / `defaults/main.yaml`)

Enable the `workshop` component and set participant count and limits:

```yaml
workshop_enabled: true
workshop_user_count: 50          # Dynamic: provisions user01..userNN
workshop_sandbox_max_pods: "130" # Raise above (user_count + warmpool + router replicas) if >50 users
workshop_sandbox_router_replicas: 6
workshop_preclaim_sandboxes: true

# Per-user LiteLLM limits
workshop_user_rpm_limit: 60
workshop_user_max_budget: 20.0

# Read-only UI SSO (platform realm)
workshop_langfuse_sso_enabled: true
workshop_headlamp_viewer_enabled: true

# Where all workshop artifacts land in one bundle folder (defaults to ~/workshop-bundle)
workshop_bundle_dir: "{{ lookup('env', 'HOME') | default('/tmp', true) }}/workshop-bundle"
workshop_users_output_dir: "{{ workshop_bundle_dir }}/users"
workshop_cleanup_users_on_teardown: false
```

> **Note:** `pgvector` TLS must also be enabled (`pgvector_tls_enabled: true`) so `pg.<domain>:5432` enforces `sslmode=require`.

---

## 2. Pre-Workshop Setup (Admin Install)

Run the `workshop` role via `toolkit_manager.sh` / Ansible (`--tags workshop` or full deploy with `workshop_enabled: true`).

### What `install.yaml` does automatically:
1. **Gateway Exposure & TLS:**
   - Adds `pgvector-tcp` (`:5432`) and `redis-tls` (`:6379`, TLS-terminated using `gateway-wildcard-tls`) listeners to `eg-gateway` + `TCPRoute`s and Istio `AuthorizationPolicy` rules. Only one workshop-specific certificate (`pgvector-tls`, for PostgreSQL `STARTTLS`) is required.
   - Exposes `https://sandbox.<domain>` via `HTTPRoute` (`sandbox-external`), protected by `SecurityPolicy` (`sandbox-jwt-auth`) and a cluster `ResourceQuota`.
   - Scales `sandbox-router` to `workshop_sandbox_router_replicas` (default `6`).
2. **Per-User Provisioning (`provision_workshop_users.py`):**
   - **Keycloak:** Creates `user01`..`userNN` in `agent-toolkit` (for Sandbox JWTs) and `platform` (for read-only Langfuse `VIEWER` + Headlamp `platform-viewers`).
   - **LiteLLM:** Generates per-user virtual keys (`sk-...`) with `rpm_limit` and `max_budget` (admin endpoints remain blocked).
   - **PostgreSQL (`pgvector`):** Creates `userNN` + isolated `db_userNN`, revokes `PUBLIC` access to `postgres`/`agentdb`, and enforces `hostnossl ... reject` for `workshop_users` (TLS required).
   - **Redis Stack:** Creates per-user ACLs scoped to `userNN:*` (`-KEYS -SCAN -CLIENT -FLUSHALL -FLUSHDB -CONFIG -SHUTDOWN -ACL`) and runs `ACL SAVE`.
   - **Pre-Claimed Sandboxes & IDOR Lock:** Creates persistent `SandboxClaim`s (`workshop-user01`..`workshop-userNN`, labelled `app.kubernetes.io/managed-by=workshop`) and updates `SecurityPolicy/sandbox-jwt-auth` (`defaultAction: Deny`) so each user's JWT `preferred_username` can only access their assigned `X-Sandbox-ID`.
   - **Credentials & Bundle Output:** Writes everything into one folder (`workshop_bundle_dir`):
     - `users/`: `user01.env`..`userNN.env` + `summary.csv` (`0700` dir / `0600` files).
     - `notebooks/`: `01`–`06` `.ipynb`, `workshop_utils.py`, `requirements.txt`, `README.md`, and `gateway-ca.crt` (for automatic TLS verification).

---

## 3. Distribute to Participants

From `{{ workshop_bundle_dir }}`, give each participant:
1. Their assigned `users/userXX.env` file (one per participant).
2. The `notebooks/` folder (already includes `demos/` + `gateway-ca.crt`).

Participants should **not** receive `kubeconfig`, `summary.csv`, or any admin credentials.

---

## 4. Validate Before the Workshop

Run the built-in validation tasks (`--tags workshop` with `validate`, or `roles/workshop/tasks/validate.yaml`), which verify:
- `sandbox-external` HTTPRoute and `sandbox-jwt-auth` SecurityPolicy are accepted.
- `pgvector-external` and `redis-external` TCPRoutes exist and `sandbox-router` is ready.
- Expected `user01.env`..`userNN.env` files are generated.

---

## 5. Post-Workshop Teardown (Admin Cleanup)

Run teardown (`workshop_action=teardown` or `roles/workshop/tasks/teardown.yaml`):
- Deletes all `SandboxClaim`s labelled `app.kubernetes.io/managed-by=workshop` (releases all pre-claimed pods).
- Removes `sandbox-external`, `sandbox-jwt-auth`, `sandbox-workshop-quota`, DB `TCPRoute`s, Istio `AuthorizationPolicy` rules, and `eg-gateway` TCP/TLS listeners.
- When `workshop_cleanup_users_on_teardown: true`, also drops `db_user01`..`db_userNN` + roles in `pgvector`, unlinks `userNN:*` keys & deletes Redis ACLs, deletes LiteLLM virtual keys, deletes Keycloak workshop users, and removes `~/workshop-bundle`.
