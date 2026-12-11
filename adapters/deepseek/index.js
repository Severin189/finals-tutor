import { readFileSync } from "node:fs";
import { dirname } from "node:path";
import { fileURLToPath } from "node:url";

export const name = "finals-tutor";
export const inject = ["skills"];

export function apply(ctx) {
  const path = fileURLToPath(new URL("../../.agents/skills/finals-tutor/SKILL.md", import.meta.url));
  const markdown = readFileSync(path, "utf8");
  const header = /^---\r?\n([\s\S]*?)\r?\n---\r?\n/.exec(markdown);
  const description = header?.[1].match(/^description: ([^\r\n]+)$/m)?.[1];
  if (!description || !/^name: finals-tutor$/m.test(header[1])) {
    throw new Error("The packaged finals-tutor SKILL.md must declare its name and one-line description.");
  }

  // Cordis scopes this registration to the plugin and removes it on disposal.
  ctx.skills.register({
    name,
    description,
    content: markdown.slice(header[0].length).trim(),
    source: "runtime",
    invocation: { modelInvocable: true, userInvocable: true },
    resourceBase: { kind: "directory", path: dirname(path) },
    path,
  });
}
