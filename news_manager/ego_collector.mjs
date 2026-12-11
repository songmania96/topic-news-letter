// Fixed, host-owned paper collector for the news manager (started by news_manager/papers.py).
//
// The AI model never controls this browser. For each DOI the script opens the article in the
// user's ego lite browser, waits passively for any automatic site check, saves the article text,
// its tables, every main-text figure image and the supplementary files, and renders supplementary
// PDF pages to PNG images. When the web page carries no full text (an accepted manuscript), it
// saves the publisher's PDF of the article instead and renders its pages. It never clicks inside a
// page, never signs in and never interacts with a check page or CAPTCHA: such papers are recorded
// as "blocked" and left alone.

const CHECK_TITLE = /잠시만 기다리십시오|just a moment|attention required|보안 확인|checking your browser|please wait\.\.\./i;
const BOT_TEXT = /are you a robot|verify you are human|사람인지 확인|captcha|unusual traffic|access denied|request unsuccessful|press (&|and) hold/i;
const SI_EXCLUDE = /peer review|reporting summary|source data|video|movie|\.(mp4|avi|mov|wmv|mpe?g)(\?|$)/i;
const SI_MAIN = /supplementary information|supporting information|suppmat|_si_|si_00\d|moesm1_|electronic supplementary|\besi\b|mmc1\./i;
const DOC_FILE = /\.(pdf|docx?)(\?|$)/i;
const SHEET_FILE = /\.(xlsx?|csv|tsv)(\?|$)/i;
const DATA_FILE = /\.(txt|dat|cif|xyz|json|zip)(\?|$)/i;
const TEXT_FILE = /\.(txt|csv|tsv|dat|cif|xyz|json|md|mol2?|pdb|sdf|inp|out|log)(\?|$)/i;

export function pad(value, width = 2) {
  return String(value).padStart(width, "0");
}

export function sanitizeName(name) {
  const cleaned = String(name || "file").replace(/[?#].*$/, "").replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^[._]+/, "");
  return (cleaned || "file").slice(-80);
}

export function sniff(bytes) {
  const head = Buffer.from(bytes.subarray(0, 16));
  const ascii = head.toString("latin1");
  if (ascii.startsWith("%PDF")) return "pdf";
  if (head[0] === 0x50 && head[1] === 0x4b) return "zip";
  if (head[0] === 0xff && head[1] === 0xd8) return "jpeg";
  if (head.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) return "png";
  if (ascii.startsWith("GIF8")) return "gif";
  if (ascii.startsWith("RIFF") && ascii.slice(8, 12) === "WEBP") return "webp";
  if (head[0] === 0xd0 && head[1] === 0xcf && head[2] === 0x11 && head[3] === 0xe0) return "ole";
  if (/^\s*<(!doctype|html|\?xml|head|body)/i.test(ascii)) return "html";
  return "unknown";
}

export const IMAGE_KINDS = new Set(["jpeg", "png", "gif", "webp"]);
export const EXTENSIONS = { jpeg: ".jpg", png: ".png", gif: ".gif", webp: ".webp", pdf: ".pdf" };

// Plain text (CSV, CIF, XYZ, ...) has no magic number: no NUL bytes and almost only printable characters.
export function looksText(bytes) {
  const head = Buffer.from(bytes.subarray(0, 65536));
  if (!head.length || head.includes(0)) return false;
  let printable = 0;
  for (const byte of head) {
    if (byte === 9 || byte === 10 || byte === 13 || (byte >= 32 && byte !== 127)) printable += 1;
  }
  return printable / head.length >= 0.97;
}

// Order supplementary links: the main SI document first, then other documents, data files and spreadsheets.
// Peer-review files, reporting summaries, source-data spreadsheets and videos are left out.
export function rankSupplements(links) {
  const seen = new Set();
  const kept = [];
  for (const link of links) {
    const key = link.href;
    if (seen.has(key) || SI_EXCLUDE.test(`${link.label} ${link.href} ${link.filename || ""}`)) continue;
    seen.add(key);
    const name = link.filename || link.href;
    const text = `${link.label} ${link.filename} ${link.href}`;
    const sheet = SHEET_FILE.test(name);
    const data = DATA_FILE.test(name);
    const document = DOC_FILE.test(name) || (!sheet && !data && /downloadSupplement|suppl_file|esm\/|article-supplement\//i.test(link.href));
    const score = (SI_MAIN.test(text) ? 0 : 10) + (document ? 0 : sheet ? 20 : 15);
    kept.push({ ...link, score });
  }
  return kept.sort((a, b) => a.score - b.score);
}

// The file name of a supplementary link. Silverchair sites (ACS, RSC) link '/article-supplement/<id>/<type>/<name>/'.
export function supplementName(href) {
  try {
    const parsed = new URL(href);
    const silver = parsed.pathname.match(/\/article-supplement\/\d+\/([A-Za-z0-9]+)\/([^/]+)\/?$/);
    if (silver) return `${decodeURIComponent(silver[2].replace(/\+/g, " "))}.${silver[1].toLowerCase()}`;
    return parsed.searchParams.get("file") || decodeURIComponent(parsed.pathname.split("/").pop() || "");
  } catch (error) {
    return "";
  }
}

// Silverchair's 'download slide' link carries the signed URL of the full-size figure: '...?image=<url>&sec=...'.
export function silverchairImage(href) {
  const match = String(href || "").match(/[?&]image=(https?:\/\/.+?)(?:&(?:sec|ar|xsltPath|imagename|siteId)=|$)/);
  return match ? match[1] : null;
}

// Runs inside the article page: text, tables, figures (with publisher-specific high-resolution upgrades), SI links
// and the publisher's PDF link. Functions run by page.evaluate must be self-contained, so the helpers live inside.
export function extractArticle() {
  const host = location.host;
  const norm = (value) => (value || "").replace(/\u00a0/g, " ").replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  const line = (value) => norm(value).replace(/\s*\n\s*/g, " ");
  const words = (value) => (value.match(/\S+/g) || []).length;
  // ACS and RSC moved to the Silverchair platform in 2026: body in div#ContentColumn, abstract in section.abstract.
  const silverchair = { abstract: ["section.abstract"], body: ["div#ContentColumn", "div.article-body", "div.widget-ArticleFulltext"] };
  const rules = [
    { host: /(^|\.)nature\.com$/, abstract: ["#Abs1-content", "section[data-title='Abstract']"], body: ["div.c-article-body"] },
    { host: /(^|\.)wiley\.com$/, abstract: ["section.article-section__abstract"], body: ["section.article-section__full"] },
    { host: /(^|\.)acs\.org$/, abstract: [...silverchair.abstract, "div.article_abstract", "#abstractBox"],
      body: [...silverchair.body, "div.hlFld-Fulltext", "div.article_content-left", "div.article_content"] },
    { host: /(^|\.)rsc\.org$/, abstract: [...silverchair.abstract, "div.capsule__text", "div.abstract"],
      body: [...silverchair.body, "div#pnlArticleContent", "div.article__body"] },
    { host: /(^|\.)science\.org$/, abstract: ["section#abstract", "div#abstracts"], body: ["section#bodymatter", "div.article__body"] },
  ];
  const rule = rules.find((item) => item.host.test(host)) || {};
  const pick = (selectors) => {
    let best = null;
    for (const selector of selectors) {
      for (const element of document.querySelectorAll(selector)) {
        if (element.closest("header, footer, nav")) continue;
        const text = norm(element.innerText);
        if (!best || text.length > best.text.length) best = { selector, text, element };
      }
    }
    return best;
  };
  const abstract = pick(rule.abstract || ["section.abstract", "div.abstract", "#abstract", "[class*=abstract]"]);
  const body = pick([...(rule.body || []), "article", "main"]) || { selector: "body", text: norm(document.body.innerText), element: document.body };

  const imageCandidates = (img, container) => {
    const candidates = [];
    const add = (value) => {
      if (!value || value.startsWith("data:") || /preloader|spacer|blank\.gif/i.test(value)) return;
      try {
        const absolute = new URL(value, location.href).href;
        if (!candidates.includes(absolute)) candidates.push(absolute);
      } catch (error) { /* ignore malformed */ }
    };
    for (const anchor of container.querySelectorAll("a[href]")) {
      const href = anchor.getAttribute("href") || "";
      if (/\.(jpe?g|png|gif|webp)(\?|$)/i.test(href)) add(href);
    }
    add(img.getAttribute("data-lg-src"));
    add(img.getAttribute("data-hi-res-src"));
    add(img.getAttribute("data-original"));
    const srcset = img.getAttribute("srcset");
    if (srcset) {
      const best = srcset.split(",").map((part) => part.trim().split(/\s+/)).sort((a, b) => parseFloat(b[1] || 0) - parseFloat(a[1] || 0))[0];
      if (best) add(best[0]);
    }
    add(img.getAttribute("data-src"));
    const displayed = img.currentSrc || img.src;
    const lazy = Boolean(img.getAttribute("data-src")) && /preloader|spacer|blank\.gif|^data:/i.test(displayed || "");
    add(displayed);
    const upgraded = [];
    for (const anchor of container.querySelectorAll("a[href*='image=']")) {  // Silverchair: signed full-size figure URL
      const match = (anchor.getAttribute("href") || "").match(/[?&]image=(https?:\/\/.+?)(?:&(?:sec|ar|xsltPath|imagename|siteId)=|$)/);
      if (match) upgraded.push(match[1]);
    }
    for (const url of candidates) {
      if (/media\.springernature\.com\/(lw\d+|m\d+|w\d+h\d+)\//.test(url)) {
        upgraded.push(url.replace(/\/(lw\d+|m\d+|w\d+h\d+)\//, "/full/").replace(/\?as=webp$/, ""));
      }
      if (/\/asset\/images\/medium\//.test(url)) {
        const large = url.replace("/asset/images/medium/", "/asset/images/large/");
        upgraded.push(large.replace(/\.gif(\?|$)/i, ".jpg$1"), large.replace(/\.gif(\?|$)/i, ".jpeg$1"));
      }
      if (/rsc\.org\/image\/article\/.+-f\d+\.gif$/i.test(url)) upgraded.push(url.replace(/(-f\d+)\.gif$/i, "$1_hi-res.gif"));
    }
    const ordered = [...upgraded, ...candidates].filter((value, index, all) => all.indexOf(value) === index).slice(0, 6);
    return { ordered, displayed, upgraded: upgraded.length, lazy };
  };

  const FIGURE_LABEL = /^(?:Extended Data\s+)?(?:Fig(?:ure)?\.?|Scheme|Chart)\s*S?\d+[a-z]?/i;
  const GRAPHICAL = "section.article-section__abstract, section.abstract, div.abstract, #abstract, [class*='graphical' i], [id*='graphical' i]";
  const figures = [];
  const seen = new Set();
  const byImage = new Map();  // Nature (gallery) and Silverchair (modal) pages repeat each figure: keep one
  for (const node of document.querySelectorAll("figure, div.c-article-section__figure")) {
    const container = node.closest("div.c-article-section__figure") || node;
    const img = container.querySelector("img");
    if (!img || seen.has(container) || container.closest("header, footer, nav, div.table-wrap, div.article-table-content")) continue;
    seen.add(container);
    const captionParts = [container.querySelector("figcaption"), container.querySelector(".c-article-section__figure-description")]
      .filter(Boolean).map((element) => norm(element.innerText));
    let caption = [...new Set(captionParts)].join("\n").slice(0, 4000);
    const { ordered, displayed, upgraded, lazy } = imageCandidates(img, container);
    const natural = [img.naturalWidth || 0, img.naturalHeight || 0];
    if (natural[0] && natural[0] < 120 && !upgraded && !lazy) continue;  // icons and logos
    let label = (caption.match(FIGURE_LABEL) || [null])[0];
    const labelNode = container.querySelector(".fig-label, .figure-label");
    if (!label && labelNode) {
      label = (line(labelNode.innerText).match(FIGURE_LABEL) || [null])[0];
      if (label) caption = `${label} ${caption}`.trim();
    }
    if (!label && container.closest(GRAPHICAL)) label = "Graphical abstract";  // an unnumbered picture in the abstract
    const imageKey = (ordered[0] || displayed || "").split("?")[0];
    const earlier = byImage.get(imageKey);
    if (earlier) {
      if (caption.length > earlier.caption.length) earlier.caption = caption;
      earlier.label = earlier.label || label;
      continue;
    }
    const entry = { label, caption, candidates: ordered, displayed, natural };
    byImage.set(imageKey, entry);
    figures.push(entry);
  }

  // Tables: the text of every visible table in the article body, and the picture of image-only tables.
  const TABLE_LABEL = /(?:Extended Data\s+)?Table\s*S?\d+[A-Za-z]?/i;
  const WRAPS = "div.table-wrap, div.article-table-content, div.c-article-table, div.c-article-table-container, figure, section.table, div.table, [class*='table-wrap' i], [class*='tableWrap' i]";
  const CAPTIONS = ".table-wrap-title, header.article-table-caption, .article-table-caption, figcaption, .c-article-table__figcaption, caption, [class*='caption' i]";
  const FOOTERS = ".table-wrap-foot, .article-section__table-footnotes, .c-article-table-footer, tfoot, [class*='table-foot' i], [class*='footnote' i]";
  const tables = [];
  const wraps = new Set();
  for (const table of (body.element || document).querySelectorAll("table")) {
    if (table.closest("header, footer, nav, .table-modal, .reveal-modal, [aria-hidden='true']") || table.parentElement?.closest("table")) continue;
    if (!table.getClientRects().length) continue;  // a hidden copy
    const wrap = table.closest(WRAPS) || table;
    if (wraps.has(wrap)) continue;
    wraps.add(wrap);
    const captionNode = wrap.querySelector(CAPTIONS) || table.querySelector("caption");
    let caption = captionNode ? line(captionNode.innerText).slice(0, 2500) : "";
    const label = (caption.match(TABLE_LABEL) || line(wrap.innerText).slice(0, 300).match(TABLE_LABEL) || [null])[0];
    if (label && !caption.includes(label)) caption = `${label} ${caption}`.trim();
    const rows = [];
    let widest = 0;
    for (const row of table.querySelectorAll("tr")) {
      const cells = [...row.children].filter((cell) => cell.tagName === "TD" || cell.tagName === "TH").map((cell) => line(cell.innerText));
      widest = Math.max(widest, cells.length);
      if (cells.some(Boolean)) rows.push(cells.join(" | "));
    }
    const images = [...table.querySelectorAll("img")].map((img) => imageCandidates(img, img.parentElement || table)).filter((item) => item.ordered.length);
    if (!label && (rows.length < 2 || widest < 2) && !images.length) continue;  // layout tables
    const footer = wrap.querySelector(FOOTERS);
    tables.push({ label, caption, rows: rows.slice(0, 400), rowCount: rows.length, notes: footer ? line(footer.innerText).slice(0, 2000) : "",
      images: images.slice(0, 2).map((item) => ({ candidates: item.ordered, displayed: item.displayed })) });
  }
  // Nature shows only the caption in the article and the table itself on '/articles/<id>/tables/<n>'.
  const tableLinks = [];
  for (const stub of document.querySelectorAll("div.c-article-table")) {
    if (stub.querySelector("table") || stub.closest("header, footer, nav")) continue;
    const anchor = [...stub.querySelectorAll("a[href*='/tables/']")].find((item) => /\/tables\/\d+\/?$/.test(item.href));
    if (!anchor || tableLinks.some((item) => item.href === anchor.href)) continue;
    const captionNode = stub.querySelector("figcaption, [class*='caption' i]") || stub;
    const caption = line(captionNode.innerText).replace(/\s*Full size table\s*$/i, "").slice(0, 2500);
    tableLinks.push({ href: anchor.href, label: (caption.match(TABLE_LABEL) || [null])[0], caption });
  }

  const supplements = [];
  const byHref = new Map();
  const siHref = /static-content\.springer\.com\/esm\/|\/action\/downloadSupplement|\/doi\/suppl\/|suppl_file|suppdata|mmc\d+\.|\/article-supplement\//i;
  const siText = /supplementary|supporting information|electronic supplementary|\besi\b/i;
  const SI_SECTION = "#supplementary-data, .dataSuppLink, section.article-section__supporting, #support-information-section, [class*='supplementary' i], [id*='suppl' i]";
  for (const anchor of document.querySelectorAll("a[href]")) {
    const href = anchor.href;
    if (!/^https?:/.test(href) || href.includes("#")) continue;
    const label = norm(anchor.innerText || anchor.getAttribute("aria-label") || "").slice(0, 160);
    const fileLike = /\.(pdf|docx?|xlsx?|zip|csv|tsv|txt|dat|cif|xyz|json)(\?|$)/i.test(href) || /downloadSupplement|suppl_file|esm\/|\/article-supplement\//i.test(href);
    if (!fileLike || !(siHref.test(href) || siText.test(label))) continue;
    const inSection = Boolean(anchor.closest(SI_SECTION));
    const earlier = byHref.get(href);
    if (earlier) {  // in-text mentions ('Supporting Information Table S1') repeat the link: keep the SI list's label
      if (inSection && !earlier.inSection && label) Object.assign(earlier, { label, inSection });
      continue;
    }
    let filename = "";
    try {
      const parsed = new URL(href);
      const silver = parsed.pathname.match(/\/article-supplement\/\d+\/([A-Za-z0-9]+)\/([^/]+)\/?$/);
      filename = silver ? `${decodeURIComponent(silver[2].replace(/\+/g, " "))}.${silver[1].toLowerCase()}`
        : parsed.searchParams.get("file") || decodeURIComponent(parsed.pathname.split("/").pop() || "");
    } catch (error) { /* ignore */ }
    const entry = { href, label, filename, inSection };
    byHref.set(href, entry);
    supplements.push(entry);
  }

  // The article's own PDF: citation_pdf_url first, then the page's 'Download PDF' links on the same site (a Nature
  // accepted article preview names the article page in citation_pdf_url and offers the manuscript as '..._reference.pdf').
  const pdfUrls = [];
  const addPdf = (value) => {
    try {
      const absolute = new URL(value, location.href).href;
      if (/^https?:/.test(absolute) && absolute.split("#")[0] !== location.href.split("#")[0] && !pdfUrls.includes(absolute)) pdfUrls.push(absolute);
    } catch (error) { /* ignore malformed */ }
  };
  const meta = document.querySelector("meta[name='citation_pdf_url']");
  if (meta && meta.content) addPdf(meta.content);
  for (const anchor of document.querySelectorAll("a[href]")) {
    let parsed = null;
    try { parsed = new URL(anchor.href); } catch (error) { continue; }
    const text = line(anchor.innerText || anchor.getAttribute("aria-label") || "");
    if (parsed.host !== host || siHref.test(anchor.href) || /supplement|supporting|peer review|reporting summary|source data/i.test(text)) continue;
    if (/download (the )?pdf|open the pdf|view pdf|article pdf|^pdf$/i.test(text) || /\/(doi\/)?(pdf|epdf|pdfdirect)\/|article-pdf|\.pdf$/i.test(parsed.pathname)) addPdf(anchor.href);
  }
  const pdfUrl = pdfUrls[0] || null;
  const head = norm(document.body.innerText).slice(0, 6000);
  const paywall = (head.match(/access through your institution|purchase pdf|buy (this )?article|get access|rent this article|log in via your institution|purchase this article|check access|subscribe to (this )?journal/i) || [null])[0];
  const titleNode = document.querySelector("h1");
  return {
    url: location.href, host, title: norm(titleNode ? titleNode.innerText : document.title).slice(0, 400),
    abstract: abstract ? abstract.text : "", body: body.text, bodySelector: body.selector,
    abstractWords: abstract ? words(abstract.text) : 0, bodyWords: words(body.text),
    figures, tables, tableLinks, supplements, paywall, pdfUrl, pdfUrls: pdfUrls.slice(0, 4),
  };
}

// Runs inside a table page ('/articles/<id>/tables/<n>'): the table text, or its picture when the table is an image.
export function extractTablePage() {
  const line = (value) => (value || "").replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
  const container = document.querySelector("div.c-article-table-container, main, article") || document.body;
  const rows = [];
  for (const table of container.querySelectorAll("table")) {
    if (!table.getClientRects().length) continue;
    for (const row of table.querySelectorAll("tr")) {
      const cells = [...row.children].filter((cell) => cell.tagName === "TD" || cell.tagName === "TH").map((cell) => line(cell.innerText));
      if (cells.some(Boolean)) rows.push(cells.join(" | "));
    }
  }
  const images = [];
  for (const img of container.querySelectorAll("div.c-article-table-image img, img")) {
    if ((img.naturalWidth || 0) < 200 || img.closest("header, footer, nav")) continue;
    const candidates = [];
    for (const value of [img.getAttribute("data-src"), img.currentSrc, img.src]) {
      if (!value || value.startsWith("data:")) continue;
      const absolute = new URL(value, location.href).href;
      if (/media\.springernature\.com\/(lw\d+|m\d+|w\d+h\d+)\//.test(absolute)) {
        candidates.push(absolute.replace(/\/(lw\d+|m\d+|w\d+h\d+)\//, "/full/").replace(/\?as=webp$/, ""));
      }
      candidates.push(absolute);
    }
    images.push({ candidates: [...new Set(candidates)].slice(0, 4), displayed: img.currentSrc || img.src });
    if (images.length >= 2) break;
  }
  const footer = container.querySelector(".c-article-table-footer, [class*='footnote' i]");
  return { rows: rows.slice(0, 400), rowCount: rows.length, images, notes: footer ? line(footer.innerText).slice(0, 2000) : "" };
}

function message(error) {
  return String(error?.message || error).replace(/\s+/g, " ").slice(0, 200);
}

function progress(text) {
  console.log("PROGRESS " + JSON.stringify({ message: text }));
}

async function head(fs, path) {
  const handle = await fs.open(path, "r");
  try {
    const buffer = Buffer.alloc(16);
    await handle.read(buffer, 0, 16, 0);
    return buffer;
  } finally {
    await handle.close();
  }
}

async function nodeFetchToFile(fs, url, target, maxBytes, timeoutMs) {
  const response = await fetch(url, { redirect: "follow", signal: AbortSignal.timeout(timeoutMs) });
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    return { ok: false, status: response.status };
  }
  const declared = Number(response.headers.get("content-length") || 0);
  if (declared > maxBytes) {
    await response.body?.cancel().catch(() => {});
    return { ok: false, status: response.status, reason: "too_large" };
  }
  const chunks = [];
  let total = 0;
  for await (const chunk of response.body) {
    total += chunk.length;
    if (total > maxBytes) return { ok: false, status: response.status, reason: "too_large" };
    chunks.push(chunk);
  }
  const data = Buffer.concat(chunks);
  await fs.writeFile(target, data);
  return { ok: true, status: response.status, kind: sniff(data), bytes: data.length };
}

async function pageFetchToFile(fs, page, url, target, timeoutMs) {
  const response = await page.fetch(url, { saveAs: target, timeout: timeoutMs });
  const stat = await fs.stat(target).catch(() => null);
  if (!response.ok || !stat) {
    await fs.rm(target, { force: true });
    return { ok: false, status: response.status };
  }
  return { ok: true, status: response.status, kind: sniff(await head(fs, target)), bytes: stat.size };
}

async function saveImage(fs, page, figure, base, host) {
  const attempts = [];
  for (const url of figure.candidates) {
    const temp = `${base}.part`;
    try {
      const sameHost = new URL(url).host === host;
      const result = sameHost
        ? await pageFetchToFile(fs, page, url, temp, 30000)
        : await nodeFetchToFile(fs, url, temp, 40 * 1024 * 1024, 30000);
      attempts.push(result.status || result.reason || "fail");
      if (result.ok && IMAGE_KINDS.has(result.kind)) {
        const file = base + EXTENSIONS[result.kind];
        await fs.rename(temp, file);
        return { ok: true, file, url, bytes: result.bytes, kind: result.kind };
      }
    } catch (error) {
      attempts.push(message(error).slice(0, 60));
    }
    await fs.rm(temp, { force: true });
  }
  // Last resort: the image the page already displays, read from the browser's memory cache (no new request).
  try {
    const tree = await page.cdp("Page.getFrameTree", {});
    const content = await page.cdp("Page.getResourceContent", { frameId: tree.frameTree.frame.id, url: figure.displayed });
    const data = Buffer.from(content.content, content.base64Encoded ? "base64" : "utf8");
    const kind = sniff(data);
    if (IMAGE_KINDS.has(kind)) {
      const file = base + EXTENSIONS[kind];
      await fs.writeFile(file, data);
      return { ok: true, file, url: figure.displayed, bytes: data.length, kind, via: "cache" };
    }
  } catch (error) {
    attempts.push("cache: " + message(error).slice(0, 60));
  }
  return { ok: false, attempts };
}

async function navigationDownload(fs, page, url, target, maxBytes) {
  const waiting = page.waitForEvent("download", { timeout: 60000 }).catch(() => null);
  await page.goto(url, { timeout: 60000 }).catch(() => {});
  const download = await waiting;
  if (!download) {
    const title = await page.title().catch(() => "");
    return { ok: false, reason: CHECK_TITLE.test(title) ? "site_check" : "no_download" };
  }
  const name = sanitizeName(download.suggestedFilename());
  const file = `${target}-${name}`;
  await download.saveAs(file);
  const stat = await fs.stat(file);
  if (stat.size > maxBytes) {
    await fs.rm(file, { force: true });
    return { ok: false, reason: "too_large" };
  }
  return { ok: true, file, kind: sniff(await head(fs, file)), bytes: stat.size, via: "download" };
}

async function headBytes(fs, path, size) {
  const handle = await fs.open(path, "r");
  try {
    const buffer = Buffer.alloc(size);
    const { bytesRead } = await handle.read(buffer, 0, size, 0);
    return buffer.subarray(0, bytesRead);
  } finally {
    await handle.close();
  }
}

// A data file without a magic number (CSV, CIF, TXT, ...) counts as "text" when its name and content say so.
async function fileKind(fs, file, kind, name) {
  if (kind !== "unknown" || !TEXT_FILE.test(`${name} ${file}`)) return kind;
  return looksText(await headBytes(fs, file, 65536)) ? "text" : kind;
}

async function saveSupplement(fs, page, link, siDir, index, host, limits) {
  const base = `${siDir}/${pad(index)}`;
  const name = sanitizeName(link.filename || link.href.split("/").filter(Boolean).pop());
  const target = `${base}-${name}`;
  const attempts = [];
  const sameHost = new URL(link.href).host === host;
  const tries = sameHost ? ["page", "navigate"] : ["node", "navigate"];
  for (const how of tries) {
    try {
      let result;
      if (how === "node") result = await nodeFetchToFile(fs, link.href, target, limits.si_bytes, 120000);
      else if (how === "page") result = await pageFetchToFile(fs, page, link.href, target, 120000);
      else result = await navigationDownload(fs, page, link.href, base, limits.si_bytes);
      if (result.ok && result.bytes > limits.si_bytes) {
        await fs.rm(result.file || target, { force: true });
        attempts.push(`${how}:too_large`);
        continue;
      }
      if (result.ok) {
        let file = result.file || target;
        const kind = await fileKind(fs, file, result.kind, name);
        if (kind !== "html" && kind !== "unknown") {
          if (kind === "pdf" && !/\.pdf$/i.test(file)) {  // the browser's PDF viewer needs the extension
            await fs.rename(file, file + ".pdf");
            file += ".pdf";
          }
          return { ok: true, file, kind, bytes: result.bytes, via: result.via || how };
        }
        await fs.rm(file, { force: true });
        attempts.push(`${how}:${kind}`);
        continue;
      }
      attempts.push(`${how}:${result.reason || result.status || result.kind}`);
    } catch (error) {
      attempts.push(`${how}:${message(error).slice(0, 80)}`);
    }
  }
  return { ok: false, attempts };
}

// Notes never carry signed addresses: drop query strings from anything recorded about a request.
function unsigned(text) {
  return String(text).replace(/\?[^\s"'<>]*/g, "?…");
}

// Opening the PDF like a reader does: it downloads, or it opens in the browser's viewer at its final address, often a
// signed CDN URL that window.fetch could not follow from the article page (CORS). Take the file from the download, from
// that final address, or from the viewer's own copy. Nothing on the page is clicked.
async function pdfByNavigation(fs, page, url, target, limits) {
  const waiting = page.waitForEvent("download", { timeout: 15000 }).catch(() => null);
  await page.goto(url, { timeout: 60000 }).catch(() => {});
  const download = await Promise.race([waiting, page.waitForTimeout(5000).then(() => null)]);
  if (download) {
    await download.saveAs(target);
    const stat = await fs.stat(target);
    return { ok: true, kind: sniff(await head(fs, target)), bytes: stat.size, via: "download" };
  }
  const finalUrl = await page.url();
  const tries = [];
  if (/^https?:/.test(finalUrl) && finalUrl !== url) {
    try {
      const result = await nodeFetchToFile(fs, finalUrl, target, limits.si_bytes, 120000);
      if (result.ok && result.kind === "pdf") return { ...result, via: "final_url" };
      tries.push(`final_url:${result.reason || (result.ok ? result.kind : result.status)}`);
    } catch (error) {
      tries.push("final_url:" + message(error).slice(0, 40));
    }
    await fs.rm(target, { force: true });
  }
  try {
    const tree = await page.cdp("Page.getFrameTree", {});
    const content = await page.cdp("Page.getResourceContent", { frameId: tree.frameTree.frame.id, url: finalUrl });
    const data = Buffer.from(content.content, content.base64Encoded ? "base64" : "utf8");
    const kind = sniff(data);
    if (kind === "pdf" && data.length <= limits.si_bytes) {
      await fs.writeFile(target, data);
      return { ok: true, kind, bytes: data.length, via: "viewer" };
    }
    tries.push(`viewer:${kind}`);
  } catch (error) {
    tries.push("viewer:" + message(error).slice(0, 40));
  }
  return { ok: false, reason: tries.join(",") || "no_pdf" };
}

// The publisher's PDF of the article, for pages that carry no full text such as accepted manuscripts: each address the
// page offers (citation_pdf_url, then its 'Download PDF' links) by fetch, then by opening it.
async function saveArticlePdf(fs, page, urls, dir, host, limits) {
  const target = `${dir}/article.pdf`;
  const attempts = [];
  for (const url of urls.slice(0, 3)) {
    const sameHost = new URL(url).host === host;
    for (const how of [...(sameHost ? ["page", "node"] : ["node", "page"]), "open"]) {
      try {
        const result = how === "page" ? await pageFetchToFile(fs, page, url, target, 120000)
          : how === "node" ? await nodeFetchToFile(fs, url, target, limits.si_bytes, 120000)
          : await pdfByNavigation(fs, page, url, target, limits);
        if (result.ok && result.kind === "pdf" && result.bytes <= limits.si_bytes) {
          return { ok: true, file: target, url: unsigned(url), bytes: result.bytes, via: result.via || how };
        }
        attempts.push(`${how}:${result.reason || (result.ok ? result.kind : result.status)}`);
      } catch (error) {
        attempts.push(`${how}:${message(error).slice(0, 60)}`);
      }
      await fs.rm(target, { force: true });
    }
  }
  return { ok: false, url: urls[0] ? unsigned(urls[0]) : null, attempts: attempts.map(unsigned) };
}

// Wait out the automatic site check and any redirect that follows it.
async function settle(page, limits) {
  await page.waitForLoadState("load", { timeout: 30000 }).catch(() => {});
  const started = Date.now();
  while (CHECK_TITLE.test(await page.title().catch(() => "")) && Date.now() - started < limits.interstitial_ms) {
    await page.waitForTimeout(2000);
  }
  await page.waitForLoadState("load", { timeout: 30000 }).catch(() => {});
}

// A page that is still navigating (interstitial, redirect) makes evaluate fail: wait and try again.
async function evaluateWithRetry(page, fn, attempts = 3) {
  let failure = null;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      return await page.evaluate(fn);
    } catch (error) {
      failure = error;
      await page.waitForTimeout(3000);
      await page.waitForLoadState("load", { timeout: 20000 }).catch(() => {});
    }
  }
  throw failure;
}

export function tablesText(tables) {
  return tables.map((table, index) => {
    const lines = [table.caption || table.label || `Table ${index + 1}`];
    lines.push(...(table.rows || []));
    if ((table.rowCount || 0) > (table.rows || []).length) lines.push(`... (${table.rowCount - table.rows.length} more rows not shown)`);
    if (!(table.rows || []).length) lines.push(table.image?.ok ? "[the table is a picture: see the attached table image]" : "[table content not available]");
    if (table.notes) lines.push("Notes: " + table.notes);
    return lines.join("\n");
  }).join("\n\n");
}

async function collectPaper(fs, page, paper, limits) {
  const dir = paper.dir;
  await fs.mkdir(`${dir}/figures`, { recursive: true });
  await fs.mkdir(`${dir}/si`, { recursive: true });
  const result = { doi: paper.doi, status: "failed", notes: [], figures: [], tables: [], supplements: [] };
  const deadline = Date.now() + limits.paper_seconds * 1000;
  const fullWords = limits.full_text_words || 1200;
  try {
    await page.goto("https://doi.org/" + encodeURI(paper.doi), { timeout: 60000 });
  } catch (error) {
    result.notes.push("open_failed: " + message(error));
    return result;
  }
  await settle(page, limits);
  const look = () => evaluateWithRetry(page, () => ({ title: document.title, text: (document.body ? document.body.innerText : "").slice(0, 3000) }));
  const checking = (seen) => CHECK_TITLE.test(seen.title) || BOT_TEXT.test(`${seen.title} ${seen.text}`);
  let first = await look();
  if (checking(first)) {
    // Such a check often clears by itself a little later: open the article once more after a pause. Never click.
    progress(`사이트 확인 화면이 떠서 잠시 뒤 한 번 더 엽니다: ${paper.doi}`);
    await page.waitForTimeout(20000);
    await page.goto("https://doi.org/" + encodeURI(paper.doi), { timeout: 60000 }).catch(() => {});
    await settle(page, { ...limits, interstitial_ms: Math.max(limits.interstitial_ms || 0, 45000) });
    first = await look();
    if (!checking(first)) result.notes.push("site_check_cleared_on_retry");
  }
  result.url = await page.url();
  if (checking(first)) {
    result.status = "blocked";
    result.notes.push("site_check: the site asked for human verification; nothing was clicked");
    return result;
  }
  await page.evaluate(async () => {  // lazy-loaded figures appear only once scrolled into view
    for (let y = 0; document.body && y < document.body.scrollHeight; y += 1000) {
      window.scrollTo(0, y);
      await new Promise((resolve) => setTimeout(resolve, 120));
    }
    window.scrollTo(0, 0);
  }).catch(() => {});
  await page.waitForTimeout(1500);
  const info = await evaluateWithRetry(page, extractArticle);
  result.url = info.url;
  result.host = info.host;
  result.title = info.title;
  result.paywall = info.paywall;
  const mainText = [info.abstract ? "ABSTRACT\n" + info.abstract : "", "MAIN TEXT\n" + info.body].filter(Boolean).join("\n\n");
  await fs.writeFile(`${dir}/body.txt`, mainText.slice(0, 600000), "utf8");
  result.body = { file: `${dir}/body.txt`, words: info.bodyWords, abstract_words: info.abstractWords, selector: info.bodySelector };
  result.status = info.bodyWords >= fullWords ? "full" : (info.paywall ? "abstract_only" : "partial");
  progress(`그림 ${Math.min(info.figures.length, limits.figures)}개 저장 중: ${paper.doi}`);
  for (const [index, figure] of info.figures.slice(0, limits.figures).entries()) {
    if (Date.now() > deadline) {
      result.notes.push("time_budget: figures");
      break;
    }
    const saved = await saveImage(fs, page, figure, `${dir}/figures/fig${pad(index + 1)}`, info.host);
    result.figures.push({ label: figure.label, caption: figure.caption, natural: figure.natural, ...saved });
  }
  if (info.figures.length > limits.figures) result.notes.push(`figures_truncated: ${info.figures.length}`);
  // Tables in the page; a picture-only table is saved as an image while the article page is still open.
  const tables = info.tables.slice(0, limits.tables).map((table) => ({ ...table, source: "html" }));
  for (const [index, table] of tables.entries()) {
    if (!table.rows.length && table.images.length && Date.now() < deadline) {
      await fs.mkdir(`${dir}/tables`, { recursive: true });
      table.image = await saveImage(fs, page, table.images[0], `${dir}/tables/tab${pad(index + 1)}`, info.host);
    }
  }
  const links = rankSupplements(info.supplements).slice(0, limits.si_files);
  if (!links.length) result.notes.push("no_supplement_links_found");
  const ranked = rankSupplements(info.supplements);
  if (ranked.length > links.length) result.notes.push(`supplements_truncated: ${ranked.length}`);
  for (const [index, link] of links.entries()) {
    if (Date.now() > deadline) {
      result.notes.push("time_budget: supplements");
      break;
    }
    progress(`보충자료 받는 중 (${index + 1}/${links.length}): ${paper.doi}`);
    const saved = await saveSupplement(fs, page, link, `${dir}/si`, index + 1, info.host, limits);
    result.supplements.push({ label: link.label, url: link.href, ...saved });
  }
  if (info.bodyWords < fullWords && info.pdfUrls.length) {  // e.g. an accepted manuscript: the full text is only in the PDF
    progress(`웹페이지에 본문 전문이 없어 출판사 PDF 원고를 받는 중: ${paper.doi}`);
    result.article_pdf = await saveArticlePdf(fs, page, info.pdfUrls, dir, info.host, limits);
  }
  const room = Math.max(0, limits.tables - tables.length);
  for (const [index, stub] of info.tableLinks.slice(0, room).entries()) {  // Nature: tables on their own pages
    if (Date.now() > deadline) {
      result.notes.push("time_budget: tables");
      break;
    }
    progress(`표 페이지 여는 중 (${index + 1}/${Math.min(info.tableLinks.length, room)}): ${paper.doi}`);
    const table = { label: stub.label, caption: stub.caption, source: "table_page", url: stub.href, rows: [], rowCount: 0, notes: "" };
    try {
      await page.goto(stub.href, { timeout: 60000 });
      await settle(page, limits);
      await page.waitForTimeout(1000);
      const found = await evaluateWithRetry(page, extractTablePage);
      Object.assign(table, { rows: found.rows, rowCount: found.rowCount, notes: found.notes });
      if (!found.rows.length && found.images.length) {
        await fs.mkdir(`${dir}/tables`, { recursive: true });
        table.image = await saveImage(fs, page, found.images[0], `${dir}/tables/tab${pad(tables.length + 1)}`, new URL(stub.href).host);
      }
    } catch (error) {
      table.error = message(error).slice(0, 120);
    }
    tables.push(table);
  }
  const listed = info.tables.length + info.tableLinks.length;
  if (listed > tables.length) result.notes.push(`tables_truncated: ${listed}`);
  if (tables.length) {
    await fs.writeFile(`${dir}/body.txt`, (mainText.slice(0, 600000) + "\n\nTABLES\n" + tablesText(tables)).slice(0, 900000), "utf8");
  }
  result.tables = tables.map((table) => ({
    label: table.label, caption: (table.caption || "").slice(0, 2500), source: table.source, rows: table.rowCount || 0,
    ...(table.image ? { image: table.image } : {}), ...(table.error ? { error: table.error } : {}),
  }));
  return result;
}

async function renderPdf(fs, page, item, limits) {
  const { createHash } = await import("node:crypto");
  const { pathToFileURL } = await import("node:url");
  await fs.mkdir(item.out, { recursive: true });
  const target = item.remote_url || pathToFileURL(item.pdf).href;
  const cap = item.article ? (limits.article_pages || limits.pdf_pages) : limits.pdf_pages;
  await page.cdp("Emulation.setDeviceMetricsOverride", { width: 1240, height: 1754, deviceScaleFactor: 1, mobile: false });
  await page.goto("about:blank");
  await page.goto(`${target}#view=Fit`, { timeout: 90000 });
  await page.waitForTimeout(3500);
  const snapshot = await page.snapshot().catch(() => "");
  const match = snapshot.match(/text "\/"\s*\n\s*text "(\d{1,4})"/);
  const count = match ? Number(match[1]) : null;
  // Without the built-in viewer's page counter another PDF viewer (a browser extension) has the file, and it ignores
  // '#page=N': its screenshots would not be the pages. Make none rather than wrong ones.
  if (!count) return { pages: null, rendered: 0, files: [], truncated: false, error: "pdf_viewer_unrecognised" };
  const limit = Math.min(count || cap, cap);
  const files = [];
  let previous = null;
  for (let number = 1; number <= limit; number += 1) {
    await page.goto("about:blank");
    await page.goto(`${target}#page=${number}&view=Fit&toolbar=0`, { timeout: 90000 });
    await page.waitForTimeout(number === 1 ? 2500 : 1800);
    const path = `${item.out}/p${pad(number, 3)}.png`;
    await page.screenshot({ path });
    let data = await fs.readFile(path);
    if (data.length < 25000) {  // probably still rendering: wait once more
      await page.waitForTimeout(2500);
      await page.screenshot({ path });
      data = await fs.readFile(path);
    }
    const digest = createHash("sha256").update(data).digest("hex");
    if (!count && digest === previous) {  // past the last page
      await fs.rm(path, { force: true });
      break;
    }
    previous = digest;
    files.push(path);
  }
  return { pages: count, rendered: files.length, files, truncated: Boolean(count && count > limit) };
}

export async function run(jobUrl, helpers = {}) {
  const fs = await import("node:fs/promises");
  const makeSpace = helpers.taskSpace || globalThis.taskSpace;
  const job = JSON.parse(await fs.readFile(new URL(jobUrl), "utf8"));
  const limits = job.limits;
  const output = { started_at: new Date().toISOString(), papers: [], renders: [] };
  const save = () => fs.writeFile(new URL(job.result_url), JSON.stringify(output, null, 2), "utf8");
  const task = await makeSpace(job.space_name);
  const page = task.page("p1");
  try {
    for (const paper of job.papers) {
      progress(`논문 원문 여는 중: ${paper.doi}`);
      try {
        output.papers.push(await collectPaper(fs, page, paper, limits));
      } catch (error) {
        output.papers.push({ doi: paper.doi, status: "failed", notes: ["collector_error: " + message(error)], figures: [], tables: [], supplements: [] });
      }
      await save();
    }
    const pdfs = limits.render_pdfs === false ? [] : [...job.render];  // on Windows the host renders PDF pages itself
    for (const paper of limits.render_pdfs === false ? [] : output.papers) {
      if (paper.article_pdf?.ok) {
        pdfs.push({ doi: paper.doi, pdf: paper.article_pdf.file, out: paper.article_pdf.file.replace(/\.pdf$/i, "") + "-pages", article: true });
      }
      for (const supplement of paper.supplements || []) {
        if (supplement.ok && supplement.kind === "pdf") {
          pdfs.push({ doi: paper.doi, pdf: supplement.file, out: supplement.file.replace(/\.[^./\\]+$/, "") + "-pages" });
        }
      }
    }
    for (const item of pdfs) {
      progress(`${item.article ? "본문 PDF 원고" : "보충자료 PDF"} 페이지 이미지 만드는 중: ${item.doi}`);
      try {
        output.renders.push({ ...item, ...(await renderPdf(fs, page, item, limits)) });
      } catch (error) {
        output.renders.push({ ...item, error: message(error) });
      }
      await save();
    }
  } finally {
    await page.cdp("Emulation.clearDeviceMetricsOverride", {}).catch(() => {});
    output.finished_at = new Date().toISOString();
    await save();
    await task.finish({ keep: [] }).catch(() => {});
  }
  console.log("COLLECTOR_DONE");
}
