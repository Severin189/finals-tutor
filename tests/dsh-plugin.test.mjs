import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { dirname, join, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const sourceRoot = fileURLToPath(new URL("../", import.meta.url));
const bundle = resolve(process.env.FINALS_DSH_BUNDLE_DIR || sourceRoot);
const manifest = JSON.parse(await readFile(join(bundle, "package.json"), "utf8"));
const plugin = await import(pathToFileURL(join(bundle, manifest.exports["."])));

async function verifySkill(definition) {
  assert.equal(definition.name, "finals-tutor");
  assert.equal(definition.invocation.modelInvocable, true);
  assert.equal(definition.invocation.userInvocable, true);
  assert.ok(definition.description.includes("期末复习"));
  const source = await readFile(definition.path, "utf8");
  assert.ok(source.includes("description: " + definition.description));
  assert.ok(source.trimEnd().endsWith(definition.content));
  assert.equal(definition.resourceBase.kind, "directory");
  assert.equal(definition.resourceBase.path, dirname(definition.path));
  for (const [, relative] of definition.content.matchAll(/\]\(((?:references|modules)\/[^)]+)\)/g)) {
    assert.ok((await readFile(join(definition.resourceBase.path, relative))).length > 0);
  }
  for (const script of ["intake.py", "setup_tools.py", "bootstrap.ps1", "bootstrap.sh"]) {
    assert.ok((await readFile(join(definition.resourceBase.path, "scripts", script))).length > 0);
  }
  const outline = await readFile(join(definition.resourceBase.path, "modules", "outline.md"), "utf8");
  assert.ok(definition.content.includes("modules/outline.md"));
  for (const section of ["课程目录", "考点与题型", "推荐复习路线"]) {
    assert.ok(outline.includes(section), `Missing outline section: ${section}`);
  }
}

test("the native plugin registers the canonical skill with its installed resources", async () => {
  const definitions = [];
  plugin.apply({ skills: { register: (skill) => definitions.push(skill) } });
  assert.equal(definitions.length, 1);
  await verifySkill(definitions[0]);
});

// Point this at a temporary npm installation of @deepseek-ai/dsh-app-boot
// and @deepseek-ai/dsh-skill from the same release. No account is needed.
const runtime = process.env.FINALS_DSH_RUNTIME_DIR;
test("DSH accepts the installed manifest and composes the bundle without exemptions", { skip: !runtime }, async () => {
  const installed = createRequire(join(resolve(runtime), "package.json"));
  const boot = await import(pathToFileURL(installed.resolve("@deepseek-ai/dsh-app-boot")));
  assert.ok(manifest.engines.dsh);
  assert.equal(boot.evaluatePluginCompatibility(manifest), undefined, boot.getDshRuntimeVersion());
  for (const version of ["0.2.2-rc.5", "0.3.0-rc.1", "0.3.0-rc.2", "0.3.0"]) {
    assert.equal(boot.evaluatePluginCompatibility(manifest, {}, version), undefined, version);
  }
  for (const version of ["0.2.2-rc.4", "0.3.0-alpha.1", "0.4.0-rc.1", "0.4.0"]) {
    assert.ok(boot.evaluatePluginCompatibility(manifest, {}, version), version);
  }
  const patches = boot.loadOverlayPatches("dsh", join(bundle, manifest.dsh.bundle.patch));
  const entries = boot.composeEntries([patches], assert.fail);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].name, manifest.name);
  assert.equal(entries[0].id, plugin.name);
  assert.notEqual(entries[0].disabled, true);
});

test("Cordis can list, load, unload and reenable the installed skill", { skip: !runtime }, async () => {
  const installed = createRequire(join(resolve(runtime), "package.json"));
  const { Context } = await import(pathToFileURL(installed.resolve("@deepseek-ai/cordis")));
  const { SkillRegistry } = await import(pathToFileURL(installed.resolve("@deepseek-ai/dsh-skill")));
  const ctx = new Context();
  try {
    await ctx.plugin(SkillRegistry);
    for (let pass = 0; pass < 2; pass++) {
      const fiber = ctx.plugin(plugin);
      await fiber;
      assert.equal((await ctx.skills.list()).filter((skill) => skill.name === "finals-tutor").length, 1);
      await verifySkill(await ctx.skills.get("finals-tutor"));
      await fiber.dispose();
      assert.equal(await ctx.skills.get("finals-tutor"), undefined);
    }
  } finally {
    await ctx.fiber.dispose();
  }
});
