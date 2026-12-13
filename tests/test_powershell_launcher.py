import json
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SHELL = shutil.which("pwsh") or shutil.which("powershell")


@unittest.skipUnless(SHELL and (ROOT / "run.ps1").exists(), "PowerShell launcher unavailable")
class LauncherTests(unittest.TestCase):
    def invoke(self, options):
        script = """
        function Invoke-HarnessFixture {
            $global:LASTEXITCODE = 3
            ConvertTo-Json -Compress -InputObject $args
        }
        $project = (Get-ChildItem templates/unreal-project/*.uproject)[0].FullName
        & ./run.ps1 -Project $project -Python Invoke-HarnessFixture -NoEditor -NoInstall -SkipValidation """ + options + """
        exit $LASTEXITCODE
        """
        return subprocess.run([SHELL, "-NoProfile", "-NonInteractive", "-Command", script],
                              cwd=ROOT, capture_output=True, timeout=30)

    def test_jsonl_forwards_review_and_waiting_exit_code(self):
        result = self.invoke('-Prompt "Create folder" -Permissions plan -Jsonl -NoProjectInstructions')
        self.assertEqual(result.returncode, 3, result.stderr)
        args = json.loads(result.stdout)
        self.assertIn("Create folder", args)
        self.assertEqual(args[args.index("--permissions") + 1], "plan")
        self.assertIn("--jsonl", args)
        self.assertIn("--no-project-instructions", args)

    def test_resume_forwards_a_single_decision(self):
        result = self.invoke('-ResumeTask abc -Answer "use folder A" -Json')
        self.assertEqual(result.returncode, 3, result.stderr)
        args = json.loads(result.stdout)
        self.assertEqual(args[args.index("--answer") + 1], "use folder A")
        self.assertNotEqual(self.invoke("-ResumeTask abc -Answer A -ApproveBatch B").returncode, 0)
