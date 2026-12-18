# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for roles/agent_api/files/agent_api.py (stdlib unittest, no cluster)."""

import base64
import importlib.util
import json
import pathlib
import socket
import struct
import sys
import unittest
from datetime import datetime, timezone
from dataclasses import replace

SRC = pathlib.Path(__file__).resolve().parents[2] / "roles" / "agent_api" / "files" / "agent_api.py"
spec = importlib.util.spec_from_file_location("agent_api", SRC)
api = importlib.util.module_from_spec(spec)
sys.modules["agent_api"] = api  # dataclasses resolve types through sys.modules
spec.loader.exec_module(api)

NOW = 1_800_000_000.0
BASE = api.Settings(
    auth_mode="litellm_vkey", litellm_url="http://litellm:4000", key_metadata_flag="agent_api",
    jwt_issuer="https://kc/realms/inference", jwt_audience="inference-client",
    userinfo_url="http://kc/userinfo", required_group="", sandbox_namespace="sbx", warmpool="pool",
    router_url="http://router:8080", redis_host="r", redis_port=6379, redis_password="",
    max_sandboxes=2, default_ttl=3600, max_ttl=7200, max_exec_timeout=120, max_body=1024,
    max_output=100, max_kv_keys=2, max_value=64, max_collections=1, max_docs=2, max_dim=8,
    auth_cache_ttl=60, ready_timeout=1)


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


class Fetch:
    """Records calls and answers from a queue of (status, body)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, method, url, headers=None, body=None, timeout=30, context=None, max_bytes=None):
        self.calls.append((method, url, headers, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def vkey_info(**over):
    info = {"user_id": "alice", "blocked": None, "expires": None, "metadata": {"agent_api": True}}
    info.update(over)
    return 200, {"key": "hashed", "info": info}


class VkeyAuthTest(unittest.TestCase):
    def auth(self, *answers):
        self.fetch = Fetch(*answers)
        return api.Authenticator(BASE, fetch=self.fetch, clock=lambda: NOW)

    def test_valid_key_and_cache(self):
        a = self.auth(vkey_info())
        self.assertEqual(a.authenticate("Bearer sk-abc").user, "alice")
        self.assertEqual(a.authenticate("Bearer sk-abc").user, "alice")
        self.assertEqual(len(self.fetch.calls), 1)
        self.assertEqual(self.fetch.calls[0][2]["Authorization"], "Bearer sk-abc")

    def test_rejections(self):
        cases = [
            ("Bearer sk-x", (401, None), 401),
            ("Bearer sk-x", vkey_info(blocked=True), 401),
            ("Bearer sk-x", vkey_info(metadata={}), 403),
            ("Bearer sk-x", vkey_info(user_id=""), 403),
            ("Bearer sk-x", vkey_info(user_id="bad user"), 403),
            ("Bearer sk-x", vkey_info(expires="2020-01-01T00:00:00Z"), 401),
        ]
        for header, answer, status in cases:
            with self.subTest(answer=answer):
                with self.assertRaises(api.ApiError) as ctx:
                    self.auth(answer).authenticate(header)
                self.assertEqual(ctx.exception.status, status)

    def test_no_lookup_for_malformed(self):
        for header in (None, "", "Basic x", "Bearer ", "Bearer eyJ.not-a-key", "Bearer sk-" + "a" * 9000):
            with self.subTest(header=header):
                a = self.auth()
                with self.assertRaises(api.ApiError) as ctx:
                    a.authenticate(header)
                self.assertEqual(ctx.exception.status, 401)
                self.assertEqual(self.fetch.calls, [])

    def test_cache_bounded_by_key_expiry(self):
        a = self.auth(vkey_info(expires="2027-01-15T08:00:10+00:00"), vkey_info())
        a.authenticate("Bearer sk-abc")
        until = list(a._cache.values())[0][1]
        self.assertLessEqual(until, NOW + 60)


class JwtAuthTest(unittest.TestCase):
    S = replace(BASE, auth_mode="jwt")
    GOOD = {"iss": "https://kc/realms/inference", "aud": ["inference-client"], "sub": "s1",
            "exp": NOW + 300, "preferred_username": "bob"}

    def auth(self, *answers, settings=None):
        self.fetch = Fetch(*answers)
        return api.Authenticator(settings or self.S, fetch=self.fetch, clock=lambda: NOW)

    def test_valid(self):
        a = self.auth((200, {"sub": "s1", "preferred_username": "bob"}))
        self.assertEqual(a.authenticate("Bearer " + jwt(self.GOOD)).user, "bob")
        self.assertEqual(self.fetch.calls[0][1], "http://kc/userinfo")

    def test_azp_counts_as_audience(self):
        claims = dict(self.GOOD, aud="account", azp="inference-client")
        a = self.auth((200, {"sub": "s1", "preferred_username": "bob"}))
        self.assertEqual(a.authenticate("Bearer " + jwt(claims)).user, "bob")

    def test_claim_rejections_skip_keycloak(self):
        for over in ({"iss": "https://evil"}, {"aud": ["other"]}, {"exp": NOW - 1}, {"exp": "soon"}):
            with self.subTest(over=over):
                a = self.auth()
                with self.assertRaises(api.ApiError) as ctx:
                    a.authenticate("Bearer " + jwt(dict(self.GOOD, **over)))
                self.assertEqual(ctx.exception.status, 401)
                self.assertEqual(self.fetch.calls, [])

    def test_keycloak_rejections(self):
        for answer in ((401, None), (200, {"sub": "other", "preferred_username": "bob"})):
            with self.subTest(answer=answer):
                with self.assertRaises(api.ApiError) as ctx:
                    self.auth(answer).authenticate("Bearer " + jwt(self.GOOD))
                self.assertEqual(ctx.exception.status, 401)

    def test_required_group(self):
        s = replace(self.S, required_group="workshop")
        ok = self.auth((200, {"sub": "s1", "preferred_username": "bob", "groups": ["/workshop"]}), settings=s)
        self.assertEqual(ok.authenticate("Bearer " + jwt(self.GOOD)).user, "bob")
        no = self.auth((200, {"sub": "s1", "preferred_username": "bob", "groups": []}), settings=s)
        with self.assertRaises(api.ApiError) as ctx:
            no.authenticate("Bearer " + jwt(self.GOOD))
        self.assertEqual(ctx.exception.status, 403)

    def test_garbage_token(self):
        for token in ("a.b", "a.!!!.c", "a." + base64.urlsafe_b64encode(b"[1]").decode() + ".c"):
            with self.subTest(token=token):
                with self.assertRaises(api.ApiError):
                    self.auth().authenticate("Bearer " + token)


class FakeKube:
    def __init__(self):
        self.claims = {}

    def list_claims(self, owner, purpose=None):
        return [c for c in self.claims.values()
                if c["metadata"]["labels"][api.OWNER_LABEL] == owner
                and (purpose is None or c["metadata"]["labels"][api.PURPOSE_LABEL] == purpose)]

    def get_claim(self, name):
        return self.claims.get(name)

    def create_claim(self, body):
        body["status"] = {"sandbox": {"name": "pool-abc"}, "conditions": [{"type": "Ready", "status": "True"}]}
        self.claims[body["metadata"]["name"]] = body
        return body

    def delete_claim(self, name):
        self.claims.pop(name, None)

    def wait_ready(self, name, timeout):
        self.waits = getattr(self, "waits", 0) + 1
        return self.claims.get(name)


ALICE, BOB = api.Identity("alice"), api.Identity("bob")


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.kube = FakeKube()
        self.fetch = Fetch()
        self.sbx = api.Sandboxes(BASE, self.kube, fetch=self.fetch, sleep=lambda _: None)
        api.Kube.token = staticmethod(lambda: "sa-token")

    def test_create_labels_ttl_and_limit(self):
        view = self.sbx.create(ALICE, 600)
        claim = self.kube.claims[view["id"]]
        self.assertRegex(view["id"], api.SANDBOX_ID_RE)
        self.assertEqual(claim["metadata"]["labels"][api.OWNER_LABEL], ALICE.owner)
        self.assertEqual(claim["spec"]["lifecycle"]["shutdownPolicy"], "Delete")
        self.assertEqual(claim["spec"]["warmPoolRef"], {"name": "pool"})
        self.sbx.create(ALICE)
        with self.assertRaises(api.ApiError) as ctx:
            self.sbx.create(ALICE)
        self.assertEqual(ctx.exception.status, 429)
        self.sbx.create(BOB)  # limits are per user

    def test_ttl_bounds(self):
        for ttl in (59, 7201, "600", 1.5):
            with self.subTest(ttl=ttl), self.assertRaises(api.ApiError):
                self.sbx.create(ALICE, ttl)

    def test_other_users_sandbox_is_not_found(self):
        sid = self.sbx.create(ALICE)["id"]
        for call in (lambda: self.sbx.execute(BOB, sid, "id", None), lambda: self.sbx.delete(BOB, sid)):
            with self.assertRaises(api.ApiError) as ctx:
                call()
            self.assertEqual(ctx.exception.status, 404)
        self.assertIn(sid, self.kube.claims)
        self.assertEqual(self.fetch.calls, [])

    def test_bad_ids_never_reach_kubernetes(self):
        for sid in ("../x", "u-zzzz", "python-pool-abc", "u-0123456789-ABCDEFGH"):
            with self.subTest(sid=sid), self.assertRaises(api.ApiError):
                self.sbx.execute(ALICE, sid, "id", None)

    def test_exec_headers_retry_and_caps(self):
        sid = self.sbx.create(ALICE)["id"]
        self.fetch.answers = [(502, None), OSError("reset"), (200, {"stdout": "x" * 500, "stderr": "", "exit_code": 0})]
        out = self.sbx.execute(ALICE, sid, "echo", 999)
        self.assertEqual(len(out["stdout"]), 100)
        method, url, headers, body = self.fetch.calls[-1]
        self.assertEqual(url, "http://router:8080/execute")
        self.assertEqual(headers["X-Sandbox-ID"], "pool-abc")
        self.assertEqual(headers["Authorization"], "Bearer sa-token")
        self.assertEqual(body["timeout_seconds"], 120)

    def test_exec_gives_up(self):
        sid = self.sbx.create(ALICE)["id"]
        self.fetch.answers = [(502, None)] * 5
        with self.assertRaises(api.ApiError) as ctx:
            self.sbx.execute(ALICE, sid, "id", None)
        self.assertEqual(ctx.exception.status, 502)

    def test_session_reuses_mcp_sandbox(self):
        first = self.sbx.session(ALICE)
        self.assertEqual(self.sbx.session(ALICE), first)
        self.assertNotEqual(self.sbx.session(BOB), first)

    def test_session_reuses_existing_api_sandbox(self):
        api_sid = self.sbx.create(BOB)["id"]
        self.assertEqual(self.sbx.session(BOB), api_sid)
        self.assertEqual(len(self.kube.list_claims(BOB.owner)), 1)


class KubeListTest(unittest.TestCase):
    def test_terminating_claims_are_ignored(self):
        k = api.Kube("sbx", host="https://k8s")
        items = [{"metadata": {"name": "a"}}, {"metadata": {"name": "b", "deletionTimestamp": "2026-01-01T00:00:00Z"}}]
        k._req = lambda method, path, body=None: (200, {"items": items})
        self.assertEqual([c["metadata"]["name"] for c in k.list_claims("o")], ["a"])


class CommandTest(unittest.TestCase):
    def test_build(self):
        self.assertEqual(api.build_command({"code": "print('a b')"}), "python3 -c 'print('\"'\"'a b'\"'\"')'")
        self.assertEqual(api.build_command({"code": "ls | wc", "language": "shell"}), "sh -c 'ls | wc'")
        self.assertEqual(api.build_command({"command": "python3 --version"}), "python3 --version")
        for bad in ({}, {"code": 1}, {"code": "x", "language": "ruby"}, {"command": "  "}):
            with self.subTest(bad=bad), self.assertRaises(api.ApiError):
                api.build_command(bad)


class RespTest(unittest.TestCase):
    def test_encode(self):
        self.assertEqual(api.resp_encode("SET", "k", b"\x00\r\n"), b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$3\r\n\x00\r\n\r\n")

    def test_read(self):
        a, b = socket.socketpair()
        b.sendall(b"+OK\r\n:3\r\n$-1\r\n$3\r\na\r\n\r\n*2\r\n$1\r\nx\r\n:1\r\n-ERR boom\r\n")
        r = api._Reader(a)
        self.assertEqual([r.read(), r.read(), r.read(), r.read(), r.read()], ["OK", 3, None, b"a\r\n", [b"x", 1]])
        with self.assertRaises(api.RedisError):
            r.read()
        a.close()
        b.close()


class FakeRedis:
    def __init__(self):
        self.calls = []
        self.data, self.sets, self.indexes, self.prefixes = {}, {}, {}, {}
        self.missing_msg = "Unknown index name"

    def pipeline(self, *cmds):
        return [self.call(*c) for c in cmds]

    def call(self, *args):
        self.calls.append(args)
        cmd = args[0]
        if cmd == "SET":
            self.data[args[1]] = args[2]
            return "OK"
        if cmd == "GET":
            return self.data.get(args[1])
        if cmd == "DEL":
            return int(self.data.pop(args[1], None) is not None)
        if cmd == "EXISTS":
            return int(args[1] in self.data)
        if cmd == "SADD":
            self.sets.setdefault(args[1], set()).add(args[2])
            return 1
        if cmd == "SREM":
            for member in args[2:]:
                self.sets.get(args[1], set()).discard(member)
            return 1
        if cmd == "SISMEMBER":
            return int(args[2] in self.sets.get(args[1], set()))
        if cmd == "SCARD":
            return len(self.sets.get(args[1], set()))
        if cmd == "SMEMBERS":
            return [m.encode() for m in self.sets.get(args[1], set())]
        if cmd == "FT.INFO":
            if args[1] not in self.indexes:
                raise api.RedisError(self.missing_msg)
            return [b"num_docs", str(self.indexes[args[1]]).encode()]
        if cmd == "FT.CREATE":
            self.indexes[args[1]] = 0
            self.prefixes[args[1]] = args[6]
            return "OK"
        if cmd == "HSET":
            for idx in self.indexes:
                self.indexes[idx] += 1
            return 3
        if cmd == "FT.DROPINDEX":
            self.indexes.pop(args[1], None)
            return "OK"
        if cmd == "FT.SEARCH":
            if args[1] not in self.indexes:
                raise api.RedisError(self.missing_msg)
            return [1, f"{self.prefixes[args[1]]}d1".encode(),
                    [b"text", b"hello", b"metadata", b"{}", b"score", b"0.1"]]
        raise AssertionError(f"unexpected {args}")


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.r = FakeRedis()
        self.mem = api.Memory(BASE, self.r)

    def test_keys_are_tenant_prefixed(self):
        self.mem.kv_put(ALICE, "note", "v", None)
        self.assertEqual(self.mem.kv_get(ALICE, "note"), "v")
        with self.assertRaises(api.ApiError) as ctx:
            self.mem.kv_get(BOB, "note")
        self.assertEqual(ctx.exception.status, 404)
        for args in self.r.calls:
            if args[0] in ("SET", "GET", "SADD"):
                self.assertTrue(args[1].startswith("u:"), args)

    def test_validation_and_quota(self):
        for key, value in (("a b", "v"), ("../x", "v"), ("k", 5), ("k", "x" * 65)):
            with self.subTest(key=key), self.assertRaises(api.ApiError):
                self.mem.kv_put(ALICE, key, value, None)
        self.mem.kv_put(ALICE, "a", "1", None)
        self.mem.kv_put(ALICE, "b", "1", None)
        with self.assertRaises(api.ApiError) as ctx:
            self.mem.kv_put(ALICE, "c", "1", None)
        self.assertEqual(ctx.exception.status, 429)
        self.mem.kv_put(ALICE, "a", "2", None)  # overwrite stays allowed
        del self.r.data[f"u:{ALICE.owner}:kv:b"]  # expired
        self.mem.kv_put(ALICE, "c", "1", None)
        self.assertEqual(self.mem.kv_list(ALICE), ["a", "c"])

    def test_vectors(self):
        self.mem.vec_upsert(ALICE, "docs", {"id": "d1", "text": "hello", "embedding": [0.1, 0.2]})
        create = [c for c in self.r.calls if c[0] == "FT.CREATE"][0]
        self.assertEqual(create[1], f"idx:u:{ALICE.owner}:docs")
        self.assertIn(f"u:{ALICE.owner}:vec:docs:", create)
        hset = [c for c in self.r.calls if c[0] == "HSET"][0]
        self.assertEqual(struct.unpack("<2f", hset[-1]), struct.unpack("<2f", struct.pack("<2f", 0.1, 0.2)))
        with self.assertRaises(api.ApiError):  # collection limit 1
            self.mem.vec_upsert(ALICE, "other", {"id": "d1", "embedding": [1.0]})
        with self.assertRaises(api.ApiError):  # bob has no such collection
            self.mem.vec_search(BOB, "docs", [0.1, 0.2], 3)
        hits = self.mem.vec_search(ALICE, "docs", [0.1, 0.2], 3)
        self.assertEqual(hits[0]["id"], "d1")
        for bad in ({"id": "d", "embedding": "x"}, {"id": "d", "embedding": [1] * 9}, {"id": "a b", "embedding": [1]}):
            with self.subTest(bad=bad), self.assertRaises(api.ApiError):
                self.mem.vec_upsert(ALICE, "docs", bad)
        with self.assertRaises(api.ApiError):
            self.mem.vec_search(ALICE, "Bad Name", [1.0], 3)

    def test_missing_index_wordings(self):
        for msg in ("Unknown index name", "idx: no such index", "SEARCH_INDEX_NOT_FOUND Index not found: idx:u:x:d"):
            with self.subTest(msg=msg):
                self.r.missing_msg = msg
                self.assertIsNone(self.mem._info("idx:none"))
        self.r.missing_msg = "WRONGTYPE something else"
        with self.assertRaises(api.RedisError):
            self.mem._info("idx:none")


class McpTest(unittest.TestCase):
    def setUp(self):
        self.kube = FakeKube()
        self.fetch = Fetch()
        sbx = api.Sandboxes(BASE, self.kube, fetch=self.fetch, sleep=lambda _: None)
        api.Kube.token = staticmethod(lambda: "sa-token")
        self.mcp = api.Mcp(sbx, api.Memory(BASE, FakeRedis()))

    def rpc(self, method, params=None, mid=1):
        return self.mcp.handle(ALICE, {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})

    def test_handshake_and_list(self):
        init = self.rpc("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertIsNone(self.mcp.handle(ALICE, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertIn("run_code", names)
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)
        self.assertEqual(self.mcp.handle(ALICE, {"id": 1})["error"]["code"], -32600)

    def test_run_code_and_memory(self):
        self.fetch.answers = [(200, {"stdout": "4\n", "stderr": "", "exit_code": 0}),
                              (200, {"stdout": "", "stderr": "boom", "exit_code": 1})]
        ok = self.rpc("tools/call", {"name": "run_code", "arguments": {"code": "print(2+2)"}})
        self.assertEqual(ok["result"]["content"][0]["text"], "4\n")
        self.assertFalse(ok["result"]["isError"])
        bad = self.rpc("tools/call", {"name": "run_code", "arguments": {"code": "x"}})
        self.assertTrue(bad["result"]["isError"])
        self.assertEqual(len(self.kube.list_claims(ALICE.owner, "mcp")), 1)
        self.rpc("tools/call", {"name": "memory_set", "arguments": {"key": "k", "value": "v"}})
        got = self.rpc("tools/call", {"name": "memory_get", "arguments": {"key": "k"}})
        self.assertEqual(got["result"]["content"][0]["text"], "v")
        err = self.rpc("tools/call", {"name": "memory_get", "arguments": {"key": "../etc"}})
        self.assertTrue(err["result"]["isError"])


class RoutersRouteTest(unittest.TestCase):
    S = replace(BASE, broker_url="http://broker:8080", broker_token="tok")
    CONF = {"tiers": {"SIMPLE": "a", "MEDIUM": "b", "COMPLEX": "c", "REASONING": "d"}}

    def app(self, *answers, settings=None):
        self.fetch = Fetch(*answers)
        s = settings or self.S
        return api.App(s, None, None, None, api.Routers(s, fetch=self.fetch))

    def test_forwards_owner_and_trims_reply(self):
        reply = {"name": "router-a-b", "tiers": self.CONF["tiers"], "default": "b", "extra": "x"}
        app = self.app((201, reply))
        status, body = app.route("POST", "/v1/routers", {}, api.Identity("a@b"), self.CONF)
        self.assertEqual((status, body), (201, {"name": "router-a-b", "tiers": self.CONF["tiers"], "default": "b"}))
        method, url, headers, sent = self.fetch.calls[0]
        self.assertEqual(url, "http://broker:8080/routers/a%40b")
        self.assertEqual(headers, {"Authorization": "Bearer tok", "X-Router-Owner": "a@b"})
        self.assertEqual(sent, self.CONF)

    def test_get_and_delete_send_no_body(self):
        app = self.app((200, {"name": "r", "tiers": {}, "default": "a"}), (204, None))
        self.assertEqual(app.route("GET", "/v1/routers", {}, ALICE, {"x": 1})[0], 200)
        self.assertEqual(app.route("DELETE", "/v1/routers", {}, ALICE, None), (204, None))
        self.assertEqual([c[3] for c in self.fetch.calls], [None, None])

    def test_bad_bodies_never_reach_the_broker(self):
        bad = [None, [], {"tiers": {"SIMPLE": "a"}}, dict(self.CONF, owner="bob"),
               {"tiers": dict(self.CONF["tiers"], SIMPLE="a b")}, dict(self.CONF, default=5)]
        for body in bad:
            with self.subTest(body=body):
                app = self.app()
                with self.assertRaises(api.ApiError) as ctx:
                    app.route("PUT", "/v1/routers", {}, ALICE, body)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(self.fetch.calls, [])

    def test_paths_and_disabled(self):
        for method, path in (("GET", "/v1/routers/bob"), ("PATCH", "/v1/routers")):
            with self.subTest(path=path), self.assertRaises(api.ApiError) as ctx:
                self.app().route(method, path, {}, ALICE, None)
            self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(api.ApiError) as ctx:
            self.app(settings=BASE).route("GET", "/v1/routers", {}, ALICE, None)
        self.assertEqual(ctx.exception.status, 404)

    def test_broker_errors(self):
        cases = [((409, {"error": "you already have a router"}), 409, "you already have a router"),
                 ((400, {"error": "model 'x' does not exist"}), 400, "model 'x' does not exist"),
                 ((401, {"error": "unauthorized"}), 502, "router service failed"),
                 ((500, None), 502, "router service failed"),
                 (OSError("refused"), 502, "router service unreachable")]
        for answer, status, msg in cases:
            with self.subTest(answer=answer), self.assertRaises(api.ApiError) as ctx:
                self.app(answer).route("POST", "/v1/routers", {}, ALICE, self.CONF)
            self.assertEqual((ctx.exception.status, ctx.exception.message), (status, msg))


class SlowSandboxTest(unittest.TestCase):
    """A claim that is not Ready in time: 202, then exec waits for it."""

    def setUp(self):
        self.kube = FakeKube()
        self.kube.create_claim = self._pending
        self.fetch = Fetch()
        self.sbx = api.Sandboxes(BASE, self.kube, fetch=self.fetch, sleep=lambda _: None)
        api.Kube.token = staticmethod(lambda: "sa-token")

    def _pending(self, body):
        body["status"] = {}
        self.kube.claims[body["metadata"]["name"]] = body
        return body

    def test_create_answers_202_and_exec_waits(self):
        app = api.App(BASE, None, self.sbx, None)
        status, view = app.route("POST", "/v1/sandboxes", {}, ALICE, {})
        self.assertEqual((status, view["ready"]), (202, False))
        self.assertIn(view["id"], self.kube.claims)
        with self.assertRaises(api.ApiError) as ctx:
            self.sbx.execute(ALICE, view["id"], "id", None)
        self.assertEqual((ctx.exception.status, ctx.exception.retry_after), (409, 5))
        self.assertEqual(self.fetch.calls, [])
        self.kube.claims[view["id"]]["status"] = {"sandbox": {"name": "cold-1"},
                                                   "conditions": [{"type": "Ready", "status": "True"}]}
        self.fetch.answers = [(200, {"stdout": "ok", "stderr": "", "exit_code": 0})]
        self.assertEqual(self.sbx.execute(ALICE, view["id"], "id", None)["stdout"], "ok")
        self.assertEqual(self.fetch.calls[0][2]["X-Sandbox-ID"], "cold-1")

    def test_session_reuses_a_starting_mcp_sandbox(self):
        sid = self.sbx.session(ALICE)
        self.assertEqual(self.sbx.session(ALICE), sid)
        self.assertEqual(len(self.kube.claims), 1)

    def test_wait_never_hands_over_someone_elses_claim(self):
        sid = self.sbx.create(ALICE)["id"]
        self.kube.wait_ready = lambda name, timeout: dict(self.kube.claims[name], metadata={
            "name": name, "labels": {api.OWNER_LABEL: BOB.owner}})
        with self.assertRaises(api.ApiError) as ctx:
            self.sbx.execute(ALICE, sid, "id", None)
        self.assertEqual(ctx.exception.status, 404)

    def test_claim_gone_while_waiting_is_410(self):
        sid = self.sbx.create(ALICE)["id"]
        self.kube.wait_ready = lambda name, timeout: None  # expired or deleted meanwhile
        with self.assertRaises(api.ApiError) as ctx:
            self.sbx.execute(ALICE, sid, "id", None)
        self.assertEqual(ctx.exception.status, 410)

    def test_ttl_covers_the_ready_wait(self):
        sid = self.sbx.create(ALICE, ttl=600)["id"]
        shutdown = self.kube.claims[sid]["spec"]["lifecycle"]["shutdownTime"]
        left = (datetime.strptime(shutdown, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                - datetime.now(timezone.utc)).total_seconds()
        self.assertGreater(left, 600 + BASE.ready_timeout - 5)

    def test_delete_can_be_disabled(self):
        sbx = api.Sandboxes(replace(BASE, allow_delete=False), self.kube, fetch=self.fetch, sleep=lambda _: None)
        sid = sbx.create(ALICE)["id"]
        with self.assertRaises(api.ApiError) as ctx:
            sbx.delete(ALICE, sid)
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn(sid, self.kube.claims)
        with self.assertRaises(api.ApiError) as ctx:  # still no probing of other users' ids
            sbx.delete(BOB, sid)
        self.assertEqual(ctx.exception.status, 404)

    def test_output_over_the_cap_is_refused(self):
        sbx = api.Sandboxes(BASE, FakeKube(), fetch=self.fetch, sleep=lambda _: None)
        sid = sbx.create(ALICE)["id"]
        self.fetch.answers = [api.ResponseTooLarge("big")]
        with self.assertRaises(api.ApiError) as ctx:
            sbx.execute(ALICE, sid, "yes", None)
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(len(self.fetch.calls), 1)  # not retried


class WaitReadyTest(unittest.TestCase):
    def kube(self, states, watch_ok=True):
        k = api.Kube("sbx", host="https://k8s")
        seq = iter(states)
        k.get_claim = lambda name: next(seq)
        self.watches = []
        k._watch = lambda name, rv, timeout: self.watches.append(rv) or watch_ok
        return k

    @staticmethod
    def claim(rv, ready):
        return {"metadata": {"name": "c", "resourceVersion": rv},
                "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}}

    def test_watches_from_the_last_version(self):
        k = self.kube([self.claim("1", False), self.claim("2", False), self.claim("3", True)])
        self.assertEqual(k.wait_ready("c", 30)["metadata"]["resourceVersion"], "3")
        self.assertEqual(self.watches, ["1", "2"])

    def test_gone_and_timeout(self):
        self.assertIsNone(self.kube([None]).wait_ready("c", 30))
        last = self.kube([self.claim("1", False)] * 3).wait_ready("c", 0)
        self.assertEqual(last["metadata"]["resourceVersion"], "1")

    def test_falls_back_to_slow_polling(self):
        k = self.kube([self.claim("1", False), self.claim("1", True)], watch_ok=False)
        slept = []
        orig, api.time.sleep = api.time.sleep, slept.append
        try:
            self.assertTrue(api.claim_sandbox(k.wait_ready("c", 30))[1])
        finally:
            api.time.sleep = orig
        self.assertEqual(len(slept), 1)
        self.assertLessEqual(slept[0], 1.0)


class _Backend:
    """Local HTTP server that counts TCP connections."""

    def __init__(self, body=b'{"ok": true}', close_after=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        outer = self
        self.conns, self.requests = 0, 0

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                outer.conns += 1

            def log_message(self, *a):
                return

            def _reply(self):
                outer.requests += 1
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if close_after and outer.requests >= close_after:
                    self.close_connection = True

            do_GET = do_POST = _reply

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class HttpPoolTest(unittest.TestCase):
    def test_reuses_connections(self):
        b = _Backend()
        pool = api.HttpPool()
        try:
            for _ in range(5):
                self.assertEqual(pool.request("GET", b.url + "/x?a=1", {}, None, 5, None, 1024), (200, b'{"ok": true}'))
            self.assertEqual(b.conns, 1)
        finally:
            pool.close()
            b.close()

    def test_closed_socket_is_not_reused(self):
        b = _Backend(close_after=1)
        pool = api.HttpPool()
        try:
            pool.request("POST", b.url, {}, b"{}", 5, None, 1024)
            self.assertEqual(pool.request("POST", b.url, {}, b"{}", 5, None, 1024)[0], 200)
            self.assertEqual((b.conns, b.requests), (2, 2))
        finally:
            pool.close()
            b.close()

    def test_size_cap(self):
        b = _Backend(body=b"x" * 2000)
        try:
            with self.assertRaises(api.ResponseTooLarge):
                api.HttpPool().request("GET", b.url, {}, None, 5, None, 1000)
        finally:
            b.close()

    def test_rejects_other_schemes(self):
        with self.assertRaises(ValueError):
            api.HttpPool().request("GET", "file:///etc/passwd", {}, None, 5, None, 10)


class RedisPipelineTest(unittest.TestCase):
    def test_one_round_trip_and_errors_keep_the_connection_in_sync(self):
        a, b = socket.socketpair()
        r = api.Redis("h", 1, "")
        r._connect = lambda: (a, api._Reader(a))
        b.sendall(b":1\r\n-ERR wrong\r\n$1\r\nv\r\n+OK\r\n")
        with self.assertRaises(api.RedisError):
            r.pipeline(("EXISTS", "k"), ("BAD",), ("GET", "k"))
        self.assertEqual(r.call("PING"), "OK")  # same pooled connection, next reply
        sent = b.recv(4096)
        self.assertEqual(sent.count(b"*"), 4)
        a.close()
        b.close()


class MemoryBatchTest(unittest.TestCase):
    def setUp(self):
        self.r = FakeRedis()
        self.mem = api.Memory(BASE, self.r)

    def test_batch_validates_all_before_writing(self):
        docs = [{"id": "a", "embedding": [1.0]}, {"id": "bad id", "embedding": [1.0]}]
        with self.assertRaises(api.ApiError):
            self.mem.vec_upsert_many(ALICE, "docs", docs)
        self.assertFalse([c for c in self.r.calls if c[0] in ("HSET", "FT.CREATE")])

    def test_batch_doc_quota(self):
        self.mem.vec_upsert_many(ALICE, "docs", [{"id": "a", "embedding": [1.0]}, {"id": "b", "embedding": [1.0]}])
        with self.assertRaises(api.ApiError) as ctx:
            self.mem.vec_upsert_many(ALICE, "docs", [{"id": "c", "embedding": [1.0]}])
        self.assertEqual(ctx.exception.status, 429)

    def test_kv_list_filters_expired(self):
        self.mem.kv_put(ALICE, "a", "1", 5)
        self.mem.kv_put(ALICE, "b", "1", None)
        del self.r.data[f"u:{ALICE.owner}:kv:a"]
        self.assertEqual(self.mem.kv_list(ALICE), ["b"])
        with self.assertRaises(api.ApiError):
            self.mem.kv_put(ALICE, "c", "1", True)


class ServerTest(unittest.TestCase):
    """Real sockets: /healthz bypasses the gate, saturation answers 503 fast."""

    class Auth:
        def authenticate(self, header):
            if header != "Bearer good":
                raise api.ApiError(401, "invalid credential")
            return ALICE

    def start(self, **over):
        import threading
        s = replace(BASE, queue_wait=0.05, **over)
        app = api.App(s, self.Auth(), None, None)
        srv = api.Server(("127.0.0.1", 0), api.make_handler(app), s.max_connections)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return app, srv.server_address[1]

    @staticmethod
    def get(port, path, headers=None, method="GET", body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, r.getheader("Retry-After"), r.read()
        finally:
            c.close()

    def test_gate_and_health(self):
        app, port = self.start(max_inflight=1)
        self.assertEqual(self.get(port, "/v1/whoami", {"Authorization": "Bearer good"})[0], 200)
        self.assertEqual(self.get(port, "/v1/whoami")[0], 401)
        app.gate.acquire()
        try:
            self.assertEqual(self.get(port, "/healthz")[0], 200)
            status, retry, _ = self.get(port, "/v1/whoami", {"Authorization": "Bearer good"})
            self.assertEqual((status, retry), (503, "2"))
        finally:
            app.gate.release()
        self.assertEqual(self.get(port, "/v1/whoami", {"Authorization": "Bearer good"})[0], 200)

    def test_bad_lengths(self):
        _, port = self.start()
        auth = {"Authorization": "Bearer good"}
        self.assertEqual(self.get(port, "/v1/whoami", dict(auth, **{"Content-Length": "-1"}))[0], 413)
        self.assertEqual(self.get(port, "/v1/whoami", dict(auth, **{"Content-Length": "x"}))[0], 400)

    def test_connection_cap(self):
        _, port = self.start(max_connections=1)
        held = socket.create_connection(("127.0.0.1", port))
        try:
            import time
            time.sleep(0.1)
            status, retry, _ = self.get(port, "/healthz")
            self.assertEqual((status, retry), (503, "2"))
        finally:
            held.close()


class RouterBusyTest(unittest.TestCase):
    def test_broker_busy_is_retryable(self):
        s = replace(BASE, broker_url="http://broker:8080", broker_token="tok")
        r = api.Routers(s, fetch=Fetch((503, {"error": "busy"})))
        with self.assertRaises(api.ApiError) as ctx:
            r.call("GET", ALICE)
        self.assertEqual((ctx.exception.status, ctx.exception.retry_after), (503, 5))


if __name__ == "__main__":
    unittest.main()
