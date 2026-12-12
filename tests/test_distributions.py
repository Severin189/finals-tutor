import base64
import hashlib
import json
from pathlib import Path
import posixpath
import re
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
        cls.modules = {path.stem: path.read_bytes() for path in (SKILL / "modules").glob("*.md")}
        build(cls.output)

    def test_local_skill_is_discoverable_with_all_relative_resources(self):
        with ZipFile(self.output / "finals-tutor-skill.zip") as archive:
            archive.extractall(self.output / "codex")
        installed = self.output / "codex/finals-tutor"
        self.assertEqual((installed / "SKILL.md").read_bytes(), (SKILL / "SKILL.md").read_bytes())
        self.assertTrue((installed / "scripts/intake.py").is_file())
        for resource in [*SKILL.glob("scripts/*.py"), *SKILL.glob("scripts/bootstrap.*"), *SKILL.glob("requirements*.txt")]:
            self.assertEqual((installed / resource.relative_to(SKILL)).read_bytes(), resource.read_bytes())
        for path in (SKILL / "references").glob("*.md"):
            self.assertEqual((installed / "references" / path.name).read_bytes(), path.read_bytes())

    def test_scope_policy_survives_every_export_and_web_has_no_local_installer(self):
        with ZipFile(self.output / "finals-tutor-skill.zip") as local, \
                ZipFile(self.output / "finals-tutor-antigravity.zip") as agy, \
                ZipFile(self.output / "finals-tutor-gemini.zip") as gemini, \
                tarfile.open(self.output / "finals-tutor-dsh.tgz") as dsh:
            for script in ("bootstrap.ps1", "bootstrap.sh", "setup_tools.py"):
                relative = "finals-tutor/scripts/" + script
                expected = (SKILL / "scripts" / script).read_bytes()
                self.assertEqual(local.read(relative), expected)
                self.assertEqual(agy.read("finals-tutor/skills/" + relative), expected)
                self.assertEqual(dsh.extractfile("package/.agents/skills/" + relative).read(), expected)
            web = gemini.read("SKILL.md").decode()
            self.assertNotIn("setup_tools.py", web)
            self.assertNotIn("--install", web)
            for text in (web, local.read("finals-tutor/SKILL.md").decode(),
                         agy.read("finals-tutor/skills/finals-tutor/SKILL.md").decode(),
                         dsh.extractfile("package/.agents/skills/finals-tutor/SKILL.md").read().decode()):
                self.assertIn("考试范围以学生在对话中的明确说法为准", text)
                self.assertIn("只更新改动的部分", text)

    def assert_module_exports(self, target, replacements):
        expected = self.modules | replacements
        with ZipFile(target / "finals-tutor-skill.zip") as codex, \
             ZipFile(target / "finals-tutor-claude.zip") as claude, \
             ZipFile(target / "finals-tutor-antigravity.zip") as agy, \
             tarfile.open(target / "finals-tutor-dsh.tgz") as dsh:
            for name, content in expected.items():
                relative = f"finals-tutor/modules/{name}.md"
                self.assertEqual(codex.read(relative), content)
                self.assertEqual(claude.read(relative), content)
                self.assertEqual(agy.read("finals-tutor/skills/" + relative), content)
                self.assertEqual(dsh.extractfile("package/.agents/skills/" + relative).read(), content)

        chat = (target / "finals-tutor-chat.txt").read_text(encoding="utf-8")
        with ZipFile(target / "finals-tutor-gemini.zip") as gemini:
            self.assertEqual(gemini.read("SKILL.md").decode().split("\n---\n", 1)[1], chat)
        self.assertNotIn("modules/", chat)
        self.assertNotIn("references/", chat)
        self.assertNotRegex(chat, r"\]\((?!https?://)[^)\n]*\.md(?:#[^)\n]*)?\)")
        lines = chat.splitlines()
        for name, content in expected.items():
            source = content.decode("utf-8-sig").replace("\r\n", "\n").strip()
            if source.startswith("# "):
                heading = source.splitlines()[0]
                self.assertEqual(lines.count(heading), 1, name)
                self.assertIn(f"《{heading[2:]}》", chat)
            if "](" not in source:
                self.assertEqual(chat.count(source), 1, name)
            else:
                # Local links become section references. Unlinked paragraphs stay intact.
                for paragraph in source.split("\n\n"):
                    if "](" not in paragraph:
                        self.assertIn(paragraph, chat, name)
        return chat

    def test_teaching_modules_can_each_be_replaced_without_changing_other_modules(self):
        teaching = ("teach", "cs", "method", "modeling", "engineering",
                    "examples", "practice", "followup", "progress", "quality")
        self.assertLessEqual({"collect", "analyze", "outline", *teaching}, self.modules.keys())
        self.assert_module_exports(self.output, {})
        with TemporaryDirectory() as scratch:
            for name in teaching:
                with self.subTest(module=name):
                    linked = "modeling" if name == "teach" else "teach"
                    title = self.modules[linked].decode("utf-8-sig").splitlines()[0].removeprefix("# ")
                    custom = Path(scratch) / f"{name}.md"
                    custom.write_text(f"# 自定义 {name}\n\n只使用 {name} 的新讲法。\n\n"
                                      f"参见[{title}](../modules/{linked}.md)。", encoding="utf-8")
                    target = Path(scratch) / name
                    build(target, [f"{name}={custom}"])
                    chat = self.assert_module_exports(target, {name: custom.read_bytes()})
                    self.assertEqual(chat.count(f"参见《{title}》。"), 1)
                    old_title, *old_body = self.modules[name].decode("utf-8-sig").splitlines()
                    self.assertNotIn(old_title, chat.splitlines())
                    self.assertNotIn(f"《{old_title.removeprefix('# ')}》", chat)
                    self.assertNotIn("\n".join(old_body).strip(), chat)

    def test_engineering_links_to_replaced_modeling_when_both_are_overridden(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            modeling = root / "modeling.md"
            modeling.write_text("# 自定义建模\n\n建模步骤。", encoding="utf-8")
            engineering = root / "engineering.md"
            engineering.write_text("# 自定义工科\n\n工科参见[自定义建模](../modules/modeling.md)。", encoding="utf-8")
            target = root / "build"
            build(target, [f"engineering={engineering}", f"modeling={modeling}"])
            chat = self.assert_module_exports(target, {"modeling": modeling.read_bytes(),
                                                       "engineering": engineering.read_bytes()})
            self.assertEqual(chat.count("工科参见《自定义建模》。"), 1)

    def test_swap_independent_modules_across_all_hosts(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            custom = root / "我的讲法.md"
            custom.write_text("用一张流程表展示解法。", encoding="utf-8")
            other = root / "考点.md"
            other.write_text("按解题动作汇总。", encoding="utf-8")
            target = root / "build"
            build(target, [f"teach={custom}", f"analyze={other}"])
            replacements = {"teach": custom.read_bytes(), "analyze": other.read_bytes()}
            chat = self.assert_module_exports(target, replacements)
            for name in replacements:
                self.assertNotIn(self.modules[name].decode().splitlines()[0], chat.splitlines())
            self.assertNotIn((SKILL / "references/worked-example.md").read_text(encoding="utf-8").strip(), chat)
            for invalid in (["missing=a.md"], [f"teach={custom}", f"teach={other}"]):
                with self.assertRaises(ValueError):
                    build(target, invalid)
                self.assertEqual((target / "finals-tutor-chat.txt").read_text(encoding="utf-8"), chat)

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
            self.assertEqual(body.count(path.read_text(encoding="utf-8").strip()), 1, path.name)

    def test_claude_upload_is_a_single_folder_with_cloud_only_resources(self):
        with ZipFile(self.output / "finals-tutor-claude.zip") as archive:
            files = {name: archive.read(name).decode("utf-8-sig") for name in archive.namelist()}
        entry = files["finals-tutor/SKILL.md"].replace("\r\n", "\n")
        header, body = entry.split("\n---\n", 1)
        self.assertTrue(header.startswith("---\nname: finals-tutor\n"))
        description = next(line for line in header.splitlines() if line.startswith("description: "))
        self.assertLessEqual(len(description.removeprefix("description: ")), 200)
        canonical = (SKILL / "SKILL.md").read_text(encoding="utf-8").split("\n---\n", 1)[1]
        self.assertTrue(body.endswith(canonical.lstrip()))
        self.assertIn("云端执行环境与学生的电脑隔离", body)
        self.assertIn("当前对话", files["finals-tutor/references/intake.md"])
        self.assertIn("BV 号", files["finals-tutor/references/bilibili.md"])
        for name, content in files.items():
            self.assertTrue(name.startswith("finals-tutor/") and name.endswith(".md"), name)
            self.assertNotIn("scripts/", content)
            self.assertNotIn("--install", content)
            for link in re.findall(r"\]\(([^)#\n]+\.md)(?:#[^)\n]*)?\)", content):
                if not urlsplit(link).scheme:
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), link))
                    self.assertIn(target, files, f"{name} -> {link}")

    def test_claude_code_marketplace_reuses_the_local_skill_and_plugin_version(self):
        manifests = ROOT / ".claude-plugin"
        market = json.loads((manifests / "marketplace.json").read_text(encoding="utf-8"))
        plugin = json.loads((manifests / "plugin.json").read_text(encoding="utf-8"))
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        listing, = market["plugins"]
        self.assertEqual(market["name"], "severin189")
        self.assertEqual(listing["name"], plugin["name"])
        self.assertEqual(plugin["name"], SKILL.name)
        self.assertEqual(plugin["version"], package["version"])
        path, = plugin["skills"]
        self.assertEqual((ROOT / listing["source"] / path).resolve(), SKILL.resolve())
        self.assertEqual((self.output / "Claude 使用说明.md").read_bytes(),
                         (ROOT / "adapters/claude/使用说明.md").read_bytes())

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
