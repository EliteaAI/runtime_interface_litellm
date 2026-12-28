"""litellm_resolve_model raises a clear error when the owner project has no project_llm_key (#7991).

Run standalone (no pylon runtime needed):
    python3 tests/test_7991_resolve_model_missing_key.py
"""

import importlib.util
import os
import sys
import types
import unittest

SECRETS = {}
MODELS = {"items": []}


def _load_rpc():
    pylon = types.ModuleType("pylon")
    pylon_core = types.ModuleType("pylon.core")
    pylon_tools = types.ModuleType("pylon.core.tools")
    web_stub = types.ModuleType("pylon.core.tools.web")
    web_stub.rpc = lambda *a, **kw: (lambda func: func)
    pylon_tools.web = web_stub
    tools_stub = types.ModuleType("tools")
    rpc_manager = types.SimpleNamespace(
        timeout=lambda _t: types.SimpleNamespace(configurations_get_models=lambda **_kw: MODELS),
    )
    tools_stub.context = types.SimpleNamespace(rpc_manager=rpc_manager)
    tools_stub.VaultClient = lambda project_id: types.SimpleNamespace(
        get_secrets=lambda: dict(SECRETS.get(int(project_id), {})),
    )
    stubs = {
        "pylon": pylon, "pylon.core": pylon_core, "pylon.core.tools": pylon_tools,
        "pylon.core.tools.web": web_stub, "tools": tools_stub,
    }
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        path = os.path.join(os.path.dirname(__file__), "..", "rpc", "model_resolution.py")
        spec = importlib.util.spec_from_file_location("_model_resolution_7991", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
    return module.RPC()


RPC = _load_rpc()
REPAIRS = []
RPC.project_key_repairs = types.SimpleNamespace(
    request=lambda project_id: REPAIRS.append(project_id) or f"project {project_id} is being set up",
)


class ResolveModelMissingKeyTest(unittest.TestCase):
    def setUp(self):
        SECRETS.clear()
        REPAIRS.clear()
        MODELS["items"] = []

    def test_key_present_is_returned(self):
        SECRETS[5] = {"project_llm_key": "sk-5"}
        result = RPC.litellm_resolve_model(5, "whisper", "asr")
        self.assertEqual(result["project_llm_key"], "sk-5")
        self.assertEqual(result["litellm_model"], "5_whisper")

    def test_missing_key_raises_clear_error(self):
        with self.assertRaises(RuntimeError) as ctx:
            RPC.litellm_resolve_model(5, "whisper", "asr")
        self.assertIn("project 5 is being set up", str(ctx.exception))
        self.assertEqual(REPAIRS, [5])

    def test_empty_key_raises(self):
        SECRETS[5] = {"project_llm_key": ""}
        with self.assertRaises(RuntimeError):
            RPC.litellm_resolve_model(5, "whisper", "asr")

    def test_error_names_shared_config_owner(self):
        # Shared model owned by project 1: the owner's key is used, so the owner is named
        MODELS["items"] = [{"name": "tts-1", "project_id": 1}]
        SECRETS[7] = {"project_llm_key": "sk-7"}
        with self.assertRaises(RuntimeError) as ctx:
            RPC.litellm_resolve_model(7, "tts-1", "tts")
        self.assertIn("project 1", str(ctx.exception))
        self.assertEqual(REPAIRS, [1])


if __name__ == "__main__":
    unittest.main()
