/**
 * Renders the group page in headless Chromium at several viewport widths and
 * asserts the layout actually does what the CSS intends.
 *
 * The static checker (scripts/web_ui_check.py) proves ids and handlers resolve;
 * it cannot tell you whether the desktop grid produced two columns or silently
 * collapsed. This does — it measures real boxes after real layout.
 *
 * Network is stubbed, so this needs no server and no database: the API calls
 * the page makes are answered from fixtures below.
 *
 * Run:  node scripts/web_layout_check.js
 * Needs puppeteer; skips with exit 0 (and says so) when it isn't installed, so
 * it can sit in CI before the dependency is added.
 */
"use strict";

const path = require("path");
const fs = require("fs");
const http = require("http");

const API = path.join(__dirname, "..", "rollCall", "api");
const WEB = path.join(API, "web");

// The page links /web/style.css and /shared/tokens.css as absolute paths, so a
// file:// load silently gets no CSS at all and every layout assertion below
// would be measuring an unstyled document. Serve the real directory layout
// over HTTP instead — same paths the browser sees in production.
const MIME = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript",
               ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json" };

// The production Content-Security-Policy, read from the one place it is
// defined. Served on every page here so a handler the CSP refuses fails THIS
// check — in a real browser a refused handler is just a dead button and a
// console line nobody sees. Falls back to no header (and says so) only if
// python3 is missing, so the layout checks still run.
let CSP = null;
try {
  CSP = require("child_process").execFileSync("python3", ["-c",
    "import sys; sys.path.insert(0, sys.argv[1]); import security_headers as s; print(s._csp_common())",
    API], { encoding: "utf8" }).trim();
} catch (e) {
  console.log("  (CSP not applied: could not read it from security_headers.py — " + e.message.split("\n")[0] + ")");
}
const cspViolations = [];

function startServer() {
  const server = http.createServer((req, res) => {
    const url = req.url.split("?")[0];
    if (url.startsWith("/api/")) {
      res.setHeader("Content-Type", "application/json");
      const body = fixtureFor(url);
      if (body.__status) res.statusCode = body.__status;
      return res.end(JSON.stringify(body));
    }
    // /web/group/<token> is a client-routed page served by index.html — the
    // app reads the token off the URL and only enters group mode when it's
    // there. Loading plain /web/index.html renders the home screen instead,
    // which has none of the layout under test.
    let rel = url;
    if (url === "/" || url === "/web/" || /^\/web\/group\//.test(url)) rel = "/web/index.html";
    const file = path.join(API, rel.replace(/^\//, ""));
    if (!file.startsWith(API) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
      res.writeHead(404); return res.end("nope");
    }
    const headers = { "Content-Type": MIME[path.extname(file)] || "text/plain" };
    if (CSP && path.extname(file) === ".html") headers["Content-Security-Policy"] = CSP;
    res.writeHead(200, headers);
    fs.createReadStream(file).pipe(res);
  });
  return new Promise(r => server.listen(0, "127.0.0.1", () => r(server)));
}

// puppeteer bundles a Chromium; puppeteer-core needs one pointed at via
// PUPPETEER_EXECUTABLE_PATH. Accept either so this runs both in CI (bundled)
// and against a distro chromium locally, which matters on arm64 where the
// prebuilt x86 image only runs under emulation and times out.
let puppeteer;
try {
  puppeteer = require("puppeteer");
} catch (_) {
  try {
    puppeteer = require("puppeteer-core");
  } catch (_) {
    console.log("SKIPPED: neither puppeteer nor puppeteer-core installed");
    process.exit(0);
  }
}
const EXEC = process.env.PUPPETEER_EXECUTABLE_PATH || undefined;

const GROUP = {
  group_name: "Test FC",
  bot_username: "TestBot",
  rollcalls: [{
    num: 1, id: 1, title: "Saturday Football", status: "open",
    in: Array.from({ length: 14 }, (_, i) => ({ name: `Player ${i + 1}`, is_proxy: false })),
    // A max-length (100-char) comment: side by side with the name it once
    // squeezed the name to "…" on a phone. The roster check below needs it.
    out: [{ name: "Omkar Kulkarni", is_proxy: false,
            comment: "Can't make it today, stuck at the office till late, sorry all. Will be there next week for sure" }],
    maybe: [{ name: "Piyush", is_proxy: false }],
    waiting: [],
    location: "GroundZero", event_fee: 1500, in_list_limit: 16,
  }],
};

const GROUP_EMPTY = {
  group_name: "Test FC",
  bot_username: "TestBot",
  rollcalls: [],
  upcoming: [{ display_title: "Sunday Turf", scheduled_at: "2030-09-06T13:00:00Z" }],
};

const ADMIN_GROUPS = {
  groups: [
    { chat_id: -1001, group_name: "Test FC", group_web_token: "testtoken123" },
    { chat_id: -1002, group_name: "Second Club", group_web_token: "othertoken456" },
  ],
};

// A full game: one real member IN, a guest on the waitlist. Drives the
// "which list am I on" check (detectCurrentVote) below.
const GROUP_FULL = {
  group_name: "Test FC",
  bot_username: "TestBot",
  rollcalls: [{
    num: 1, id: 2, rollcall_id: 2, title: "Full Game", status: "open", limit: 1,
    in: [{ name: "Priya", is_proxy: false, user_id: 555 }],
    out: [], maybe: [],
    waiting: [{ name: "Ravi K", is_proxy: true, user_id: null }],
  }],
};

// Email sign-in: a person with no Telegram gets an id at or above 2^52.
const EMAIL_USER = { id_token: "4503599627370500.9999999999.feedface", user_id: 4503599627370500,
                     name: "Asha", email: "asha@example.com", purpose: "login", group_token: "testtoken123" };

// Account sheet (services/account.py) for that email-only person.
const ACCOUNT = { user_id: 4503599627370500, name: "Asha", email: "asha@example.com", has_telegram: false,
                  email_only: true, email_enabled: true, email_notify: "auto", can_delete: true };

const ROUTES = [
  [/\/auth\/account\/sign-out-everywhere$/, { id_token: "4503599627370500.9999999999.fresh" }],
  [/\/auth\/account(\/email-notify)?$/, ACCOUNT],
  [/\/auth\/email\/config$/, { enabled: true }],
  [/\/auth\/email\/verify$/, EMAIL_USER],
  [/\/web\/groups$/, { chat_id: -4503599627370497, group_token: "newgrouptoken", group_name: "Sunday Turf" }],
  [/\/web\/group\/emptytoken$/, GROUP_EMPTY],
  [/\/web\/group\/fulltoken$/, GROUP_FULL],
  [/\/web\/group\/[^/]+$/, GROUP],
  [/admin-status/, { is_admin: true }],
  // /help — the theme check loads it; an empty {} throws in its renderer.
  [/\/commands$/, { commands: [], user_category_order: [], admin_category_order: [], category_emoji: {} }],
  [/\/auth\/admin\/groups/, ADMIN_GROUPS],
  [/\/portal\/groups/, { groups: ADMIN_GROUPS.groups.map(g => ({ ...g, has_active_rollcall: false })) }],
  [/\/members$/, { members: [{ user_id: 1, first_name: "Amit", username: "amit" }] }],
  [/\/templates$/, []],
  [/\/scheduled-rollcalls/, { items: [] }],
  [/\/identities\/suggestions$/, { suggestions: [] }],
  [/\/identities$/, { identities: [], groups: [], discarded: [], standalone: [] }],
  [/\/stats/, { sessions: 81, avg_attendance: 11.1, members: 128, leaderboard: [], recent: [] }],
  [/\/presence/, { active_now: 18, total_views: 240 }],   // the fields app.js reads — { viewers } never showed the badge
  [/\/dues\//, { enabled: false }],
  [/\/upcoming/, { items: [] }],
];

function fixtureFor(url) {
  for (const [re, body] of ROUTES) if (re.test(url)) return body;
  return {};
}

const WIDTHS = [
  // 320 is the narrowest mainstream viewport (iPhone SE / small Android) and
  // the one the header runs out of room on first.
  { name: "small-phone", w: 320, h: 700, twoCol: false, roster: false },
  { name: "phone", w: 390, h: 844, twoCol: false, roster: false },
  { name: "tablet", w: 820, h: 1180, twoCol: false, roster: null },
  { name: "laptop", w: 1280, h: 900, twoCol: true, roster: true },
  { name: "wide", w: 1680, h: 1000, twoCol: true, roster: true },
];

(async () => {
  const failures = [];
  const server = await startServer();
  const BASE = `http://127.0.0.1:${server.address().port}`;
  const browser = await puppeteer.launch({
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
    ...(EXEC ? { executablePath: EXEC } : {}),
  });
  // Every page this script opens reports CSP refusals.
  const _newPage = browser.newPage.bind(browser);
  browser.newPage = async () => {
    const p = await _newPage();
    p.on("console", m => {
      if (/Content Security Policy/i.test(m.text())) cspViolations.push(`${p.url().replace(BASE, "")}: ${m.text().slice(0, 160)}`);
    });
    return p;
  };

  for (const vp of WIDTHS) {
    const page = await browser.newPage();
    await page.setViewport({ width: vp.w, height: vp.h });

    const consoleErrors = [];
    page.on("pageerror", e => consoleErrors.push(String(e.message)));

    // Local server answers same-origin assets and /api/; block only the
    // third-party calls (Google Fonts, telegram.org) so this runs offline.
    await page.setRequestInterception(true);
    page.on("request", req => {
      const url = req.url();
      if (url.startsWith(BASE)) return req.continue();
      return req.respond({ status: 200, contentType: "text/plain", body: "" });
    });

    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 400));   // let the initial fetch render

    // Force the states under test to be present regardless of what the
    // fixture fetch decided, so the assertions measure layout rather than
    // data plumbing.
    await page.evaluate(g => {
      document.getElementById("loading").classList.add("hidden");
      document.getElementById("main").classList.remove("hidden");
      if (typeof groupData !== "undefined") { try { groupData = g; } catch (_) {} }
      // Populate the roster so the container query has real content to lay out.
      const sect = (label, cls, items) =>
        `<div class="list-sect"><div class="list-lbl ${cls}">${label}<span class="list-cnt">(${items.length})</span></div>` +
        `<ul class="list-items">${items.map((u, i) =>
          `<li><span class="li-pos">${i + 1}</span><span class="av">${u.name[0]}</span>` +
          `<span class="li-name">${u.name}</span></li>`).join("")}</ul></div>`;
      document.getElementById("lists-container").innerHTML =
        sect("IN", "in", g.rollcalls[0].in) +
        sect("OUT", "out", g.rollcalls[0].out) +
        sect("MAYBE", "maybe", g.rollcalls[0].maybe);
      document.getElementById("admin-card").classList.remove("hidden");
      document.getElementById("no-rollcalls").classList.remove("hidden");
      document.getElementById("stats-card").classList.remove("hidden");
      document.getElementById("bookmark-card").classList.remove("hidden");
      // Worst-case header: every optional control visible at once. Install is
      // shown whenever the PWA is installable and notify whenever push is
      // available, so an admin on a phone really can get all of them — that
      // combination is what overflowed the bar and made the page scroll
      // sideways, and it only shows up if the test asks for it.
      document.getElementById("admin-nav-btn").classList.remove("hidden");
      document.getElementById("install-btn").classList.remove("hidden");
      document.getElementById("notify-btn").classList.remove("hidden");
    }, GROUP);

    const m = await page.evaluate(() => {
      const box = id => {
        const el = document.getElementById(id);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), right: Math.round(r.right) };
      };
      const sects = [...document.querySelectorAll("#lists-container > .list-sect")]
        .map(e => { const r = e.getBoundingClientRect(); return { x: Math.round(r.x), y: Math.round(r.y) }; });
      return {
        app: box("app"),
        lists: box("lists-card"),
        side: box("col-side"),
        main: box("col-main"),
        acct: box("acct-btn"),
        adminNav: box("admin-nav-btn"),
        adminViewActive: document.getElementById("view-admin").classList.contains("active"),
        sects,
        docScrollW: document.documentElement.scrollWidth,
        innerW: window.innerWidth,
        // Flex siblings can paint over each other without the PAGE scrolling.
        // The group switcher in the header did exactly that — the name ran
        // under the Install button while every overflow assertion passed.
        headerOverlap: (() => {
          // Compare the RENDERED edges, not the flex wrappers: .brand-inner
          // can be wider than the control drawn inside it, so wrapper maths
          // reported a 0px gap while the group switcher was genuinely 1px
          // under the notification bell at 320px.
          const vis = el => el && el.offsetParent !== null;
          // The right-most edge of ANYTHING drawn on the left (the viewers
          // badge sits after the wordmark and ran under Install / 🔔 / ⚙).
          const lefts = [...document.querySelectorAll(".brand-inner *")].filter(vis);
          const right = [...document.querySelectorAll(".brand-actions > *")].filter(vis)[0];
          if (!lefts.length || !right) return 0;
          return Math.round(Math.max(...lefts.map(e => e.getBoundingClientRect().right))
                            - right.getBoundingClientRect().left);
        })(),
      };
    });

    const tag = `${vp.name} (${vp.w}px)`;

    if (consoleErrors.length) failures.push(`${tag}: JS error — ${consoleErrors[0]}`);

    // The header's two halves must not paint over each other.
    if (m.headerOverlap > 0) {
      failures.push(`${tag}: brand name overlaps the header buttons by ${m.headerOverlap}px`);
    }

    // No horizontal overflow at any width.
    if (m.docScrollW > m.innerW + 1) {
      failures.push(`${tag}: page scrolls horizontally (${m.docScrollW} > ${m.innerW})`);
    }

    // Account control is always reachable.
    if (!m.acct || m.acct.w === 0) failures.push(`${tag}: account button not visible`);
    // Admin entry is in the header, i.e. near the top of the page.
    if (!m.adminNav || m.adminNav.y > 80) failures.push(`${tag}: admin nav button not in the header`);
    // Rollcall is the landing view; admin is somewhere you go, not something
    // you have to scroll past.
    if (m.adminViewActive) failures.push(`${tag}: admin view should not be the default`);

    // Two-column expectations.
    const sideBesideMain = m.side && m.main && m.side.x > m.main.x + 100;
    if (vp.twoCol && !sideBesideMain) {
      failures.push(`${tag}: expected two columns, side col at x=${m.side && m.side.x} vs main x=${m.main && m.main.x}`);
    }
    if (vp.twoCol === false && sideBesideMain) {
      failures.push(`${tag}: expected single column, but side col sits beside main`);
    }

    // Roster: IN should sit beside OUT once the card is wide enough.
    if (vp.roster === true && m.sects.length >= 2) {
      if (!(m.sects[1].x > m.sects[0].x + 50)) {
        failures.push(`${tag}: roster did not split — OUT at x=${m.sects[1].x}, IN at x=${m.sects[0].x}`);
      }
    }
    if (vp.roster === false && m.sects.length >= 2) {
      if (m.sects[1].x > m.sects[0].x + 50) {
        failures.push(`${tag}: roster split on a phone — should stay stacked`);
      }
    }

    // Content shouldn't be a thin ribbon in a sea of nothing, nor edge-to-edge.
    if (vp.w >= 1280 && m.app && m.app.w > 1400) {
      failures.push(`${tag}: content width ${m.app.w}px — no max-width applied`);
    }

    console.log(`  ${tag}: app=${m.app && m.app.w}px twoCol=${sideBesideMain} sections=${m.sects.map(s => s.x).join(",")}`);
    await page.close();
  }

  // ── "New version ready": only when the page's own files changed ──────────
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 700 });
    const html = fs.readFileSync(path.join(WEB, "index.html"), "utf8").replace('name="app-build" content=""', 'name="app-build" content="aaaaaaaaaa"');
    let live = "aaaaaaaaaa";
    await page.setBypassServiceWorker(true);     // or it fetches the page past this script
    await page.setRequestInterception(true);
    page.on("request", req => {
      const url = req.url();
      if (/\/web\/app-build$/.test(url)) return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ build: live }) });
      if (/\/web\/group\/testtoken123$/.test(url) && req.isNavigationRequest()) return req.respond({ status: 200, contentType: "text/html", body: html });
      if (url.startsWith(BASE)) return req.continue();
      return req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    // Coming back to the app, `min` minutes after the last time.
    let clock = 0;
    const back = async min => {
      clock += min * 60000;
      await page.evaluate(ms => { window.__now = window.__now || Date.now; Date.now = () => window.__now.call(Date) + ms; document.dispatchEvent(new Event("visibilitychange")); }, clock);
      await new Promise(r => setTimeout(r, 250));
      return page.evaluate(() => {
        const b = document.getElementById("update-bar"), r = b.getBoundingClientRect();
        return { on: r.width > 0, fits: r.left >= 0 && r.right <= 320 && r.bottom <= 700,
          small: [...b.querySelectorAll("button")].some(x => x.getBoundingClientRect().height < 44) };
      });
    };
    const said = [(await back(1)).on];
    live = "bbbbbbbbbb";
    const bar = await back(1);
    said.push(bar.on);
    await page.evaluate(() => document.querySelector(".update-later").click());
    said.push((await back(5)).on, (await back(70)).on);
    const reloaded = page.waitForNavigation({ timeout: 5000 }).then(() => true, () => false);
    await page.evaluate(() => document.querySelector(".update-now").click());
    said.push(await reloaded);
    if (said.join() !== "false,true,false,true,true" || !bar.fits || bar.small)
      failures.push(`update note: ${said.join()} ${JSON.stringify(bar)}`);
    else console.log("  update note: only for a new page, later, update now, 320px");
    await page.close();
  }

  // ── Identity behaviour ──────────────────────────────────────────────────
  // Layout alone can't tell you the account menu opens, offers the right
  // items for each identity state, or that Sign out actually clears the
  // stored credentials. Those are the point of the change, so assert them.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 1280, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));

    // A) Signed out.
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 400));
    let s = await page.evaluate(() => {
      document.getElementById("acct-btn").click();
      const m = document.getElementById("acct-menu");
      return { open: !m.classList.contains("hidden"), text: m.innerText,
               label: document.getElementById("acct-label").innerText };
    });
    if (!s.open) failures.push("identity: account menu did not open when signed out");
    if (!/sign in/i.test(s.text)) failures.push(`identity: signed-out menu has no Sign in — got "${s.text.replace(/\n/g, " | ")}"`);
    if (/sign out/i.test(s.text)) failures.push("identity: signed-out menu offers Sign out");
    if (!/sign in/i.test(s.label)) failures.push(`identity: chip should read "Sign in", got "${s.label}"`);

    // The menu items must be the topmost thing at their own coordinates.
    //
    // This is the assertion the rest of this file could not make: every check
    // here drives the UI with el.click(), which dispatches straight at the
    // node and never hit-tests. The tap-to-close backdrop was appended to
    // <body> at z-index 299 while the menu sits inside .brand-bar — sticky,
    // z-index:100, therefore a stacking context — so the menu's 300 only ever
    // ranked it among the bar's own children, and the backdrop covered the
    // whole bar. Every item was dead to a real mouse: the click hit the
    // backdrop, the menu closed, nothing happened. Sign out "not working" was
    // this; so were Sign in, Change name and Admin controls.
    s = await page.evaluate(() => {
      const items = [...document.querySelectorAll("#acct-menu .acct-menu-item")];
      return items.map(it => {
        const r = it.getBoundingClientRect();
        const top = document.elementFromPoint(Math.round(r.x + r.width / 2),
                                              Math.round(r.y + r.height / 2));
        return { label: it.innerText.trim().replace(/\s+/g, " "),
                 reachable: top === it || it.contains(top),
                 blockedBy: top ? (top.id || top.className) : "nothing" };
      });
    });
    s.filter(i => !i.reachable).forEach(i =>
      failures.push(`identity: menu item "${i.label}" is not clickable — covered by ${i.blockedBy}`));

    // Backdrop click closes it.
    s = await page.evaluate(() => {
      const bd = document.getElementById("acct-backdrop");
      if (bd) bd.click();
      return { closed: document.getElementById("acct-menu").classList.contains("hidden"),
               backdropGone: !document.getElementById("acct-backdrop") };
    });
    if (!s.closed) failures.push("identity: backdrop click did not close the menu");
    if (!s.backdropGone) failures.push("identity: backdrop left behind after close");

    // B) Signed in as a verified Telegram user.
    await page.evaluate(() => {
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 400));
    s = await page.evaluate(() => {
      document.getElementById("acct-btn").click();
      const m = document.getElementById("acct-menu");
      return { text: m.innerText, label: document.getElementById("acct-label").innerText,
               av: document.getElementById("acct-av").innerText };
    });
    if (!/sign out/i.test(s.text)) failures.push(`identity: signed-in menu has no Sign out — got "${s.text.replace(/\n/g, " | ")}"`);
    if (!/amit/i.test(s.text)) failures.push("identity: signed-in menu doesn't name the user");
    if (!/amit/i.test(s.label)) failures.push(`identity: chip should show the name, got "${s.label}"`);
    if (s.av !== "A") failures.push(`identity: avatar initial should be A, got "${s.av}"`);

    // C) Sign out really clears everything.
    s = await page.evaluate(async () => {
      window.confirm = () => true;          // auto-accept the confirmation
      // signOut awaits the confirmation (Telegram's webview needs an async
      // dialog), so the assertions below have to await it too.
      await signOut();
      return {
        tok: localStorage.getItem("rc_identity_token"),
        uid: localStorage.getItem("rc_verified_tg_user_id"),
        name: localStorage.getItem("rc_verified_tg_name"),
        label: document.getElementById("acct-label").innerText,
        adminHidden: document.getElementById("admin-card").classList.contains("hidden"),
        navHidden: document.getElementById("admin-nav-btn").classList.contains("hidden"),
        menuClosed: document.getElementById("acct-menu").classList.contains("hidden"),
      };
    });
    if (s.tok || s.uid || s.name) failures.push(`identity: sign out left credentials behind (token=${s.tok} uid=${s.uid} name=${s.name})`);
    if (!/sign in/i.test(s.label)) failures.push(`identity: chip after sign out should read "Sign in", got "${s.label}"`);
    if (!s.adminHidden) failures.push("identity: admin card still visible after sign out");
    if (!s.navHidden) failures.push("identity: admin nav button still visible after sign out");
    if (!s.menuClosed) failures.push("identity: menu left open after sign out");

    // D) Sign-in is ONE dialog reached from a small, fixed number of places.
    //    It used to be four competing affordances with three destinations:
    //    the header menu, an inline Telegram/Guest chooser next to the vote
    //    buttons, a "Verify with Telegram" link buried in the dues card, and
    //    a button in the admin note. Beyond the always-present header chip
    //    (icon-only on narrow screens) there must be exactly one CTA.
    s = await page.evaluate(() => {
      const vis = el => el && el.offsetParent !== null && el.getBoundingClientRect().width > 0;
      const hits = [];
      document.querySelectorAll("button, a").forEach(el => {
        if (!vis(el) || el.id === "acct-btn" || el.closest("#signin-modal")) return;
        if (/sign in|verify with telegram/i.test(el.innerText || "")) {
          hits.push((el.innerText || "").trim().replace(/\s+/g, " "));
        }
      });
      return { hits, chip: vis(document.getElementById("acct-btn")) };
    });
    if (!s.chip) failures.push("identity: header account chip not visible when signed out");
    if (s.hits.length !== 1) {
      failures.push(`identity: expected exactly 1 sign-in CTA besides the header chip, found ${s.hits.length}: ${JSON.stringify(s.hits)}`);
    }

    //    The dialog BORROWS the chooser rather than cloning it — a second
    //    #name-input would make every getElementById a coin toss — and every
    //    borrowed row has to go home when it closes.
    s = await page.evaluate(() => {
      openSignIn();
      const body = document.getElementById("signin-body");
      return {
        open: !document.getElementById("signin-modal").classList.contains("hidden"),
        pickerInDialog: !!body.querySelector("#identity-picker-row"),
        pickerVisible: !document.getElementById("identity-picker-row").classList.contains("hidden"),
        promptHidden: document.getElementById("signin-prompt-row").classList.contains("hidden"),
        nameInputs: document.querySelectorAll("#name-input").length,
      };
    });
    if (!s.open) failures.push("identity: openSignIn() did not open the dialog");
    if (!s.pickerInDialog || !s.pickerVisible) failures.push("identity: dialog does not show the Telegram/Guest chooser");
    if (!s.promptHidden) failures.push("identity: inline prompt still visible behind the open dialog");
    if (s.nameInputs !== 1) failures.push(`identity: #name-input duplicated (${s.nameInputs} in the document)`);

    s = await page.evaluate(() => {
      closeSignIn();
      const card = document.getElementById("identity-card");
      return {
        closed: document.getElementById("signin-modal").classList.contains("hidden"),
        restored: ["identity-picker-row", "name-input-row", "tg-deeplink-row", "tg-widget-wrap"]
          .every(id => card.contains(document.getElementById(id))),
        promptBack: !document.getElementById("signin-prompt-row").classList.contains("hidden"),
        scrollLocked: document.body.classList.contains("modal-open"),
      };
    });
    if (!s.closed) failures.push("identity: closeSignIn() left the dialog open");
    if (!s.restored) failures.push("identity: borrowed rows were not returned to the identity card");
    if (!s.promptBack) failures.push("identity: inline sign-in prompt did not come back after closing");
    if (s.scrollLocked) failures.push("identity: body left scroll-locked after closing the dialog");

    if (errs.length) failures.push(`identity: JS error — ${errs[0]}`);
    console.log(`  identity: menu, sign-out and sign-in flows exercised`);
    await page.close();
  }

  // ── Admin menu ──────────────────────────────────────────────────────────
  // The admin card is a two-level menu: a group picker + a list of entries at
  // the root, and exactly one submenu panel below that. Before it was one flat
  // scroll of every control at once, with the group switcher hidden unless you
  // happened to administer a second group — so the panel never said which
  // group it was editing. Both halves are asserted here because neither the
  // static wiring check nor the layout assertions above can see them.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 420, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));

    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(() => {
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    // admin-status is a live round-trip with retries, so poll for the answer
    // rather than sleeping a guessed interval — a fixed wait here is a flaky
    // test that fails on a slow machine and says "admin menu broken".
    // The header group switcher is filled by a second async call after the
    // admin answer, so "card visible" alone still races it.
    await page.waitForFunction(
      () => !document.getElementById("admin-card").classList.contains("hidden")
            && !!document.getElementById("group-switch").value,
      { timeout: 8000 },
    ).catch(() => failures.push("admin: admin card / group switcher never became ready")); 

    const root = await page.evaluate(() => {
      document.getElementById("admin-nav-btn").click();
      const sel = document.getElementById("group-switch");
      return {
        open: document.getElementById("view-admin").classList.contains("active"),
        menuVisible: !document.getElementById("admin-menu").classList.contains("hidden"),
        pickerVisible: !!(sel && sel.getBoundingClientRect().width > 0),
        options: sel ? [...sel.options].map(o => o.value) : [],
        selected: sel ? sel.value : null,
        // End Active must appear on a cold load, not only after the next poll.
        endVisible: document.getElementById("end-rc-row").style.display !== "none",
      };
    });
    if (!root.open) failures.push("admin: header button did not open the panel");
    if (!root.menuVisible) failures.push("admin: menu level not visible on open");
    // The switcher lives in the HEADER now, not inside the admin panel — it
    // answers "which group am I looking at", which applies to reading stats
    // and voting just as much as to administering.
    if (!root.pickerVisible) failures.push("group switcher not visible in the header");
    if (root.options.length !== 2) failures.push(`group switcher should list both groups, got ${JSON.stringify(root.options)}`);
    if (root.selected !== "testtoken123") failures.push(`current group not selected, got "${root.selected}"`);
    if (!root.endVisible) failures.push("admin: End Active Rollcall hidden for an admin with an open rollcall");

    for (const name of ["settings", "access", "templates", "scheduled", "merge"]) {
      const s = await page.evaluate(async n => {
        await window.openAdminSection(n);
        const p = document.getElementById(`adm-panel-${n}`);
        return {
          shown: !!p && !p.classList.contains("hidden"),
          menuHidden: document.getElementById("admin-menu").classList.contains("hidden"),
          others: [...document.querySelectorAll(".adm-panel")]
            .filter(el => el.id !== `adm-panel-${n}` && !el.classList.contains("hidden")).length,
        };
      }, name);
      if (!s.shown) failures.push(`admin: ${name} panel did not open`);
      if (!s.menuHidden) failures.push(`admin: menu still shown behind the ${name} panel`);
      if (s.others) failures.push(`admin: ${s.others} other panel(s) open alongside ${name}`);

      const back = await page.evaluate(() => {
        window.closeAdminSection();
        return {
          menuVisible: !document.getElementById("admin-menu").classList.contains("hidden"),
          panelsOpen: [...document.querySelectorAll(".adm-panel")].filter(el => !el.classList.contains("hidden")).length,
        };
      });
      if (!back.menuVisible) failures.push(`admin: Back from ${name} did not return to the menu`);
      if (back.panelsOpen) failures.push(`admin: ${back.panelsOpen} panel(s) still open after Back from ${name}`);
    }

    if (errs.length) failures.push(`admin: JS error — ${errs[0]}`);
    console.log("  admin: two-level menu, group picker and all submenu panels exercised");
    await page.close();
  }

  // ── Views + empty state ─────────────────────────────────────────────────
  // The page was one long scroll: game, vote, roster, stats, dues, admin. It
  // is four destinations now, and exactly one may be on screen at a time —
  // if two ever render together the whole point is lost and nothing else
  // here would notice. The empty state is checked in the same pass because
  // "no rollcall" used to leave the main column blank while the rest of the
  // page carried on below it.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 420, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));

    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(() => {
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.waitForFunction(() => !document.getElementById("vn-admin").classList.contains("hidden"),
                               { timeout: 8000 })
              .catch(() => failures.push("views: Admin tab never appeared for an admin"));

    const VIEWS = ["rollcall", "stats", "dues", "admin"];
    for (const v of VIEWS) {
      const s = await page.evaluate(name => {
        const before = (document.querySelector(".view.active") || {}).id;
        window.showView(name);
        return {
          before,
          active: [...document.querySelectorAll(".view")]
            .filter(el => el.classList.contains("active")).map(el => el.id),
          tabActive: [...document.querySelectorAll(".vn-item")]
            .filter(el => el.classList.contains("active")).map(el => el.id),
        };
      }, v);
      // Dues is off in the fixture: an admin still gets the tab, to turn it
      // on (a member doesn't — see "dues tab" below).
      const expected = `view-${v}`;
      if (s.active.length !== 1) {
        failures.push(`views: ${s.active.length} views active at once after showView("${v}") — ${s.active.join(", ")}`);
      } else if (s.active[0] !== expected) {
        failures.push(`views: showView("${v}") landed on ${s.active[0]}, expected ${expected}`);
      }
      if (s.tabActive.length !== 1) {
        failures.push(`views: ${s.tabActive.length} tabs highlighted after showView("${v}")`);
      }
    }

    // Empty state: it is the column's content, not a footnote under one.
    // Loaded through the real path from a fixture group with nothing running,
    // rather than by reaching into the page's variables.
    await page.goto(`${BASE}/web/group/emptytoken`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 900));
    const es = await page.evaluate(() => {
      const box = document.getElementById("no-rollcalls");
      return {
        shown: !box.classList.contains("hidden"),
        text: box.innerText.replace(/\n/g, " | "),
        actions: [...box.querySelectorAll("button")].map(b => b.innerText.trim()),
        // Things that only make sense while a rollcall exists.
        voteVisible: !document.getElementById("vote-card").classList.contains("hidden"),
        rcCardVisible: !document.getElementById("rc-card").classList.contains("hidden"),
        identityVisible: !document.getElementById("identity-card").classList.contains("hidden"),
        refreshVisible: !document.getElementById("refresh-bar-wrap").classList.contains("hidden"),
      };
    });
    if (!es.shown) failures.push("views: empty state not shown when there are no rollcalls");
    if (!/next/i.test(es.text)) failures.push(`views: empty state doesn't name the next scheduled rollcall — "${es.text}"`);
    if (!es.actions.length) failures.push("views: empty state offers no action at all");
    if (es.voteVisible) failures.push("views: vote buttons still shown with no rollcall");
    if (es.rcCardVisible) failures.push("views: rollcall header card still shown with no rollcall");
    if (es.identityVisible) failures.push("views: identity strip still shown with no rollcall");
    if (es.refreshVisible) failures.push("views: refresh countdown still shown with no rollcall");

    if (errs.length) failures.push(`views: JS error — ${errs[0]}`);
    console.log("  views: four destinations, one at a time, plus the empty state");
    await page.close();
  }

  // ── Telegram Mini App mode ──────────────────────────────────────────────
  // body.tg-mode used to hide the whole brand bar, on the reasoning that
  // Telegram already draws a title bar. But the bar is also where the account
  // chip and the Admin button live, so an admin opening the group from the
  // Telegram menu button had no top-level menu at all and no route to admin
  // controls. Only a browser can see this — the CSS rule reads as harmless.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 420, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));

    await page.evaluateOnNewDocument(() => {
      window.Telegram = { WebApp: {
        initData: "", initDataUnsafe: { user: { id: 168415137, first_name: "Amit" } },
        ready() {}, expand() {},
      } };
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 700));

    const s = await page.evaluate(() => {
      const admin = document.getElementById("admin-nav-btn");
      return {
        tgMode: document.body.classList.contains("tg-mode"),
        barHeight: document.getElementById("brand-bar").getBoundingClientRect().height,
        acctWidth: document.getElementById("acct-btn").getBoundingClientRect().width,
        adminWidth: admin.classList.contains("hidden") ? 0 : admin.getBoundingClientRect().width,
        overflow: document.documentElement.scrollWidth - window.innerWidth,
        installOffered: (() => {
          document.getElementById("acct-btn").click();
          const t = document.getElementById("acct-menu").innerText;
          document.getElementById("acct-btn").click();
          return /install app/i.test(t) ||
            !document.getElementById("install-btn").classList.contains("hidden");
        })(),
        bellShown: !document.getElementById("notify-btn").classList.contains("hidden"),
      };
    });
    if (s.bellShown) failures.push("tg-mode: 🔔 web-push bell shown inside the Telegram Mini App");
    if (!s.tgMode) failures.push("tg-mode: Telegram Mini App not detected from initDataUnsafe");
    if (s.installOffered) failures.push("tg-mode: Install app offered inside the Telegram Mini App");
    if (!(s.barHeight > 0)) failures.push("tg-mode: header not rendered inside the Mini App");
    if (!(s.acctWidth > 0)) failures.push("tg-mode: account chip not reachable inside the Mini App");
    if (!(s.adminWidth > 0)) failures.push("tg-mode: Admin button not reachable inside the Mini App");
    if (s.overflow > 1) failures.push(`tg-mode: page overflows by ${s.overflow}px`);
    if (errs.length) failures.push(`tg-mode: JS error — ${errs[0]}`);

    console.log("  tg-mode: header controls survive inside the Telegram Mini App");
    await page.close();
  }

  // ── Roster: a long comment never hides the name ─────────────────────────
  // The real renderLists output, at the narrowest phone, for a member and for
  // an admin (whose row also carries Move→ and a 44px ✕). A comment must not
  // take any width from the name — it goes under it, clamped to two lines.
  for (const admin of [false, true]) {
    const who = admin ? "admin" : "member";
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 700, isMobile: true, hasTouch: true });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    // localStorage outlives the page: earlier checks sign in, so the member
    // run must clear it or it silently becomes a second admin run.
    await page.evaluateOnNewDocument(adm => {
      localStorage.clear();
      if (!adm) return;
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    }, admin);
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    const ready = await page.waitForFunction(adm => {
      const c = document.querySelector("#lists-container .li-comment");
      return c && !!c.closest("li").querySelector(".li-admin-acts") === adm;
    }, { timeout: 8000 }, admin).then(() => true, () => false);
    if (!ready) {
      failures.push(`roster(${who}): commented row never rendered`);
    } else {
      const s = await page.evaluate(() => {
        const c = document.querySelector("#lists-container .li-comment");
        const name = c.closest("li").querySelector(".li-name");
        // A row with no comment, same controls: the width a name is entitled to.
        const plain = [...document.querySelectorAll("#lists-container li")]
          .find(li => !li.querySelector(".li-comment")).querySelector(".li-name");
        const lh = parseFloat(getComputedStyle(c).lineHeight);
        return { nameW: name.clientWidth, plainW: plain.clientWidth,
                 lines: Math.round(c.getBoundingClientRect().height / lh),
                 overflow: document.documentElement.scrollWidth - window.innerWidth };
      });
      if (s.nameW < s.plainW - 1)
        failures.push(`roster(${who}): long comment squeezes the name to ${s.nameW}px (${s.plainW}px without one)`);
      if (s.lines > 2) failures.push(`roster(${who}): comment not clamped (${s.lines} lines)`);
      if (s.overflow > 1) failures.push(`roster(${who}): page overflows by ${s.overflow}px`);
    }
    if (errs.length) failures.push(`roster(${who}): JS error — ${errs[0]}`);
    await page.close();
  }
  console.log("  roster: a long comment takes no width from the name at 320px, member and admin");

  // ── Install option (outside Telegram) ───────────────────────────────────
  // telegram-web-app.js is loaded on every page and defines Telegram.WebApp in
  // ANY browser, with empty initData. The other checks block telegram.org, so
  // window.Telegram never existed here — which is how `if(tg)return;` hid the
  // ⬇ Install button from every real visitor while this file stayed green.
  // The stub below is what the real script leaves behind outside Telegram.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 390, height: 844, isMobile: true, hasTouch: true });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.evaluateOnNewDocument(() => {
      window.Telegram = { WebApp: { initData: "", initDataUnsafe: {}, ready() {}, expand() {} } };
      // Headless Chrome may or may not fire a real beforeinstallprompt for
      // this page, and when. Swallow the real one (registered before app.js,
      // so it runs first) and drive the app's listener with synthetic ones.
      window.addEventListener("beforeinstallprompt", e => { if (e.isTrusted) e.stopImmediatePropagation(); });
    });

    // A /app QR scan: the sheet opens on arrival and the flag is dropped.
    await page.goto(`${BASE}/web/group/testtoken123?install=1`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 900));
    // The bell only appears once the service worker has registered.
    await page.waitForFunction(() => !document.getElementById("notify-btn").classList.contains("hidden"),
                               { timeout: 4000 }).catch(() => {});
    let s = await page.evaluate(() => {
      const m = document.getElementById("install-modal");
      const bell = document.getElementById("notify-btn");
      const close = m.querySelector(".signin-close");
      const r = close.getBoundingClientRect();
      const top = document.elementFromPoint(Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2));
      return { open: !m.classList.contains("hidden"),
               body: document.getElementById("install-body").innerText,
               search: location.search,
               pushApi: "PushManager" in window,
               bellShown: !bell.classList.contains("hidden"),
               closeReachable: top === close || close.contains(top),
               overflow: document.documentElement.scrollWidth - window.innerWidth };
    });
    // Same `if(tg)` bug, same stub: the bell was hidden from every browser.
    if (s.pushApi && !s.bellShown) failures.push("install: 🔔 web-push bell hidden outside Telegram");
    if (!s.open) failures.push("install: ?install=1 did not open the install sheet");
    if (!s.body.trim()) failures.push("install: install sheet opened empty");
    if (/install=1/.test(s.search)) failures.push("install: ?install=1 left in the URL — a reload reopens the sheet");
    if (!s.closeReachable) failures.push("install: sheet close button is covered by something");
    if (s.overflow > 1) failures.push(`install: page overflows by ${s.overflow}px with the sheet open`);

    await page.keyboard.press("Escape");
    s = await page.evaluate(async () => {
      const modal = document.getElementById("install-modal");
      const isOpen = () => !modal.classList.contains("hidden");
      const tick = () => new Promise(r => setTimeout(r, 0));
      const out = { closed: !isOpen() };
      const clickInstallItem = () => {
        document.getElementById("acct-btn").click();
        const item = [...document.querySelectorAll("#acct-menu .acct-menu-item")]
          .find(i => /install app/i.test(i.innerText));
        if (item) item.click();
        return !!item;
      };
      let prompts = 0;
      const offerPrompt = () => {
        const ev = new Event("beforeinstallprompt", { cancelable: true });
        ev.prompt = () => { prompts++; };
        ev.userChoice = Promise.resolve({ outcome: "dismissed" });
        window.dispatchEvent(ev);
      };

      // Browser prompt available: the tap goes straight to it, no sheet.
      offerPrompt();
      out.item = clickInstallItem();
      await tick();
      out.menuPrompted = prompts === 1 && !isOpen();

      // That event is now spent, so the next tap shows the manual steps
      // rather than calling prompt() on it again (which would throw).
      clickInstallItem();
      out.manualOpened = isOpen() && prompts === 1;
      out.manualSteps = !!document.querySelector("#install-body .inst-steps, #install-body .inst-qr");

      // The browser offers a prompt while the sheet is open (a ?install=1 scan
      // usually opens it first): the steps become the one-tap button.
      offerPrompt();
      const go = document.querySelector("#install-body .inst-go");
      out.swapped = !!go;
      if (go) go.click();
      await tick();
      out.sheetPrompted = prompts === 2;
      out.fellBack = isOpen() && !document.querySelector("#install-body .inst-go");
      closeInstallHelp();
      return out;
    });
    if (!s.closed) failures.push("install: Escape did not close the install sheet");
    if (!s.item) failures.push("install: account menu has no Install app item outside Telegram");
    if (!s.menuPrompted) failures.push("install: menu item did not go straight to the browser's install prompt");
    if (!s.manualOpened) failures.push("install: spent prompt reused, or the menu item did not open the sheet");
    if (!s.manualSteps) failures.push("install: sheet opened without install steps");
    if (!s.swapped) failures.push("install: a prompt arriving while the sheet is open did not show the Install button");
    if (!s.sheetPrompted) failures.push("install: sheet's Install button did not trigger the prompt");
    if (!s.fellBack) failures.push("install: after 'Not now' the sheet did not fall back to the manual steps");
    if (errs.length) failures.push(`install: JS error — ${errs[0]}`);

    console.log("  install: menu item + sheet reachable outside Telegram, ?install=1 opens it once");
    await page.close();
  }

  // ── Home screen (/web/ with no group token) ─────────────────────────────
  // Had no account control and no theme toggle at all. The chip is MOVED here
  // rather than cloned, so this also guards against a second #acct-wrap
  // appearing — which would break every getElementById that touches it.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 1280, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));

    await page.goto(`${BASE}/web/`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 400));

    const s = await page.evaluate(() => {
      const wraps = document.querySelectorAll("#acct-wrap, .acct-wrap");
      const acct = document.getElementById("acct-wrap");
      const home = document.getElementById("home-brand-actions");
      return {
        homeVisible: !document.getElementById("home-screen").classList.contains("hidden"),
        wrapCount: wraps.length,
        inHomeHeader: !!(acct && home && home.contains(acct)),
        chipVisible: acct ? acct.getBoundingClientRect().width > 0 : false,
        hasTheme: !!document.getElementById("theme-btn-home"),
        installCard: !document.getElementById("home-install").classList.contains("hidden"),
      };
    });
    if (!s.installCard) failures.push("home: no Install card on the home screen outside the app");

    if (!s.homeVisible) failures.push("home: home screen did not render at /web/");
    if (s.wrapCount !== 1) failures.push(`home: expected exactly one .acct-wrap in the document, found ${s.wrapCount}`);
    if (!s.inHomeHeader) failures.push("home: account chip was not moved into the home header");
    if (!s.chipVisible) failures.push("home: account chip is present but not visible");
    if (!s.hasTheme) failures.push("home: no theme toggle in the home header");
    if (errs.length) failures.push(`home: JS error — ${errs[0]}`);

    console.log(`  home: account chip relocated into the home header`);
    await page.close();
  }

  // ── Owner: tag-post GIFs (home, app owner only) ─────────────────────────
  // The lists every group's after-game post rides on. Rendered at 320px from
  // the owner's own API; add / switch off / remove send the right calls.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 900, isMobile: true, hasTouch: true });
    await page.setRequestInterception(true);
    const calls = [];
    let gifs = { gifs: [
      { id: 9, name: "Casper the very long ghost GIF name that must not overflow", url: null, on: true },
      { id: 1, name: "GIF #1 (giphy.com)", url: "https://media.giphy.com/media/x/giphy.gif", on: true },
      { id: 2, name: "GIF #2 (giphy.com)", url: "https://media.giphy.com/media/y/giphy.gif", on: false },
    ] };
    const json = (req, body, status = 200) => req.respond({ status, contentType: "application/json", body: JSON.stringify(body) });
    page.on("request", req => {
      const u = req.url().split("?")[0];
      if (!req.url().startsWith(BASE)) return req.respond({ status: 200, contentType: "text/plain", body: "" });
      if (/\/api\/v1\/web\/owner\/gifs/.test(u)) {
        if (req.method() !== "GET") {
          calls.push({ method: req.method(), path: u.replace(/.*\/owner\/gifs/, ""), body: req.postData() ? JSON.parse(req.postData()) : null });
          if (req.method() === "POST" && u.endsWith("/owner/gifs")) gifs = { gifs: [...gifs.gifs, { id: 10, name: "Boo", url: "https://x.example/boo.gif", on: true }] };
          return json(req, { ok: true });
        }
        return json(req, gifs);
      }
      if (/\/owner\/app-usage$/.test(u)) return json(req, {}, 403);
      req.continue();
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.evaluateOnNewDocument(() => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", "100");
      localStorage.setItem("rc_verified_tg_name", "Owner");
      localStorage.setItem("rc_identity_token", "100.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/web/`, { waitUntil: "load" });
    const shown = await page.waitForFunction(() => {
      const b = document.getElementById("home-owner-gifs");
      return b && !b.classList.contains("hidden") && b.querySelectorAll(".og-row").length === 3;
    }, { timeout: 8000 }).then(() => true, () => false);
    if (!shown) {
      failures.push("owner gifs: section never rendered with the list");
    } else {
      const s = await page.evaluate(() => ({
        overflow: document.documentElement.scrollWidth - window.innerWidth,
        offDimmed: document.querySelectorAll(".og-row.og-off").length,
        links: [...document.querySelectorAll("#home-owner-gifs .og-name a")].map(a => a.getAttribute("rel")),
      }));
      if (s.overflow > 1) failures.push(`owner gifs: overflows by ${s.overflow}px at 320`);
      if (s.offDimmed !== 1) failures.push(`owner gifs: ${s.offDimmed} rows shown as off, expected 1`);
      const small = await page.evaluate(() => {
        const out = [];
        for (const el of document.querySelectorAll("#home-owner-gifs button, #home-owner-gifs select, #home-owner-gifs input, #home-owner-gifs a")) {
          const r = el.getBoundingClientRect();
          if (el.offsetParent === null || !r.width) continue;
          if (Math.min(r.width, r.height) < 40) out.push(`${el.id || el.className || el.tagName} ${Math.round(r.width)}x${Math.round(r.height)}`);
          if (el.tagName === "INPUT" && parseFloat(getComputedStyle(el).fontSize) < 16) out.push(`${el.id} text ${getComputedStyle(el).fontSize}`);
        }
        return out;
      });
      if (small.length) failures.push(`owner gifs: small tap targets / zooming fields — ${small.slice(0, 4).join(", ")}`);
      if (!s.links.length || s.links.some(r => !/noopener/.test(r || ""))) failures.push("owner gifs: GIF links must open with rel=noopener");

      await page.type("#og-url", "https://x.example/boo.gif");
      await page.type("#og-label", "Boo");
      await page.evaluate(() => [...document.querySelectorAll("#home-owner-gifs button")].find(b => /Add/.test(b.textContent)).click());
      await page.waitForFunction(() => document.querySelectorAll("#home-owner-gifs .og-row").length === 4, { timeout: 4000 }).catch(() => {});
      const add = calls.find(c => c.method === "POST" && c.path === "");
      if (!add || "kind" in add.body || add.body.url !== "https://x.example/boo.gif" || add.body.label !== "Boo")
        failures.push(`owner gifs: Add sent ${JSON.stringify(add)}`);
      await page.evaluate(() => document.querySelector("#home-owner-gifs .og-row .og-btn").click());
      await new Promise(r => setTimeout(r, 400));
      const off = calls.find(c => c.path === "/9/on");
      if (!off || off.body.on !== false) failures.push(`owner gifs: switching #9 off sent ${JSON.stringify(off)}`);
    }
    if (errs.length) failures.push(`owner gifs: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log("  owner gifs: one list, add / switch off, 320px");
    await page.close();
  }

  // ── Portal ──────────────────────────────────────────────────────────────
  // The portal is a separate app with its own IIFE-scoped JS, so none of the
  // group page's coverage says anything about it. It now carries the same
  // account control, which means the same failure modes.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 1280, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));

    await page.goto(`${BASE}/portal/index.html`, { waitUntil: "load" });
    await page.evaluate(() => {
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/portal/index.html`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 400));

    let s = await page.evaluate(() => {
      const btn = document.getElementById("acct-btn");
      if (btn) btn.click();
      const m = document.getElementById("acct-menu");
      return {
        hasChip: !!btn,
        label: (document.getElementById("acct-label") || {}).innerText,
        av: (document.getElementById("acct-av") || {}).innerText,
        open: m ? !m.classList.contains("hidden") : false,
        text: m ? m.innerText : "",
        oldLogout: !!document.getElementById("logout-btn"),
      };
    });

    if (!s.hasChip) failures.push("portal: account chip missing");
    if (!s.open) failures.push("portal: account menu did not open");
    if (!/sign out/i.test(s.text)) failures.push(`portal: menu has no Sign out — got "${s.text.replace(/\n/g, " | ")}"`);
    if (!/amit/i.test(s.text)) failures.push("portal: menu doesn't name the signed-in user");
    if (s.av !== "A") failures.push(`portal: avatar initial should be A, got "${s.av}"`);
    if (s.oldLogout) failures.push("portal: old #logout-btn still present alongside the new control");

    // Same hit-test as the group page. The portal's .topbar is sticky at
    // z-index:200, so it has the identical stacking-context trap.
    const reach = await page.evaluate(() => {
      const items = [...document.querySelectorAll("#acct-menu .acct-menu-item")];
      return items.map(it => {
        const r = it.getBoundingClientRect();
        const top = document.elementFromPoint(Math.round(r.x + r.width / 2),
                                              Math.round(r.y + r.height / 2));
        return { label: it.innerText.trim().replace(/\s+/g, " "),
                 reachable: top === it || it.contains(top),
                 blockedBy: top ? (top.id || top.className) : "nothing" };
      });
    });
    reach.filter(i => !i.reachable).forEach(i =>
      failures.push(`portal: menu item "${i.label}" is not clickable — covered by ${i.blockedBy}`));

    // Sign out must actually sign you out — and be redrawn afterwards. It
    // cleared storage but left the chip showing the name of the account you
    // had just left, which reads as a button that did nothing.
    page.on("dialog", async d => { await d.accept(); });
    await page.evaluate(() => {
      // Re-open if the previous assertions left it closed; the item only
      // exists while the menu is rendered.
      const menu = document.getElementById("acct-menu");
      if (menu.classList.contains("hidden")) document.getElementById("acct-btn").click();
      document.getElementById("acct-signout-item").click();
    });
    await new Promise(r => setTimeout(r, 400));
    s = await page.evaluate(() => ({
      token: localStorage.getItem("rc_identity_token"),
      guestName: localStorage.getItem("rollcall_name"),
      label: document.getElementById("acct-label").innerText,
      verifyScreen: document.getElementById("verify-screen").style.display !== "none",
    }));
    if (s.token) failures.push("portal: sign out left the identity token behind");
    if (s.guestName) failures.push("portal: sign out left the group page's guest name behind");
    if (!/sign in/i.test(s.label)) failures.push(`portal: chip still reads "${s.label}" after sign out`);
    if (!s.verifyScreen) failures.push("portal: sign out did not return to the verify screen");

    // ...and a signed-OUT visitor must not be offered Sign out at all: with
    // nothing stored, the button cleared nothing and nothing changed.
    await page.evaluate(() => {
      localStorage.clear();
      location.reload();
    });
    await new Promise(r => setTimeout(r, 700));
    s = await page.evaluate(() => {
      document.getElementById("acct-btn").click();
      return { text: document.getElementById("acct-menu").innerText,
               label: document.getElementById("acct-label").innerText };
    });
    if (/sign out/i.test(s.text)) failures.push("portal: signed-out menu still offers Sign out");
    if (!/sign in/i.test(s.text)) failures.push(`portal: signed-out menu has no Sign in — got "${s.text.replace(/\n/g, " | ")}"`);
    if (!/sign in/i.test(s.label)) failures.push(`portal: signed-out chip reads "${s.label}"`);

    // An expired sign-in lands on the sign-in screen, not on an error.
    ROUTES.unshift([/\/portal\/groups$/, { __status: 401, detail: "Verify with Telegram to view your portal." }]);
    await page.evaluate(() => {
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.1.expired");
      location.reload();
    });
    await new Promise(r => setTimeout(r, 700));
    ROUTES.shift();
    s = await page.evaluate(() => ({ screen: document.getElementById("verify-screen").offsetHeight > 0,
      note: document.getElementById("verify-status").innerText, token: localStorage.getItem("rc_identity_token") }));
    if (!s.screen || s.token || !/sign in again/i.test(s.note)) failures.push(`portal: expired sign-in did not return to the sign-in screen — ${JSON.stringify(s)}`);

    // A pageerror here would previously have been the stale
    // $id("portal-identity") throwing on load.
    if (errs.length) failures.push(`portal: JS error — ${errs[0]}`);

    console.log(`  portal: account chip, menu and sign-out exercised`);
    await page.close();
  }

  // ── New Rollcall modal: optional template on the Once tab ────────────────
  // Static analysis (web_ui_check.py) proves every id/handler here resolves;
  // it cannot prove the runtime SHOW/HIDE toggle actually flips the right
  // blocks, which is exactly the class of bug a typo'd element id produces
  // (both blocks visible, or both hidden, or the wrong one shown) without
  // ever throwing a JS error. Driven through the real app.js in a real
  // browser, not a re-implementation of the toggle logic.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 1280, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));

    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 400));
    await page.evaluate(() => {
      document.getElementById("loading").classList.add("hidden");
      document.getElementById("main").classList.remove("hidden");
    });

    let s = await page.evaluate(() => {
      openNewRollcallModal();
      _nrcSetTiming("schedule");
      // Default recurrence is "once" — the optional block should already
      // be the one showing, with no re-render needed to reach that state.
      const vis = id => {
        const e = document.getElementById(id);
        return !!e && e.offsetParent !== null;
      };
      return {
        recurrence: document.getElementById("nrc-recurrence")?.value,
        optionalVisibleByDefault: vis("nrc-tmplname-optional"),
        requiredVisibleByDefault: vis("nrc-tmplname-required"),
      };
    });
    if (s.recurrence !== "once") failures.push(`nrc: default recurrence was "${s.recurrence}", expected "once"`);
    if (!s.optionalVisibleByDefault) failures.push("nrc: optional template block is not visible on the default Once tab");
    if (s.requiredVisibleByDefault) failures.push("nrc: required template block is ALSO visible on the Once tab (should be hidden)");

    // Switch to a recurring type — the required field must take over, since
    // a repeat genuinely needs a real, named template to live in between
    // firings (unlike a one-off, which schedule_once handles on its own).
    s = await page.evaluate(() => {
      document.getElementById("nrc-recurrence").value = "weekly";
      _nrcOnRecurrenceChange("weekly");
      const vis = id => {
        const e = document.getElementById(id);
        return !!e && e.offsetParent !== null;
      };
      return { optional: vis("nrc-tmplname-optional"), required: vis("nrc-tmplname-required") };
    });
    if (s.optional) failures.push("nrc: optional template block is still visible after switching to Weekly");
    if (!s.required) failures.push("nrc: required template block did not appear after switching to Weekly");

    // Back to Once, then exercise the checkbox itself — unchecked means the
    // name row stays hidden (nothing will be kept); checking it reveals the
    // name input, matching the immediate-start tab's own established pattern.
    s = await page.evaluate(() => {
      document.getElementById("nrc-recurrence").value = "once";
      _nrcOnRecurrenceChange("once");
      const rowHiddenInitially = document.getElementById("nrc-once-template-row").classList.contains("hidden");
      const check = document.getElementById("nrc-once-save-template-check");
      check.checked = true;
      check.dispatchEvent(new Event("change"));
      const rowVisibleAfterCheck = !document.getElementById("nrc-once-template-row").classList.contains("hidden");
      check.checked = false;
      check.dispatchEvent(new Event("change"));
      const rowHiddenAfterUncheck = document.getElementById("nrc-once-template-row").classList.contains("hidden");
      return { rowHiddenInitially, rowVisibleAfterCheck, rowHiddenAfterUncheck };
    });
    if (!s.rowHiddenInitially) failures.push("nrc: once-template name row is visible before the checkbox is ever checked");
    if (!s.rowVisibleAfterCheck) failures.push("nrc: once-template name row did not appear after checking 'save as template'");
    if (!s.rowHiddenAfterUncheck) failures.push("nrc: once-template name row stayed visible after unchecking 'save as template'");

    if (errs.length) failures.push(`nrc: JS error — ${errs[0]}`);

    console.log(`  new-rollcall: Once tab's template field is optional, toggles correctly`);
    await page.close();
  }

  // ── Theme (Light / Dark / Auto) ─────────────────────────────────────────
  // One shared implementation (/shared/theme-init.js) behind every surface.
  // It replaced a two-way toggle with no way back to following the device,
  // copied three times. Assert the modes, the live device follow, the old
  // rc_dark migration, and that no page still carries its own copy.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 1280, height: 900 });
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(`${page.url().replace(BASE, "")}: ${e.message}`));
    const state = () => page.evaluate(() => {
      let stored = null, old = null;
      try { stored = localStorage.getItem("rc_theme"); old = localStorage.getItem("rc_dark"); } catch (e) {}
      return { dark: document.documentElement.classList.contains("dark"),
               mode: window.rcTheme && rcTheme.get(), stored, old,
               icons: [...document.querySelectorAll("[data-theme-toggle]")].map(b => b.textContent) };
    });
    const GROUP = `${BASE}/web/group/testtoken123`;

    // Existing users: a saved rc_dark carries over instead of resetting.
    await page.goto(GROUP, { waitUntil: "load" });
    await page.evaluate(() => { localStorage.clear(); localStorage.setItem("rc_dark", "1"); });
    await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "light" }]);
    await page.reload({ waitUntil: "load" });
    let s = await state();
    if (!s.dark || s.mode !== "dark") failures.push(`theme: rc_dark=1 did not carry over as Dark (mode=${s.mode}, dark=${s.dark})`);
    if (s.stored !== "dark" || s.old !== null) failures.push(`theme: rc_dark not migrated to rc_theme (rc_theme=${s.stored}, rc_dark=${s.old})`);

    // Auto, and it follows the device live — no reload.
    await page.evaluate(() => { localStorage.clear(); });
    await page.reload({ waitUntil: "load" });
    s = await state();
    if (s.mode !== "auto" || s.dark) failures.push(`theme: fresh visitor on a light device should be Auto/light (mode=${s.mode}, dark=${s.dark})`);
    await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "dark" }]);
    await new Promise(r => setTimeout(r, 100));
    s = await state();
    if (!s.dark) failures.push("theme: Auto did not follow the device switching to dark");

    // Header button cycles Auto → Light → Dark → Auto, with real clicks.
    const seen = [];
    for (let i = 0; i < 3; i++) {
      await page.click("#theme-btn");
      s = await state();
      seen.push(`${s.mode}/${s.dark ? "dark" : "light"}`);
    }
    if (seen.join(",") !== "light/light,dark/dark,auto/dark")
      failures.push(`theme: header button cycle wrong — got ${seen.join(", ")}`);
    if (new Set(s.icons).size !== 1) failures.push(`theme: header toggles disagree on the mode: ${s.icons.join(" ")}`);

    // Account menu: segmented row, real click, menu stays open.
    await page.click("#acct-btn");
    await new Promise(r => setTimeout(r, 100));
    const opts = await page.$$eval("#acct-menu [data-theme-opt]", els => els.map(e => e.dataset.themeOpt));
    if (opts.join(",") !== "light,dark,auto") failures.push(`theme: account menu theme row wrong — ${JSON.stringify(opts)}`);
    else {
      await page.click('#acct-menu [data-theme-opt="light"]');
      s = await state();
      const m = await page.evaluate(() => ({
        open: !document.getElementById("acct-menu").classList.contains("hidden"),
        on: [...document.querySelectorAll("#acct-menu [data-theme-opt].on")].map(e => e.dataset.themeOpt) }));
      if (s.mode !== "light" || s.dark) failures.push(`theme: menu Light did not apply (mode=${s.mode}, dark=${s.dark})`);
      if (!m.open) failures.push("theme: picking a theme closed the account menu");
      if (m.on.join() !== "light") failures.push(`theme: menu highlights ${JSON.stringify(m.on)}, expected light`);
    }

    // Every other surface runs the same code, not a leftover copy.
    for (const p of ["/web/", "/portal/index.html", "/help/index.html", "/index/index.html"]) {
      await page.goto(`${BASE}${p}`, { waitUntil: "load" });
      const r = await page.evaluate(() => ({
        shared: !!window.rcTheme && window.toggleTheme === window.rcTheme.cycle,
        buttons: document.querySelectorAll("[data-theme-toggle]").length,
        dark: document.documentElement.classList.contains("dark") }));
      if (!r.shared) failures.push(`theme: ${p} overrides the shared toggleTheme`);
      if (!r.buttons) failures.push(`theme: ${p} has no theme button`);
      if (r.dark) failures.push(`theme: ${p} ignored the saved Light choice`);
    }
    if (errs.length) failures.push(`theme: JS error — ${errs[0]}`);

    console.log("  theme: Light/Dark/Auto cycle, live device follow, rc_dark migration, all 4 surfaces");
    await page.close();
  }

  // Vote status for a guest (no Telegram). A guest who taps IN on a full
  // game is on the waitlist and used to see no status at all; and a guest
  // who types a real member's name must not be shown that member's vote —
  // their own tap would add a separate guest entry.
  {
    const page = await browser.newPage();
    await page.setRequestInterception(true);
    page.on("request", req =>
      req.url().startsWith(BASE) ? req.continue()
                                 : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    const statusFor = async name => {
      await page.goto(`${BASE}/web/group/fulltoken`, { waitUntil: "load" });
      await page.evaluate(n => { localStorage.clear(); localStorage.setItem("rollcall_name", n); }, name);
      await page.reload({ waitUntil: "load" });
      await new Promise(r => setTimeout(r, 500));
      return page.evaluate(() => (document.getElementById("vote-status-row") || {}).innerText || "");
    };
    let t = await statusFor("Ravi K");
    if (!/WAITLIST/.test(t) || !/#1/.test(t))
      failures.push(`vote status: a waitlisted guest should see "on the WAITLIST (#1)", got "${t.trim()}"`);
    t = await statusFor("priya");
    if (/You're/.test(t))
      failures.push(`vote status: a guest named like a real member was shown that member's vote: "${t.trim()}"`);
    if (errs.length) failures.push(`vote status: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log("  vote status: waitlisted guest, guest sharing a member's name");
    await page.close();
  }

  // Sign-in without Telegram: an emailed link (?email_code=) signs in, is
  // stripped from the URL, joins the group, and the menu says "email" —
  // plus the Email option in the sign-in dialog and Create group.
  {
    const page = await browser.newPage();
    await page.setRequestInterception(true);
    const posts = [];
    page.on("request", req => {
      if (req.method() === "POST") posts.push(req.url().replace(BASE, ""));
      return req.url().startsWith(BASE) ? req.continue()
        : req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(() => localStorage.clear());
    await page.goto(`${BASE}/web/group/testtoken123?email_code=abc123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 700));
    let s = await page.evaluate(() => {
      document.getElementById("acct-btn").click();
      return { tok: localStorage.getItem("rc_identity_token"), search: location.search,
               menu: document.getElementById("acct-menu").innerText };
    });
    if (s.tok !== "4503599627370500.9999999999.feedface") failures.push("email sign-in: id token not stored");
    if (s.search.includes("email_code")) failures.push("email sign-in: code left in the URL");
    if (!/Signed in with email/.test(s.menu)) failures.push(`email sign-in: menu should say "Signed in with email" — got "${s.menu.replace(/\n/g, " | ")}"`);
    if (/Email sign-in/.test(s.menu)) failures.push("email sign-in: an email-only account was offered 'add email'");
    if (!/Create a group/.test(s.menu)) failures.push("email sign-in: menu has no Create a group");
    if (!posts.some(u => u === "/api/v1/auth/email/verify")) failures.push("email sign-in: code was not POSTed");
    if (!posts.some(u => u === "/api/v1/web/group/testtoken123/join")) failures.push("email sign-in: did not join the group");

    // A NEW account is asked its name after the link, and joins under it; the
    // form itself asks for the address only.
    ROUTES.unshift([/\/auth\/account\/name$/, { name: "Ravi K" }]);
    Object.assign(EMAIL_USER, { needs_name: true });
    posts.length = 0;
    await page.evaluate(() => { localStorage.clear(); localStorage.setItem("rollcall_name", "Ravi"); });
    await page.goto(`${BASE}/web/group/testtoken123?email_code=abc124`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 700));
    delete EMAIL_USER.needs_name;
    const joinUrl = "/api/v1/web/group/testtoken123/join";
    s = await page.evaluate(() => {
      const i = document.getElementById("fs-myname");
      return { asked: !!i && i.offsetHeight > 0, value: i && i.value, emailFormName: !!document.getElementById("email-name-input") };
    });
    if (!s.asked) failures.push("email sign-in: a new account was not asked its name");
    if (s.value !== "Ravi") failures.push(`email sign-in: name not prefilled with their guest name — "${s.value}"`);
    if (s.emailFormName) failures.push("email sign-in: the form asks for a name before knowing who it is");
    if (posts.includes(joinUrl)) failures.push("email sign-in: joined the group before the name was given");
    if (s.asked) await page.evaluate(() => document.getElementById("form-submit").click());
    await new Promise(r => setTimeout(r, 500));
    if (!posts.includes(joinUrl)) failures.push("email sign-in: did not join after the name was given");
    if (await page.evaluate(() => localStorage.getItem("rc_verified_tg_name")) !== "Ravi K") failures.push("email sign-in: the new name was not kept");
    ROUTES.shift();
    await page.evaluate(() => document.getElementById("acct-btn").click());

    // Create group from the menu → form → POST /web/groups → navigates.
    const opened = await page.evaluate(() => {
      document.querySelector('#acct-menu [data-on-click="closeAcctMenu openCreateGroup"]').click();
      const open = !document.getElementById("form-modal").classList.contains("hidden");
      if (open) document.getElementById("fs-gname").value = "Sunday Turf";
      return open;
    });
    if (!opened) failures.push("create group: form did not open");
    else {
      await Promise.all([
        page.waitForNavigation({ timeout: 5000 }).catch(() => null),
        page.evaluate(() => document.getElementById("form-submit").click()),
      ]);
      const at = await page.evaluate(() => location.pathname);
      if (at !== "/web/group/newgrouptoken") failures.push(`create group: expected to land on the new group, at ${at}`);
    }

    // Signed out: the sign-in dialog offers email when the server does.
    await page.evaluate(() => localStorage.clear());
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 500));
    s = await page.evaluate(() => {
      window.openSignIn();
      const btn = document.getElementById("picker-email-btn");
      const shown = btn && !btn.classList.contains("hidden");
      if (btn) btn.click();
      const row = document.getElementById("email-input-row");
      return { shown, rowOpen: row && !row.classList.contains("hidden") };
    });
    if (!s.shown) failures.push("sign-in: Email option hidden though the server offers it");
    if (!s.rowOpen) failures.push("sign-in: Email option did not open the email form");
    // Linking an email that already has its own account: the page asks, and
    // on yes posts the merge WITH the Telegram sign-in (and the code verify
    // carried it too — a link only works where it was asked for).
    const saved = { ...EMAIL_USER };
    Object.assign(EMAIL_USER, { user_id: 168415137, id_token: "168415137.9999999999.deadbeef", name: "Amit",
      purpose: "merge_offer", merge_from_user_id: 4503599627370500, merge_from_name: "Amit E",
      merge_token: "mt", merge_votes: 3, merge_groups: 1 });
    const heads = {};
    page.on("request", req => { if (req.method() === "POST") heads[req.url().replace(BASE, "")] = req.headers(); });
    let asked = "";
    page.on("dialog", d => { asked = d.message(); d.accept(); });
    await page.evaluate(() => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/web/group/testtoken123?email_code=mergecode`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 800));
    Object.keys(EMAIL_USER).forEach(k => delete EMAIL_USER[k]);
    Object.assign(EMAIL_USER, saved);
    if (!/already has its own RollCall account/.test(asked)) failures.push(`merge: no confirmation asked — "${asked}"`);
    const vh = heads["/api/v1/auth/email/verify"] || {};
    if (vh["x-identity-token"] !== "168415137.9999999999.deadbeef") failures.push("merge: code verify didn't carry the Telegram sign-in");
    const mh = heads["/api/v1/auth/email/merge"];
    if (!mh || mh["x-identity-token"] !== "168415137.9999999999.deadbeef") failures.push("merge: confirmed merge was not posted with the Telegram sign-in");

    if (errs.length) failures.push(`email sign-in: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log("  email sign-in: link redeemed + joined, menu, create group, sign-in option, merge offer");
    await page.close();
  }

  // The Dues tab through every sign-in state, without a reload: signed out it
  // asks you to sign in; signing in shows the balance; signing out takes it
  // off the screen; an ended sign-in says so; an admin can turn dues on.
  {
    const group = ROUTES.find(([re]) => re.test("/web/group/testtoken123"))[1];
    const was = group.dues_enabled;
    const mine = { balance: 200, entries: [], upi_vpa: null, dues_self_paid_mode: "auto" };
    const status = { is_admin: false, signed_in: true };
    const extra = [
      [/\/dues\/my$/, mine], [/\/dues\/fund$/, { fund_balance: 0 }],
      [/\/dues\/(settings|summary)$/, { balances: [], fund_balance: 0 }], [/\/dues\/enable$/, {}],
      [/\/admin-status$/, status],
    ];
    ROUTES.unshift(...extra);
    group.dues_enabled = true;
    const page = await browser.newPage();
    await page.setRequestInterception(true);
    const posts = [];
    page.on("request", req => {
      if (req.method() === "POST") posts.push(req.url().replace(BASE, ""));
      return req.url().startsWith(BASE) ? req.continue()
        : req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    page.on("dialog", d => d.accept());
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    const wait = ms => new Promise(r => setTimeout(r, ms));
    const dues = async () => {
      await page.evaluate(() => window.showView("dues"));
      await wait(300);
      return page.evaluate(() => document.getElementById("view-dues").innerText);
    };
    const signedIn = () => page.evaluate(() => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(() => localStorage.clear());
    await page.reload({ waitUntil: "load" });
    await wait(500);
    let t = await dues();
    if (!/sign in to see what you owe/i.test(t)) failures.push(`dues: signed out should ask to sign in — "${t}"`);

    // In place, the way Telegram's approval lands (no reload).
    const verified = [/\/auth\/tg-verify\/status\//, { verified: true, user_id: 168415137, name: "Amit", id_token: "168415137.9999999999.deadbeef" }];
    const started = [/\/auth\/tg-verify\/start$/, { code: "abc", deep_link: BASE + "/help/index.html", expires_in: 600 }];
    ROUTES.unshift(verified, started);
    await page.evaluate(() => { window.open = () => null; window.openSignIn(); window.startTgVerify(); });
    await wait(3200);
    t = await dues();
    if (!/200/.test(t) || !/you owe/i.test(t) || /sign in to see/i.test(t)) failures.push(`dues: balance missing after signing in without a reload — "${t}"`);

    await page.evaluate(() => window.signOut());
    await wait(700);
    t = await dues();
    if (/200/.test(t) || !/sign in to see/i.test(t)) failures.push(`dues: still on screen after signing out — "${t}"`);

    status.signed_in = false;
    await signedIn();
    await page.reload({ waitUntil: "load" });
    await wait(700);
    t = await dues();
    if (!/sign in to see/i.test(t)) failures.push(`dues: an ended sign-in should ask to sign in again — "${t}"`);
    if (await page.evaluate(() => localStorage.getItem("rc_identity_token"))) failures.push("sign-in: an ended sign-in was kept");

    status.signed_in = true;
    group.dues_enabled = false;
    await signedIn();
    await page.reload({ waitUntil: "load" });
    await wait(700);
    if (await page.evaluate(() => document.getElementById("vn-dues").offsetHeight)) failures.push("dues: tab offered to a member of a group with dues off");
    status.is_admin = true;
    await page.reload({ waitUntil: "load" });
    await wait(700);
    t = await dues();
    if (!/turn on dues/i.test(t)) failures.push(`dues: an admin of a group with dues off is not offered to turn it on — "${t}"`);
    await page.evaluate(() => document.querySelector("#dues-note-card button")?.click());
    await wait(700);
    if (!posts.some(u => /\/dues\/enable$/.test(u))) failures.push("dues: Turn on dues did not reach the server");
    if (!/200/.test(await dues())) failures.push("dues: not shown after turning it on");

    if (errs.length) failures.push(`dues tab: JS error — ${errs[0]}`);
    [...extra, verified, started].forEach(r => ROUTES.splice(ROUTES.indexOf(r), 1));
    group.dues_enabled = was;
    await page.evaluate(() => localStorage.clear());
    console.log("  dues tab: signed out, signed in place, signed out, ended sign-in, off + turned on");
    await page.close();
  }

  // Email sign-in on My Groups: offered when the server can send mail (and
  // only then), opens the email form on /web/, and the emailed link brings
  // you back to the portal, signed in. "Off" isn't remembered for a day.
  {
    const cfg = ROUTES.find(([re]) => re.test("/auth/email/config"))[1];
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 700 });
    await page.setRequestInterception(true);
    page.on("request", req => req.url().startsWith(BASE) ? req.continue()
      : req.respond({ status: 200, contentType: "text/plain", body: "" }));
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    const wait = ms => new Promise(r => setTimeout(r, ms));
    const emailShown = () => page.evaluate(() => {
      const b = document.getElementById("email-signin-btn");
      return { on: !!b && b.offsetHeight > 0, wide: document.documentElement.scrollWidth > window.innerWidth };
    });

    cfg.enabled = false;
    await page.goto(`${BASE}/portal/index.html`, { waitUntil: "load" });
    await page.evaluate(() => localStorage.clear());
    await page.reload({ waitUntil: "load" });
    await wait(400);
    if ((await emailShown()).on) failures.push("portal email: offered though the server can't send mail");

    cfg.enabled = true;
    await page.reload({ waitUntil: "load" });
    await wait(400);
    let s = await emailShown();
    if (!s.on) failures.push("portal email: hidden though the server offers it");
    if (s.wide) failures.push("portal email: page scrolls sideways at 320px");
    const offered = s.on;

    // Telegram's own button: its section shows only once the button exists.
    const widget = [/\/auth\/tg-login\/config$/, { bot_username: "TestBot", widget_enabled: true }];
    ROUTES.unshift(widget);
    await page.reload({ waitUntil: "load" });
    await wait(500);
    s = await page.evaluate(async () => {
      const seen = id => document.getElementById(id).offsetHeight > 0;
      const mount = document.getElementById("tg-login-widget");
      const r = { link: seen("tg-widget-open"), early: seen("tg-widget-wrap") || !!mount.querySelector("script"),
                  codeEarly: seen("member-code-wrap") };
      document.getElementById("tg-widget-open").click();
      r.asked = !!mount.querySelector("script");
      r.waiting = seen("tg-widget-note");
      mount.appendChild(document.createElement("iframe"));
      await new Promise(done => setTimeout(done, 600));
      r.settled = !seen("tg-widget-note") && seen("tg-login-widget");
      document.getElementById("member-code-open").click();
      r.code = seen("member-code-input") && document.activeElement.id === "member-code-input";
      r.wide = document.documentElement.scrollWidth > window.innerWidth;
      return r;
    });
    ROUTES.splice(ROUTES.indexOf(widget), 1);
    if (!s.link) failures.push("portal sign-in: no link for Telegram's own button");
    if (s.early || s.codeEarly) failures.push("portal sign-in: a less common way in was open before anyone asked");
    if (!s.asked || !s.waiting) failures.push("portal sign-in: tapping the link did not load Telegram's button");
    if (!s.settled) failures.push("portal sign-in: loading note still shown once Telegram's button arrived");
    if (!s.code) failures.push("portal sign-in: login code box did not open focused");
    if (s.wide) failures.push("portal sign-in: scrolls sideways at 320px with everything open");

    if (offered) {
      await Promise.all([
        page.waitForNavigation({ timeout: 5000 }).catch(() => null),
        page.evaluate(() => document.getElementById("email-signin-btn").click()),
      ]);
      await wait(800);
      s = await page.evaluate(() => {
        const row = document.getElementById("email-input-row");
        return { at: location.pathname + location.search, form: !!row && row.offsetHeight > 0 };
      });
      if (s.at !== "/web/") failures.push(`portal email: expected /web/, at ${s.at}`);
      if (!s.form) failures.push("portal email: the email form did not open");

      // The emailed link, opened in the same browser.
      await page.goto(`${BASE}/web/?email_code=abc123`, { waitUntil: "load" }).catch(() => null);
      await wait(1200);
      s = await page.evaluate(() => ({ at: location.pathname, tok: localStorage.getItem("rc_identity_token"),
        want: localStorage.getItem("rc_after_signin") }));
      if (s.at !== "/portal/") failures.push(`portal email: signed in but not back on the portal, at ${s.at}`);
      if (!s.tok) failures.push("portal email: not signed in after the link");
      if (s.want) failures.push("portal email: the way back was left behind for the next sign-in");

      // Join by link or create one: the only two ways to a new group.
      // (This static server has no page at /portal/ itself.)
      await page.goto(`${BASE}/portal/index.html`, { waitUntil: "load" });
      await wait(500);
      s = await page.evaluate(() => {
        const inp = document.getElementById("group-link-input");
        const btn = document.querySelector('[data-on-click="openGroupLink"]');
        const r = { menuClosed: document.getElementById("acct-menu").offsetHeight === 0, shown: inp.offsetHeight > 0, create: document.getElementById("create-group-btn").getAttribute("href"),
                    wide: document.documentElement.scrollWidth > window.innerWidth };
        inp.value = "https://evil.example/login"; btn.click();
        r.stayed = document.getElementById("toast").classList.contains("show");
        return r;
      });
      if (!s.shown || s.create !== "/web/?create=1") failures.push("my groups: no way to join by link or create a group");
      if (!s.menuClosed) failures.push("my groups: the closed account menu shows as an empty box");
      if (!s.stayed) failures.push("my groups: a link to another site was not refused");
      if (s.wide) failures.push("my groups: scrolls sideways at 320px");
      await Promise.all([
        page.waitForNavigation({ timeout: 5000 }).catch(() => null),
        page.evaluate(() => {
          document.getElementById("group-link-input").value = "https://elsewhere.example/web/group/testtoken123?x=1";
          document.querySelector('[data-on-click="openGroupLink"]').click();
        }),
      ]);
      const to = await page.evaluate(() => location.href);
      if (to !== `${BASE}/web/group/testtoken123`) failures.push(`my groups: pasted link opened ${to}`);
    }

    // A browser that saw email off an hour ago asks again; one that saw it on doesn't.
    for (const [on, hidden] of [[false, false], [true, false]]) {
      await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
      await page.evaluate(v => {
        localStorage.clear();
        localStorage.setItem("rc_email_cfg", JSON.stringify({ on: v, at: Date.now() - 3600000 }));
      }, on);
      await page.reload({ waitUntil: "load" });
      await wait(500);
      const isHidden = await page.evaluate(() => {
        window.openSignIn();
        return document.getElementById("picker-email-btn").classList.contains("hidden");
      });
      if (isHidden !== hidden) failures.push(`sign-in: Email option hidden=${isHidden} with "${on ? "on" : "off"}" remembered an hour ago`);
    }

    if (errs.length) failures.push(`portal email: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log("  email sign-in on My Groups: offered, form opens, back to the portal, stale setting");
    await page.close();
  }

  // Account sheet: from the menu and from ?account=1 (the link in emails);
  // the email setting saves, "sign out everywhere" keeps THIS device signed
  // in with the fresh token, and it fits a 320px phone.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 700 });
    await page.setRequestInterception(true);
    const posts = {};
    page.on("request", req => {
      if (req.method() === "POST") posts[req.url().replace(BASE, "")] = req.postData() || "";
      return req.url().startsWith(BASE) ? req.continue()
        : req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    page.on("dialog", d => d.accept());
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(u => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", String(u.user_id));
      localStorage.setItem("rc_verified_tg_name", u.name);
      localStorage.setItem("rc_identity_token", u.id_token);
    }, EMAIL_USER);
    await page.reload({ waitUntil: "load" });
    await new Promise(r => setTimeout(r, 500));
    const item = await page.evaluate(() => {
      document.getElementById("acct-btn").click();
      const b = document.querySelector('#acct-menu [data-on-click="closeAcctMenu openAccount"]');
      if (b) b.click();
      return !!b;
    });
    if (!item) failures.push("account: menu has no Account item");
    await new Promise(r => setTimeout(r, 400));
    let a = await page.evaluate(() => {
      const m = document.getElementById("account-modal");
      const sel = document.getElementById("acct-notify");
      if (sel) { sel.value = "off"; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      return { open: m && !m.classList.contains("hidden"), text: (document.getElementById("account-body") || {}).innerText || "",
               sel: !!sel, wide: document.documentElement.scrollWidth > window.innerWidth };
    });
    if (!a.open) failures.push("account: sheet did not open");
    if (!/asha@example\.com/.test(a.text)) failures.push(`account: email not shown — "${a.text.slice(0, 80)}"`);
    for (const label of ["Connect Telegram", "Change email", "Sign out on all other devices", "Delete account"])
      if (!a.text.includes(label)) failures.push(`account: no "${label}" button`);
    if (!a.sel) failures.push("account: no email-notification setting for an email-only account");
    if (a.wide) failures.push("account: sheet overflows a 320px screen");
    await new Promise(r => setTimeout(r, 300));
    if (!/"pref":"off"/.test(posts["/api/v1/auth/account/email-notify"] || "")) failures.push("account: email setting was not saved");
    await page.evaluate(() => document.querySelector('#account-body [data-on-click="acctSignOutEverywhere"]').click());
    await new Promise(r => setTimeout(r, 400));
    const tok = await page.evaluate(() => localStorage.getItem("rc_identity_token"));
    if (tok !== "4503599627370500.9999999999.fresh") failures.push(`account: sign out everywhere didn't keep this device signed in (${tok})`);
    // The "Email settings" link in a notification email.
    await page.goto(`${BASE}/web/group/testtoken123?account=1`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 900));
    a = await page.evaluate(() => ({ open: !document.getElementById("account-modal").classList.contains("hidden"),
                                     search: location.search }));
    if (!a.open) failures.push("account: ?account=1 did not open the sheet");
    if (a.search.includes("account=")) failures.push("account: ?account=1 left in the URL");
    if (errs.length) failures.push(`account: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log("  account: menu + ?account=1, email setting saved, sign out everywhere keeps this device, 320px");
    await page.close();
  }

  // Connect Telegram from an email account: the panel opens OVER the page (it
  // once had no position and pushed the page down), nothing changes before
  // "Merge accounts", and "Not now" leaves the email sign-in as it was.
  {
    const TG = { verified: true, user_id: 168415137, name: "Asha T", username: "ashat", id_token: null, approval: "168415137.9999999999.ok" };
    const preview = { from_user_id: EMAIL_USER.user_id, email: "asha@example.com", votes: 5, groups: 1,
                      into_votes: 78, into_groups: 2, into_name: "Asha T", problems: [] };
    const extra = [
      [/\/auth\/account\/connect\/start$/, { code: "c1", deep_link: "https://t.me/TestBot?start=v_c1", expires_in: 600 }],
      [/\/auth\/tg-verify\/status\/c1$/, TG],
      [/\/auth\/account\/connect\/preview$/, preview],
      [/\/auth\/account\/connect\/merge$/, { groups: 1, dues_groups: 0, email: "asha@example.com", user_id: 168415137, name: "Asha T", id_token: "168415137.9999999999.tg" }],
    ];
    ROUTES.unshift(...extra);
    for (const width of [320, 1280]) {
      const page = await browser.newPage();
      await page.setViewport({ width, height: 760 });
      await page.setRequestInterception(true);
      const posts = [];
      page.on("request", req => {
        if (req.method() === "POST") posts.push([req.url().replace(BASE, ""), req.headers()["x-identity-token"], req.postData() || ""]);
        return req.url().startsWith(BASE) ? req.continue() : req.respond({ status: 200, contentType: "text/plain", body: "" });
      });
      const errs = [];
      page.on("pageerror", e => errs.push(String(e.message)));
      await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
      await page.evaluate(u => {
        localStorage.clear();
        localStorage.setItem("rc_verified_tg_user_id", String(u.user_id));
        localStorage.setItem("rc_verified_tg_name", u.name);
        localStorage.setItem("rc_identity_token", u.id_token);
        window.open = () => null;
      }, EMAIL_USER);
      await page.reload({ waitUntil: "load" });
      await page.evaluate(() => { window.open = () => null; });
      await new Promise(r => setTimeout(r, 500));
      const until = async (fn, what) => {
        for (let i = 0; i < 40; i++) { if (await page.evaluate(fn)) return true; await new Promise(r => setTimeout(r, 150)); }
        failures.push(`connect telegram @${width}: ${what}`); return false;
      };
      const click = sel => page.evaluate(q => { const b = document.querySelector(q); if (b) b.click(); return !!b; }, sel);
      const token = () => page.evaluate(() => localStorage.getItem("rc_identity_token"));
      const toReview = async () => {
        await page.evaluate(() => { openAccount(); });
        if (!await until(() => !!document.querySelector('[data-on-click="acctConnectTelegram"]'), "no Connect Telegram button")) return false;
        await click('[data-on-click="acctConnectTelegram"]');
        return until(() => /78 games in 2 groups/.test(document.getElementById("account-body").innerText), "both accounts were not shown");
      };

      if (await toReview()) {
        const box = await page.evaluate(() => {
          const m = document.getElementById("account-modal"), r = m.querySelector(".signin-sheet").getBoundingClientRect();
          return { pos: getComputedStyle(m).position, mid: Math.abs(r.left + r.width / 2 - innerWidth / 2), in: r.top >= 0 && r.bottom <= innerHeight + 1,
                   wide: document.documentElement.scrollWidth > innerWidth };
        });
        if (box.pos !== "fixed" || box.mid > 10 || !box.in) failures.push(`account @${width}: the panel is not over the page (${JSON.stringify(box)})`);
        if (box.wide) failures.push(`connect telegram @${width}: scrolls sideways`);
        if (await token() !== EMAIL_USER.id_token) failures.push(`connect telegram @${width}: signed in as Telegram before anyone agreed`);
        await click('#account-body [data-on-click="openAccount"]');            // Not now
        await new Promise(r => setTimeout(r, 300));
        if (posts.some(x => /connect\/merge$/.test(x[0])) || await token() !== EMAIL_USER.id_token)
          failures.push(`connect telegram @${width}: "Not now" changed something`);

        preview.problems = ["You're on 'Sunday' with both accounts. Vote OUT with one of them first."];
        if (await toReview()) {
          if (await click("#acct-merge-btn")) failures.push(`connect telegram @${width}: merge offered with a problem open`);
          preview.problems = [];
          await click('[data-on-click="acctRecheck"]');
          if (await until(() => !!document.getElementById("acct-merge-btn"), "Check again did not offer the merge")) {
            await click("#acct-merge-btn");
            await until(() => localStorage.getItem("rc_identity_token") === "168415137.9999999999.tg", "not signed in as the merged account");
            const sent = posts.filter(x => /connect\/merge$/.test(x[0]));
            if (sent.length !== 1 || sent[0][1] !== EMAIL_USER.id_token || !sent[0][2].includes(TG.approval))
              failures.push(`connect telegram @${width}: merge was not posted once with the email sign-in and Telegram's approval`);
          }
        }
        preview.problems = [];
      }
      if (errs.length) failures.push(`connect telegram @${width}: JS error — ${errs[0]}`);
      await page.evaluate(() => localStorage.clear());
      await page.close();
    }
    extra.forEach(r => ROUTES.splice(ROUTES.indexOf(r), 1));
    console.log("  connect telegram: panel over the page, both accounts shown, Not now, problem, merge, 320 + 1280px");
  }

  // Membership card for someone without Telegram who isn't in the group yet:
  // "Ask to join" → waiting; once a member, the card goes and the menu
  // offers "Leave this group". Fits 320px.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 700 });
    await page.setRequestInterception(true);
    let ms = { member: false, can_join: true, needs_approval: true, pending: false, denied: false };
    const posts = [];
    page.on("request", req => {
      const u = req.url();
      if (/\/admin-status/.test(u)) return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ is_admin: false }) });
      if (/\/membership$/.test(u)) return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(ms) });
      if (/\/join$/.test(u) && req.method() === "POST") {
        posts.push(u); ms = { ...ms, pending: true, can_join: true };
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ joined: false, pending: true }) });
      }
      return u.startsWith(BASE) ? req.continue() : req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(u => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", String(u.user_id));
      localStorage.setItem("rc_verified_tg_name", u.name);
      localStorage.setItem("rc_identity_token", u.id_token);
    }, EMAIL_USER);
    await page.reload({ waitUntil: "load" });
    await new Promise(r => setTimeout(r, 700));
    let c = await page.evaluate(() => {
      const el = document.getElementById("membership-card");
      return { shown: el && !el.classList.contains("hidden"), text: el ? el.innerText : "",
               wide: document.documentElement.scrollWidth > window.innerWidth };
    });
    if (!c.shown) failures.push("membership: card not shown to a non-member without Telegram");
    if (!/Ask to join/.test(c.text)) failures.push(`membership: no "Ask to join" — "${c.text.slice(0, 80)}"`);
    if (c.wide) failures.push("membership: card overflows a 320px screen");
    await page.evaluate(() => document.querySelector('#membership-card [data-on-click="joinThisGroup"]').click());
    await new Promise(r => setTimeout(r, 500));
    c = await page.evaluate(() => document.getElementById("membership-card").innerText);
    if (!posts.length) failures.push("membership: Ask to join did not POST /join");
    if (!/Waiting for an admin/.test(c)) failures.push(`membership: not shown as waiting after asking — "${c.slice(0, 80)}"`);
    ms = { member: true, can_join: false, can_leave: true };
    await page.reload({ waitUntil: "load" });
    await new Promise(r => setTimeout(r, 700));
    c = await page.evaluate(() => {
      document.getElementById("acct-btn").click();
      return { hidden: document.getElementById("membership-card").classList.contains("hidden"),
               leave: !!document.querySelector('#acct-menu [data-on-click="closeAcctMenu leaveThisGroup"]') };
    });
    if (!c.hidden) failures.push("membership: card still shown to a member");
    if (!c.leave) failures.push("membership: member without Telegram has no 'Leave this group' in the menu");
    if (errs.length) failures.push(`membership: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log("  membership: ask to join → waiting, member gets Leave this group, 320px");
    await page.close();
  }

  // Lineup: the two teams on a pitch (services/lineup.py). At 320px the pitch
  // fits, every spot sits inside it, a drag from Subs onto an empty spot and
  // a tap-then-tap both send lineup_place, and nothing overflows.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 1000 });
    await page.setRequestInterception(true);
    const slots = (form, team, names) => {
      const lines = [1].concat(form.split("-").map(Number));
      const roles = lines.length === 4 ? ["GK", "DEF", "MID", "FWD"] : ["GK", "DEF", "FWD"];
      const out = []; let k = 0;
      lines.forEach((n, li) => { for (let i = 0; i < n; i++) {
        const name = names[k++] || null;
        out.push({ pos: `${li}:${i}`, role: roles[li], key: name ? `u${team}${k}` : null, name });
      } });
      return out;
    };
    const lineup = {
      available: true, sport: "football", side: 7, side_auto: true, options: ["2-3-1", "3-2-1", "2-2-2"],
      locked: false, placed: 13, text: "⚽ Lineup — Lineup Game · 7-a-side",
      teams: [
        { no: 1, label: "A", emoji: "🔴", formation: "2-3-1",
          slots: slots("2-3-1", 1, ["Ravi", "Priya", "Sam", "Amit", "Kiran", "Leo"]),   // FWD empty
          subs: [{ key: "pdev", name: "Dev" }] },
        { no: 2, label: "B", emoji: "🔵", formation: "3-2-1",
          slots: slots("3-2-1", 2, ["Arjun", "Zaid", "Neha", "Omar", "Tanvi", "Vikram", "Joel Fernandes-Long"]),
          subs: [] },
      ],
    };
    const teams = { formed: true, count: 2, locked: false, locked_by: null, players_in: 14,
                    teams: [{ no: 1, label: "A", emoji: "🔴", players: [] }, { no: 2, label: "B", emoji: "🔵", players: [] }],
                    lineup };
    const group = { group_name: "Test FC", bot_username: "TestBot", teams_enabled: true, sport: "football",
                    rollcalls: [{ num: 1, id: 7, rollcall_id: 7, title: "Lineup Game", status: "open",
                                  in: [], out: [], maybe: [], waiting: [], teams }] };
    const posts = [];
    page.on("request", req => {
      const u = req.url();
      if (/\/api\/v1\/web\/group\/testtoken123$/.test(u.split("?")[0]))
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(group) });
      if (/\/teams$/.test(u) && req.method() === "POST") {
        posts.push(JSON.parse(req.postData() || "{}"));
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ ...teams, message: "" }) });
      }
      if (/\/admin-status/.test(u)) return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ is_admin: false }) });
      return u.startsWith(BASE) ? req.continue() : req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(u => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", String(u.user_id));
      localStorage.setItem("rc_verified_tg_name", u.name);
      localStorage.setItem("rc_identity_token", u.id_token);
    }, EMAIL_USER);
    await page.reload({ waitUntil: "load" });
    await new Promise(r => setTimeout(r, 800));
    const g = await page.evaluate(() => {
      const card = document.getElementById("teams-card");
      const pitch = card && card.querySelector(".lu-pitch");
      if (!pitch) return { pitch: false };
      const pr = pitch.getBoundingClientRect();
      const discs = [...pitch.querySelectorAll(".lu-disc")].map(d => d.getBoundingClientRect());
      const inside = discs.every(r => r.left >= pr.left - 1 && r.right <= pr.right + 1 && r.top >= pr.top - 1 && r.bottom <= pr.bottom + 1);
      let overlap = 0;
      for (let i = 0; i < discs.length; i++) for (let j = i + 1; j < discs.length; j++) {
        const a = discs[i], b = discs[j];
        if (a.left < b.right - 2 && b.left < a.right - 2 && a.top < b.bottom - 2 && b.top < a.bottom - 2) overlap++;
      }
      const labels = [...pitch.querySelectorAll(".lu-nm")].map(n => n.getBoundingClientRect());
      let covers = 0;
      for (const l of labels) for (const d of discs)
        if (l.left < d.right - 2 && d.left < l.right - 2 && l.top < d.bottom - 2 && d.top < l.bottom - 2) covers++;
      overlap += covers;
      return { pitch: true, spots: discs.length, inside, overlap, w: pr.width,
               wide: document.documentElement.scrollWidth > window.innerWidth,
               formSelects: card.querySelectorAll(".lu-form select").length,
               copy: !!card.querySelector('[data-on-click="lineupCopy"]') };
    });
    if (!g.pitch) failures.push("lineup: no pitch drawn for a group with a sport and 2 teams");
    else {
      if (g.spots !== 14) failures.push(`lineup: expected 14 spots on the pitch, got ${g.spots}`);
      if (!g.inside) failures.push("lineup: a spot is drawn outside the pitch at 320px");
      if (g.overlap) failures.push(`lineup: ${g.overlap} spot/name overlap(s) at 320px`);
      if (g.wide) failures.push("lineup: the card overflows a 320px screen");
      if (g.formSelects !== 2) failures.push("lineup: each team should have its own formation picker");
      if (!g.copy) failures.push("lineup: no Copy text button");
    }
    // Drag Dev (a sub) onto Team A's empty forward spot.
    await page.evaluate(() => document.querySelector("#teams-card .lu-pitch").scrollIntoView({ block: "start" }));
    await new Promise(r => setTimeout(r, 200));
    const box = async sel => page.evaluate(s => { const r = document.querySelector(s).getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; }, sel);
    if (g.pitch) {
      const from = await box('.lu-chip[data-lu-key="pdev"]');
      const to = await box('.lu-slot[data-lu-team="1"][data-lu-pos="3:0"] .lu-disc');
      await page.mouse.move(from.x, from.y); await page.mouse.down();
      await page.mouse.move(from.x + 10, from.y - 10, { steps: 3 });
      await page.mouse.move(to.x, to.y, { steps: 8 }); await page.mouse.up();
      await new Promise(r => setTimeout(r, 400));
      const drop = posts.find(p => p.action === "lineup_place");
      if (!drop || drop.who_key !== "pdev" || drop.team_no !== 1 || drop.position !== "3:0")
        failures.push(`lineup: dragging a sub onto an empty spot sent ${JSON.stringify(drop)}`);
      // Tap a player, then a spot on the other team.
      posts.length = 0;
      await page.evaluate(() => document.querySelector('.lu-slot[data-lu-key="u11"]').click());
      await page.evaluate(() => document.querySelector('.lu-slot[data-lu-team="2"][data-lu-pos="1:0"]').click());
      await new Promise(r => setTimeout(r, 400));
      const tap = posts.find(p => p.action === "lineup_place");
      if (!tap || tap.who_key !== "u11" || tap.team_no !== 2 || tap.position !== "1:0")
        failures.push(`lineup: tap-then-tap sent ${JSON.stringify(tap)}`);
    }
    if (errs.length) failures.push(`lineup: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log(`  lineup: 14 spots inside a ${Math.round(g.w || 0)}px pitch, no overlaps, drag + tap place, 320px`);
    await page.close();

    // The 30s background sync must hold off while someone is working on the
    // teams — it redrew the lists above the card and moved it under a finger.
    // The page's 30s timer is shortened to 1s here; nothing else changes.
    const p2 = await browser.newPage();
    await p2.setViewport({ width: 320, height: 1000 });
    await p2.evaluateOnNewDocument(() => {
      const st = window.setTimeout;
      window.setTimeout = (fn, ms, ...a) => st(fn, ms === 30000 ? 1000 : ms, ...a);
    });
    await p2.setRequestInterception(true);
    let groupGets = 0;
    p2.on("request", req => {
      const u = req.url();
      if (/\/api\/v1\/web\/group\/testtoken123$/.test(u.split("?")[0])) {
        groupGets++;
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(group) });
      }
      if (/\/admin-status/.test(u)) return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ is_admin: false }) });
      return u.startsWith(BASE) ? req.continue() : req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    const errs2 = [];
    p2.on("pageerror", e => errs2.push(String(e.message)));
    await p2.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await p2.evaluate(u => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", String(u.user_id));
      localStorage.setItem("rc_verified_tg_name", u.name);
      localStorage.setItem("rc_identity_token", u.id_token);
    }, EMAIL_USER);
    await p2.reload({ waitUntil: "load" });
    await new Promise(r => setTimeout(r, 2600));
    const idleGets = groupGets;
    if (idleGets < 2) failures.push(`teams quiet: the background sync never ran on an idle page (${idleGets} loads)`);
    const pt = await p2.evaluate(() => { const el = document.querySelector("#teams-card .lu-pitch"); el.scrollIntoView({ block: "center" }); const r = el.getBoundingClientRect();
      return { x: r.left + 4, y: r.top + 4 }; });
    // A finger scrolling past the card (pointerdown, no click) must not pause it,
    // nor an empty text field left focused.
    await p2.evaluate(p => {
      const el = document.elementFromPoint(p.x, p.y);
      el.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
      el.dispatchEvent(new PointerEvent("pointercancel", { bubbles: true }));
      const f = document.createElement("input"); f.type = "text"; f.id = "quiet-probe";
      document.body.appendChild(f); f.focus();
    }, pt);
    const scrollFrom = groupGets;
    await new Promise(r => setTimeout(r, 2600));
    if (groupGets - scrollFrom < 1) failures.push("teams quiet: a scroll over the card or an empty focused field paused the sync");
    await p2.evaluate(() => { const f = document.getElementById("quiet-probe"); f.blur(); f.remove(); });
    // A menu left focused after its pick (a desktop mouse leaves focus on it)
    // must not stop the sync for as long as the tab is open.
    await p2.evaluate(() => {
      const sel = document.createElement("select"); sel.id = "quiet-sel";
      sel.innerHTML = "<option>a</option><option>b</option>";
      document.body.appendChild(sel); sel.focus();
    });
    const selFrom = groupGets;
    await new Promise(r => setTimeout(r, 2600));
    if (groupGets - selFrom < 1) failures.push("teams quiet: a menu left focused paused the sync");
    await p2.evaluate(() => { const f = document.getElementById("quiet-sel"); f.blur(); f.remove(); });
    // Someone clearing a field to retype it: empty, but being typed in — hold off.
    await p2.evaluate(() => {
      const f = document.createElement("input"); f.type = "text"; f.id = "quiet-typing";
      document.body.appendChild(f); f.focus();
      f.dispatchEvent(new KeyboardEvent("keydown", { key: "Backspace", bubbles: true }));
      f.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const typeFrom = groupGets;
    await new Promise(r => setTimeout(r, 2600));
    if (groupGets !== typeFrom) failures.push(`teams quiet: the page re-synced ${groupGets - typeFrom}× under a field being retyped (empty)`);
    await p2.evaluate(() => { const f = document.getElementById("quiet-typing"); f.blur(); f.remove(); });
    await p2.mouse.click(pt.x, pt.y);   // a tap on the teams card, nothing more
    const before = groupGets;
    await new Promise(r => setTimeout(r, 3000));
    if (groupGets !== before) failures.push(`teams quiet: the page re-synced ${groupGets - before}× while the teams were being edited`);
    if (errs2.length) failures.push(`teams quiet: JS error — ${errs2[0]}`);
    await p2.evaluate(() => localStorage.clear());
    console.log(`  teams quiet: background sync runs when idle (${idleGets}), holds off after a tap on the teams card`);
    await p2.close();
  }

  // ── Dues admin (2026-12-15) ───────────────────────────────────────────────
  // The settle card names a game by id (never "the open rollcall"), asks for
  // a missing ground cost, and each balance row has its own actions. Checked
  // at 320px with real requests captured, so a regression to the old
  // "close whatever is first" call shows up here, not in a group's ledger.
  {
    const p = await browser.newPage();
    await p.setViewport({ width: 320, height: 800, isMobile: true, hasTouch: true });
    await p.setRequestInterception(true);
    const posts = [];
    let fee = 0, col = null, paid = false, cupi = null, settled = false, penalties = [], came = [];
    const json = (req, body) => req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    // Paise, as production counts; a cost that doesn't divide evenly.
    const game = sub => { const net = fee - sub, per = Math.ceil(net / 18); return {
      rollcall_id: 41, title: "Sunday Turf", ground_cost: fee, needs_fee: !fee,
      in_count: 18, subsidy: sub, max_subsidy: 50000, per_head: per, remainder: per * 18 - net,
      fund_balance: 50000, collector_uid: col, collector_name: col ? "Priya Ramaswamy-Krishnan" : null, collector_paid_ground: paid,
      collector_upi: cupi, pay_to: { game: cupi || "group@upi", fund: "fund@ybl", own: !!cupi }, review_open: true,
      players: [{ user_id: 1, member_name: "Amit" }, { user_id: 2, member_name: "Priya Ramaswamy-Krishnan" },
                { user_id: null, member_name: "Ravi K" }, { user_id: 4, member_name: "Sam" },
                ...["Karan", "Neha", "Rohit", "Vikram", "Anil", "Shiva", "Mohan", "Suresh", "Deepak", "Arjun", "Kunal", "Nikhil", "Farhan", "Zubin"].map((n, i) => ({ user_id: 20 + i, member_name: n })), ...came],
      penalties, others: [{ user_id: 9, member_name: "Zed", guest: false }],
      tiers: [{ name: "late15", amount: 5000, is_ditch: false, late: true }, { name: "ditch", amount: 10000, is_ditch: true, late: false }],
    }; };
    p.on("request", req => {
      const u = req.url().split("?")[0];
      if (!req.url().startsWith(BASE)) return req.respond({ status: 200, contentType: "text/plain", body: "" });
      if (req.method() !== "GET" && /\/dues\//.test(u)) {
        posts.push({ path: u.replace(/.*\/dues/, ""), body: JSON.parse(req.postData() || "{}") });
        const b = posts[posts.length - 1].body;
        if (/\/game\/41\/fee$/.test(u)) fee = Math.round(parseFloat(b.fee) * 100);
        if (/\/game\/41\/collector$/.test(u)) { col = b.user_id; paid = b.paid_ground; if (b.upi != null) cupi = b.upi; }
        if (/\/close-game$/.test(u)) settled = true;
        if (/\/game\/41\/penalties$/.test(u)) for (const x of b.people) {
          penalties = penalties.filter(y => y.user_id !== x.user_id);
          if (x.tier_name) penalties.push({ user_id: x.user_id, member_name: { 9: "Zed", 2: "Priya Ramaswamy-Krishnan", 4: "Sam" }[x.user_id], tier: x.tier_name, amount: x.tier_name === "ditch" ? 10000 : 5000 });
        }
        if (/\/game\/41\/player$/.test(u)) { came.push({ user_id: null, member_name: b.new_name, came: `p${b.new_name.toLowerCase()}` }); return json(req, { name: b.new_name, in_count: 19 }); }
        if (/\/game\/41\/player\/remove$/.test(u)) { came = came.filter(x => x.came !== b.key); return json(req, { name: "Raju", in_count: 18 }); }
        if (/\/import$/.test(u)) return json(req, { count: 1, total: 30000, check: "abc123", to_line: "Everyone here pays Sanat: sanat@okaxis", entries: [{ member_name: "Zara", label: "Zara", amount: 30000, reason: "June", is_new_name: true, similar: "Zora", line: "Zara: owes ₹300" }] });
        return json(req, { ok: true });
      }
      if (/\/web\/group\/testtoken123$/.test(u)) return json(req, { ...GROUP, dues_enabled: true, currency: { code: "INR", symbol: "₹", decimals: 2 } });
      if (/\/dues\/my$/.test(u)) return json(req, { balance: 22143, entries: [{ entry_type: "share", amount: 17143, member_name: "Amit" }, { entry_type: "penalty", amount: 5000, member_name: "Amit" }],
        upi_vpa: "coll@okaxis", collector_name: "Priya", game_title: "Last Sunday", treasury_upi: "fund@ybl",
        payees: [{ amount: 17143, upi: "coll@okaxis", receiver_uid: 2, receiver_name: "Priya", parts: [{ rollcall_id: 37, label: "Last Sunday", amount: 17143 }] },
                 { amount: 5000, upi: "fund@ybl", receiver_uid: null, receiver_name: null, to: "Treasury Fund Balance (fines)", parts: [{ rollcall_id: null, label: "Penalties", amount: 5000 }] }],
        games: [{ rollcall_id: 37, on: "Last Sunday on 30 Aug", share: 10000, fines: 5000, amount: 15000,
                  payees: [{ amount: 10000, upi: "coll@okaxis", receiver_uid: 2, receiver_name: "Priya" }, { amount: 5000, upi: "fund@ybl", receiver_uid: null, receiver_name: null, to: "Treasury Fund Balance (fines)" }] },
                { rollcall_id: 21, on: "Wednesday Evening Badminton Doubles on 12 Aug", share: 7143, fines: 0, amount: 7143,
                  payees: [{ amount: 7143, upi: "old@okaxis", receiver_uid: null, receiver_name: null, to: "the group" }] }],
        dues_self_paid_mode: "auto" });
      if (/\/dues\/fund$/.test(u)) return json(req, { fund_balance: 50000 });
      if (/\/dues\/settings$/.test(u)) return json(req, { upi_vpa: "group@upi", treasury_upi: "fund@ybl", weekly_nudge: true, dues_record: true, dues_record_email: false, dues_round_step: 1, dues_self_paid_mode: "auto", currency: { code: "INR", symbol: "₹", decimals: 2 } });
      if (/\/dues\/summary$/.test(u)) return json(req, { fund_balance: 50000, balances: [
        { member_name: "Amit", balance: 22143, user_id: 1 }, { member_name: "Ravi K", balance: 15000, user_id: null },
        { member_name: "Sam", balance: -5000, user_id: 4, why: "paid ₹300 when ₹250 was owed, 27 Dec" }], games: [
        { rollcall_id: 37, on: "Last Sunday on 30 Aug", amount: 27143, people: [
          { name: "Ravi K", member_name: "Ravi K", user_id: null, share: 10000, fines: 2000, amount: 12000 }, { name: "Amit", member_name: "Amit", user_id: 1, share: 10143, fines: 5000, amount: 15143 }] },
        { rollcall_id: 21, on: "Wednesday Evening Badminton Doubles on 12 Aug", amount: 10000, people: [
          { name: "Amit", member_name: "Amit", user_id: 1, share: 7000, fines: 0, amount: 7000 }, { name: "Ravi K", member_name: "Ravi K", user_id: null, share: 3000, fines: 0, amount: 3000, to: [{ amount: 3000, receiver_uid: 2, receiver_name: "Priya" }] }] }] });
      if (/\/dues\/unsettled$/.test(u)) return json(req, { games: settled ? [] : [{ rollcall_id: 41, title: "Sunday Turf", ended_at: "2030-09-06 14:00" },
                                                                   { rollcall_id: 39, title: "Wednesday", ended_at: "2030-09-03 21:00" }] });
      if (/\/dues\/closures$/.test(u)) return json(req, { closures: [{ rollcall_id: 37, title: "Last Sunday", per_head: 25000, in_count: 12, closed_at: "2030-08-30 15:00" }] });
      if (/\/dues\/game\/41$/.test(u)) return json(req, game(+(new URL(req.url()).searchParams.get("subsidy") || 0)));
      if (/\/dues\/tiers$/.test(u)) return json(req, { tiers: [{ name: "late15", amount: 7500, late_minutes_threshold: 15, description: "15 to 30 minutes late" }, { name: "ditch", amount: 20000, is_ditch: true }] });
      if (/\/dues\/fund\/history$/.test(u)) return json(req, { total: 1, last_month: "🏦 Treasury Fund Balance — August 2030\n\nStart of month: ₹0\n\n⬆️ Money in: ₹350\n  • Fines (3): ₹350\n\n⬇️ Money out: ₹200\n  • Shuttlecocks: ₹200\n\n💰 End of month: ₹150", transactions: [{ txn_type: "expense", amount: -12000, description: "Shuttles", created_at: "2030-09-01" }] });
      if (/\/dues\/game\/37\/addable$/.test(u)) return json(req, { per_head: 25000, people: [{ user_id: 9, member_name: "Zed", label: "Zed" }] });
      if (/\/dues\/new-season$/.test(u)) return json(req, { members: 3, owed_total: 37143, credit_total: 5000, fund_balance: 50000 });
      if (/\/dues\/qr-token$/.test(u)) return json(req, { token: "t" });
      if (/\/dues\/payees$/.test(u)) return json(req, { payees: [
        { amount: 17143, upi: "coll@okaxis", receiver_uid: 2, receiver_name: "Priya", parts: [] }, { amount: 5000, upi: "fund@ybl", receiver_uid: null, receiver_name: null, parts: [] }] });
      req.continue();
    });
    const errs = [];
    p.on("pageerror", e => errs.push(String(e.message)));
    await p.evaluateOnNewDocument(() => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", "168415137");
      localStorage.setItem("rc_verified_tg_name", "Amit");
      localStorage.setItem("rc_identity_token", "168415137.9999999999.deadbeef");
    });
    await p.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    const ready = await p.waitForFunction(() => document.querySelector("#dues-todo-body .btn-primary")
      && document.querySelector("#dues-balances-body .dues-more-btn"), { timeout: 8000 }).then(() => true, () => false);
    if (!ready) {
      failures.push("dues: settle card or balances never rendered");
    } else {
      const wait = ms => new Promise(r => setTimeout(r, ms));
      const shot = n => process.env.DUES_SHOTS ? p.screenshot({ path: `${process.env.DUES_SHOTS}/${n}.png`, fullPage: true }) : null;
      // 320 itself: innerWidth grows with an overflowing page on a phone.
      const over = () => p.evaluate(() => Math.max(document.documentElement.scrollWidth - 320,
        ...[...document.querySelectorAll("#dues-balances-body")].map(e => e.scrollWidth - e.clientWidth)));
      const click = async (sel, re) => { const ok = await p.evaluate((s, r) => { const b = [...document.querySelectorAll(s)].find(x => x.offsetParent && new RegExp(r).test(x.textContent)); b?.click(); return !!b; }, sel, re.source);
        if (!ok) failures.push(`dues: no visible "${re.source}" button in ${sel}`); await wait(450); };
      // Same bar as web_device_matrix.js (whose fixtures keep dues off):
      // controls ≥ 40px, fields ≥ 16px text (iOS zooms on smaller).
      const fits = async (what, scope = "#view-dues") => {
        const bad = await p.evaluate(sc => { const out = [];
          for (const el of document.querySelectorAll(`${sc} button, ${sc} a.dues-upi-btn, ${sc} select, ${sc} input:not([type=checkbox])`)) {
            const r = el.getBoundingClientRect();
            if (el.offsetParent === null || !r.width || el.classList.contains("dues-hdr-toggle")) continue;
            if (Math.min(r.width, r.height) < 40) out.push(`${el.id || el.className || el.textContent} ${Math.round(r.width)}x${Math.round(r.height)}`);
            if (/INPUT|SELECT/.test(el.tagName) && parseFloat(getComputedStyle(el).fontSize) < 16) out.push(`${el.id} zooms`);
          } return out; }, scope);
        if (bad.length) failures.push(`dues ${what}: small tap targets / zooming fields — ${bad.slice(0, 4).join(", ")}`);
        const o = await over(); if (o > 1) failures.push(`dues ${what}: overflows by ${o}px at 320`);
      };
      await p.evaluate(() => window.showView("dues")); await wait(200);
      const s1 = await p.evaluate(() => ({
        why: document.querySelector(".dues-why")?.innerText.replace(/\s+/g, " "),
        pay: [...document.querySelectorAll("#dues-pay-row .dues-upi-btn")].map(a => a.innerText + (/pa=([^&]+)&am=([\d.]+)/.exec(a.href)?.slice(1).join() || "")).join("|"),
        ledgerShut: document.getElementById("dues-ledger-body").classList.contains("hidden"),
        todo: document.getElementById("dues-todo-body").innerText.replace(/\s+/g, " "),
        panes: [...document.querySelectorAll(".dues-pane")].filter(x => x.offsetParent).length }));
      if (!/Game fees ₹171.43 Penalties ₹50/.test(s1.why)) failures.push(`dues: why I owe reads "${s1.why}"`);
      if (s1.pay !== "💳 Pay ₹171.43 to Priyacoll%40okaxis,171.43|💳 Pay ₹50 to Treasury Fund Balance (fines)fund%40ybl,50") failures.push(`dues: pay buttons — ${s1.pay}`);
      // One game: its own amount, address, QR and "I've paid"; then all again.
      const pick = id => p.evaluate(id => {
        document.querySelector(`.dues-game-tab[data-game="${id}"]`).click();
        return { pay: [...document.querySelectorAll("#dues-pay-row .dues-upi-btn")].map(a => /pa=([^&]+)&am=([\d.]+)/.exec(a.href)?.slice(1).join()).join("|"),
                 qr: [...document.querySelectorAll(".dues-qr-img")].map(i => i.dataset.game || "").join(),
                 paid: document.getElementById("self-paid-btn").innerText, focus: document.activeElement.dataset.game };
      }, id);
      const old = await pick("21");
      if (old.pay !== "old%40okaxis,71.43" || old.qr !== "21" || !/₹71.43 for this game/.test(old.paid) || old.focus !== "21") failures.push(`dues: an older game reads ${JSON.stringify(old)}`);
      await fits("one game");
      const all = await pick("");
      if (all.pay !== "coll%40okaxis,171.43|fund%40ybl,50" || all.qr !== "," || /this game/.test(all.paid)) failures.push(`dues: back to all games reads ${JSON.stringify(all)}`);
      if (!s1.ledgerShut) failures.push("dues: the ledger is open before it's asked for");
      if (!/Sunday Turf.*Wednesday.*2 people, ₹371.43.*Amit.*Ravi K/.test(s1.todo) || !/In credit: Sam ₹50/.test(s1.todo)) failures.push(`dues: To do reads "${s1.todo}"`);
      if (s1.panes !== 1) failures.push(`dues: ${s1.panes} admin parts on screen, expected 1`);
      await p.evaluate(() => window.toggleDuesLedger());
      if (!/Manage dues · 2 to settle/.test(await p.evaluate(() => document.getElementById("dues-jump").offsetParent ? document.getElementById("dues-jump").innerText : ""))) failures.push("dues: an admin who owes has no way past their own card");
      await fits("to do"); await shot("1-todo");
      await p.evaluate(() => window.toggleDuesLedger());

      // Someone in credit: said in words, with why (owner: "₹150 cr" told nobody anything).
      const cr = await p.evaluate(() => [...document.querySelectorAll("#dues-balances-body tr")].map(r => r.textContent).find(t => /Sam/.test(t)) || "");
      if (!/₹50 in credit/.test(cr) || !/paid ₹300 when ₹250 was owed/.test(cr)) failures.push(`dues: a credit reads "${cr}"`);
      // More than they owe is stopped once, and nothing is sent.
      const before = posts.filter(x => x.path === "/mark-paid").length;
      await p.evaluate(() => document.querySelector("#dues-todo-body .dues-todo-paid").click());
      await p.waitForFunction(() => document.getElementById("dm-choice")?.offsetParent, { timeout: 4000 }).catch(() => {});
      await p.evaluate(() => { document.getElementById("dm-input").value = "9999"; document.getElementById("dm-confirm-btn").click(); }); await wait(300);
      const warn = await p.evaluate(() => document.body.innerText);
      if (!/more than .* owes/.test(warn) || posts.filter(x => x.path === "/mark-paid").length !== before) failures.push("dues: paying more than owed wasn't stopped");
      await p.evaluate(() => document.getElementById("dues-confirm-modal").classList.add("hidden")); await wait(200);

      // Mark paid asks who got the money and sends the answer.
      await p.evaluate(() => document.querySelector("#dues-todo-body .dues-todo-paid").click());
      await p.waitForFunction(() => document.getElementById("dm-choice")?.offsetParent, { timeout: 4000 }).catch(() => {});
      const who = await p.evaluate(() => { const s = document.getElementById("dm-choice");
        if (!s || !s.offsetParent) return null;
        const r = s.getBoundingClientRect(), v = [...s.options].map(o => o.value).join(); s.value = "2";
        const small = r.height < 40 || parseFloat(getComputedStyle(s).fontSize) < 16;
        document.getElementById("dm-confirm-btn").click(); return { v, small, over: document.documentElement.scrollWidth - innerWidth }; });
      await new Promise(r => setTimeout(r, 600));
      const mp = posts.find(x => x.path === "/mark-paid");
      if (!who || who.v !== ",2,fund" || who.small || who.over > 1 || mp?.body.receiver !== 2) failures.push(`dues: "Who received it?" ${JSON.stringify(who)} sent ${JSON.stringify(mp)}`);

      // By game: the same total, one game's own amount, and it stays picked.
      await click("#dues-owe-by button", /By game/);
      const list = () => p.evaluate(() => document.getElementById("dues-todo-body").innerText.replace(/\s+/g, " "));
      await p.evaluate(() => [...document.querySelectorAll(".dues-owe-game")][1].querySelector("summary").click()); await wait(200);
      const bg = await list();
      if (!/2 people, ₹371.43.*Last Sunday on 30 Aug ₹271.43 · 2 people.*Ravi K ₹120 Game ₹100 \+ penalty ₹20.*Doubles on 12 Aug ₹100 · 2 people Amit ₹70/.test(bg)) failures.push(`dues: by game reads "${bg}"`);
      await fits("by game"); await shot("1b-by-game");
      await p.evaluate(() => window.reloadDues()); await wait(700);
      if (await list() !== bg) failures.push(`dues: a redraw folded the list by game — "${await list()}"`);
      const nPaid = posts.filter(x => x.path === "/mark-paid").length;
      await p.evaluate(() => document.querySelectorAll(".dues-game-paid")[3].click()); await wait(500);
      const ask = await p.evaluate(() => { document.getElementById("dm-choice").value = ""; const i = document.getElementById("dm-input"), was = [document.getElementById("dm-sub").innerText, i.value].join("|"); i.value = "31"; document.getElementById("dm-confirm-btn").click(); return was; }); await wait(300);
      const over1 = posts.filter(x => x.path === "/mark-paid").length;
      await p.evaluate(() => { document.getElementById("dm-input").value = "30"; document.getElementById("dm-confirm-btn").click(); }); await wait(700);
      const one = posts.filter(x => x.path === "/mark-paid").slice(nPaid).map(x => x.body);
      if (!/Doubles on 12 Aug.*\|30$/.test(ask) || over1 !== nPaid || one.length !== 1 || one[0].proxy_name !== "Ravi K" || one[0].game !== 21 || one[0].shown !== 3000 || one[0].amount !== 3000 || one[0].allow_extra)
        failures.push(`dues: one game's payment asked "${ask}" and sent ${JSON.stringify(one)}`);

      // Settle, step by step.
      await click("#dues-todo-body button", /Settle/);
      const step = () => p.evaluate(() => document.querySelector("#dues-close-body .dues-steps [aria-current]")?.innerText.replace(/\s+/g, " "));
      const text = () => p.evaluate(() => document.getElementById("dues-close-body").innerText.replace(/\s+/g, " "));
      const s2 = { step: await step(), text: await text(), games: await p.evaluate(() => document.querySelectorAll("#settle-game option").length) };
      if (s2.step !== "1 Players" || s2.games !== 2 || !/Amit.*Ravi K/.test(s2.text)) failures.push(`dues: settle opens at ${JSON.stringify(s2)}`);
      await fits("players"); await shot("2-players");
      if (!/no-show review/.test(await text())) failures.push("dues: open no-show review not mentioned with the penalties");
      // Everyone once, small enough for 18; pick a penalty, tap names, one save.
      const pen = (sel, re) => click(`#dues-close-body ${sel}`, re);
      const pressed = () => p.evaluate(() => [...document.querySelectorAll(".dues-chip[aria-pressed=true]")].map(b => b.innerText.replace(/\s+/g, " ")).join("|"));
      const box = await p.evaluate(() => ({ n: document.querySelectorAll(".dues-chip").length, h: document.querySelector(".dues-chips").offsetHeight }));
      if (box.n !== 18 || box.h > 420) failures.push(`dues: 18 names take ${box.h}px (${box.n} shown)`);
      await pen(".dues-chip", /Priya/);
      await pen(".dues-tier", /ditch/); await pen(".dues-chip", /Sam/); await pen(".dues-chip", /Karan/); await pen(".dues-chip", /Karan/);
      await p.evaluate(() => { const s = document.getElementById("pen-add"); s.value = "0"; s.dispatchEvent(new Event("change", { bubbles: true })); }); await wait(200);
      if (await pressed() !== "Priya Ramaswamy-Krishnan ₹50|Sam ₹100|Zed ➕ ₹100") failures.push(`dues: marked players read "${await pressed()}"`);
      if (posts.some(x => /penalt/.test(x.path))) failures.push("dues: a penalty was charged before Next");
      await p.evaluate(() => window.reloadDues()); await wait(600);
      if (!/^Priya.*Sam.*Zed/.test(await pressed())) failures.push("dues: a redraw lost the marked players");
      await fits("penalties"); await shot("3-penalties");
      // Someone who played without voting: added by name, taken off again, ticks kept.
      await p.evaluate(() => { const s = document.getElementById("played-add"); s.value = "new"; s.dispatchEvent(new Event("change", { bubbles: true })); }); await wait(300);
      await p.type("#dm-input", "Raju"); await fits("new player", "#dues-confirm-modal"); await shot("3a-new-player");
      await p.evaluate(() => document.getElementById("dm-confirm-btn").click()); await wait(500);
      const cameNow = await text();
      if (!/Raju played too/.test(cameNow) || !/Sam ₹100/.test(await pressed())) failures.push(`dues: after adding a player the page reads "${cameNow}"`);
      await fits("player added"); await shot("3b-player-added");
      await click("#dues-close-body .dues-chip", /played too/);
      const took = posts.filter(x => /\/player/.test(x.path)).map(x => `${x.path}:${x.body.new_name || x.body.key}`).join();
      if (took !== "/game/41/player:Raju,/game/41/player/remove:praju" || /Raju/.test(await text())) failures.push(`dues: adding and taking off a player sent ${took}`);
      await click("#settle-next", /cost/);
      const sentPen = posts.filter(x => x.path === "/game/41/penalties");
      if (sentPen.length !== 1 || JSON.stringify(sentPen[0].body.people) !== '[{"user_id":2,"tier_name":"late15"},{"user_id":4,"tier_name":"ditch"},{"user_id":9,"tier_name":"ditch"}]')
        failures.push(`dues: saving penalties sent ${JSON.stringify(sentPen)}`);
      // Changed my mind about two of them.
      await click(".dues-nav button", /Back/); await pen(".dues-tier", /late15/); await pen(".dues-chip", /Priya/); await pen(".dues-chip", /Zed/);
      await click("#settle-next", /cost/);
      const colOpts = await p.evaluate(() => document.querySelectorAll("#settle-collector option").length);
      const off = posts.filter(x => x.path === "/game/41/penalties")[1];
      if (JSON.stringify(off?.body.people) !== '[{"user_id":2,"tier_name":null},{"user_id":9,"tier_name":"late15"}]') failures.push(`dues: changing penalties sent ${JSON.stringify(off)}`);
      if (colOpts !== 18) failures.push(`dues: collector picker has ${colOpts} options, expected nobody + 17 members (guests can't collect)`);
      await click("#settle-next", /check/);                                    // no cost yet: stays
      if (!/Cost/.test(await step())) failures.push("dues: went to Check without a ground cost");
      await p.type("#settle-fee", "1200.10"); await p.type("#close-subsidy", "200");
      await p.evaluate(() => { const c = document.getElementById("settle-collector"); c.value = "2"; c.dispatchEvent(new Event("change", { bubbles: true })); document.getElementById("settle-col-paid").click(); });
      await p.type("#settle-col-upi", "priya.ramaswamy.krishnan@okaxis");
      await p.evaluate(() => window.reloadDues()); await wait(600);   // the page redraws under the admin
      const kept = await p.evaluate(() => [document.getElementById("settle-fee")?.value, document.getElementById("close-subsidy")?.value, document.getElementById("settle-collector")?.value, document.getElementById("settle-col-paid")?.checked, document.getElementById("settle-col-upi")?.value].join());
      if (kept !== "1200.10,200,2,true,priya.ramaswamy.krishnan@okaxis") failures.push(`dues: a redraw lost what was typed — ${kept}`);
      if (posts.some(x => /collector$/.test(x.path))) failures.push("dues: the collector was sent before Next");
      await fits("cost"); await shot("4-cost");
      await click("#settle-next", /check/);
      const sums = await text();
      if (!/₹1200.10 From Treasury Fund Balance −₹200 Left to share ₹1000.10 ₹1000.10 ÷ 18 players ₹55.5611… Each player pays ₹55.57 18 × ₹55.57 = ₹1000.26 ₹0.16 to Treasury Fund Balance/.test(sums)
          || !/credited ₹1200.10/.test(sums) || !/Zed · late15 ₹50/.test(sums) || !/Treasury Fund Balance after this ₹300.16/.test(sums)
          || !/Collector Priya Ramaswamy-Krishnan Pay ground share to priya.ramaswamy.krishnan@okaxis Pay fines to Treasury Fund Balance · fund@ybl/.test(sums)) failures.push(`dues: the check reads "${sums}"`);
      await fits("check"); await shot("5-check");
      // Back and Next again with nothing changed: nothing is sent twice.
      await click(".dues-nav button", /Back/); await click("#settle-next", /check/);
      for (const x of ["fee", "collector"]) { const n = posts.filter(q => q.path === `/game/41/${x}`).length; if (n !== 1) failures.push(`dues: ${x} sent ${n} times`); }
      await click(".dues-nav button", /Settle game/); await shot("6-confirm");
      await p.evaluate(() => document.getElementById("dm-confirm-btn").click());
      await wait(700);
      const close = posts.find(x => x.path === "/close-game");
      if (close?.body.rollcall_id !== 41 || close?.body.subsidy !== 20000) failures.push(`dues: settling sent ${JSON.stringify(close)}`);
      if (!/Every ended game is settled/.test(await p.evaluate(() => document.getElementById("dues-todo-body").innerText))) failures.push("dues: To do still lists the settled game");

      await click("#dues-tabs button", /Money/);
      await p.evaluate(() => document.querySelectorAll("#view-dues .dues-pane[data-pane=money] details").forEach(d => { d.open = true; }));
      await fits("money"); await shot("7-money");
      await p.evaluate(() => { document.querySelectorAll("#dues-balances-body .dues-more-btn")[1].click(); });
      await p.evaluate(() => document.querySelector("#dues-more-1 .dues-act[data-act='waive']").click());
      await p.waitForFunction(() => !document.getElementById("dm-reason")?.classList.contains("hidden"), { timeout: 3000 }).catch(() => {});
      await p.evaluate(() => { document.getElementById("dm-input").value = "50"; document.getElementById("dm-reason").value = "rain"; document.getElementById("dm-confirm-btn").click(); });
      await new Promise(r => setTimeout(r, 400));
      const w = posts.find(x => x.path === "/waive");
      // Second action in a row: the sheet's Confirm must work again (it
      // stayed disabled after the first success until a reload).
      if (!w || w.body.proxy_name !== "Ravi K" || w.body.amount !== 5000 || w.body.reason !== "rain")
        failures.push(`dues: waive on a guest row (after closing a game) sent ${JSON.stringify(w)}`);
    }
    if (ready) {
      // Settings: every one Telegram has. Nothing small, nothing sideways at 320.
      const wait = ms => new Promise(r => setTimeout(r, ms));
      await p.evaluate(() => { window.confirm = () => true;
        window.duesTab("settings"); });
      const st = await p.evaluate(() => {
        const b = document.getElementById("dues-settings-body"), small = [];
        window.editTier(0);
        document.querySelectorAll("#dues-settings-body details").forEach(d => { d.open = true; });
        for (const el of b.querySelectorAll("button, select, textarea, input:not([type=checkbox])")) {
          const r = el.getBoundingClientRect();
          if (!r.width) continue;
          if (Math.min(r.width, r.height) < 40) small.push(`${el.id || el.className} ${Math.round(r.width)}x${Math.round(r.height)}`);
          if (/INPUT|TEXTAREA|SELECT/.test(el.tagName) && parseFloat(getComputedStyle(el).fontSize) < 16) small.push(`${el.id} zooms`);
        }
        return { small, over: document.documentElement.scrollWidth - 320, treasury: document.getElementById("settings-treasury")?.value,
          tiers: b.querySelectorAll(".dues-tier-edit").length, nudge: document.getElementById("settings-weekly_nudge")?.checked,
          mins: document.getElementById("tier-mins").value, fixedName: document.getElementById("tier-name").readOnly };
      });
      if (st.small.length || st.over > 1 || st.treasury !== "fund@ybl" || st.tiers !== 2 || !st.nudge || st.mins !== "15" || !st.fixedName)
        failures.push(`dues settings: ${JSON.stringify(st)}`);
      await p.screenshot({ path: process.env.SET_SHOT || "/dev/null", type: "png", fullPage: true }).catch(() => {});
      // A settled game keeps its address unless the box is ticked (/set_upi <id> all).
      const moved = [];
      p.on("request", r => { if (r.method() === "PATCH" && /dues\/settings$/.test(r.url())) moved.push(JSON.parse(r.postData()).upi_settled_too || false); });
      for (const on of [false, true]) {
        await p.evaluate(v => { document.getElementById("settings-vpa-all").checked = v; window.saveSettings(); }, on);
        await wait(400);
      }
      if (moved.join() !== "false,true") failures.push(`dues settings: move settled games sent ${moved.join()}`);
      await p.evaluate(() => { window.editTier(0); document.getElementById("tier-amount").value = "80"; window.saveTier(); });
      await wait(400);
      await p.evaluate(() => { const t = document.getElementById("settings-weekly_report"); t.checked = true; t.dispatchEvent(new Event("change", { bubbles: true })); });
      await p.evaluate(() => { const t = document.getElementById("settings-dues_record_email"); t.checked = true; t.dispatchEvent(new Event("change", { bubbles: true })); });
      await wait(300);
      await p.evaluate(() => { const t = document.getElementById("import-text"); t.closest("details").open = true; t.value = "Zara 300"; document.getElementById("import-to").value = "Sanat"; window.importDues(); window.loadFundHistory(); });
      await wait(700);
      if (process.env.DUES_SHOTS) await (await p.$("#import-check")).screenshot({ path: `${process.env.DUES_SHOTS}/import.png` });
      const imp = await p.evaluate(() => { const t = document.getElementById("import-check").innerText; document.getElementById("import-add")?.click(); return t; });
      await wait(400);
      if (!/Zara: owes ₹300/.test(imp) || !/did you mean Zora\?/.test(imp) || !/pays Sanat: sanat@okaxis/.test(imp)) failures.push(`dues settings: import preview reads ${imp}`);
      const hist = await p.evaluate(() => document.getElementById("fund-history").innerText);
      if (!/Money in: ₹350\n\s*• Fines \(3\): ₹350/.test(hist)) failures.push(`dues settings: last month's statement reads ${hist}`);
      await p.evaluate(() => window.addToGame(37, "Last Sunday"));
      await wait(300);
      await p.evaluate(() => document.getElementById("dm-confirm-btn").click());
      await wait(500);
      await p.evaluate(() => window.newSeason());
      await wait(300);
      await p.evaluate(() => { document.getElementById("dm-choice").value = "zero"; document.getElementById("dm-confirm-btn").click(); });
      await wait(500);
      const sent = path => posts.filter(x => x.path === path).map(x => x.body);
      const tier = sent("/tiers/late15")[0], add = sent("/add-adhoc")[0];
      if (tier?.amount !== 8000 || tier?.late_minutes_threshold !== 15) failures.push(`dues settings: saving a penalty sent ${JSON.stringify(tier)}`);
      if (!sent("/settings").some(b => b.weekly_report === true)) failures.push("dues settings: the Sunday balances switch sent nothing");
      if (!sent("/settings").some(b => b.dues_record_email === true)) failures.push("dues settings: the record email switch sent nothing");
      if (sent("/import").map(b => b.preview).join() !== "true,false" || sent("/import")[1].check !== "abc123" || sent("/import").some(b => b.pay_to !== "Sanat")) failures.push(`dues settings: import sent ${JSON.stringify(sent("/import"))}`);
      if (add?.rollcall_id !== 37 || add?.user_id !== 9) failures.push(`dues: add player sent ${JSON.stringify(add)}`);
      if (sent("/new-season")[0]?.zero_fund !== true) failures.push(`dues: new season sent ${JSON.stringify(sent("/new-season"))}`);
      if (!/Shuttles/.test(hist) || !/₹120/.test(hist)) failures.push(`dues: fund history reads "${hist}"`);
    }
    {
      // ₹ in paise: the page's own reading and showing (rollCall/money.py's rules).
      const src = require("fs").readFileSync(require("path").join(__dirname, "../rollCall/api/web/app.js"), "utf8");
      const cut = src.slice(src.indexOf("let _cur="), src.indexOf("// Handler arguments are passed as data"));
      const m = new Function(cut + ';_setCurrency({code:"INR",symbol:"₹",decimals:2});return{_money,_moneyIn,_moneyNum};')();
      const got = [m._money(30000), m._money(17143), m._money(-4005), m._money(5), m._moneyIn("300"), m._moneyIn("11.22"), m._moneyIn("₹1,200.5"), m._moneyIn("1.234"), m._moneyNum(18000)].join("|");
      if (got !== "₹300|₹171.43|₹-40.05|₹0.05|30000|1122|120050|NaN|180") failures.push(`dues: paise read or shown wrong — ${got}`);
    }
    if (errs.length) failures.push(`dues: JS error — ${errs[0]}`);
    await p.evaluate(() => localStorage.clear());
    console.log("  dues: what I owe and whom to pay, to do, settle step by step by id, money, settings, 320px");
    await p.close();
  }

  // A crowd opening the page at once from one address (venue Wi-Fi, carrier
  // NAT) gets a 429 on the group load: the page waits and tries again, it
  // doesn't show "Rate limit: 60 requests / 60s" as if the link were bad.
  {
    const p3 = await browser.newPage();
    await p3.setViewport({ width: 320, height: 800 });
    await p3.setRequestInterception(true);
    let groupHits = 0;
    p3.on("request", req => {
      const u = req.url().split("?")[0];
      if (/\/api\/v1\/web\/group\/testtoken123$/.test(u)) {
        groupHits++;
        if (groupHits === 1) return req.respond({ status: 429, contentType: "application/json",
          headers: { "Retry-After": "2" }, body: JSON.stringify({ detail: "Rate limit: 60 requests / 60s. Retry after 2s." }) });
      }
      req.continue();
    });
    await p3.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 600));
    const waiting = await p3.evaluate(() => document.querySelector("#loading p")?.textContent || "");
    if (!/trying again/i.test(waiting)) failures.push(`busy retry: loading text was "${waiting}" after a 429`);
    await new Promise(r => setTimeout(r, 3000));
    const st = await p3.evaluate(() => ({
      err: !document.getElementById("error-screen").classList.contains("hidden"),
      main: !document.getElementById("main").classList.contains("hidden") }));
    if (st.err || !st.main || groupHits < 2) failures.push(`busy retry: page did not recover after a 429 (${JSON.stringify(st)}, ${groupHits} loads)`);
    else console.log("  busy retry: a 429 on the group load waits and loads, no error screen");
    await p3.close();
  }

  // Lineup, 3 teams (services/lineup.py layout "boards"): a half-pitch per
  // team. At a phone (320, stacked) and a laptop (1024, two per row — the
  // page column is ~550px, and a third board would be too small) every spot sits
  // inside its own board, no spot or name overlaps another, the page doesn't
  // scroll sideways, and dragging a player onto another team's board works.
  for (const width of [320, 1024]) {
    const page = await browser.newPage();
    await page.setViewport({ width, height: 1400 });
    await page.setRequestInterception(true);
    const slots = (form, team, names) => {
      const lines = [1].concat(form.split("-").map(Number));
      const roles = lines.length === 4 ? ["GK", "DEF", "MID", "FWD"] : ["GK", "DEF", "FWD"];
      const out = []; let k = 0;
      lines.forEach((n, li) => { for (let i = 0; i < n; i++) {
        const name = names[k++] || null;
        out.push({ pos: `${li}:${i}`, role: roles[li], key: name ? `u${team}${k}` : null, name });
      } });
      return out;
    };
    const lineup = {
      available: true, sport: "football", kind: "pitch", layout: "boards", side: 6, side_auto: true,
      options: ["2-2-1", "2-1-2", "3-1-1"], locked: false, placed: 17, text: "⚽ Lineup — Rotation · 6-a-side · 3 teams",
      teams: [
        { no: 1, label: "A", emoji: "🔴", formation: "2-2-1",
          slots: slots("2-2-1", 1, ["Ravi", "Priya", "Sam", "Amit", null, "Leo"]), subs: [{ key: "pdev", name: "Dev" }] },
        { no: 2, label: "B", emoji: "🔵", formation: "2-1-2",
          slots: slots("2-1-2", 2, ["Arjun", "Zaid", "Neha", "Omar", "Tanvi", "Vikram"]), subs: [] },
        { no: 3, label: "C", emoji: "🟢", formation: "3-1-1",
          slots: slots("3-1-1", 3, ["Joel Fernandes-Long", "Kiran", "Meera", "Rohan", "Sahil", "Yash"]), subs: [] },
      ],
    };
    const tl = lineup.teams.map(t => ({ no: t.no, label: t.label, emoji: t.emoji, players: [] }));
    const teams = { formed: true, count: 3, locked: false, locked_by: null, players_in: 18, teams: tl, lineup };
    const group = { group_name: "Test FC", bot_username: "TestBot", teams_enabled: true, sport: "football", activity: "football",
                    rollcalls: [{ num: 1, id: 8, rollcall_id: 8, title: "Rotation", status: "open",
                                  in: [], out: [], maybe: [], waiting: [], teams }] };
    const posts = [];
    page.on("request", req => {
      const u = req.url();
      if (/\/api\/v1\/web\/group\/testtoken123$/.test(u.split("?")[0]))
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(group) });
      if (/\/teams$/.test(u) && req.method() === "POST") {
        posts.push(JSON.parse(req.postData() || "{}"));
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ ...teams, message: "" }) });
      }
      if (/\/admin-status/.test(u)) return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ is_admin: false }) });
      return u.startsWith(BASE) ? req.continue() : req.respond({ status: 200, contentType: "text/plain", body: "" });
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await page.evaluate(u => {
      localStorage.clear();
      localStorage.setItem("rc_verified_tg_user_id", String(u.user_id));
      localStorage.setItem("rc_verified_tg_name", u.name);
      localStorage.setItem("rc_identity_token", u.id_token);
    }, EMAIL_USER);
    await page.reload({ waitUntil: "load" });
    await new Promise(r => setTimeout(r, 800));
    const g = await page.evaluate(() => {
      const card = document.getElementById("teams-card");
      const boards = card ? [...card.querySelectorAll(".lu-board .lu-pitch")] : [];
      let outside = 0, overlap = 0, spots = 0;
      const rects = boards.map(b => b.getBoundingClientRect());
      const tops = rects.map(r => Math.round(r.top));
      let boardsOverlap = 0;
      for (let i = 0; i < rects.length; i++) for (let j = i + 1; j < rects.length; j++) {
        const a = rects[i], b = rects[j];
        if (a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom) boardsOverlap++;
      }
      for (const pitch of boards) {
        const pr = pitch.getBoundingClientRect();
        const discs = [...pitch.querySelectorAll(".lu-disc")].map(d => d.getBoundingClientRect());
        const labels = [...pitch.querySelectorAll(".lu-nm")].map(n => n.getBoundingClientRect());
        spots += discs.length;
        for (const r of discs.concat(labels))
          if (r.left < pr.left - 1 || r.right > pr.right + 1 || r.top < pr.top - 1 || r.bottom > pr.bottom + 1) outside++;
        const hit = (a, b) => a.left < b.right - 2 && b.left < a.right - 2 && a.top < b.bottom - 2 && b.top < a.bottom - 2;
        for (let i = 0; i < discs.length; i++) for (let j = i + 1; j < discs.length; j++) if (hit(discs[i], discs[j])) overlap++;
        for (const l of labels) for (const d of discs) if (hit(l, d)) overlap++;
        for (let i = 0; i < labels.length; i++) for (let j = i + 1; j < labels.length; j++) if (hit(labels[i], labels[j])) overlap++;
      }
      return { boards: boards.length, spots, outside, overlap, boardsOverlap, rows: new Set(tops).size,
               wide: document.documentElement.scrollWidth > window.innerWidth,
               formSelects: card ? card.querySelectorAll(".lu-form select").length : 0,
               w: boards[0] ? boards[0].getBoundingClientRect().width : 0 };
    });
    const tag = `lineup 3 teams @${width}`;
    if (g.boards !== 3) failures.push(`${tag}: expected 3 half-pitch boards, got ${g.boards}`);
    else {
      if (g.spots !== 18) failures.push(`${tag}: expected 18 spots, got ${g.spots}`);
      if (g.outside) failures.push(`${tag}: ${g.outside} spot(s)/name(s) spill outside their board`);
      if (g.overlap) failures.push(`${tag}: ${g.overlap} spot/name overlap(s)`);
      if (g.wide) failures.push(`${tag}: the page scrolls sideways`);
      if (g.formSelects !== 3) failures.push(`${tag}: each team should have its own formation picker`);
      if (g.boardsOverlap) failures.push(`${tag}: boards overlap each other`);
      if (width >= 1024 && g.rows !== 2) failures.push(`${tag}: expected two boards per row on a laptop, got ${g.rows} rows`);
      if (width <= 320 && g.rows !== 3) failures.push(`${tag}: boards should stack on a phone, got ${g.rows} rows`);
      // Team C's player onto Team A's empty spot (another board): dragged on a
      // laptop, where the boards sit side by side; tap-then-tap on a phone,
      // where they're stacked and a drag would have to scroll.
      if (width >= 1024) {
        // A and C are in different rows; scroll so both are on screen.
        await page.evaluate(() => document.querySelector(".lu-boards").scrollIntoView({ block: "start" }));
        await new Promise(r => setTimeout(r, 200));
        const box = sel => page.evaluate(s => { const r = document.querySelector(s).getBoundingClientRect();
          return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; }, sel);
        const from = await box('.lu-slot[data-lu-key="u35"] .lu-disc');
        const to = await box('.lu-slot[data-lu-team="1"][data-lu-pos="2:0"] .lu-disc');
        await page.mouse.move(from.x, from.y); await page.mouse.down();
        await page.mouse.move(from.x + 10, from.y - 10, { steps: 3 });
        await page.mouse.move(to.x, to.y, { steps: 10 }); await page.mouse.up();
      } else {
        await page.evaluate(() => document.querySelector('.lu-slot[data-lu-key="u35"]').click());
        await page.evaluate(() => document.querySelector('.lu-slot[data-lu-team="1"][data-lu-pos="2:0"]').click());
      }
      await new Promise(r => setTimeout(r, 400));
      const drop = posts.find(p => p.action === "lineup_place");
      if (!drop || drop.who_key !== "u35" || drop.team_no !== 1 || drop.position !== "2:0")
        failures.push(`${tag}: placing across boards sent ${JSON.stringify(drop)}`);
    }
    if (errs.length) failures.push(`${tag}: JS error — ${errs[0]}`);
    await page.evaluate(() => localStorage.clear());
    console.log(`  ${tag}: ${g.boards} boards (${Math.round(g.w)}px), ${g.spots} spots inside, no overlaps, placed across boards`);
    await page.close();
  }

  // Landing page: both ways in (Telegram, and the web without it), at 320px.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 700 });
    await page.goto(`${BASE}/index/index.html`, { waitUntil: "load" });
    const l = await page.evaluate(() => ({
      web: !!document.querySelector('a.cta[href="/web/?create=1"]'),
      tg: !!document.querySelector("a.cta:not(.cta-alt)"),
      wide: document.documentElement.scrollWidth > window.innerWidth,
    }));
    if (!l.web) failures.push("landing: no 'Start on the web' way in for people without Telegram");
    if (!l.tg) failures.push("landing: no 'Add to a Telegram group' button");
    if (l.wide) failures.push("landing: overflows a 320px screen");
    console.log("  landing: Telegram and web-only ways in, 320px");
    await page.close();
  }

  // shared/actions.js — the one listener every button now goes through.
  {
    const page = await browser.newPage();
    const errs = [], logged = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    page.on("console", m => logged.push(m.text()));
    await page.goto(`${BASE}/web/`, { waitUntil: "load" });
    const r = await page.evaluate(() => {
      const out = {};
      const nasty = `O'Brien "x" <img src=x> & \\ \u2603`;
      window.__probe = function (a, b, el) { out.args = [a, b]; out.el = el && el.id; };
      window.__outer = function () { out.outer = (out.outer || 0) + 1; };
      window.__stopper = function (ev) { ev.stopPropagation(); out.stopped = true; };
      document.body.insertAdjacentHTML("beforeend", `
        <div id="t-outer" data-on-click="__outer">
          <button id="t-btn" data-on-click="__probe" data-args="${rcArgs(nasty, 7, RC_THIS)}"><span id="t-inner">x</span></button>
          <a id="t-stop" data-on-click="$stop">link</a>
          <button id="t-sp" data-on-click="__stopper" data-args="${rcArgs(RC_EVENT)}">s</button>
          <button id="t-native" data-on-click="fetch" data-args="${rcArgs("/api/x")}">n</button>
        </div>`);
      let docSaw = 0;
      document.addEventListener("click", () => { docSaw++; });
      document.getElementById("t-inner").click();      // bubbles to button, then outer
      out.argsOk = JSON.stringify(out.args) === JSON.stringify([nasty, 7]) && out.el === "t-btn";
      out.outerAfterBtn = out.outer;
      document.getElementById("t-stop").click();        // $stop: outer must NOT run
      out.outerAfterStop = out.outer;
      const before = docSaw;
      document.getElementById("t-sp").click();          // stopPropagation keeps it from document
      out.docAfterStop = docSaw - before;
      document.getElementById("t-native").click();      // built-in: must be refused
      return out;
    });
    if (!r.argsOk) failures.push(`actions: data-args did not round-trip (${JSON.stringify(r.args)})`);
    if (r.outerAfterBtn !== 1) failures.push("actions: handler did not bubble to the ancestor once");
    if (r.outerAfterStop !== 1) failures.push("actions: $stop let the click reach the ancestor's handler");
    if (r.docAfterStop !== 0 || !r.stopped) failures.push("actions: stopPropagation() in a handler did not stop the click");
    if (!logged.some(t => t.includes("no such page function fetch")))
      failures.push("actions: a built-in (fetch) was callable from data-on-click");
    if (errs.length) failures.push(`actions: JS error — ${errs[0]}`);
    console.log("  actions: args round-trip, bubbling, $stop, stopPropagation, built-ins refused");
    await page.close();
  }

  // ── Lists in step with Telegram (services/web.lists_rev) ──────────────────
  // A page left open must pick up a vote cast in Telegram: the 20 s presence
  // poll carries a fingerprint of the lists; a new one reloads the group —
  // not while someone is typing, and not when nothing changed.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 390, height: 844 });
    // Hold the page's timers so the 20 s poll runs on demand.
    await page.evaluateOnNewDocument(() => {
      const real = window.setInterval.bind(window);
      window.__intervals = [];
      window.setInterval = (fn, ms, ...a) => { window.__intervals.push({ fn, ms }); return real(() => {}, 3600e3); };
      window.__tick = async ms => { for (const t of window.__intervals) if (t.ms === ms) await t.fn(); };
    });
    let rev = "aaaa", groupLoads = 0, extra = [];
    await page.setRequestInterception(true);
    page.on("request", req => {
      const u = req.url();
      if (!u.startsWith(BASE)) return req.respond({ status: 200, contentType: "text/plain", body: "" });
      const pathOnly = u.replace(BASE, "").split("?")[0];
      if (/\/presence$/.test(pathOnly))
        return req.respond({ status: 200, contentType: "application/json",
                             body: JSON.stringify({ active_now: 1, total_views: 2, rev }) });
      if (pathOnly === "/api/v1/web/group/testtoken123") {
        groupLoads++;
        const g = JSON.parse(JSON.stringify(GROUP));
        g.rollcalls[0].in.push(...extra);
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(g) });
      }
      req.continue();
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    await new Promise(r => setTimeout(r, 400));
    const poll = async () => { await page.evaluate(() => window.__tick(20000)); await new Promise(r => setTimeout(r, 300)); };
    const shows = () => page.evaluate(() => document.body.innerText.includes("Ravi From Telegram"));

    await poll();                                  // first fingerprint: remembered, no reload
    const base = groupLoads;
    await poll();
    if (groupLoads !== base) failures.push("lists sync: reloaded although nothing changed");
    // A vote lands in Telegram.
    rev = "bbbb"; extra = [{ name: "Ravi From Telegram", is_proxy: false }];
    // Someone is typing: wait.
    await page.evaluate(() => {
      const i = document.createElement("input"); i.id = "__typing"; document.body.appendChild(i);
      i.focus(); i.value = "half a sentence"; i.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await poll();
    if (groupLoads !== base) failures.push("lists sync: reloaded while someone was typing");
    await page.evaluate(() => { const i = document.getElementById("__typing"); i.value = ""; i.blur(); i.remove(); });
    // Typing pauses the sync for 15 s after the last key; let that pass.
    await page.evaluate(() => { document.dispatchEvent(new Event("__noop")); });
    await page.evaluate(() => { window.Date.now = (n => () => n + 60000)(Date.now()); });
    await poll();
    if (groupLoads !== base + 1) failures.push(`lists sync: ${groupLoads - base} reloads after a change (want 1)`);
    if (!(await shows())) failures.push("lists sync: the vote cast in Telegram is not on the page");
    await poll();
    if (groupLoads !== base + 1) failures.push("lists sync: reloaded again for the same fingerprint");
    if (errs.length) failures.push(`lists sync: JS error — ${errs[0]}`);
    console.log("  lists sync: a change reloads once, never mid-typing, never for nothing");
    await page.close();
  }

  // ── Which rollcall is on screen ───────────────────────────────────────────
  // Replies and refreshes belong to a rollcall, not to a tab number: a reply
  // landing after a tab switch, an earlier game ending, the first game
  // opening, a namesake on the list.
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 390, height: 844 });
    await page.evaluateOnNewDocument(() => {
      const real = window.setTimeout.bind(window);
      window.__refresh = null;                       // the page's own 30 s refresh, run on demand
      window.setTimeout = (fn, ms, ...a) => { if (ms === 30000 && fn.name === "silentRefresh") { window.__refresh = fn; return 0; } return real(fn, ms, ...a); };
      localStorage.setItem("rollcall_name", "Ravi K");
    });
    const mk = (id, title, more) => ({ rollcall_id: id, id, title, web_token: "tok" + id, status: "open",
                                       in: [], out: [], maybe: [], waiting: [], ...more });
    const guest = { name: "Ravi K", is_proxy: true, user_id: null };
    const member = { name: "Ravi K", is_proxy: false, user_id: 77 };
    let games = [mk(1, "Alpha"), mk(2, "Bravo", { in: [member] })], upcoming = [], held = null;
    await page.setRequestInterception(true);
    page.on("request", req => {
      const u = req.url();
      if (!u.startsWith(BASE)) return req.respond({ status: 200, contentType: "text/plain", body: "" });
      const pathOnly = u.replace(BASE, "").split("?")[0];
      const json = b => req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(b) });
      if (pathOnly === "/api/v1/web/tok1/vote") {
        held = () => json(mk(1, "Alpha", { in: [guest, member], fee: "600 + 200", fee_per_head: "300" }));
        return;
      }
      if (pathOnly === "/api/v1/web/group/testtoken123")
        return json({ group_name: "Test FC", bot_username: "TestBot", rollcalls: games, upcoming });
      req.continue();
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    const wait = ms => new Promise(r => setTimeout(r, ms));
    await wait(400);
    const see = () => page.evaluate(() => ({
      title: document.getElementById("rc-title").textContent,
      badge: document.getElementById("count-badge").textContent,
      meta: document.getElementById("rc-meta").innerText,
      lists: document.getElementById("lists-container").innerText,
      listsShown: document.getElementById("lists-card").offsetParent !== null,
      emptyShown: document.getElementById("no-rollcalls").offsetParent !== null,
      empty: document.getElementById("no-rollcalls").innerText,
    }));
    const tab = i => page.evaluate(n => document.querySelectorAll("#tab-bar .tab-btn")[n].click(), i);
    const refresh = async () => { await page.evaluate(() => window.__refresh && window.__refresh()); await wait(250); };

    await page.evaluate(() => document.getElementById("btn-in").click());   // vote on Alpha …
    for (let i = 0; i < 40 && !held; i++) await wait(50);
    if (!held) failures.push("rollcall on screen: the vote was never sent");
    else {
      await tab(1);                                                          // … look at Bravo …
      held(); await wait(250);                                               // … then the reply lands
      let s = await see();
      if (!/Bravo/.test(s.title)) failures.push(`rollcall on screen: switching to Bravo shows "${s.title}"`);
      if (!/^1\b/.test(s.badge)) failures.push(`rollcall on screen: Alpha's reply was drawn on Bravo (badge "${s.badge}")`);
      await tab(0);
      s = await see();
      if (!/Alpha/.test(s.title) || !/^2\b/.test(s.badge))
        failures.push(`rollcall on screen: Alpha lost its vote — "${s.title}", "${s.badge}"`);
      if (!/300\/person/.test(s.meta)) failures.push(`rollcall on screen: per-head fee should be 300 — "${s.meta}"`);
      const yous = await page.evaluate(() => (document.getElementById("lists-container").innerText.match(/\byou\b/gi) || []).length);
      if (yous > 1) failures.push(`rollcall on screen: ${yous} people marked "you" — a namesake is not you`);
      // Bravo is open; Alpha ends.
      await tab(1);
      games = [mk(2, "Bravo", { in: [member] }), mk(3, "Charlie")];
      await refresh();
      s = await see();
      if (!/Bravo/.test(s.title)) failures.push(`rollcall on screen: after an earlier game ended, Bravo turned into "${s.title}"`);
      // Everything ends; a daily template opens next.
      games = []; upcoming = [{ name: "daily", title: "Daily Turf", recurrence_type: "daily", schedule_time: "09:00",
                                next_open_at: "2030-09-06T03:30:00Z" }];
      await refresh();
      s = await see();
      if (s.listsShown || !s.emptyShown) failures.push("rollcall on screen: the last game ended but its lists stayed");
      if (!/Daily Turf/.test(s.empty)) failures.push(`rollcall on screen: next opening of a daily schedule missing — "${s.empty}"`);
      // The first game opens.
      games = [mk(4, "Delta", { in: [member] })];
      await refresh();
      s = await see();
      if (!/Delta/.test(s.title) || !s.listsShown || s.emptyShown)
        failures.push(`rollcall on screen: a game opened but the page shows "${s.title}", lists ${s.listsShown}`);
    }
    if (errs.length) failures.push(`rollcall on screen: JS error — ${errs[0]}`);
    console.log("  rollcall on screen: reply after a tab switch, earlier game ends, last ends, first opens");
    await page.close();
  }

  // ── Rename people ─────────────────────────────────────────────────────────
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 320, height: 700 });
    await page.evaluateOnNewDocument(() => { localStorage.setItem("rc_identity_token", "tok"); });
    const people = [
      { kind: "user", user_id: 7, proxy_name: null, display_name: 'Amit "K" <b>', account_name: "Amit", merged_into: null },
      { kind: "proxy", user_id: null, proxy_name: "Mohn", display_name: "Mohn", merged_into: null },
      { kind: "proxy", user_id: null, proxy_name: "Ajya", display_name: "Ajya", merged_into: { kind: "user", user_id: 7, proxy_name: null } },
    ];
    const sent = [], split = [];
    await page.setRequestInterception(true);
    page.on("request", req => {
      const u = req.url();
      const json = b => req.respond({ status: 200, contentType: "application/json", body: JSON.stringify(b) });
      if (!u.startsWith(BASE)) return req.respond({ status: 200, contentType: "text/plain", body: "" });
      if (/\/identities\/rename$/.test(u)) {
        const b = JSON.parse(req.postData()); sent.push(b);
        people[1].proxy_name = people[1].display_name = b.new_name || "x";
        return json({ old: "Mohn", new: b.new_name || "Amit", changed: true });
      }
      if (/\/identities\/games\?/.test(u)) return json({ guest: "Mohan", games: [
        { rollcall_id: 12, title: "Turf <b> with a long name that wraps", day: "2026-12-20", name: "Mohn", status: "in", open: false },
        { rollcall_id: 9, title: "Turf", day: "2026-12-13", name: "Mohn", status: "in", open: false }] });
      if (/\/identities\/split$/.test(u)) {
        split.push(JSON.parse(req.postData()));
        return json({ guest: "Mohan", other: "Mohn", moved: 1, guest_balance: 0, other_balance: 0 });
      }
      if (/\/identities$/.test(u)) return json({ identities: people, groups: [], discarded: [], standalone: [] });
      if (/\/admin-status/.test(u)) return json({ is_admin: true });
      req.continue();
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123`, { waitUntil: "load" });
    const wait = ms => new Promise(r => setTimeout(r, ms));
    for (let i = 0; i < 40 && !(await page.evaluate(() => !document.getElementById("vn-admin").classList.contains("hidden"))); i++) await wait(100);
    await page.evaluate(() => { showView("admin"); return openAdminSection("rename"); });
    await wait(200);
    const rows = () => page.evaluate(() => [...document.querySelectorAll("#rename-body .gr-row")].map(r => r.innerText.replace(/\s+/g, " ")));
    let r = await rows();
    if (r.length !== 2 || !r[0].includes('Amit "K" <b>') || !/really Amit/.test(r[0]) || !/guest/.test(r[1]))
      failures.push(`rename people: rows ${JSON.stringify(r)}`);
    await page.evaluate(() => document.querySelectorAll("#rename-body button")[1].click());
    await page.evaluate(() => { document.getElementById("rename-input").value = ""; });
    await page.type("#rename-input", "Mohan");
    if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/rename.png` });
    const wide = await page.evaluate(() => document.documentElement.scrollWidth);
    const box = await page.evaluate(() => document.getElementById("rename-input").offsetWidth);
    if (box < 180) failures.push(`rename people: the name box is only ${box}px wide`);
    if (wide > 320) failures.push(`rename people: page is ${wide}px wide at 320px`);
    await page.keyboard.press("Enter"); await wait(300);
    if (sent.length !== 1 || sent[0].guest !== "Mohn" || sent[0].user_id !== null || sent[0].new_name !== "Mohan")
      failures.push(`rename people: sent ${JSON.stringify(sent)}`);
    r = await rows();
    if (!/Mohan/.test(r[1] || "")) failures.push(`rename people: list still shows ${JSON.stringify(r)}`);
    await page.evaluate(() => document.querySelectorAll("#rename-body button")[0].click());
    await page.evaluate(() => [...document.querySelectorAll("#rename-body button")].find(b => /own name/.test(b.innerText)).click());
    await wait(300);
    if (sent.length !== 2 || sent[1].user_id !== 7 || sent[1].new_name !== null) failures.push(`rename people: own name sent ${JSON.stringify(sent[1])}`);
    const press = t => page.evaluate(t => [...document.querySelectorAll("#rename-body button")].find(b => b.innerText.includes(t)).click(), t);
    await page.evaluate(() => document.querySelectorAll("#rename-body button")[1].click());
    await press("Two people?"); await wait(300);
    await page.evaluate(() => document.querySelectorAll("#split-box input[type=checkbox]")[1].click());
    await page.type("#split-name", "Mohn");
    if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/split.png` });
    const splitWide = await page.evaluate(() => document.documentElement.scrollWidth);
    if (splitWide > 320) failures.push(`split guest: page is ${splitWide}px wide at 320px`);
    await press("Move 1 game"); await wait(300);
    if (split.length !== 1 || split[0].guest !== people[1].proxy_name || split[0].other !== "Mohn" || String(split[0].rollcall_ids) !== "9")
      failures.push(`split guest: sent ${JSON.stringify(split)}`);
    if (await page.evaluate(() => !!document.getElementById("split-box"))) failures.push("split guest: the list stayed open");
    if (errs.length) failures.push(`rename people: JS error — ${errs[0]}`);
    console.log("  rename people: list, rename, back to own name, 320px");
    await page.close();
  }

  // ── Buttons in Telegram that mean one game ────────────────────────────────
  // "?rc=2&go=teams" opens the second game with its teams on screen, also
  // when cards above them load in later; a game that ended says so.
  for (const width of [390, 1280]) for (const ended of [false, true]) {
    const page = await browser.newPage();
    await page.setViewport({ width, height: 700 });
    const players = Array.from({ length: 14 }, (_, i) => ({ name: "Player " + i, is_proxy: true, user_id: null }));
    const mk = (id, title) => ({ rollcall_id: id, id, title, web_token: "tok" + id, status: "open",
      in: players, out: [], maybe: [], waiting: [],
      teams: { formed: true, locked: false, count: 2, players_in: 14, versions: [], teams: [1, 2].map(n => ({
        no: n, label: "AB"[n - 1], emoji: "🔴", players: players.slice((n - 1) * 7, n * 7).map((p, i) => ({ key: `p${n}${i}`, name: p.name })) })) } });
    await page.setRequestInterception(true);
    page.on("request", req => {
      const u = req.url();
      if (!u.startsWith(BASE)) return req.respond({ status: 200, contentType: "text/plain", body: "" });
      if (u.replace(BASE, "").split("?")[0] === "/api/v1/web/group/testtoken123")
        return req.respond({ status: 200, contentType: "application/json", body: JSON.stringify({ group_name: "Test FC",
          bot_username: "TestBot", rollcalls: ended ? [mk(1, "Alpha")] : [mk(1, "Alpha"), mk(2, "Bravo")], upcoming: [] }) });
      req.continue();
    });
    const errs = [];
    page.on("pageerror", e => errs.push(String(e.message)));
    await page.goto(`${BASE}/web/group/testtoken123?rc=2&go=teams`, { waitUntil: "load" });
    const wait = ms => new Promise(r => setTimeout(r, ms));
    await wait(500);
    await page.evaluate(() => {                    // a card above arrives late
      const d = document.createElement("div"); d.style.height = "300px";
      document.getElementById("rc-card").before(d);
    });
    await wait(300);
    const s = await page.evaluate(() => {
      const card = document.getElementById("teams-card").getBoundingClientRect();
      return { title: document.getElementById("rc-title").textContent, top: card.top, y: window.scrollY,
               bar: document.querySelector("#app .brand-bar").offsetHeight, search: location.search,
               room: document.documentElement.scrollHeight - innerHeight - window.scrollY,
               jump: !document.getElementById("jump-teams").classList.contains("hidden"), text: document.body.innerText };
    });
    const at = `telegram link (${width}px${ended ? ", ended" : ""})`;
    if (s.search) failures.push(`${at}: "${s.search}" stayed in the address`);
    if (ended) {
      if (!/Alpha/.test(s.title) || s.y > 0) failures.push(`${at}: should open plainly at the top — "${s.title}", ${s.y}`);
      if (!/has ended/.test(s.text)) failures.push(`${at}: doesn't say the game has ended`);
    } else {
      if (!/Bravo/.test(s.title)) failures.push(`${at}: opened "${s.title}", not Bravo`);
      if (s.top < s.bar || (s.top > s.bar + 30 && s.room > 2)) failures.push(`${at}: teams at ${s.top}px (header ${s.bar}px)`);
      if (s.top > 600) failures.push(`${at}: teams are off screen`);
      if (!s.jump) failures.push(`${at}: no "Go to teams" button`);
      await page.mouse.wheel({ deltaY: -400 }); await wait(200);
      const y1 = await page.evaluate(() => window.scrollY);
      await page.evaluate(() => { document.getElementById("lists-card").style.paddingBottom = "50px"; }); await wait(200);
      const y2 = await page.evaluate(() => window.scrollY);
      if (y1 >= s.y || Math.abs(y2 - y1) > 60) failures.push(`${at}: the page fights the reader's own scrolling (${s.y} → ${y1} → ${y2})`);
    }
    if (errs.length) failures.push(`${at}: JS error — ${errs[0]}`);
    if (process.env.SHOT && !ended) { await page.evaluate(() => window.jumpToTeams()); await wait(200); await page.screenshot({ path: `${process.env.SHOT}/teams${width}.png` }); }
    await page.close();
  }
  console.log("  telegram link: opens the named game at its teams, or says it ended");

  await browser.close();
  server.close();

  if (!CSP) failures.push("CSP: could not load the production policy, so inline-script regressions went unchecked");
  for (const v of new Set(cspViolations)) failures.push(`CSP refused: ${v}`);

  if (failures.length) {
    console.log(`\nFAILED: ${failures.length} layout problem(s)\n`);
    failures.forEach(f => console.log(`  ✗ ${f}`));
    process.exit(1);
  }
  console.log(`\nPASSED: layout correct at ${WIDTHS.length} viewport widths`);
})().catch(e => { console.error("layout check crashed:", e); process.exit(1); });
