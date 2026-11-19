"""Discovery and invocation of the EE-SDE manifest script.

Discovery is by what is present (the SDE lets a Windows provider run either
variant), and the invocation is picked from the script's own type — so these
tests run identically on any host.
"""

import tempfile
import unittest
from pathlib import Path

import manifest_bundle


class FindScript(unittest.TestCase):
    """find_script is a pure query: finds, never writes."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def _names(self):
        return sorted(p.name for p in self.dir.iterdir())

    def test_empty_dir_returns_none(self):
        self.assertIsNone(manifest_bundle.find_script(self.dir))

    def test_finds_sh(self):
        (self.dir / "create_manifest.sh").write_text("#!/bin/bash\n")
        self.assertEqual(
            manifest_bundle.find_script(self.dir), self.dir / "create_manifest.sh"
        )

    def test_finds_ps1(self):
        (self.dir / "create_manifest.ps1").write_text("# ps\n")
        self.assertEqual(
            manifest_bundle.find_script(self.dir), self.dir / "create_manifest.ps1"
        )

    def test_raw_powershell_delivery_not_recognised(self):
        # The SDE delivers the PowerShell code as a .txt, but their own
        # instructions say to save it as create_manifest.ps1 — the raw .txt
        # is not a runnable script and must not be picked up.
        (self.dir / "create_manifest_powershell.txt").write_text("# txt\n")
        self.assertIsNone(manifest_bundle.find_script(self.dir))

    def test_find_is_pure_no_files_written(self):
        (self.dir / "create_manifest.sh").write_text("#!/bin/bash\n")
        manifest_bundle.find_script(self.dir)
        self.assertEqual(self._names(), ["create_manifest.sh"])


class CommandFor(unittest.TestCase):
    """Invocation dispatches on the script's type, not the host platform."""

    def test_sh_runs_via_bash(self):
        cmd = manifest_bundle._command_for(Path("/x/create_manifest.sh"))
        self.assertEqual(cmd, ["bash", "/x/create_manifest.sh"])

    def test_ps1_runs_via_powershell_file(self):
        cmd = manifest_bundle._command_for(Path("C:/x/create_manifest.ps1"))
        self.assertEqual(
            cmd[:5], ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
        )
        self.assertTrue(cmd[5].endswith("create_manifest.ps1"))


class RequiredTools(unittest.TestCase):
    """Tool requirements are keyed on the script's type."""

    def test_ps1_needs_powershell_only(self):
        self.assertEqual(
            manifest_bundle._required_tools_for(Path("x/create_manifest.ps1")),
            ("powershell",),
        )

    def test_sh_needs_posix_toolset(self):
        self.assertEqual(
            manifest_bundle._required_tools_for(Path("x/create_manifest.sh")),
            ("bash", "openssl", "gzip", "ssh-keygen"),
        )


if __name__ == "__main__":
    unittest.main()
