// Fixed, host-owned page tasks for the news manager (started by news_manager/ego_tasks.py).
//
// 2026-12-03 user decision: every web page the news programme opens, and the rendered check of each
// illustration, goes through the user's ego lite browser. Two job kinds:
// - "open": open public scholarly pages (search results, article landing pages, journal metric
//   pages) and return their text, metadata and links. A site's automatic check is waited for
//   passively; a check page or CAPTCHA is never clicked and is reported as "blocked".
// - "render": take an exact-width screenshot of a local, validated illustration page.
// The AI model never controls this browser: the host passes the URLs and reads the result file.

const CHECK_TITLE = /잠시만 기다리십시오|just a moment|attention required|보안 확인|checking your browser|please wait\.\.\./i;
const BOT_TEXT = /are you a robot|verify you are human|사람인지 확인|captcha|unusual traffic|access denied|request unsuccessful|press (&|and) hold/i;
const ARTICLE_LINK = /doi\.org\/10\.|\/doi\/(abs\/|full\/|pdf\/)?10\.|\/articles?\/|\/science\/article\/|\/content\/articlelanding\/|\/en\/content\//i;

function message(error) {
  return String((error && error.message) || error).replace(/\s+/g, " ").slice(0, 200);
}

// Runs inside the page: metadata, the abstract block, readable text and links (article links first).
export function extractPage(options) {
  const clean = (value) => (value || "").replace(/ /g, " ").replace(/[ \t]+/g, " ").replace(/\n{3,}/g, "\n\n").trim();
  const meta = {};
  for (const node of document.querySelectorAll("meta[name], meta[property]")) {
    const key = (node.getAttribute("name") || node.getAttribute("property") || "").toLowerCase();
    if (!/^(citation_|dc\.|prism\.|og:|description$|article:)/.test(key) || /^citation_(author|reference)/.test(key)) continue;
    const value = clean(node.getAttribute("content"));
    if (!value) continue;
    meta[key] = meta[key] || [];
    if (meta[key].length < 3) meta[key].push(value.slice(0, 6000));
  }
  const selectors = ["#Abs1-content", "section[aria-labelledby='Abs1']", "section[data-title='Abstract']",
    "div.abstractSection", "section.article-section__abstract", "div.article-section__abstract", "div.abstract",
    "section.abstract", "#abstract", "#abstracts", "[role='doc-abstract']", ".capsule__text", "#abstract-1",
    ".hlFld-Abstract", "div[class*='abstract']", "section[class*='abstract']"];
  let abstract = "";
  for (const selector of selectors) {
    const node = document.querySelector(selector);
    const text = node ? clean(node.innerText) : "";
    if (text.length > 150) {
      abstract = text.slice(0, 6000);
      break;
    }
  }
  const main = document.querySelector("main") || document.querySelector("article") || document.querySelector("[role='main']") || document.body;
  const text = clean(main ? main.innerText : "").slice(0, options.textLimit);
  const pattern = new RegExp(options.articlePattern, "i");
  const articleLinks = [];
  const otherLinks = [];
  const seen = new Set();
  for (const anchor of document.querySelectorAll("a[href]")) {
    const href = anchor.href;
    const label = clean(anchor.innerText).replace(/\s+/g, " ");
    if (!/^https?:/i.test(href) || label.length < 4 || seen.has(href)) continue;
    seen.add(href);
    (pattern.test(href) ? articleLinks : otherLinks).push({ text: label.slice(0, 220), href: href.slice(0, 600) });
  }
  return { title: document.title, meta, abstract, text, links: articleLinks.concat(otherLinks).slice(0, options.linkLimit) };
}

async function openPage(page, item, limits) {
  const result = { url: item.url, ok: false, status: "failed" };
  try {
    await page.goto(item.url, { timeout: limits.goto_ms });
  } catch (error) {
    result.error = "open_failed: " + message(error);
    return result;
  }
  await page.waitForLoadState("load", { timeout: 20000 }).catch(() => {});
  const started = Date.now();
  while (CHECK_TITLE.test(await page.title().catch(() => "")) && Date.now() - started < limits.interstitial_ms) {
    await page.waitForTimeout(2000);
  }
  result.final_url = await page.url().catch(() => item.url);
  const first = await page.evaluate(() => ({
    title: document.title, contentType: document.contentType,
    text: (document.body ? document.body.innerText : "").slice(0, 3000),
  }));
  if (CHECK_TITLE.test(first.title) || BOT_TEXT.test(`${first.title} ${first.text}`)) {
    result.status = "blocked";
    result.error = "site_check: the site asked for human verification; nothing was clicked";
    return result;
  }
  if (first.contentType && !/html|xml/i.test(first.contentType)) {
    result.status = "not_html";
    result.error = "content_type: " + first.contentType;
    return result;
  }
  await page.waitForTimeout(800); // abstracts and search results are often filled in by late scripts
  const info = await page.evaluate(extractPage, {
    textLimit: limits.text_chars, linkLimit: limits.links, articlePattern: ARTICLE_LINK.source,
  });
  return { ...result, ok: true, status: "ok", ...info };
}

async function renderPage(fs, page, item) {
  await page.cdp("Emulation.setDeviceMetricsOverride", { width: item.width, height: 200, deviceScaleFactor: 1, mobile: false });
  await page.goto("about:blank");
  await page.goto(item.url, { timeout: 30000 });
  await page.waitForLoadState("load", { timeout: 15000 }).catch(() => {});
  await page.waitForFunction(() => {
    const image = document.querySelector("img");
    return !image || (image.complete && image.naturalWidth > 0);
  }, undefined, { timeout: 10000 }).catch(() => {});
  const content = await page.evaluate(() => ({
    bottom: Math.ceil(Math.max(document.body.getBoundingClientRect().bottom, document.documentElement.getBoundingClientRect().bottom)),
    width: document.documentElement.scrollWidth,
    image: (() => { const image = document.querySelector("img"); return image ? image.complete && image.naturalWidth > 0 : false; })(),
  }));
  const height = Math.min(3000, Math.max(200, content.bottom));
  await page.cdp("Emulation.setDeviceMetricsOverride", { width: item.width, height, deviceScaleFactor: 1, mobile: false });
  await page.waitForTimeout(300);
  await fs.rm(item.out, { force: true });
  try {
    await page.screenshot({ path: item.out });
  } catch (error) {
    // The screenshot call can time out once on a busy browser; retry a single time.
    await page.waitForTimeout(1000);
    await page.screenshot({ path: item.out });
  }
  return { ...item, ok: true, height, content_height: content.bottom, content_width: content.width, image_loaded: content.image };
}

export async function run(jobUrl, helpers = {}) {
  const fs = await import("node:fs/promises");
  const makeSpace = helpers.taskSpace || globalThis.taskSpace;
  const job = JSON.parse(await fs.readFile(new URL(jobUrl), "utf8"));
  const output = { kind: job.kind, started_at: new Date().toISOString(), items: [] };
  const save = () => fs.writeFile(new URL(job.result_url), JSON.stringify(output, null, 2), "utf8");
  const task = await makeSpace(job.space_name);
  const page = task.page("p1");
  try {
    for (const item of job.items) {
      try {
        output.items.push(job.kind === "render" ? await renderPage(fs, page, item) : await openPage(page, item, job.limits));
      } catch (error) {
        output.items.push({ ...item, ok: false, status: "failed", error: message(error) });
      }
      await save();
    }
  } finally {
    await page.cdp("Emulation.clearDeviceMetricsOverride", {}).catch(() => {});
    output.finished_at = new Date().toISOString();
    await save();
    await task.finish({ keep: [] }).catch(() => {});
  }
  console.log("EGO_PAGES_DONE");
}
