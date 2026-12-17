// Build a CV PDF from its cv.md with md-to-pdf (npm), loaded from $MD_TO_PDF when set.
// Usage (from the repo root):
//   node scripts/build_cv.js set-a | set-b | <dir with cv.md> [--skip-fact-check] [--out <file.pdf>]
// e.g. node scripts/build_cv.js workspace/pipeline/ads/preparing/2026-12-13-acme-senior-fullstack/cv
// Runs scripts/check_cv_facts.py on the cv.md first and refuses to build if a claim isn't in
// profile.md or the short answers, unless --skip-fact-check.
// Writes "<dir>/<Name> CV.pdf", the name from the cv.md "# Name" heading, or --out.
const path = require("path");
const fs = require("fs");
const { spawnSync } = require("child_process");

const USAGE = "usage: node scripts/build_cv.js set-a|set-b|<dir with cv.md> [--skip-fact-check] [--out <file.pdf>]";
const ROOT = path.resolve(__dirname, "..");
const SETS = path.join(ROOT, "workspace", "answers");
const shown = (p) => (path.relative(ROOT, p).startsWith("..") ? p : path.relative(ROOT, p));

function parseArgs(argv) {
  const args = { target: null, skipFactCheck: false, out: null };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--skip-fact-check") args.skipFactCheck = true;
    else if (argv[i] === "--out") args.out = argv[++i];
    else if (!args.target && !argv[i].startsWith("--")) args.target = argv[i];
    else throw new Error(USAGE);
  }
  if (!args.target || (args.out !== null && !args.out)) throw new Error(USAGE);
  return args;
}

function cvDir(target) {
  const dir = ["set-a", "set-b"].includes(target) ? path.join(SETS, target) : path.resolve(target);
  if (!fs.existsSync(path.join(dir, "cv.md"))) throw new Error(`No cv.md in ${dir}\n${USAGE}`);
  return dir;
}

(async () => {
  const args = parseArgs(process.argv.slice(2));
  const dir = cvDir(args.target);
  const md = path.join(dir, "cv.md");

  if (args.skipFactCheck) {
    console.warn("Skipping the fact check (--skip-fact-check).");
  } else {
    const check = spawnSync("python3", [path.join(__dirname, "check_cv_facts.py"), md], { stdio: "inherit" });
    if (check.status !== 0) {
      console.error(`Refusing to build: ${shown(md)} failed the fact check. ` +
        "Add the fact to profile.md, mark the line <!-- fact-ok: reason -->, or pass --skip-fact-check.");
      process.exit(1);
    }
  }

  const name = (fs.readFileSync(md, "utf8").match(/^# (.+)$/m) || [])[1];
  if (!name && !args.out) throw new Error(`${shown(md)} has no "# Name" heading; pass --out`);
  let mdToPdf;
  try {
    ({ mdToPdf } = require(process.env.MD_TO_PDF || "md-to-pdf"));
  } catch {
    throw new Error("md-to-pdf not found: `npm install md-to-pdf`, or set MD_TO_PDF to its folder");
  }
  const pdf = await mdToPdf({ path: md });
  const out = args.out ? path.resolve(args.out) : path.join(dir, `${name.trim()} CV.pdf`);
  fs.writeFileSync(out, pdf.content);
  console.log(`Wrote ${shown(out)} (${pdf.content.length} bytes)`);
})().catch((err) => {
  console.error(err.message);
  process.exit(1);
});
