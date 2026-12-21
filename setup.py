"""Bundle installer resources in one archive, avoiding Windows wheel path limits."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def run(self):
        super().run()
        root = Path(__file__).resolve().parent
        sources = [root / "scripts/install.py", root / "unreal_harness/unreal/contracts/action_contract.py"]
        for folder in ("templates/unreal-project/Content/Python", "templates/unreal-project/Plugins/UnrealCodexGraph", ".agents/skills/unreal-game-builder"):
            sources += sorted(path for path in (root / folder).rglob("*") if path.is_file() and
                              path.suffix in {".py", ".json", ".uplugin", ".cs", ".h", ".cpp", ".ini", ".md", ".yaml"})
        with ZipFile(Path(self.build_lib) / "unreal_harness/_resources.zip", "w", compression=ZIP_DEFLATED) as archive:
            for source in sources:
                archive.write(source, source.relative_to(root).as_posix())


setup(cmdclass={"build_py": BuildPy})
