"""A project whose LLM key is missing from vault gets one, without duplicate teams.

Run standalone (no pylon runtime needed):
    python3 tests/test_project_llm_key_heal.py
"""

import os
import sys
import types
import unittest


class FakeVault:
    """In-memory vault shared by every VaultClient(project_id) in a test."""

    def __init__(self):
        self.by_project = {}

    def client(self, project_id):
        secrets = self.by_project.setdefault(int(project_id), {})

        def update_secrets(add=None, **_kw):
            secrets.update(add or {})

        return types.SimpleNamespace(get_secrets=lambda: dict(secrets), update_secrets=update_secrets)


VAULT = FakeVault()


def _stub_pylon_and_tools():
    pylon = types.ModuleType("pylon")
    pylon_core = types.ModuleType("pylon.core")
    pylon_tools = types.ModuleType("pylon.core.tools")
    log_stub = types.ModuleType("pylon.core.tools.log")
    for name in ("info", "debug", "warning", "error", "exception"):
        setattr(log_stub, name, lambda *a, **kw: None)
    web_stub = types.ModuleType("pylon.core.tools.web")

    def method(*_a, **_kw):
        def mark(func):
            func.registered = True
            return func
        return mark

    web_stub.method = method
    pylon_tools.log = log_stub
    pylon_tools.web = web_stub
    tools_stub = sys.modules.get("tools") or types.ModuleType("tools")
    tools_stub.context = getattr(tools_stub, "context", types.SimpleNamespace())
    tools_stub.VaultClient = VAULT.client
    sys.modules["tools"] = tools_stub
    for name, mod in [
        ("pylon", pylon), ("pylon.core", pylon_core), ("pylon.core.tools", pylon_tools),
        ("pylon.core.tools.log", log_stub), ("pylon.core.tools.web", web_stub),
    ]:
        sys.modules.setdefault(name, mod)
    # Logger stub for admin_tasks
    logs_mod = types.ModuleType("plugins.admin.tasks.logs")

    class _NullLogger:
        def __getattr__(self, _name):
            return lambda *a, **kw: None

    class _MakeLogger:
        def __enter__(self):
            return _NullLogger()

        def __exit__(self, *exc):
            return False

    logs_mod.make_logger = _MakeLogger
    for name in ("plugins", "plugins.admin", "plugins.admin.tasks"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["plugins.admin.tasks.logs"] = logs_mod


_stub_pylon_and_tools()
_METHODS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "methods")
sys.path.insert(0, _METHODS)
try:
    import project_entities  # noqa: E402
    import admin_tasks  # noqa: E402
finally:
    sys.path.remove(_METHODS)

project_entities.VaultClient = VAULT.client
admin_tasks.VaultClient = VAULT.client


class FakeLiteLLM:
    """LiteLLM double with teams and keys; team_list honours the alias filter like the client."""

    def __init__(self, teams=None, keys=None):
        self.teams = list(teams or [])
        self.keys = list(keys or [])
        self.calls = []

    def litellm_api_call(self, endpoint, *args, **kwargs):
        self.calls.append((endpoint, args, kwargs))
        if endpoint == "team_list":
            alias = args[0] if args else None
            # Loose match, like a substring filter: project_1 also returns project_10
            return [t for t in self.teams if alias is None or alias in t["team_alias"]]
        if endpoint == "team_new":
            team = {"team_alias": args[0], "team_id": f"id-{args[0]}", "models": kwargs.get("models")}
            self.teams.append(team)
            return team
        if endpoint == "key_generate":
            key = {"key_alias": args[0], "team_id": args[1], "token": f"tok-{len(self.keys)}"}
            self.keys.append(key)
            return {"key": f"sk-{args[0]}-{len(self.keys)}"}
        if endpoint == "key_list":
            return [k for k in self.keys if k["team_id"] == args[0]]
        if endpoint == "key_delete":
            self.keys = [k for k in self.keys if k["token"] != args[0]]
            return {}
        if endpoint == "model_info":
            return []
        return {}

    def count(self, endpoint):
        return len([c for c in self.calls if c[0] == endpoint])


def _module(litellm):
    double = types.SimpleNamespace(
        service_node=types.SimpleNamespace(call=litellm),
        get_public_project_id=lambda: 1,
        descriptor=types.SimpleNamespace(config={}),
    )
    for name, func in vars(project_entities.Method).items():
        if getattr(func, "registered", False):  # as pylon does: undecorated helpers are not on self
            setattr(double, name, func.__get__(double))
    double.project_key_repairs = types.SimpleNamespace(
        run_now=lambda project_id, force=False: bool(double.ensure_project_llm_key(project_id, force=force)),
    )
    double.parse_admin_task_param = lambda param: {
        "project_ids": [int(p) for p in param.split("=", 1)[1].split(",")] if param else None,
        "dry_run": False,
    }
    return double


def _seed(module, project_ids, param=""):
    rpc = types.SimpleNamespace(project_list=lambda **_kw: [{"id": p} for p in project_ids])
    original = admin_tasks.context
    admin_tasks.context = types.SimpleNamespace(rpc_manager=types.SimpleNamespace(timeout=lambda *_: rpc))
    try:
        admin_tasks.Method.seed_llm_keys(module, param=param)
    finally:
        admin_tasks.context = original


class TestEnsureProjectLlmKey(unittest.TestCase):

    def setUp(self):
        VAULT.by_project.clear()

    def test_key_in_vault_is_returned_without_calling_litellm(self):
        VAULT.client(5).update_secrets(add={"project_llm_key": "sk-existing"})
        litellm = FakeLiteLLM()
        self.assertEqual(_module(litellm).ensure_project_llm_key(5), "sk-existing")
        self.assertEqual(litellm.calls, [])

    def test_new_project_gets_team_and_key(self):
        litellm = FakeLiteLLM()
        key = _module(litellm).ensure_project_llm_key(7)
        self.assertEqual(VAULT.client(7).get_secrets()["project_llm_key"], key)
        self.assertEqual(litellm.count("team_new"), 1)

    def test_team_without_key_gets_key_and_no_second_team(self):
        # The reported case: team created, key creation failed
        litellm = FakeLiteLLM(teams=[{"team_alias": "project_21839", "team_id": "t-21839"}])
        key = _module(litellm).ensure_project_llm_key(21839)
        self.assertEqual(litellm.count("team_new"), 0)
        self.assertEqual(VAULT.client(21839).get_secrets()["project_llm_key"], key)
        self.assertEqual(litellm.keys[-1]["team_id"], "t-21839")

    def test_unusable_old_key_with_same_alias_is_replaced(self):
        litellm = FakeLiteLLM(
            teams=[{"team_alias": "project_3", "team_id": "t-3"}],
            keys=[{"key_alias": "project_key_3", "team_id": "t-3", "token": "old"}],
        )
        _module(litellm).ensure_project_llm_key(3)
        tokens = [k["token"] for k in litellm.keys if k["team_id"] == "t-3"]
        self.assertEqual(len(tokens), 1)
        self.assertNotIn("old", tokens)

    def test_half_created_team_is_opted_into_client_tags_and_keeps_its_metadata(self):
        litellm = FakeLiteLLM(teams=[{"team_alias": "project_9", "team_id": "t-9", "metadata": {"a": 1}}])
        _module(litellm).ensure_project_llm_key(9)
        updates = [c for c in litellm.calls if c[0] == "team_update"]
        self.assertEqual(updates[0][1], ("t-9", {"metadata": {"a": 1, "allow_client_tags": True}}))

    def test_opted_in_team_is_not_updated_again(self):
        litellm = FakeLiteLLM(teams=[
            {"team_alias": "project_9", "team_id": "t-9", "metadata": {"allow_client_tags": True}}])
        _module(litellm).ensure_project_llm_key(9)
        self.assertEqual(litellm.count("team_update"), 0)

    def test_failure_names_the_step(self):
        for endpoint in ("team_list", "team_new", "team_update", "key_generate"):
            litellm = FakeLiteLLM()
            original = litellm.litellm_api_call

            def call(name, *args, _fail=endpoint, _call=original, **kwargs):
                if name == _fail:
                    raise TimeoutError()
                return _call(name, *args, **kwargs)

            litellm.litellm_api_call = call
            with self.assertRaises(project_entities.ProjectKeyError) as ctx:
                _module(litellm).ensure_project_llm_key(7)
            self.assertEqual(ctx.exception.step, endpoint)

    def test_similar_alias_is_not_taken_for_the_project_team(self):
        litellm = FakeLiteLLM(teams=[{"team_alias": "project_10", "team_id": "t-10"}])
        _module(litellm).ensure_project_llm_key(1)
        self.assertEqual(litellm.count("team_new"), 1)
        self.assertEqual(litellm.keys[-1]["team_id"], "id-project_1")


class TestSeedLlmKeys(unittest.TestCase):

    def setUp(self):
        VAULT.by_project.clear()

    def test_team_without_key_is_repaired_not_skipped(self):
        litellm = FakeLiteLLM(teams=[{"team_alias": "project_21839", "team_id": "t-21839"}])
        _seed(_module(litellm), [21839], param="project_ids=21839")
        self.assertIn("project_llm_key", VAULT.client(21839).get_secrets())
        self.assertEqual(litellm.count("team_new"), 0)

    def test_scoped_run_does_not_list_every_team(self):
        litellm = FakeLiteLLM(teams=[{"team_alias": "project_21839", "team_id": "t-21839"}])
        _seed(_module(litellm), [21839], param="project_ids=21839")
        unfiltered = [c for c in litellm.calls if c[0] == "team_list" and not c[1]]
        self.assertEqual(unfiltered, [])

    def test_project_with_team_and_key_is_left_alone(self):
        VAULT.client(4).update_secrets(add={"project_llm_key": "sk-ok"})
        litellm = FakeLiteLLM(teams=[{"team_alias": "project_4", "team_id": "t-4"}])
        _seed(_module(litellm), [4])
        self.assertEqual(litellm.count("key_generate"), 0)
        self.assertEqual(VAULT.client(4).get_secrets()["project_llm_key"], "sk-ok")

    def test_stale_key_without_team_is_replaced(self):
        VAULT.client(8).update_secrets(add={"project_llm_key": "sk-orphan"})
        litellm = FakeLiteLLM()
        _seed(_module(litellm), [8])
        self.assertEqual(litellm.count("team_new"), 1)
        self.assertNotEqual(VAULT.client(8).get_secrets()["project_llm_key"], "sk-orphan")


if __name__ == "__main__":
    unittest.main(verbosity=2)
