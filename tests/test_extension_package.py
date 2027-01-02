import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import extension_package  # noqa: E402


class ExtensionPackageTests(unittest.TestCase):
    def test_builds_deterministic_chromium_zip_with_manifest_at_root(self):
        manifest = extension_package.load_manifest()
        with tempfile.TemporaryDirectory() as folder:
            first = extension_package.build_extension_zip(output_dir=folder)
            self.assertEqual(first.name, f"graph-knowledge-account-importer-{manifest['version']}.zip")
            first_bytes = first.read_bytes()
            second = extension_package.build_extension_zip(output_dir=folder)
            self.assertEqual(second.read_bytes(), first_bytes)

            with zipfile.ZipFile(first) as archive:
                names = archive.namelist()
                self.assertIn("manifest.json", names)
                self.assertIn("README.md", names)
                self.assertIn("LICENSE", names)
                self.assertIn("lib/prime_flow.js", names)
                self.assertIn("popup/popup.html", names)
                self.assertIn("runner/runner.html", names)
                self.assertTrue(all(not name.startswith("extension/") for name in names))
                self.assertTrue(all("\\" not in name for name in names))
                packaged_manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
                self.assertEqual(packaged_manifest["manifest_version"], 3)
                self.assertEqual(packaged_manifest["version"], manifest["version"])

    def test_hidden_files_and_python_cache_are_excluded(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "extension"
            shutil.copytree(extension_package.DEFAULT_EXTENSION_DIR, source)
            (source / "lib" / "__pycache__").mkdir(parents=True, exist_ok=True)
            (source / "lib" / "__pycache__" / "runner_core.pyc").write_bytes(b"cache")
            (source / "lib" / ".hidden.js").write_text("hidden", encoding="utf-8")
            (source / "popup" / ".DS_Store").write_bytes(b"finder")
            target = extension_package.build_extension_zip(
                extension_dir=source, output_dir=Path(folder) / "dist",
            )
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
            self.assertNotIn("lib/__pycache__/runner_core.pyc", names)
            self.assertNotIn("lib/.hidden.js", names)
            self.assertNotIn("popup/.DS_Store", names)

    def test_builds_deterministic_firefox_xpi_with_gecko_metadata(self):
        manifest = extension_package.load_manifest()
        gecko = manifest["browser_specific_settings"]["gecko"]
        with tempfile.TemporaryDirectory() as folder:
            first = extension_package.build_extension_xpi(output_dir=folder)
            self.assertEqual(
                first.name, f"graph-knowledge-account-importer-{manifest['version']}-firefox.xpi",
            )
            first_bytes = first.read_bytes()
            second = extension_package.build_extension_xpi(output_dir=folder)
            self.assertEqual(second.read_bytes(), first_bytes)
            with zipfile.ZipFile(first) as archive:
                names = archive.namelist()
                self.assertIn("manifest.json", names)
                self.assertIn("lib/platform.js", names)
                self.assertIn("popup/popup.html", names)
                self.assertIn("runner/runner.html", names)
                packaged = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertEqual(packaged["browser_specific_settings"]["gecko"]["id"], gecko["id"])
            self.assertEqual(
                packaged["browser_specific_settings"]["gecko"]["strict_min_version"],
                gecko["strict_min_version"],
            )

    def test_builds_both_release_packages(self):
        with tempfile.TemporaryDirectory() as folder:
            built = extension_package.build_release_packages(output_dir=folder, target="all")
            self.assertEqual(
                [path.suffix for path in built], [".zip", ".xpi"],
            )
            self.assertEqual(len(list(Path(folder).iterdir())), 2)

    def test_firefox_xpi_requires_gecko_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "extension"
            shutil.copytree(extension_package.DEFAULT_EXTENSION_DIR, source)
            manifest_path = source / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest.pop("browser_specific_settings", None)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "browser_specific_settings.gecko"):
                extension_package.build_extension_xpi(
                    extension_dir=source, output_path=Path(folder) / "out.xpi",
                )

    def test_invalid_manifest_and_missing_popup_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "extension"
            shutil.copytree(extension_package.DEFAULT_EXTENSION_DIR, source)
            manifest_path = source / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

            bad_version = dict(manifest, manifest_version=2)
            manifest_path.write_text(json.dumps(bad_version), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "manifest_version 3"):
                extension_package.build_extension_zip(
                    extension_dir=source, output_path=Path(folder) / "out.zip",
                )

            bad_popup = dict(manifest, action={"default_popup": "popup/missing.html"})
            manifest_path.write_text(json.dumps(bad_popup), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Manifest popup file is missing"):
                extension_package.build_extension_zip(
                    extension_dir=source, output_path=Path(folder) / "out.zip",
                )
            self.assertFalse((Path(folder) / "out.zip").exists())


if __name__ == "__main__":
    unittest.main()
