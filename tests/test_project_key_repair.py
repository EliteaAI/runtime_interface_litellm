"""Background repair of a missing project_llm_key (#8008): retries, dedup, cooldown and its triggers."""

import importlib
import importlib.util
import pathlib
import threading
import types

import pytest

from test_metering_handover import proxy  # installs the pylon/tools stubs

ROOT = pathlib.Path(__file__).resolve().parents[1]
repair = importlib.import_module("plugin_under_test.utils.project_key_repair")


class FakeRedis:
    """One shared store, as two pylon_main replicas would see it."""

    def __init__(self):
        self.data = {}

    def set(self, key, value, nx=False, ex=None):
        assert ex, "every key must expire"
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def exists(self, key):
        return int(key in self.data)

    def expire(self, key, _seconds):
        return key in self.data

    def eval(self, _script, _count, key, token):
        if self.data.get(key) == token:
            del self.data[key]
            return 1
        return 0


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(repair, "RETRY_DELAYS", (0, 0))


@pytest.fixture
def logs(monkeypatch):
    lines = []
    record = lambda message, *args: lines.append(message % args)
    monkeypatch.setattr(repair, "log", types.SimpleNamespace(
        info=record, warning=record, exception=record))
    return lines


def _wait(repairs):
    repairs._pool.shutdown(wait=True)


class Ensure:
    def __init__(self, failures=0):
        self.failures, self.calls = failures, []

    def __call__(self, project_id):
        self.calls.append(project_id)
        if len(self.calls) <= self.failures:
            error = RuntimeError("boom")
            error.step = "key_generate"
            raise error


def test_one_failure_is_retried_until_the_key_exists():
    ensure, redis = Ensure(failures=1), FakeRedis()
    repairs = repair.ProjectKeyRepairs(ensure, lambda: redis)
    assert "being set up" in repairs.request(7)
    _wait(repairs)
    assert ensure.calls == [7, 7]
    assert redis.data == {}  # lock released, no cooldown


@pytest.mark.parametrize("with_redis", [True, False])
def test_failed_repair_is_logged_with_its_step_and_cools_down(logs, with_redis):
    ensure, redis = Ensure(failures=99), FakeRedis() if with_redis else None
    repairs = repair.ProjectKeyRepairs(ensure, lambda: redis)
    repairs.request(7)
    _wait(repairs)
    assert ensure.calls == [7, 7, 7]
    assert any("project 7 after 3 attempts, failed step: key_generate" in line for line in logs)
    text = repairs.request(7)  # would raise on the closed pool if it started another repair
    assert "setup failed" in text and "project_ids=7" in text


def test_cooldown_is_shared_between_replicas():
    redis = FakeRedis()
    first = repair.ProjectKeyRepairs(Ensure(failures=99), lambda: redis)
    first.request(7)
    _wait(first)
    other = Ensure()
    second = repair.ProjectKeyRepairs(other, lambda: redis)
    assert "setup failed" in second.request(7)
    _wait(second)
    assert other.calls == []


def test_parallel_requests_start_one_repair():
    release, calls = threading.Event(), []
    repairs = repair.ProjectKeyRepairs(lambda pid: (calls.append(pid), release.wait(5)), FakeRedis)
    for _ in range(50):
        repairs.request(7)
    release.set()
    _wait(repairs)
    assert calls == [7]


def test_project_locked_by_another_replica_is_skipped():
    ensure, redis = Ensure(), FakeRedis()
    redis.data["elitea:llm_key_repair:lock:7"] = "other"
    repairs = repair.ProjectKeyRepairs(ensure, lambda: redis)
    repairs.request(7)
    _wait(repairs)
    assert ensure.calls == []
    assert redis.data == {"elitea:llm_key_repair:lock:7": "other"}


def test_many_projects_at_once_all_get_a_key_with_two_workers():
    lock, running, peak, done = threading.Lock(), [0], [0], []

    def ensure(project_id):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        threading.Event().wait(0.005)
        with lock:
            running[0] -= 1
            done.append(project_id)

    redis = FakeRedis()
    repairs = repair.ProjectKeyRepairs(ensure, lambda: redis)
    for project_id in range(40):
        repairs.request(project_id)
    _wait(repairs)
    assert sorted(done) == list(range(40))
    assert peak[0] <= 2


def test_broken_redis_does_not_stop_the_repair():
    def broken():
        raise ConnectionError()
    ensure = Ensure()
    repairs = repair.ProjectKeyRepairs(ensure, broken)
    repairs.request(7)
    _wait(repairs)
    assert ensure.calls == [7]


def test_request_after_stop_does_not_raise():
    repairs = repair.ProjectKeyRepairs(Ensure(), FakeRedis)
    repairs.stop()
    repairs.request(7)


def _requests():
    seen = []
    return seen, types.SimpleNamespace(request=lambda pid: seen.append(pid) or "being set up")


def test_llm_call_without_a_key_starts_the_repair(monkeypatch):
    seen, repairs = _requests()
    rpc = types.SimpleNamespace(projects_get_personal_project_id=lambda _user: 7)
    monkeypatch.setattr(proxy, "context", types.SimpleNamespace(
        rpc_manager=types.SimpleNamespace(timeout=lambda _t: rpc)))
    monkeypatch.setattr(proxy, "VaultClient", lambda _pid: types.SimpleNamespace(get_secrets=dict))
    method = proxy.Method()
    method.preprocess_headers = lambda headers: headers
    method.descriptor = types.SimpleNamespace(config={})
    method.get_public_project_id = lambda: 1
    method.project_key_repairs = repairs
    target = {"endpoint": "/v1/chat/completions", "headers": proxy.Headers({}), "json": {"model": "m"}, "data": None}
    auth = {"type": "token", "user": {"id": 42, "name": "user"}}
    assert method.prepare_request(target, auth) == ("being set up", 400)
    assert seen == [7]


def test_project_created_starts_the_repair():
    import sys  # pylint: disable=C0415
    sys.modules["pylon.core.tools.web"].event = lambda *_a: (lambda func: func)
    sys.modules["pylon.core.tools"].web.event = lambda *_a: (lambda func: func)
    spec = importlib.util.spec_from_file_location("_project_event_8008", ROOT / "events" / "project.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seen, repairs = _requests()
    module.Event.on_project_created(
        types.SimpleNamespace(project_key_repairs=repairs), None, None, {"id": 7})
    assert seen == [7]


@pytest.mark.parametrize("call", ["resolve_auto_routing", "guard_auto_routing"])
def test_auto_routing_without_a_key_starts_the_repair(monkeypatch, call):
    routing = importlib.import_module("plugin_under_test.methods.routing")
    seen, repairs = _requests()
    rpc = types.SimpleNamespace(configurations_get_routing_models=lambda *_a: {"items": []})
    monkeypatch.setattr(routing, "context", types.SimpleNamespace(
        rpc_manager=types.SimpleNamespace(timeout=lambda _t: rpc)))
    monkeypatch.setattr(routing, "auto_routing_settings", lambda *_a: {"enabled": True, "revision": 1})
    monkeypatch.setattr(routing, "effective_models", lambda *_a: {})
    monkeypatch.setattr(routing, "routing_price_snapshot", lambda *_a: ({}, {}, {}))
    monkeypatch.setattr(routing, "VaultClient", lambda _pid: types.SimpleNamespace(get_secrets=dict))
    method = routing.Method()
    method.project_key_repairs = repairs
    body, status = getattr(method, call)(
        {"method": "POST", "json": {}}, {"project_id": 7, "user": {"id": 42}})
    assert (body["error"], status) == ("being set up", 422)
    assert seen == [7]


def test_admin_run_uses_the_same_lock_and_reports_failures():
    calls, redis = [], FakeRedis()
    repairs = repair.ProjectKeyRepairs(lambda pid, force=False: calls.append((pid, force)), lambda: redis)
    assert repairs.run_now(7, force=True) is True
    assert calls == [(7, True)] and redis.data == {}
    redis.data["elitea:llm_key_repair:lock:7"] = "other"
    assert repairs.run_now(7) is False
    assert calls == [(7, True)]

    def fail(_pid, force=False):
        raise RuntimeError("boom")
    failing_redis = FakeRedis()
    with pytest.raises(RuntimeError):
        repair.ProjectKeyRepairs(fail, lambda: failing_redis).run_now(8)
    assert failing_redis.data == {}


def test_queued_repair_respects_a_cooldown_set_meanwhile():
    ensure, redis = Ensure(), FakeRedis()
    repairs = repair.ProjectKeyRepairs(ensure, lambda: redis)
    redis.data["elitea:llm_key_repair:failed:7"] = "1"
    repairs._run(7)
    assert ensure.calls == []


def test_routing_signer_without_a_key_starts_the_repair(monkeypatch):
    module = importlib.import_module("plugin_under_test.methods.routing_context")
    monkeypatch.setattr(module, "VaultClient", lambda _pid: types.SimpleNamespace(get_secrets=dict))
    seen, repairs = _requests()
    method = module.Method()
    method.project_key_repairs = repairs
    with pytest.raises(ValueError, match="being set up"):
        method.sign_routing_context(7, 42, {}, [], "s", "i")
    assert seen == [7]
