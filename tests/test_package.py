import importlib
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class PackageTests(unittest.TestCase):
    def test_import_has_no_stdout_side_effects(self):
        sys.modules.pop("weather_edge_mcp", None)
        buf = io.StringIO()
        with redirect_stdout(buf):
            mod = importlib.import_module("weather_edge_mcp")
        self.assertEqual(buf.getvalue(), "")
        self.assertTrue(hasattr(mod, "__version__"))

    def test_cli_parser_defaults(self):
        from weather_edge_mcp.cli import build_parser

        args = build_parser().parse_args([])
        self.assertEqual(args.transport, "stdio")
        self.assertEqual(args.port, 8050)

    def test_city_listing_contains_expected_keys(self):
        from weather_edge_mcp.core import format_city_list

        listing = format_city_list()
        self.assertIn("nyc", listing)
        self.assertIn("miami", listing)

    def test_no_private_repository_dependency_and_no_secret_defaults(self):
        import re
        pattern = re.compile(r"^\s*(from|import)\s+(copytrade|piggybank|scripts)\b", re.M)
        for path in (SRC / "weather_edge_mcp").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(pattern.search(text), f"{path.name} imports a private repository")
            self.assertNotRegex(text, r"(?i)(api[_-]?key|secret|password)\s*=\s*[\"'][A-Za-z0-9_\-]{12,}[\"']", f"{path.name} carries a credential-looking literal")

    def test_versions_agree_and_tool_names_are_preserved(self):
        import tomllib

        import weather_edge_mcp
        from weather_edge_mcp import web_app            # mcp_server is read as source: the mcp library is an install-time dependency and need not be present to check names
        declared = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        self.assertEqual({declared, weather_edge_mcp.__version__, web_app.VERSION}, {declared})
        source = (SRC / "weather_edge_mcp" / "mcp_server.py").read_text(encoding="utf-8")
        for tool in ("get_weather_signals", "get_all_signals", "get_forecast", "get_station_observation", "list_cities"):
            self.assertIn(f"def {tool}(", source)
        self.assertIn("@mcp.tool()", source)

    def test_cli_help_and_bad_arguments_are_documented_and_clean(self):
        import subprocess
        env_src = str(SRC)
        ok = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, r'{env_src}'); from weather_edge_mcp.cli import build_parser; build_parser().parse_args(['--help'])"],
                            capture_output=True, text=True, timeout=60)
        self.assertEqual(ok.returncode, 0)
        self.assertIn("--transport", ok.stdout)
        bad = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, r'{env_src}'); from weather_edge_mcp.cli import build_parser; build_parser().parse_args(['--transport', 'carrier-pigeon'])"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(bad.stdout, "")                      # a usage error goes to stderr: stdout stays clean for the stdio transport
        self.assertIn("invalid choice", bad.stderr)

    def test_public_docs_separate_software_status_from_commercial_status(self):
        page = (ROOT / "docs" / "PRODUCT.md").read_text(encoding="utf-8")
        for needle in ("simulated", "none observed", "Not cleared", "no validated demand", "off by default"):
            self.assertIn(needle, page)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("local test provider", readme)
        self.assertIn("never\nserved free by accident", readme)
        for text in (page, readme):
            for claim in ("guaranteed", "proven edge", "profitable", "paying customers"):
                self.assertNotIn(claim, text.lower())


if __name__ == "__main__":
    unittest.main()
