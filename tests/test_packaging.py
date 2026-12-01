import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent.parent
ADDON_DIR = ROOT / "anki_tts_addon"


def _read(path):
    return path.read_text(encoding="utf-8")


def _pyproject_value(key):
    match = re.search(rf'^{key} = "([^"]+)"$', _read(ROOT / "pyproject.toml"), re.M)
    return match.group(1) if match else None


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(_read(ADDON_DIR / "manifest.json"))

    def test_package_matches_addon_folder(self):
        self.assertEqual(self.manifest["package"], ADDON_DIR.name)

    def test_requires_anki_with_python_313(self):
        # The vendored aiohttp stack needs Python >= 3.10 and ships cp313
        # extensions; Anki 25.07 was the first release on Python 3.13.
        self.assertEqual(self.manifest["min_point_version"], 250700)
        self.assertNotIn("max_point_version", self.manifest)

    def test_human_version_follows_pyproject(self):
        self.assertEqual(self.manifest["human_version"], _pyproject_value("version"))


class EdgeTtsFloorTests(unittest.TestCase):
    def test_floor_is_the_same_everywhere(self):
        engine = re.search(
            r"^EDGE_TTS_MIN_VERSION = \((\d+), (\d+), (\d+)\)$",
            _read(ADDON_DIR / "tts_engine.py"),
            re.M,
        )
        build = re.search(
            r'EDGE_TTS_MIN_VERSION="\$\{EDGE_TTS_MIN_VERSION:-([\d.]+)\}"',
            _read(ROOT / "build_addon.sh"),
        )
        pyproject = re.search(r'"edge-tts>=([\d.]+)"', _read(ROOT / "pyproject.toml"))
        self.assertIsNotNone(engine)
        self.assertIsNotNone(build)
        self.assertIsNotNone(pyproject)
        floor = ".".join(engine.groups())
        self.assertEqual(build.group(1), floor)
        self.assertEqual(pyproject.group(1), floor)


@unittest.skipUnless(shutil.which("bash") and shutil.which("zip"), "build needs bash and zip")
class PackageBuildTests(unittest.TestCase):
    def test_build_excludes_user_data_and_preserves_package_on_failed_retarget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "build_addon.sh"
            shutil.copyfile(ROOT / script.name, script)
            addon = root / ADDON_DIR.name
            data = addon / "user_files"
            data.mkdir(parents=True)
            (data / "README.txt").write_text("Keep local data here.")
            (data / "personal-notes.txt").write_text("Local only")
            vendor = addon / "vendor"
            edge = vendor / "edge_tts"
            edge.mkdir(parents=True)
            (edge / "__init__.py").touch()
            (edge / "version.py").write_text('__version__ = "7.3.1"\n')
            target_file = vendor / ".anki-tts-target"
            target_file.write_text("3.13 macosx_11_0_arm64\n")
            env = dict(os.environ, ANKI_PY_VERSION="3.13",
                       ANKI_PY_PLATFORM="macosx_11_0_arm64", REFRESH_VENDOR="",
                       EDGE_TTS_MIN_VERSION="7.3.1", PIP_NO_INDEX="1", PIP_FIND_LINKS="")
            build = ["bash", str(script)]
            built = subprocess.run(build, env=env, capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stderr)
            archive = root / "anki_tts.ankiaddon"
            with ZipFile(archive) as package:
                self.assertIn("user_files/README.txt", package.namelist())
                self.assertNotIn("user_files/personal-notes.txt", package.namelist())
                self.assertNotIn("vendor/.anki-tts-target", package.namelist())
            previous = archive.read_bytes()
            env["ANKI_PY_PLATFORM"] = "win_amd64"
            failed = subprocess.run(build, env=env, capture_output=True, text=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("Vendoring", failed.stdout)
            self.assertEqual(archive.read_bytes(), previous)
            self.assertEqual(target_file.read_text().strip(), "3.13 macosx_11_0_arm64")


if __name__ == "__main__":
    unittest.main()
