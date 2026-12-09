/**
 * Phone-size screenshots of the real group page, for scripts/ux_walk.py
 * --serve (which seeds the group, serves it and calls this). Writes PNGs and
 * the visible text of each view into the output folder, and reports any JS
 * error or header control drawn over another.
 *
 *   node scripts/ux_shots.js <out-dir>      (reads <out-dir>/seed.json)
 */
"use strict";
const fs = require("fs");
const path = require("path");

let puppeteer;
try { puppeteer = require("puppeteer"); } catch (_) {
  console.log("puppeteer not installed (npm ci) — no screenshots");
  process.exit(2);
}

const OUT = process.argv[2];
const seed = JSON.parse(fs.readFileSync(path.join(OUT, "seed.json"), "utf8"));

(async () => {
  const browser = await puppeteer.launch({ headless: "new", args: ["--no-sandbox"] });
  const problems = [];

  async function view(name, signedIn, width, then) {
    const p = await browser.newPage();
    await p.setViewport({ width, height: 844 });
    p.on("pageerror", e => problems.push(`${name}: JS error — ${e.message}`));
    await p.goto(seed.url, { waitUntil: "networkidle0" });
    if (signedIn) {
      await p.evaluate(s => {
        localStorage.clear();
        localStorage.setItem("rc_verified_tg_user_id", String(s.member_id));
        localStorage.setItem("rc_verified_tg_name", s.member_name);
        localStorage.setItem("rc_identity_token", s.member);
      }, seed);
      await p.reload({ waitUntil: "networkidle0" });
    }
    await new Promise(r => setTimeout(r, 1200));
    if (then) await then(p);
    // Header: nothing on the left may be drawn over the controls on the right.
    const overlap = await p.evaluate(() => {
      const vis = e => e && e.offsetParent !== null;
      const lefts = [...document.querySelectorAll(".brand-inner *")].filter(vis);
      const right = [...document.querySelectorAll(".brand-actions > *")].filter(vis)[0];
      if (!lefts.length || !right) return 0;
      return Math.round(Math.max(...lefts.map(e => e.getBoundingClientRect().right)) - right.getBoundingClientRect().left);
    });
    if (overlap > 0) problems.push(`${name} @${width}px: header overlaps its buttons by ${overlap}px`);
    await p.screenshot({ path: path.join(OUT, `${name}-${width}.png`), fullPage: true });
    fs.writeFileSync(path.join(OUT, `${name}-${width}.txt`), await p.evaluate(() => document.body.innerText));
    await p.close();
  }
  const tab = label => async p => {
    await p.evaluate(src => {
      const re = new RegExp(src, "i");
      const el = [...document.querySelectorAll("button, a, [role=tab]")].find(e => re.test(e.innerText) && e.offsetParent);
      if (el) el.click();
    }, label);
    await new Promise(r => setTimeout(r, 1500));
  };

  for (const w of [360, 390]) {
    await view("signed-out", false, w);
    await view("member", true, w);
  }
  await view("stats", true, 390, tab("^\\W*stats"));
  await view("admin", true, 390, tab("^\\W*admin"));
  await browser.close();

  console.log(`Screenshots: ${OUT}`);
  if (problems.length) { console.log("Problems:\n  " + problems.join("\n  ")); process.exit(1); }
})();
