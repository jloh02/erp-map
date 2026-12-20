import subprocess
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(sys.executable).parent

ENTRY_POINTS = [
    ("erpmap", "erpmap", ["-m", "erpmap"]),
    ("erp-fetch", "erp-fetch", ["-m", "erpmap.pipeline.fetch"]),
    ("erp-join", "erp-join", ["-m", "erpmap.pipeline.join"]),
    ("erp-curate", "erp-curate", ["-m", "erpmap.pipeline.curate"]),
    ("erp-validate", "erp-validate", ["-m", "erpmap.pipeline.validate"]),
    ("erp-pdf-rates", "erp-pdf-rates", ["-m", "erpmap.pipeline.pdf_rates"]),
    ("erp-preview-map", "erp-preview-map", ["-m", "erpmap.pipeline.preview_map"]),
    ("erpmap-sync", "erpmap-sync", ["-m", "erpmap.sync"]),
    ("erpmap-watch", "erpmap-watch", ["-m", "erpmap.watch"]),
    ("generate-erp-icons", "generate-erp-icons", ["-m", "erpmap.icons"]),
    ("erpmap.browser", None, ["-m", "erpmap.browser"]),
]


def command_for(script_name, module_args):
    if script_name is not None and (SCRIPTS / script_name).is_file():
        return [str(SCRIPTS / script_name)]
    return [sys.executable] + module_args


class HelpTests(unittest.TestCase):
    def test_entry_points_print_help(self):
        for name, script, module_args in ENTRY_POINTS:
            with self.subTest(entry_point=name):
                result = subprocess.run(
                    command_for(script, module_args) + ["--help"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage", result.stdout.lower())

    def test_mymaps_subcommands_print_help(self):
        for command in ("inspect", "set-rate", "set-field", "create-map", "trash-map"):
            with self.subTest(command=command):
                result = subprocess.run(
                    command_for("erpmap", ["-m", "erpmap"]) + [command, "--help"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage", result.stdout.lower())

    def test_browser_phases_print_help(self):
        for phase in ("inspect", "change", "field", "create-map", "trash-map"):
            with self.subTest(phase=phase):
                result = subprocess.run(
                    command_for(None, ["-m", "erpmap.browser"]) + [phase, "--help"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage", result.stdout.lower())


class SessionGuardTests(unittest.TestCase):
    def test_browser_only_commands_refuse_without_browser(self):
        mid = "1AbCdEf0123456789AbCdEf0123456789"
        for command, args in (("create-map", []), ("trash-map", [mid])):
            with self.subTest(command=command):
                result = subprocess.run(
                    command_for("erpmap", ["-m", "erpmap"]) + [command] + args,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Supply --browser", result.stderr)


if __name__ == "__main__":
    unittest.main()
