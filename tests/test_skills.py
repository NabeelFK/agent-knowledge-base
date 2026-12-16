import json
import re
import unittest
from pathlib import Path

from akb.mcp_tools import TOOL_SPECS
from akb.operations import OPERATIONS
from akb.skill_assets import SKILL_NAME, skill_files, skill_root

NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
LINK_RE = re.compile(r"\[[^\]]+\]\((references/[^)]+)\)")
TOOL_RE = re.compile(r"\bakb_[a-z][a-z0-9_]*\b")
PRIVATE_PATH_RE = re.compile(
    r"(?i)\b[A-Z]:[\\/]+(?:Users|AKB-Processing|Obsidian|Code)\b|/(?:home|Users)/\w+"
)


def parse_frontmatter(text: str) -> tuple[dict, str]:
    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", "Missing YAML frontmatter start"
    end = lines.index("---", 1)
    header_lines = lines[1:end]
    data: dict[str, object] = {}
    i = 0
    while i < len(header_lines):
        line = header_lines[i]
        if not line.strip() or line.startswith("  "):
            i += 1
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        rest = rest.strip()
        if rest in {">-", "|", ">"}:
            folded = []
            i += 1
            while i < len(header_lines) and (
                header_lines[i].startswith("  ") or not header_lines[i].strip()
            ):
                folded.append(header_lines[i].strip())
                i += 1
            data[key] = " ".join(part for part in folded if part)
        elif rest == "":
            nested: dict[str, str] = {}
            i += 1
            while i < len(header_lines) and header_lines[i].startswith("  "):
                sub_k, _, sub_v = header_lines[i].strip().partition(":")
                nested[sub_k.strip()] = sub_v.strip().strip('"').strip("'")
                i += 1
            data[key] = nested
        else:
            data[key] = rest.strip('"').strip("'")
            i += 1
    body = "\n".join(lines[end + 1 :]).strip()
    return data, body


def validate_against_schema(arguments: dict, schema: dict) -> None:
    assert isinstance(arguments, dict)
    props = schema["properties"]
    required = set(schema.get("required", []))
    assert required <= set(arguments), f"Missing required fields: {required - set(arguments)}"
    if schema.get("additionalProperties") is False:
        extra = set(arguments) - set(props)
        assert not extra, f"Unexpected properties: {extra}"
    type_map = {
        "string": str,
        "integer": int,
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    for key, value in arguments.items():
        spec = props[key]
        expected = type_map[spec["type"]]
        if expected is int:
            assert type(value) is int, f"{key} must be int"
        else:
            assert isinstance(value, expected), f"{key} must be {spec['type']}"
        if "enum" in spec:
            assert value in spec["enum"], f"{key}={value!r} not in {spec['enum']}"
        if "minimum" in spec:
            assert value >= spec["minimum"], f"{key} < {spec['minimum']}"


class PortableSkillTests(unittest.TestCase):
    def test_packaged_skill_assets_and_frontmatter(self):
        root = skill_root()
        self.assertTrue(root.is_dir())
        files = skill_files()
        self.assertIn("SKILL.md", files)
        expected_refs = {
            "references/retrieval.md",
            "references/evidence.md",
            "references/knowledge.md",
            "references/resources.md",
            "references/collections.md",
            "references/configuration.md",
            "references/reassessment.md",
            "references/inbox.md",
            "references/processing.md",
            "references/security.md",
        }
        self.assertEqual(set(files) - {"SKILL.md"}, expected_refs)

        skill_text = files["SKILL.md"].read_text(encoding="utf-8")
        meta, body = parse_frontmatter(skill_text)
        self.assertEqual(meta["name"], SKILL_NAME)
        self.assertRegex(str(meta["name"]), NAME_RE)
        self.assertNotIn("--", str(meta["name"]))
        desc = str(meta["description"])
        self.assertTrue(1 <= len(desc) <= 1024)
        self.assertLessEqual(len(str(meta.get("compatibility", ""))), 500)
        # Keep primary SKILL.md concise for progressive disclosure.
        self.assertLess(len(body.split()), 1200)
        # Do not include client-specific non-standard frontmatter keys.
        self.assertNotIn("disable-model-invocation", meta)

        # Every relative reference link in SKILL.md must exist, and every reference must be linked.
        linked = set(LINK_RE.findall(body))
        self.assertEqual(linked, expected_refs)

    def test_documented_mcp_tools_match_registry_and_no_private_paths(self):
        files = skill_files()
        repo_root = Path(__file__).resolve().parents[1]
        docs_guide = repo_root / "docs" / "agent-skills.md"
        texts = {name: handle.read_text(encoding="utf-8") for name, handle in files.items()}
        texts["docs/agent-skills.md"] = docs_guide.read_text(encoding="utf-8")

        mentioned_tools = set()
        for name, text in texts.items():
            self.assertIsNone(PRIVATE_PATH_RE.search(text), f"Private path in {name}")
            found = set(TOOL_RE.findall(text))
            unknown = found - set(TOOL_SPECS)
            self.assertEqual(unknown, set(), f"Unknown MCP tool(s) in {name}: {unknown}")
            mentioned_tools |= found

        # Every exposed MCP tool is covered across the reference docs.
        self.assertEqual(mentioned_tools, set(TOOL_SPECS))

        # Every direct-CLI-only operation is explicitly listed as unavailable in security.md.
        direct_only = {op for op, spec in OPERATIONS.items() if not spec.agent}
        security_text = texts["references/security.md"]
        for op in direct_only:
            self.assertIn(op, security_text)
        self.assertIn("collections.delete", security_text)

    def test_behavioral_evaluation_fixtures_conform_to_mcp_schemas(self):
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "skill_scenarios.json"
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        scenarios = data["scenarios"]
        self.assertGreaterEqual(len(scenarios), 17)
        ids = [item["id"] for item in scenarios]
        self.assertEqual(len(ids), len(set(ids)))

        for scenario in scenarios:
            for field in (
                "id",
                "user_request",
                "permission_context",
                "expected_behavior",
                "allowed_operations",
                "prohibited_operations",
                "stopping_condition",
            ):
                self.assertIn(field, scenario)
            for op in scenario["allowed_operations"]:
                self.assertIn(op, TOOL_SPECS, f"Invalid allowed tool in {scenario['id']}: {op}")
            for call in scenario.get("example_calls", []):
                tool = call["tool"]
                self.assertIn(tool, TOOL_SPECS, f"Unknown example tool in {scenario['id']}: {tool}")
                validate_against_schema(call["arguments"], TOOL_SPECS[tool].input_schema)
