"""Read DOI-matched paper text for the paper chat.

Only the DOI leaves the reader for lookup. For Elsevier DOIs the user's own
API key (manager_data/secrets) is also sent, only as a request header to
api.elsevier.com; it never goes into a URL, log, cache key or result.
"""
import http.client
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path


EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
REQUEST_ERRORS = (OSError, ValueError, ET.ParseError, http.client.HTTPException)
MAIN_LIMIT = 120_000
SI_LIMIT = 32_000
PRISM = "{http://prismstandard.org/namespaces/basic/2.0/}"
ELSEVIER_PARTS = {"ABSTRACT": "Abstract", "MAIN TEXT": "Main text", "TABLES": "Tables",
                  "FIGURE CAPTIONS": "Figure captions"}
ELSEVIER_LABELS = {
    "full": "Elsevier 공식 API 본문 (이용자 API 키·기관 이용 권한으로 받은 전문, 표·그림 설명 포함, 그림 이미지 제외)",
    "partial": "Elsevier 공식 API에서 받은 짧은 본문 (이용자 API 키, 전문 여부 미확인, 그림 이미지 제외)",
}
MANAGER_ROOT = None


def configure(manager_root):
    """The common engine folder that holds manager_data/secrets for this reader process."""
    global MANAGER_ROOT
    MANAGER_ROOT = Path(manager_root) if manager_root else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, limit, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "ResearchNewsReader/1.1"})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Source too large")
    return data


class AbstractText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def strip_markup(value):
    parser = AbstractText()
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())


def _xml(raw):
    if b"<!ENTITY" in raw.upper():
        raise ValueError("External or custom entities are not supported")
    return ET.fromstring(raw)


def _text(node):
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def _pmc_body(root):
    """Keep the order of the extracted main text including table rows and captions."""
    body = root.find("body")
    if body is None:
        return ""
    blocks = []

    def visit(node, section=""):
        tag = node.tag.rsplit("}", 1)[-1]
        if tag in {"supplementary-material", "ext-link-placeholder", "ref-list", "graphic", "media"}:
            return
        if tag == "sec":
            title = _text(node.find("title"))
            if title:
                section = title
                blocks.append("§ " + title)
        elif tag in ("fig", "table-wrap"):
            label, caption = _text(node.find("label")), _text(node.find("caption"))
            if label or caption:
                blocks.append(" — ".join(filter(None, (label, caption))))
            if tag == "table-wrap":
                for row in node.findall(".//tr"):
                    cells = [_text(cell) for cell in row if cell.tag in ("td", "th")]
                    if cells:
                        blocks.append(" | ".join(cells))
                footer = _text(node.find("table-wrap-foot"))
                if footer:
                    blocks.append(footer)
            return
        elif tag in ("p", "disp-formula", "def-item", "statement"):
            # JATS can embed multi-row tables inside a paragraph. Keep their
            # cell boundaries instead of flattening numbers into one string.
            if any(e.tag in ("table-wrap", "fig", "supplementary-material") for e in node.iter() if e is not node):
                if (node.text or "").strip():
                    blocks.append(node.text.strip())
                for child in node:
                    visit(child, section)
                    if (child.tail or "").strip():
                        blocks.append(child.tail.strip())
            else:
                value = _text(node)
                if value:
                    blocks.append(value)
            return
        elif tag == "title":
            return
        elif not len(node):
            if _text(node):
                blocks.append(_text(node))
            return
        for child in node:
            visit(child, section)

    visit(body)
    # Some JATS publishers place precisely the tables and captions referred
    # to in the body at the end of the article.
    floats = root.find("floats-group")
    if floats is not None:
        visit(floats)
    return "\n\n".join(blocks)


def _europe_pmc(doi, doi_url):
    query = urllib.parse.urlencode({"query": 'DOI:"' + doi + '"', "resultType": "core",
                                    "format": "json", "pageSize": 1})
    result = json.loads(fetch(EPMC + "/search?" + query, 512_000))
    record = next((r for r in result["resultList"]["result"] if str(r.get("doi")).lower() == doi), {})
    entries = []
    abstract = record.get("abstractText")
    if isinstance(abstract, str) and strip_markup(abstract):
        entries.append(dict(scope="abstract", scope_label="공개 초록", url=doi_url, text=strip_markup(abstract)))
    pmcid = record.get("pmcid", "")
    if isinstance(pmcid, str) and re.fullmatch(r"PMC\d+", pmcid) and record.get("isOpenAccess") == "Y":
        try:
            root = _xml(fetch(EPMC + "/" + pmcid + "/fullTextXML", 9_000_000, timeout=15))
            ids = root.findall("./front/article-meta/article-id[@pub-id-type='doi']")
            if any(_text(node).lower() == doi for node in ids):
                text = _pmc_body(root)
                if text:
                    long_form = (len(text) >= 1200 and len(root.findall("./body//sec")) >= 2)
                    entries.append(dict(scope="full" if long_form else "partial",
                                        scope_label="공개 논문 본문 텍스트" if long_form else "공개 원문에서 추출된 일부 문단",
                                        text=text,
                                        url="https://pmc.ncbi.nlm.nih.gov/articles/" + pmcid + "/"))
        except REQUEST_ERRORS:
            pass
    return entries


def _crossref(doi, doi_url):
    record = json.loads(fetch("https://api.crossref.org/works/" + urllib.parse.quote(doi, safe=""),
                              1_500_000))["message"]
    abstract = record.get("abstract")
    if str(record.get("DOI")).lower() == doi and isinstance(abstract, str) and strip_markup(abstract):
        return dict(scope="abstract", scope_label="출판사가 등록한 초록", text=strip_markup(abstract), url=doi_url)
    return {}


def _repository_abstract(doi):
    # Prefer the repository's own abstract. Only query known endpoint paths,
    # never arbitrary landing-page or PDF URLs returned by an index.
    data = json.loads(fetch("https://api.openalex.org/works/https://doi.org/" +
                            urllib.parse.quote(doi, safe="/"), 1_500_000))
    if str(data.get("doi", "")).lower() != "https://doi.org/" + doi:
        return {}
    for loc in data.get("locations", []):
        m = re.fullmatch(r"pmh:(oai:digital\.csic\.es:(10261/\d+))", str(loc.get("id", "")))
        if not m:
            continue
        url = "https://digital.csic.es/dspace-oai/request?" + urllib.parse.urlencode(
            {"verb": "GetRecord", "metadataPrefix": "dim", "identifier": m[1]})
        meta = _xml(fetch(url, 600_000)).find(".//{*}GetRecord/{*}record/{*}metadata/{*}dim")
        if meta is None:
            break
        if any(_text(n).lower() == doi for n in meta.findall("{*}field[@element='identifier'][@qualifier='doi']")):
            abstract = _text(meta.find("{*}field[@element='description'][@qualifier='abstract']"))
            if abstract:
                return dict(scope="abstract", scope_label="연구기관 저장소의 공개 초록",
                            text=strip_markup(abstract), url="https://digital.csic.es/handle/" + m[2])
        break
    # For OA works the index can itself hold an author's abstract even if
    # the publisher blocks the reader. Disclose the actual source and scope.
    work_url = str(data.get("id", ""))
    index = data.get("abstract_inverted_index")
    if (data.get("open_access", {}).get("is_oa") is not True or not isinstance(index, dict)
            or not re.fullmatch(r"https://openalex\.org/W\d+", work_url)):
        return {}
    ordered = {}
    for word, positions in index.items():
        if not isinstance(word, str) or not word.strip() or not isinstance(positions, list):
            return {}
        for pos in positions:
            if type(pos) is not int or not 0 <= pos < 5000 or pos in ordered:
                return {}
            ordered[pos] = word
    if not ordered or set(ordered) != set(range(len(ordered))):
        return {}
    return dict(scope="abstract", scope_label="OpenAlex에 색인된 공개 논문 초록",
                text=" ".join(ordered[pos] for pos in range(len(ordered))), url=work_url)


def _chat_layout(text):
    """Blank-line paragraphs with '§ ' headings, the layout _excerpt ranks by section."""
    blocks, part = [], ""
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if lines and lines[0] in ELSEVIER_PARTS:
            part = lines.pop(0)
            blocks.append("§ " + ELSEVIER_PARTS[part])
        if part == "TABLES":
            if lines:
                blocks.append("\n".join(lines))  # one table: caption and rows stay together
            continue
        blocks.extend("§ " + line[3:].strip() if line.startswith("## ") else line for line in lines)
    return "\n\n".join(blocks)


def _elsevier_api(doi):
    """Elsevier full text through the user's own API key and institutional entitlement.

    Returns {} (so the public publisher route is tried) without a key, without
    entitlement, on any API error, or when the response names another DOI.
    """
    if not doi.startswith("10.1016/") or MANAGER_ROOT is None:
        return {}
    from news_manager import papers

    key = papers.elsevier_key(MANAGER_ROOT)
    if not key:
        return {}
    url = papers.ELSEVIER_ARTICLE + urllib.parse.quote(doi, safe="/()") + "?view=FULL"
    # Refuse redirects so the key header can only ever reach api.elsevier.com.
    opener = urllib.request.build_opener(NoRedirect()).open
    try:
        data, _ = papers._elsevier_get(url, key, "text/xml", 60 * 1024 * 1024, urlopen=opener, timeout=30)
        root = papers._safe_xml(data)
    except (papers.ElsevierError, *REQUEST_ERRORS):
        return {}
    found = _text(root.find(f"{papers.SV}coredata/{PRISM}doi")).lower()
    if found and found != doi:
        return {}
    # Without entitlement the API can answer with metadata and the abstract
    # only. That is not body text, so leave it to the public abstract route.
    if root.find(f".//{papers.JA}body") is None and root.find(f".//{papers.CE}sections") is None:
        return {}
    document = papers.elsevier_document(root)
    if not document["body_words"]:
        return {}
    scope = "full" if document["body_words"] >= papers.FULL_TEXT_WORDS else "partial"
    return dict(scope=scope, scope_label=ELSEVIER_LABELS[scope], text=_chat_layout(document["text"]),
                url="https://doi.org/" + urllib.parse.quote(doi, safe="/"))


@lru_cache(maxsize=24)
def article_passages(doi, time_bucket):
    """Cache public text by DOI only, never questions, answers or research context."""
    from paper_chat_publishers import get_publisher_evidence
    from paper_chat_supplements import get_supplement_evidence

    doi_url = "https://doi.org/" + urllib.parse.quote(doi, safe="/")
    errors = (*REQUEST_ERRORS, KeyError, TypeError, AttributeError)
    try:
        entries = _europe_pmc(doi, doi_url)
    except errors:
        entries = []
    licensed = {}
    if not any(r["scope"] == "full" for r in entries):
        try:
            licensed = _elsevier_api(doi)
        except errors:
            licensed = {}
        if licensed:
            # The API text already holds the abstract, so it replaces the
            # shorter public records instead of repeating them.
            entries = [licensed]
    if not licensed and not any(r["scope"] == "full" for r in entries):
        try:
            publisher = get_publisher_evidence(doi)
            if publisher and publisher.get("text") and publisher.get("scope") in ("full", "partial", "abstract"):
                if publisher["scope"] == "full":
                    publisher.setdefault("scope_label", "출판사 공개 본문 문단 (표·그림 제외)")
                entries = [publisher] if publisher["scope"] == "abstract" else entries + [publisher]
        except errors:
            pass
    if not entries:
        for lookup in (lambda: _crossref(doi, doi_url), lambda: _repository_abstract(doi)):
            try:
                record = lookup()
                if record:
                    entries.append(record)
                    break
            except errors:
                pass
    try:
        si = get_supplement_evidence(doi)
        if si and si.get("scope") == "supplement" and si.get("text"):
            entries.append(si)
    except errors:
        pass
    if not entries:
        raise ValueError("No verified public text retrieved")
    return tuple(entries)


def _excerpt(text, question, limit):
    # Long texts: search the entire extracted paper, even the last section.
    terms = set(re.findall(r"[a-z0-9][a-z0-9-]+", question.lower()))
    for trigger, words in (
        (r"소성|온도|분위기|열처리", "calcin temperature thermal heated"),
        (r"인산|인의|인\s*(?:이|은|함량|잔류|농도)|phosph", "phosph eds edx xrf icp wt%"),
        (r"방법|조건|합성|유량|측정", "method experiment synthes flow measurement"),
        (r"표|그림|분석", "table fig analys"),
        (r"잔류|남았|남은|반복|안정", "residual retention remain cycling stability"),
    ):
        if re.search(trigger, question, re.I):
            terms.update(words.split())
    # Chunk around paragraphs while propagating section context, and split
    # single long publisher blocks so later matches are still discoverable.
    chunks, heading = [], ""
    for para in re.split(r"\n\s*\n", text):
        if para.startswith("§ ") and len(para) < 250:
            heading = para
        for start in range(0, len(para), 2500):
            block = para[start:start + 2500]
            chunks.append((heading + "\n" if heading and para != heading else "") + block)
    ranked = sorted(range(len(chunks)), key=lambda i: -sum(t in chunks[i].lower() for t in terms))
    chosen = []
    for i in ranked:
        size = len(chunks[i]) + 2
        if size <= limit:
            chosen.append(i)
            limit -= size
    return "\n\n".join(chunks[i] for i in sorted(chosen))


def public_evidence(doi, question=""):
    doi = str(doi).strip().lower()
    if not re.fullmatch(r'10\.\d{4,9}/[^\s"<>]{1,240}', doi):
        return []
    try:
        rows = article_passages(doi, int(time.monotonic() // 1800))
    except REQUEST_ERRORS:
        return []
    records = []
    for row in rows:
        scope = row["scope"]
        label = row.get("scope_label") or {"full": "공개 논문 본문 텍스트", "partial": "공개 본문 일부",
                                           "abstract": "공개 초록", "supplement": "공개 보충자료"}[scope]
        limit = {"supplement": SI_LIMIT, "abstract": 12_000}.get(scope, MAIN_LIMIT)
        text = row["text"]
        if len(text) > limit:
            text = _excerpt(text, question, limit)
            if scope == "full":
                scope, label = "excerpt", label + " · 긴 본문에서 질문에 맞춰 선별한 발췌"
            else:
                label += " · 일부 발췌"
        if text:
            records.append(dict(scope=scope, scope_label=label, url=row["url"], text=text))
    return records
