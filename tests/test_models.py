"""Role model policies never require a live provider."""

import json
import tempfile
import unittest
from pathlib import Path

from agent_orchestrator import engine


class ModelPolicies(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_defaults_and_role_overrides_apply_to_new_and_resumed_sessions(self):
        for role, effort in (("lead", "high"), ("worker", "medium"), ("reviewer", "medium")):
            with self.subTest(role=role):
                self.assertEqual(engine.model_policy(self.root, role), {"reasoning_effort": effort})
        (self.root / "models.json").write_text(json.dumps({
            "lead": {"model": "planner-model", "reasoning_effort": "xhigh"},
            "worker": {"model": "execution-model"},
        }))
        for role, model, effort in (("lead", "planner-model", "xhigh"), ("worker", "execution-model", "medium")):
            for thread in (None, "saved-thread"):
                with self.subTest(role=role, thread=thread):
                    argv = engine.codex_argv({"role": role, "thread": thread}, policy=engine.model_policy(self.root, role))
                    self.assertIn('model=' + json.dumps(model), argv)
                    self.assertIn('model_reasoning_effort=' + json.dumps(effort), argv)
                    self.assertIn('approval_policy="never"', argv)
                    self.assertIn('features.multi_agent=false', argv)
                    self.assertEqual("resume" in argv, bool(thread))

    def test_bad_configuration_is_not_silently_ignored(self):
        for value in ([], {"planner": {}}, {"worker": []}, {"lead": {"typo": "model"}},
                      {"reviewer": {"model": None}}, {"worker": {"reasoning_effort": " "}},
                      {"lead": {"model": "bad\nmodel"}}):
            with self.subTest(value=value):
                (self.root / "models.json").write_text(json.dumps(value))
                with self.assertRaisesRegex(ValueError, "models.json"):
                    engine.model_policy(self.root, "lead")
        (self.root / "models.json").write_text("{")
        with self.assertRaisesRegex(ValueError, "Cannot read model settings"):
            engine.model_policy(self.root, "worker")


if __name__ == "__main__":
    unittest.main()
