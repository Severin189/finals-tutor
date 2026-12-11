import base64
import hashlib
import json
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_distributions import build, SKILL
from preview_dsh_market import market_files


class DistributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.output = Path(cls.scratch.name)
        build(cls.output)

    def test_local_skill_is_discoverable_with_all_relative_resources(self):
        with ZipFile(self.output / "finals-tutor-skill.zip") as archive:
            archive.extractall(self.output / "codex")
        installed = self.output / "codex/finals-tutor"
        self.assertEqual((installed / "SKILL.md").read_bytes(), (SKILL / "SKILL.md").read_bytes())
        self.assertTrue((installed / "scripts/intake.py").is_file())
        for player_file in ("scripts/bili_watch.py", "scripts/bili_page.py"):
            self.assertEqual((installed / player_file).read_bytes(), (SKILL / player_file).read_bytes())
        for path in (SKILL / "references").glob("*.md"):
            self.assertEqual((installed / "references" / path.name).read_bytes(), path.read_bytes())

    def test_gemini_import_and_plain_chat_have_the_same_standalone_instructions(self):
        with ZipFile(self.output / "finals-tutor-gemini.zip") as archive:
            self.assertEqual(archive.namelist(), ["SKILL.md"])
            skill = archive.read("SKILL.md").decode("utf-8")
        header, body = skill.split("\n---\n", 1)
        self.assertIn("name: finals-tutor", header.splitlines())
        self.assertEqual(body, (self.output / "finals-tutor-chat.txt").read_text(encoding="utf-8"))
        self.assertNotIn("references/", body)
        self.assertNotIn("scripts/", body)
        for path in (SKILL / "references/bilibili.md", SKILL / "references/ebooks.md", SKILL / "references/figures.md",
                     SKILL / "references/worked-example.md", ROOT / "adapters/gemini/attachments.md"):
            self.assertIn(path.read_text(encoding="utf-8").strip(), body)

    def test_antigravity_plugin_discovers_the_packaged_skill_by_default(self):
        with ZipFile(self.output / "finals-tutor-antigravity.zip") as archive:
            archive.extractall(self.output / "antigravity")
        plugin = self.output / "antigravity/finals-tutor"
        manifest = json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "finals-tutor")
        self.assertNotIn("skills", manifest)
        installed = plugin / "skills/finals-tutor"
        self.assertEqual((installed / "SKILL.md").read_bytes(), (SKILL / "SKILL.md").read_bytes())
        self.assertTrue((installed / "scripts/read_evidence.py").is_file())

    def test_dsh_package_resolves_its_bundle_entry_and_tutor_resources(self):
        with tarfile.open(self.output / "finals-tutor-dsh.tgz", "r:gz") as archive:
            package = json.load(archive.extractfile("package/package.json"))
            for relative_path in (package["exports"]["."], package["dsh"]["bundle"]["patch"]):
                self.assertIsNotNone(archive.getmember("package/" + relative_path.removeprefix("./")))
            for lang in ("en", "zh"):
                locale = package["exports"]["./locale/*.json"].replace("*", lang).removeprefix("./")
                self.assertIn("title", json.load(archive.extractfile("package/" + locale))["meta"])
            for name in ("SKILL.md", "references/intake.md", "scripts/intake.py",
                         "references/bilibili.md", "scripts/bili_watch.py", "scripts/bili_page.py"):
                member = "package/.agents/skills/finals-tutor/" + name
                self.assertEqual(archive.extractfile(member).read(), (SKILL / name).read_bytes())

    def test_private_market_install_resolves_to_the_displayed_bundle(self):
        bundle = self.output / "finals-tutor-dsh.tgz"
        origin = "http://127.0.0.1:23456"
        files = market_files(bundle, origin)
        listing, = json.loads(files["/index.json"][1])["plugins"]
        release, = listing["versions"]
        self.assertEqual(release["source"], {"type": "npm", "registry": origin + "/"})
        metadata = json.loads(files["/" + listing["name"]][1])
        package = metadata["versions"][release["version"]]
        self.assertEqual(package["engines"], release["engines"])
        url = urlsplit(package["dist"]["tarball"])
        self.assertEqual(url.netloc, "127.0.0.1:23456")
        payload = files[url.path][1]
        self.assertEqual(payload, bundle.read_bytes())
        digest = base64.b64encode(hashlib.sha512(payload).digest()).decode("ascii")
        self.assertEqual(package["dist"]["integrity"], "sha512-" + digest)


if __name__ == "__main__":
    unittest.main()
