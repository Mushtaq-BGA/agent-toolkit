# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for roles/agent_api/files/router_broker.py (stdlib unittest, no cluster)."""

import copy
import importlib.util
import pathlib
import sys
import unittest

SRC = pathlib.Path(__file__).resolve().parents[2] / "roles" / "agent_api" / "files" / "router_broker.py"
spec = importlib.util.spec_from_file_location("router_broker", SRC)
rb = importlib.util.module_from_spec(spec)
sys.modules["router_broker"] = rb  # dataclasses resolve types through sys.modules
spec.loader.exec_module(rb)

S = rb.Settings(litellm_url="http://litellm:4000", master_key="sk-master", broker_token="tok",
                excluded_models=frozenset({"hybrid-router", "qwen3guard"}), settle_timeout=10)
TIERS = {"SIMPLE": "small", "MEDIUM": "big", "COMPLEX": "big", "REASONING": "big"}


def model(name, target, mode=None, mid=None, **info):
    return {"model_name": name, "litellm_params": {"model": target},
            "model_info": {"id": mid or name, "mode": mode, **info}}


class FakeLiteLLM:
    """In-memory /model/* endpoints; `lag` hides new writes from that many /model/info reads."""

    def __init__(self, lag=0):
        self.models = [model("small", "openai/small"), model("big", "openai/big"),
                       model("hybrid-router", "auto_router/hybrid_router"), model("qwen3guard", "openai/qwen3guard"),
                       model("bge", "hosted_vllm/bge", mode="embedding"), model("rr", "cohere/rr", mode="rerank")]
        self.lag, self._hidden, self.calls, self.next_id = lag, 0, [], 0

    def __call__(self, method, url, headers=None, body=None, timeout=15):
        assert headers["Authorization"] == "Bearer sk-master"
        path = url[len("http://litellm:4000"):]
        self.calls.append((method, path, body))
        if path == "/model/info":
            if self._hidden:
                self._hidden -= 1
                return 200, {"data": copy.deepcopy(self._before)}
            return 200, {"data": copy.deepcopy(self.models)}
        self._before, self._hidden = copy.deepcopy(self.models), self.lag
        if path == "/model/new":
            self.next_id += 1
            mid = f"id-{self.next_id}"
            self.models.append({"model_name": body["model_name"], "litellm_params": body["litellm_params"],
                                "model_info": {"id": mid, **body["model_info"]}})
            return 200, {"model_id": mid}
        if path == "/model/delete":
            before = len(self.models)
            self.models = [m for m in self.models if m["model_info"]["id"] != body["id"]]
            return (200, {}) if len(self.models) < before else (400, None)
        if method == "PATCH" and path.endswith("/update"):
            mid = path.split("/")[2]
            for m in self.models:
                if m["model_info"]["id"] == mid:
                    m["litellm_params"].update(body["litellm_params"])
                    return 200, {}
            return 404, None
        return 404, None


class BrokerTest(unittest.TestCase):
    def setUp(self):
        self.ll = FakeLiteLLM()
        self.t = [0.0]
        self.b = rb.Broker(S, fetch=self.ll, sleep=lambda s: self.t.__setitem__(0, self.t[0] + s),
                           clock=lambda: self.t[0])

    def routers(self):
        return [m for m in self.ll.models if m["model_info"].get("managed_by") == "router_broker"]

    def test_names(self):
        self.assertEqual(rb.router_name("Alice.Smith@Intel.com"), "router-alice-smith-intel-com")
        self.assertEqual(rb.router_name("nb-test"), "router-nb-test")
        self.assertEqual(len(rb.router_name("a" * 64)), len("router-") + 40)
        with self.assertRaises(rb.ApiError):
            rb.router_name("...")

    def test_create_get_and_one_per_owner(self):
        out = self.b.create("alice", {"tiers": TIERS})
        self.assertEqual(out, {"name": "router-alice", "tiers": TIERS, "default": "big"})
        r = self.routers()[0]
        self.assertEqual(r["model_info"]["owner"], "alice")
        self.assertEqual(r["litellm_params"]["model"], "auto_router/complexity_router")
        self.assertEqual(r["litellm_params"]["complexity_router_config"],
                         {"tiers": TIERS, "max_tokens_from_tier_model": False})
        self.assertEqual(self.b.get("alice"), out)
        with self.assertRaises(rb.ApiError) as ctx:
            self.b.create("alice", {"tiers": TIERS, "default": "small"})
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(rb.ApiError) as ctx:
            self.b.get("bob")
        self.assertEqual(ctx.exception.status, 404)

    def test_create_saved_despite_error_reply(self):
        # LiteLLM can save the model yet answer 500 when concurrent writes race its reload.
        real = self.ll.__call__

        def flaky(method, url, headers=None, body=None, timeout=15):
            status, resp = real(method, url, headers, body, timeout)
            return (500, None) if url.endswith("/model/new") else (status, resp)
        self.b._fetch = flaky
        self.assertEqual(self.b.create("alice", {"tiers": TIERS})["name"], "router-alice")

    def test_create_not_saved_is_502(self):
        real = self.ll.__call__

        def broken(method, url, headers=None, body=None, timeout=15):
            return (500, None) if url.endswith("/model/new") else real(method, url, headers, body, timeout)
        self.b._fetch = broken
        with self.assertRaises(rb.ApiError) as ctx:
            self.b.create("alice", {"tiers": TIERS})
        self.assertEqual(ctx.exception.status, 502)

    def test_name_collision_is_refused(self):
        self.b.create("a.b", {"tiers": TIERS})
        with self.assertRaises(rb.ApiError) as ctx:
            self.b.create("a-b", {"tiers": TIERS})
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(len(self.routers()), 1)

    def test_invalid_targets(self):
        self.b.create("bob", {"tiers": TIERS})
        for bad in ("missing", "hybrid-router", "qwen3guard", "bge", "rr", "router-bob"):
            with self.subTest(bad=bad):
                with self.assertRaises(rb.ApiError) as ctx:
                    self.b.create("carol", {"tiers": dict(TIERS, COMPLEX=bad)})
                self.assertEqual(ctx.exception.status, 400)
                with self.assertRaises(rb.ApiError):
                    self.b.create("carol", {"tiers": TIERS, "default": bad})
        self.assertEqual(len(self.routers()), 1)

    def test_any_router_deployment_taints_a_name(self):
        self.ll.models.append(model("small", "auto_router/complexity_router", mid="x2"))
        with self.assertRaises(rb.ApiError):
            self.b.create("alice", {"tiers": TIERS})

    def test_body_shape(self):
        bad = [None, [], {}, {"tiers": TIERS, "owner": "bob"}, {"tiers": {"SIMPLE": "small"}},
               {"tiers": dict(TIERS, EXTRA="small")}, {"tiers": dict(TIERS, SIMPLE=1)},
               {"tiers": TIERS, "default": None}, {"tiers": dict(TIERS, SIMPLE="a b")}]
        for body in bad:
            with self.subTest(body=body), self.assertRaises(rb.ApiError) as ctx:
                self.b.create("alice", body)
            self.assertEqual(ctx.exception.status, 400)
        self.assertFalse([c for c in self.ll.calls if c[1] == "/model/new"])

    def test_update_and_delete_only_own(self):
        self.b.create("alice", {"tiers": TIERS})
        new = dict(TIERS, SIMPLE="big")
        for call in (lambda: self.b.update("bob", {"tiers": new}), lambda: self.b.delete("bob")):
            with self.assertRaises(rb.ApiError) as ctx:
                call()
            self.assertEqual(ctx.exception.status, 404)
        out = self.b.update("alice", {"tiers": new, "default": "small"})
        self.assertEqual(out, {"name": "router-alice", "tiers": new, "default": "small"})
        r = self.routers()[0]
        self.assertEqual(r["model_info"]["owner"], "alice")
        self.assertEqual(r["litellm_params"]["complexity_router_default_model"], "small")
        with self.assertRaises(rb.ApiError) as ctx:
            self.b.update("alice", {"tiers": dict(TIERS, MEDIUM="hybrid-router")})
        self.assertEqual(ctx.exception.status, 400)
        self.b.delete("alice")
        self.assertEqual(self.routers(), [])

    def test_lagging_model_list_settles_before_returning(self):
        self.ll.lag = 2
        self.b.create("alice", {"tiers": TIERS})
        with self.assertRaises(rb.ApiError) as ctx:
            self.b.create("alice", {"tiers": TIERS})
        self.assertEqual(ctx.exception.status, 409)
        self.assertGreater(self.t[0], 0)

    def test_settle_needs_a_streak_and_gives_up(self):
        reads = iter([True, False] * 50)
        self.b._settle(lambda ms: next(reads))
        self.assertGreaterEqual(self.t[0], S.settle_timeout)
        self.setUp()
        self.b._settle(lambda ms: True)
        self.assertEqual(self.t[0], 0.5 * (S.settle_reads - 1))

    def test_cleanup_deletes_only_broker_routers(self):
        self.b.create("alice", {"tiers": TIERS})
        self.b.create("bob", {"tiers": TIERS})
        self.ll.models.append(model("router-admin", "auto_router/complexity_router", owner="x"))
        self.assertEqual(self.b.cleanup(), 2)
        self.assertEqual(self.routers(), [])
        self.assertIn("router-admin", [m["model_name"] for m in self.ll.models])

    def test_litellm_down(self):
        def down(*a, **k):
            raise OSError("refused")
        b = rb.Broker(S, fetch=down)
        with self.assertRaises(rb.ApiError) as ctx:
            b.get("alice")
        self.assertEqual(ctx.exception.status, 502)


def fake_time_broker(settings=S, fetch=None):
    t = [0.0]
    return rb.Broker(settings, fetch=fetch or FakeLiteLLM(), sleep=lambda s: t.__setitem__(0, t[0] + s),
                     clock=lambda: t[0])


class HandleTest(unittest.TestCase):
    def setUp(self):
        self.b = fake_time_broker()

    def call(self, method, path, owner="alice", token="tok", body=None):
        headers = {"Authorization": f"Bearer {token}", rb.OWNER_HEADER: owner}
        return rb.handle(self.b, method, path, headers, body)

    def test_caller_checks(self):
        cases = [(dict(token="nope"), 401), (dict(token=""), 401), (dict(owner="bob"), 403),
                 (dict(owner=""), 403)]
        for kw, status in cases:
            with self.subTest(kw=kw), self.assertRaises(rb.ApiError) as ctx:
                self.call("GET", "/routers/alice", **kw)
            self.assertEqual(ctx.exception.status, status)
        no_token = rb.Broker(rb.Settings("http://x", "k", "", frozenset()), fetch=FakeLiteLLM())
        with self.assertRaises(rb.ApiError) as ctx:
            rb.handle(no_token, "GET", "/routers/alice", {"Authorization": "Bearer "}, None)
        self.assertEqual(ctx.exception.status, 401)

    def test_paths(self):
        for path in ("/routers", "/routers/alice/x", "/model/info", "/routers/a%2Fb"):
            with self.subTest(path=path), self.assertRaises(rb.ApiError) as ctx:
                self.call("GET", path, owner="a/b" if "%2F" in path else "alice")
            self.assertIn(ctx.exception.status, (403, 404))

    def test_flow(self):
        self.assertEqual(self.call("POST", "/routers/a%40b", owner="a@b", body={"tiers": TIERS})[0], 201)
        self.assertEqual(self.call("GET", "/routers/a%40b", owner="a@b")[1]["name"], "router-a-b")
        self.assertEqual(self.call("DELETE", "/routers/a%40b", owner="a@b"), (204, None))
        with self.assertRaises(rb.ApiError) as ctx:
            self.call("PATCH", "/routers/alice")
        self.assertEqual(ctx.exception.status, 405)


class LockedLiteLLM(FakeLiteLLM):
    """Thread-safe fake that counts /model/info reads."""

    def __init__(self):
        super().__init__()
        import threading
        self._lock = threading.Lock()
        self.reads = 0

    def __call__(self, method, url, headers=None, body=None, timeout=15):
        with self._lock:
            self.reads += url.endswith("/model/info")
            return super().__call__(method, url, headers, body, timeout)


class ConcurrencyTest(unittest.TestCase):
    FAST = rb.Settings(litellm_url="http://litellm:4000", master_key="sk-master", broker_token="tok",
                       excluded_models=frozenset(), settle_timeout=10, settle_reads=3, read_gap=0.005,
                       lock_wait=5)

    def run_all(self, b, owners):
        import threading
        import time as _t
        out = {}

        def one(owner):
            try:
                out[owner] = b.create(owner, {"tiers": TIERS})["name"]
            except rb.ApiError as err:
                out[owner] = err.status
        b._sleep = lambda s: _t.sleep(0.01)
        threads = [threading.Thread(target=one, args=(o,)) for o in owners]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        return out

    def test_parallel_creates_share_reads(self):
        ll = LockedLiteLLM()
        b = rb.Broker(self.FAST, fetch=ll)
        owners = [f"u{i}" for i in range(20)]
        out = self.run_all(b, owners)
        self.assertEqual(out, {o: f"router-{o}" for o in owners})
        # Serial settles would need 20 * (1 + 3) reads.
        self.assertLess(ll.reads, 40, ll.reads)

    def test_one_router_per_owner_and_unique_names(self):
        ll = LockedLiteLLM()
        out = self.run_all(rb.Broker(self.FAST, fetch=ll), ["a.b", "a-b", "a_b"])
        self.assertEqual(sorted(map(str, out.values())), ["409", "409", "router-a-b"])
        self.assertEqual(len([m for m in ll.models if m["model_info"].get("managed_by")]), 1)
        b = rb.Broker(self.FAST, fetch=LockedLiteLLM())
        b.create("x", {"tiers": TIERS})
        self.assertEqual(self.run_all(b, ["x"]), {"x": 409})

    def test_busy_owner_answers_503(self):
        b = rb.Broker(rb.Settings("http://litellm:4000", "sk-master", "tok", frozenset(), lock_wait=0.01),
                      fetch=FakeLiteLLM())
        with b._owner("alice"):
            with self.assertRaises(rb.ApiError) as ctx:
                b.delete("alice")
        self.assertEqual((ctx.exception.status, ctx.exception.retry_after), (503, 5))


class ModelCacheTest(unittest.TestCase):
    def setUp(self):
        self.t, self.reads = [0.0], []
        self.c = rb.ModelCache(lambda: self.reads.append(self.t[0]) or [{"n": len(self.reads)}],
                               lambda: self.t[0], lambda s: self.t.__setitem__(0, self.t[0] + s), 0.25)

    def test_age_and_after(self):
        self.assertEqual(self.c.get(max_age=1)[1], 1)
        self.t[0] = 0.5
        self.assertEqual(self.c.get(max_age=1)[1], 1)  # reused
        self.assertEqual(self.c.get(after=1)[1], 2)  # newer read forced
        self.assertEqual(self.c.get(after=2)[1], 3)
        self.assertEqual(self.reads, [0.0, 0.5, 0.75])  # spaced by the gap

    def test_failed_read_releases(self):
        def boom():
            raise rb.ApiError(502, "down")
        c = rb.ModelCache(boom, lambda: 0.0, lambda s: None, 0.25)
        for _ in range(2):
            with self.assertRaises(rb.ApiError):
                c.get()

    def test_models_are_slimmed(self):
        ll = FakeLiteLLM()
        ll.models[0]["model_info"]["input_cost_per_token"] = 1
        ll.models[0]["litellm_params"]["api_key"] = "secret"
        m = rb.Broker(S, fetch=ll).models()[0]
        self.assertNotIn("input_cost_per_token", m["model_info"])
        self.assertNotIn("api_key", m["litellm_params"])


class ServerTest(unittest.TestCase):
    def test_health_bypasses_a_saturated_gate(self):
        import http.client
        import threading
        b = fake_time_broker(rb.Settings("http://litellm:4000", "sk-master", "tok", frozenset(),
                                         max_inflight=1, queue_wait=0.05))
        handler = rb.make_handler(b)
        srv = rb.Server(("127.0.0.1", 0), handler, 8)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        gate = handler.gate

        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            try:
                c.request("GET", path, headers={"Authorization": "Bearer tok", rb.OWNER_HEADER: "alice"})
                r = c.getresponse()
                r.read()
                return r.status, r.getheader("Retry-After")
            finally:
                c.close()
        self.assertEqual(get("/routers/alice"), (404, None))
        gate.acquire()
        try:
            self.assertEqual(get("/healthz"), (200, None))
            self.assertEqual(get("/routers/alice"), (503, "2"))
        finally:
            gate.release()


if __name__ == "__main__":
    unittest.main()
