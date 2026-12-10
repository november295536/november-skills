"""The SDK contract (plan §1 Tests): every SDK attribute and wire method the engine and the fake runtime rely on exists
in the installed SDK, and the SDK still adds exactly the environment variables the engine expects. Runs in the SDK
venv; part of the pin upgrade checklist."""
from sdk_helpers import PIN, require_sdk, sdk_python

import json
import os
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.realpath(os.path.join(HERE, "..", "lib"))

CHECK = r'''
import dataclasses, inspect, json, os, re, sys
import copilot
from copilot import CopilotClient, RuntimeConnection
from copilot._cli_version import CLI_VERSION
from copilot._sdk_protocol_version import get_sdk_protocol_version
from copilot.client import GetAuthStatusResponse, GetStatusResponse
from copilot._generated.rpc import Model, ModelBilling, ModelPickerPriceCategory

out = {"sdk": copilot.__version__, "cli": CLI_VERSION, "protocol": get_sdk_protocol_version()}
out["client_kw"] = sorted(inspect.signature(CopilotClient.__init__).parameters)
out["stdio_kw"] = sorted(inspect.signature(RuntimeConnection.for_spawned_stdio).parameters)
out["client_methods"] = {m: inspect.iscoroutinefunction(getattr(CopilotClient, m, None))
                         for m in ("start", "stop", "force_stop", "get_status", "get_auth_status", "list_models")}
fields = lambda cls: sorted(f.name for f in dataclasses.fields(cls))
out["status_fields"] = fields(GetStatusResponse)
out["auth_fields"] = fields(GetAuthStatusResponse)
out["model_fields"] = fields(Model)
out["billing_fields"] = fields(ModelBilling)
out["price_categories"] = sorted(c.value for c in ModelPickerPriceCategory)
src = ""
root = os.path.dirname(copilot.__file__)
for top, _, files in os.walk(root):
    for name in files:
        if name.endswith(".py"):
            with open(os.path.join(top, name), encoding="utf-8") as f:
                src += f.read()
out["wire"] = {m: f'"{m}"' in src for m in json.loads(sys.argv[1])}
with open(os.path.join(root, "client.py"), encoding="utf-8") as f:
    client_src = f.read()
start = client_src.index("async def _start_cli_server")
body = client_src[start:client_src.index("\n    async def ", start + 1)]
out["env_set"] = sorted(set(re.findall(r'env\["([A-Z_]+)"\]\s*=', body)))
out["appended_flags"] = sorted(set(re.findall(r'"(--[a-z-]+)"', body)))
# The recorder's raw tap (phase-4a V7): a private hook, pinned here.
import copilot.client as client_mod
out["raw_tap"] = {"handle_notification": callable(getattr(CopilotClient, "_handle_notification", None)),
                  "set_handler": callable(getattr(client_mod.JsonRpcClient, "set_notification_method_handler",
                                                  None)),
                  "client_is_jsonrpc": "self._client = JsonRpcClient(" in client_src}
# session_options against both signatures (plan §3).
sys.path.insert(0, sys.argv[2])
import sdk_engine
req = {"level": "read", "model": "m", "cwd": "/", "effort": "high", "long_context": True, "subagents": True,
       "allow_shell": [], "add_dirs": [], "disabled_servers": [], "instructions": False,
       "instructions_dirs": ["/i"], "system_append": "x", "sandbox": {"enabled": True}}
nothing = lambda *_: None
create = sdk_engine.session_options(req, nothing, nothing)
resume = sdk_engine.session_options(req, nothing, nothing, resume=True)
# The resume path's mode calls (plan §1 Migration).
from copilot.rpc import PermissionsSetModeRequest
from copilot.session_events import PermissionMode
from copilot._generated.rpc import PermissionsApi
out["mode_api"] = {"methods": {m: inspect.iscoroutinefunction(getattr(PermissionsApi, m, None))
                               for m in ("clear_resume_escalation", "set_mode", "get_mode")},
                   "modes": sorted(m.value for m in PermissionMode),
                   "set_request": PermissionsSetModeRequest(mode=PermissionMode("manual")).to_dict(),
                   "continue_pending_work": "continue_pending_work" in inspect.signature(
                       CopilotClient.resume_session).parameters}
# The control channel (phase 8, V5): send's delivery mode, abort, and the user.message fields that confirm a message.
from copilot.session import CopilotSession
from copilot._generated.session_events import UserMessageData, UserMessageDelivery
send = inspect.signature(CopilotSession.send).parameters
out["control_api"] = {"mode": str(send["mode"].annotation) if "mode" in send else None,
                      "response_schema": "response_schema" in send,
                      "coroutines": {m: inspect.iscoroutinefunction(getattr(CopilotSession, m, None))
                                     for m in ("send", "abort")},
                      "message_id_returned": 'response["messageId"]' in src,
                      "user_message": [f for f in ("message_id", "delivery") if f in fields(UserMessageData)],
                      "delivery": sorted(d.value for d in UserMessageDelivery)}
out["options"] = {"create": sorted(create), "resume": sorted(resume),
                  "create_params": sorted(inspect.signature(CopilotClient.create_session).parameters),
                  "resume_params": sorted(inspect.signature(CopilotClient.resume_session).parameters),
                  "resume_permissions": sorted(resume["permissions"])}
# Phase 10: the context options as the SDK types name them.
from copilot.client import CreateSessionInstructionOptions, SessionInstructionOptions
from copilot.session import SystemMessageAppendConfig
out["context"] = {"create": create["instructions"], "resume": resume["instructions"],
                  "system": [create["system_message"], resume["system_message"]],
                  "instruction_keys": sorted(set(CreateSessionInstructionOptions.__annotations__)
                                             & set(SessionInstructionOptions.__annotations__)),
                  "append_keys": sorted(SystemMessageAppendConfig.__annotations__)}
# Phase 9: --ask registers the user-input handler under the interaction options (V12).
from copilot.client import SessionInteractionOptions
asked = sdk_engine.session_options(dict(req, ask=True), nothing, nothing, on_user_input=nothing)
out["interaction"] = {"keys": sorted(asked["interaction"]),
                      "allowed": sorted(SessionInteractionOptions.__annotations__),
                      "without_ask": "interaction" in create}
print(json.dumps(out))
'''

# Every method tests/fake_runtime.py answers: each must be one the SDK can send.
FAKE_METHODS = ["connect", "ping", "status.get", "auth.getStatus", "models.list", "runtime.shutdown",
                "sandbox.getHostSupport", "session.create", "session.options.update", "session.usage.getMetrics",
                "session.send", "session.abort", "session.detach",
                "session.permissions.handlePendingPermissionRequest", "session.resume",
                "session.permissions.clearResumeEscalation", "session.permissions.setMode",
                "session.permissions.getMode",
                # what the fake sends: a server request and the event notification
                "hooks.invoke", "session.event"]


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_sdk(cls)
        proc = subprocess.run([sdk_python(), "-I", "-c", CHECK, json.dumps(FAKE_METHODS), LIB], capture_output=True,
                              text=True, cwd=HERE)
        if proc.returncode:
            raise AssertionError(proc.stderr)
        cls.got = json.loads(proc.stdout)

    def test_versions_match_the_pin(self):
        self.assertEqual((self.got["sdk"], self.got["cli"], self.got["protocol"]),
                         (PIN["sdk"], PIN["cli"], PIN["protocol"]))

    def test_client_construction(self):
        self.assertLessEqual({"mode", "runtime", "github", "observability"}, set(self.got["client_kw"]))
        self.assertLessEqual({"path", "args", "env", "working_directory", "base_directory"},
                             set(self.got["stdio_kw"]))
        self.assertEqual(self.got["client_methods"], dict.fromkeys(
            ("start", "stop", "force_stop", "get_status", "get_auth_status", "list_models"), True))

    def test_response_fields(self):
        self.assertLessEqual({"version", "protocol_version"}, set(self.got["status_fields"]))
        self.assertLessEqual({"is_authenticated", "auth_type", "host", "login"}, set(self.got["auth_fields"]))
        self.assertLessEqual({"id", "name", "billing", "model_picker_price_category"}, set(self.got["model_fields"]))
        self.assertIn("multiplier", self.got["billing_fields"])
        self.assertLessEqual({"low", "medium", "high"}, set(self.got["price_categories"]))

    def test_the_fake_answers_only_methods_the_sdk_sends(self):
        self.assertEqual(self.got["wire"], dict.fromkeys(FAKE_METHODS, True))

    def test_what_the_sdk_adds_to_the_runtime_environment(self):
        """Only COPILOT_HOME and COPILOT_RUNTIME_PROCESS_FILE_LOGGING apply to this client: the token variable needs
        github.token, COPILOT_DISABLE_KEYTAR mode "empty", COPILOT_CONNECTION_TOKEN TCP. A new name here must be
        checked against the token assertion and the exact-environment test."""
        self.assertEqual(self.got["env_set"], ["COPILOT_CONNECTION_TOKEN", "COPILOT_DISABLE_KEYTAR", "COPILOT_HOME",
                                               "COPILOT_RUNTIME_PROCESS_FILE_LOGGING", "COPILOT_SDK_AUTH_TOKEN"])

    def test_flags_the_sdk_appends(self):
        """The shim forwards these to the runtime; --auth-token-env and --no-auto-login never apply (no token,
        use_logged_in_user)."""
        self.assertLessEqual({"--headless", "--no-auto-update", "--stdio", "--auth-token-env", "--no-auto-login"},
                             set(self.got["appended_flags"]))

    def test_the_recorders_raw_tap_exists(self):
        self.assertEqual(self.got["raw_tap"], {"handle_notification": True, "set_handler": True,
                                               "client_is_jsonrpc": True})

    def test_the_control_channel_calls(self):
        c = self.got["control_api"]
        self.assertIn("'enqueue', 'immediate'", c["mode"])
        self.assertEqual(c["coroutines"], {"send": True, "abort": True})
        self.assertTrue(c["message_id_returned"])
        self.assertEqual(c["user_message"], ["message_id", "delivery"])
        self.assertEqual(c["delivery"], ["idle", "queued", "steering"])
        self.assertTrue(c["response_schema"])

    def test_the_resume_mode_calls(self):
        m = self.got["mode_api"]
        self.assertEqual(m["methods"], dict.fromkeys(("clear_resume_escalation", "set_mode", "get_mode"), True))
        self.assertEqual(m["modes"], ["allow-all", "assisted", "manual"])
        self.assertEqual(m["set_request"], {"mode": "manual"})
        self.assertTrue(m["continue_pending_work"])

    def test_session_options_match_both_signatures(self):
        o = self.got["options"]
        self.assertLessEqual(set(o["create"]), set(o["create_params"]))
        self.assertLessEqual(set(o["resume"]), set(o["resume_params"]))
        self.assertNotIn("mode", o["resume_permissions"])
        self.assertIn("instructions", o["create"])
        self.assertIn("inference", o["create"])
        self.assertIn("system_message", o["resume"])

    def test_context_options_use_the_sdk_names(self):
        c = self.got["context"]
        want = {"skip_custom_instructions": True, "directories": ["/i"]}
        self.assertEqual((c["create"], c["resume"]), (want, want))
        self.assertLessEqual(set(want), set(c["instruction_keys"]))
        self.assertEqual(c["system"], [{"mode": "append", "content": "x"}] * 2)
        self.assertEqual(c["append_keys"], ["content", "mode"])

    def test_ask_sets_the_user_input_handler(self):
        i = self.got["interaction"]
        self.assertEqual(i["keys"], ["on_user_input_request"])
        self.assertIn("on_user_input_request", i["allowed"])
        self.assertFalse(i["without_ask"])


if __name__ == "__main__":
    unittest.main()
