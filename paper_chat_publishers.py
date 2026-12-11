"""Read only identified, anonymous public article HTML on supported journal sites."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from http.client import HTTPException
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit
from urllib.request import build_opener, HTTPCookieProcessor, HTTPRedirectHandler, Request


HOSTS = {
    "www.nature.com": "nature",
    "www.sciencedirect.com": "elsevier",
    "onlinelibrary.wiley.com": "wiley",
    "chemistry-europe.onlinelibrary.wiley.com": "wiley",
    "advanced.onlinelibrary.wiley.com": "wiley",
    "pubs.acs.org": "acs",
}
DOI = re.compile(r"10\.\d{4,9}/[a-z0-9._();:/+-]{1,225}", re.I)
PII = re.compile(r"S[0-9X]{16}", re.I)
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
OMIT = {"script", "style", "noscript", "template", "nav", "aside", "footer", "figure", "table", "form"}
BACK = re.compile(r"^(references|bibliography|acknowledg|funding|author |ethics|"
                  r"additional information|supplementary|supporting information|data availability|"
                  r"rights and permissions|about this article|credit authorship|declaration of)", re.I)
LICENSE = re.compile(r"https?://creativecommons\.org/(?:licenses/[^/]+|publicdomain/zero)/[0-9.]+/?", re.I)
ACCESS_NOTICE = re.compile(r"^(?:this is a preview of subscription content|to (?:read|access) (?:the |this )?full"
                           r"(?:-| )text|(?:please )?(?:log|sign) in (?:to|via|through)|"
                           r"access (?:this article )?through your (?:institution|organization)|"
                           r"(?:purchase|rent) this article|you (?:do not|don't) (?:currently )?have access)", re.I)


def _site(url):
    """Redirects are restricted to public article paths as well as exact hostnames."""
    u = urlsplit(url)
    site = HOSTS.get(u.netloc.lower())
    if (u.scheme != "https" or not site or re.search(r"[\\\s\x00-\x1f]", url)
            or any(part in {".", ".."} for part in unquote(u.path).split("/"))):
        return ""
    if site == "elsevier":
        return site if re.fullmatch(r"/science/article/(?:abs/)?pii/S[0-9X]{16}/?", u.path, re.I) else ""
    if site == "nature":
        return site if re.fullmatch(r"/articles/[a-zA-Z0-9_.-]+/?", u.path) else ""
    return site if re.fullmatch(r"/doi/(?:full/|abs/)?10\.[0-9]+/[a-zA-Z0-9_.();:/+%-]+/?", u.path) else ""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _nature_transit(url, start):
    """Nature sets anonymous first-party cookies before serving even Creative Commons articles."""
    u = urlsplit(url)
    if (_site(start) != "nature" or u.scheme != "https" or u.netloc != "idp.nature.com"
            or u.fragment or len(url) > 4096 or re.search(r"[\\\s\x00-\x1f]", url)):
        return False
    query = parse_qs(u.query, max_num_fields=3)
    if query.get("redirect_uri") != [start]:
        return False
    if u.path == "/authorize":
        return query == {"response_type": ["cookie"], "client_id": ["grover"], "redirect_uri": [start]}
    return u.path == "/transit" and set(query) == {"redirect_uri", "code"} and len(query["code"]) == 1


def _fetch(url, limit, deadline, *, metadata=False):
    """No browser credentials, persistent cookies, arbitrary redirects, or unbounded downloads."""
    start = url
    # This cookie jar starts empty, is restricted to the Nature flow, and dies with this request.
    opener = (build_opener(_NoRedirect(), HTTPCookieProcessor()) if _site(start) == "nature"
              else build_opener(_NoRedirect()))
    for _ in range(5):
        transit = _nature_transit(url, start)
        if not (_site(url) or transit or (metadata and url.startswith("https://api.crossref.org/works/"))):
            raise ValueError("Unsupported article URL")
        timeout = min(6, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError
        req = Request(url, headers={"User-Agent": "ResearchNewsReader/1.0",
                                    "Accept": "application/json" if metadata else "text/html"})
        try:
            response = opener.open(req, timeout=timeout)
        except HTTPError as err:
            with err:
                if metadata or err.code not in (301, 302, 303, 307, 308) or not err.headers.get("Location"):
                    raise
                url = urljoin(url, err.headers["Location"])
            continue
        with response:
            if transit:
                raise ValueError("No article returned")
            types = {"application/json"} if metadata else {"text/html", "application/xhtml+xml"}
            if response.headers.get_content_type() not in types:
                raise ValueError("Unexpected source type")
            data = bytearray()
            while len(data) <= limit and time.monotonic() < deadline:
                chunk = response.read1(min(64_000, limit + 1 - len(data)))
                if not chunk:
                    return url, bytes(data)
                data.extend(chunk)
            raise ValueError("Source exceeded its budget")
    raise ValueError("Too many redirects")


def _start_url(doi, deadline):
    prefix, suffix = doi.split("/", 1)
    if prefix == "10.1038":
        return "https://www.nature.com/articles/" + quote(suffix, safe=""), False
    if prefix in {"10.1002", "10.1111", "10.1021"}:
        host = "pubs.acs.org" if prefix == "10.1021" else "onlinelibrary.wiley.com"
        return "https://" + host + "/doi/" + quote(doi, safe="/"), False
    if prefix != "10.1016":
        return "", False
    _, raw = _fetch("https://api.crossref.org/works/" + quote(doi, safe=""), 1_500_000, deadline, metadata=True)
    record = json.loads(raw)["message"]
    if record.get("DOI", "").lower() != doi:
        return "", False
    # Crossref's Elsevier primary landing URL contains the publisher's PII. Construct
    # the public page ourselves rather than fetching an arbitrary metadata field.
    landing = urlsplit(record.get("resource", {}).get("primary", {}).get("URL", ""))
    pii = landing.path.rstrip("/").rsplit("/", 1)[-1]
    if landing.hostname not in {"linkinghub.elsevier.com", "www.sciencedirect.com"} or not PII.fullmatch(pii):
        return "", False
    # Only a version-of-record CC licence already in force enables a body read.
    open_license = False
    for entry in record.get("license", []):
        if isinstance(entry, dict) and entry.get("content-version") == "vor" and LICENSE.fullmatch(str(entry.get("URL", ""))):
            try:
                start = date.fromisoformat(entry["start"]["date-time"][:10])
            except (KeyError, TypeError, ValueError):
                continue
            open_license |= start <= date.today()
    return "https://www.sciencedirect.com/science/article/pii/" + pii, open_license


@dataclass
class _Frame:
    tag: str
    region: str
    title: str
    hidden: bool
    license_section: bool = False


class _ArticleHTML(HTMLParser):
    """Capture paragraphs only inside a publisher's actual article/abstract containers."""
    def __init__(self, site):
        super().__init__(convert_charrefs=True)
        self.site = site
        self.stack = [_Frame("", "", "", False)]
        self.capture = None
        self.ids = set()
        self.licensed = False
        self.preview = False
        self.paragraphs = []
        self.last_title = ""
        self.abstract_meta = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        parent = self.stack[-1]
        classes = set((a.get("class") or "").lower().split())
        elem_id = (a.get("id") or "").lower()
        title = (a.get("data-title") or parent.title)[:280]
        license_section = (parent.license_section
                           or title.casefold() in {"rights and permissions", "open access", "copyright", "license"}
                           or bool(classes & {"article-license", "article__license", "article__copyright",
                                              "copyright-line", "open-access"}))
        hidden = (parent.hidden or tag in OMIT or "hidden" in a or a.get("aria-hidden") == "true"
                  or bool(classes & {"references", "bibliography", "ref-list", "nlm_ref-list", "related-articles",
                                     "graphical", "highlights", "recommendations", "c-article-recommendations"})
                  or bool(BACK.match(a.get("data-title") or "")))
        if tag == "meta" and parent.tag == "head":
            name = (a.get("name") or a.get("property") or "").lower()
            content = (a.get("content") or "").strip()
            if name in {"citation_doi", "dc.identifier", "dc.identifier.doi"}:
                identifier = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", content, flags=re.I)
                if DOI.fullmatch(identifier):
                    self.ids.add(identifier.lower())
            if name == "citation_abstract":
                self.abstract_meta = content
        href = a.get("href") or ""
        if (tag in {"a", "link"} and "license" in (a.get("rel") or "").split()
                and LICENSE.fullmatch(href) and (parent.tag == "head" or license_section)):
            self.licensed = True
        if self.site == "elsevier" and tag == "a" and "doi" in classes and not hidden and not parent.region:
            # ScienceDirect identifies the primary DOI with a header link. A DOI
            # merely appearing in a reference or in a paragraph is insufficient.
            m = re.fullmatch(r"https://(?:dx\.)?doi\.org/(10\.\d{4,9}/.+)", href, re.I)
            if m and DOI.fullmatch(m[1]):
                self.ids.add(m[1].lower())
        if tag in VOID:
            if tag == "br" and self.capture:
                self.capture[-1].append(" ")
            return
        if (elem_id in {"preview", "section-snippets"} or elem_id.startswith("preview-section")
                or classes & {"section-snippets", "article-preview", "article-section__preview"}):
            self.preview = True
        if len(self.stack) > 256:
            raise ValueError("Article markup too deep")
        region = parent.region
        if self.site == "nature" and "c-article-section__content" in classes:
            if re.fullmatch(r"sec\d+-content", elem_id):
                region = "body"
            elif re.fullmatch(r"abs\d+-content", elem_id):
                region = "abstract"
        elif self.site == "elsevier":
            if elem_id == "body":
                region = "body"
            elif elem_id.startswith("preview-section"):
                region = "preview"
            elif {"abstract", "author"} <= classes:
                region = "abstract"
        elif self.site in {"wiley", "acs"}:
            if classes & {"abstractinfull", "abstractsection", "article-section__abstract", "article_abstract",
                          "article__abstract", "abstractinsinglesection"} or elem_id == "abstract":
                region = "abstract"
            elif classes & {"article-section__full", "article__body", "articlebody", "article_content"} and region != "abstract":
                region = "body"
        frame = _Frame(tag, region, title, hidden, license_section)
        self.stack.append(frame)
        if region != parent.region:
            self.last_title = ""
        if not hidden and region and self.capture is None:
            is_heading = tag in {"h2", "h3", "h4", "h5"}
            is_paragraph = tag == "p" or (self.site == "elsevier" and tag == "div"
                                           and re.fullmatch(r"(?:s?p|para)\d+", elem_id))
            if is_heading or is_paragraph:
                self.capture = (frame, is_heading, [])

    def handle_data(self, data):
        if self.capture and not self.stack[-1].hidden:
            self.capture[-1].append(data)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                break
        else:
            return
        if self.capture:
            frame, heading, parts = self.capture
            if any(f is frame for f in self.stack[i:]):
                text = " ".join("".join(parts).split())
                if heading:
                    self.last_title = text[:280]
                elif ACCESS_NOTICE.match(text):
                    self.preview = True
                elif text and not BACK.match(self.last_title):
                    label = frame.title or self.last_title
                    if frame.title and self.last_title and self.last_title != frame.title:
                        label = frame.title + " / " + self.last_title
                    if not BACK.match(label):
                        if len(self.paragraphs) >= 12_000:
                            raise ValueError("Excessive article markup")
                        self.paragraphs.append((frame.region, label, text))
                self.capture = None
        del self.stack[i:]


def _extract(doi, url, raw, licensed):
    parser = _ArticleHTML(_site(url))
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    if parser.ids != {doi}:
        return {}
    abstract_url = "/abs/" in urlsplit(url).path
    preview = parser.preview or abstract_url
    body_allowed = licensed or parser.licensed
    paragraphs = [(r, t, p) for r, t, p in parser.paragraphs
                  if r in {"abstract", "preview"} or (r == "body" and (body_allowed or abstract_url))]
    if not paragraphs and parser.abstract_meta:
        paragraphs.append(("abstract", "Abstract", parser.abstract_meta))
    if not paragraphs:
        return {}
    titles = {t.lower() for r, t, _ in paragraphs if r == "body" and t}
    # A public preview, a licence, and even an abstract plus an introduction
    # each fail to establish that the main article was actually served.
    scope = "abstract"
    if any(r != "abstract" for r, _, _ in paragraphs):
        scope = "partial"
        # Require distinct sections spanning scientific methods, findings, and
        # interpretation. Two displayed section excerpts cannot satisfy these checks.
        if (not preview and body_allowed and len(titles) >= 3
                and any(re.search(r"methods|methodology|experimental|materials and", t) for t in titles)
                and any(re.search(r"results|findings", t) for t in titles)
                and any(re.search(r"discussion|conclu", t) for t in titles)):
            scope = "full"
    text = "\n\n".join((t or ("Abstract" if r == "abstract" else "Article text")) + " — " + p
                       for r, t, p in paragraphs)
    return {"scope": scope, "url": url.split("?", 1)[0].split("#", 1)[0], "text": text}


def get_publisher_evidence(doi):
    """Return verified article passages or {}. Network requests contain only the DOI/PII."""
    doi = str(doi).strip().lower()
    if not DOI.fullmatch(doi):
        return {}
    try:
        deadline = time.monotonic() + 15
        url, licensed = _start_url(doi, deadline)
        if not url:
            return {}
        url, raw = _fetch(url, 4_000_000, deadline)
        return _extract(doi, url, raw, licensed)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, HTTPException, RecursionError, AssertionError):
        return {}
