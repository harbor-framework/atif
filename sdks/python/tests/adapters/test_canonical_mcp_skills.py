# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for adapter MCP prefix parsing, sentinel filtering, and nested skill canonicalization."""

from __future__ import annotations

import time
import unittest

from atif.adapters._common import canonicalize_action
from atif.adapters._common.canonical_skills import (
    extract_skill_ref_from_path,
    extract_skill_script_from_cmd,
)
from atif.v2 import CanonicalAction


class CanonicalMcpSkillsTest(unittest.TestCase):
    """Verifies adapter MCP prefixes, sentinel server filtering, and nested skill rules."""

    def test_mcp_prefix_and_resource_server_extraction(self) -> None:
        # 1. Single-underscore eager MCP tool (`mcp_docs-bridge_docs_bridge_save_doc_node`)
        c_eager = canonicalize_action(
            "mcp_docs-bridge_docs_bridge_save_doc_node",
            {"project_name": "demo"},
        )
        assert c_eager is not None
        validated_eager = CanonicalAction.model_validate(c_eager)
        assert validated_eager.mcp is not None
        self.assertEqual(validated_eager.mcp.server_name, "docs-bridge_docs_bridge")
        self.assertEqual(validated_eager.mcp.tool_name, "save_doc_node")
        self.assertEqual(validated_eager.type, "mcp_tool")

        # 2. Single-underscore `mcp_<srv>_<tool>` and hyphen `mcp-<srv>_<tool>`
        c_srv = CanonicalAction.model_validate(
            canonicalize_action("mcp_github_get_issue", {"issue": 7})
        )
        assert c_srv.mcp is not None
        self.assertEqual(c_srv.mcp.server_name, "github")
        self.assertEqual(c_srv.mcp.tool_name, "get_issue")

        c_hyp = CanonicalAction.model_validate(canonicalize_action("mcp-linear_list_issues", {}))
        assert c_hyp.mcp is not None
        self.assertEqual(c_hyp.mcp.server_name, "linear")
        self.assertEqual(c_hyp.mcp.tool_name, "list_issues")

        # 3. `list_resources(ServerName=...)` & `read_resource(ServerName=..., Uri=...)`
        c_lr = CanonicalAction.model_validate(
            canonicalize_action("list_resources", {"ServerName": "docs-bridge"})
        )
        self.assertEqual(c_lr.type, "resource_discovery")
        assert c_lr.mcp is not None
        self.assertEqual(c_lr.mcp.server_name, "docs-bridge")
        self.assertEqual(c_lr.mcp.tool_name, "list_resources")

        c_rr = CanonicalAction.model_validate(
            canonicalize_action(
                "read_resource",
                {"ServerName": "docs-bridge", "Uri": "schema://Document"},
            )
        )
        self.assertEqual(c_rr.type, "resource_discovery")
        assert c_rr.mcp is not None and c_rr.resource_discovery is not None
        self.assertEqual(c_rr.mcp.server_name, "docs-bridge")
        self.assertEqual(c_rr.resource_discovery.query, "schema://Document")

    def test_no_sentinel_mcp_servers_and_nested_skill_paths(self) -> None:
        # 4. Never emit `"unknown"` or `"default"` as MCP `server_name`
        self.assertIsNone(canonicalize_action("call_mcp_tool", {}))
        self.assertIsNone(
            canonicalize_action("call_mcp_tool", {"ServerName": "unknown", "ToolName": "ping"})
        )
        self.assertIsNone(
            canonicalize_action("call_mcp_tool", {"ServerName": "default", "ToolName": "ping"})
        )

        # 5. Broadened nested & repo `SKILL.md` / skill dir reference & script paths
        c_repo_skill = CanonicalAction.model_validate(
            canonicalize_action("read_file", {"Path": "/repo/tools/bugaboo/SKILL.md"})
        )
        self.assertEqual(c_repo_skill.type, "skill_reference")
        assert c_repo_skill.skill_reference is not None
        self.assertEqual(c_repo_skill.skill_reference.skill_name, "bugaboo")

        c_nested_ref = CanonicalAction.model_validate(
            canonicalize_action(
                "view_file",
                {"Path": "/repo/plugins/design/skills/ui-polish/references/checklist.md"},
            )
        )
        self.assertEqual(c_nested_ref.type, "skill_reference")
        assert c_nested_ref.skill_reference is not None
        self.assertEqual(c_nested_ref.skill_reference.skill_name, "ui-polish")

        c_nested_ss = CanonicalAction.model_validate(
            canonicalize_action(
                "run_command",
                {
                    "CommandLine": (
                        "python3 /repo/plugins/design/skills/ui-polish/scripts/lint.py --strict"
                    )
                },
                exit_code=2,
            )
        )
        self.assertEqual(c_nested_ss.type, "skill_script")
        assert c_nested_ss.skill_script is not None
        self.assertEqual(c_nested_ss.skill_script.skill_name, "ui-polish")
        self.assertEqual(c_nested_ss.skill_script.script_name, "lint.py")
        self.assertIsNotNone(c_nested_ss.skill_script)

        self.assertEqual(
            CanonicalAction.model_validate(
                canonicalize_action("load_skill", {"name": "deploy"})
            ).type,
            "skill_activate",
        )
        self.assertEqual(
            CanonicalAction.model_validate(
                canonicalize_action("get_skill_doc", {"skill": "deploy", "path": "SKILL.md"})
            ).type,
            "skill_reference",
        )
        self.assertEqual(
            CanonicalAction.model_validate(
                canonicalize_action(
                    "execute_skill",
                    {"skill": "deploy", "script": "run.py"},
                    exit_code=0,
                )
            ).type,
            "skill_script",
        )
        for disc_tool in (
            "list_skills",
            "find_skills",
            "search_skills",
            "skill_find",
            "skill_search",
        ):
            self.assertEqual(
                CanonicalAction.model_validate(
                    canonicalize_action(disc_tool, {"query": "deploy"})
                ).type,
                "resource_discovery",
            )

    def test_skill_ref_and_script_cmd_linear_runtime_on_25kb_inputs(self) -> None:
        adv_path = "/workspace/skills/" + "a/" * 12_500 + "references/guide.md"
        adv_cmd = "python3 " + "KEY=val " * 50 + "/skills/" + "x/" * 12_500 + "scripts/run.py --k"
        adv_slash_only = "skills/" * 4_000 + "references/" * 1_000
        for fn, payload in (
            (extract_skill_ref_from_path, adv_path),
            (extract_skill_ref_from_path, adv_slash_only),
            (extract_skill_script_from_cmd, adv_cmd),
        ):
            self.assertGreaterEqual(len(payload), 25_000)
            t0 = time.perf_counter()
            fn(payload)
            self.assertLess((time.perf_counter() - t0) * 1000.0, 50.0)

        for tool_name, args in (
            ("read_file", {"file_path": adv_path}),
            ("Bash", {"command": adv_cmd}),
        ):
            t0 = time.perf_counter()
            canonicalize_action(tool_name, args)
            self.assertLess((time.perf_counter() - t0) * 1000.0, 50.0)


if __name__ == "__main__":
    unittest.main()
