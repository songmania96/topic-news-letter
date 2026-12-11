"""Preserve the live research brief while updating its form-generated settings.

Only the bounded generated section is merged. Everything outside it is kept
verbatim, and no historical copy of the owner's instructions is consulted.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import hashlib
from pathlib import Path
import re


BLOCK_START = "<!-- news-manager:generated:start -->"
BLOCK_END = "<!-- news-manager:generated:end -->"
_MARKER_TOKEN = "news-manager:generated"
_LEGACY_PREFIX = re.compile(
    r"\A# [^\r\n]+ — 뉴스 작성 기준\r?\n\r?\n종류: (?:research|general)\r?\n주제: "
)
_LEGACY_CUSTOM = re.compile(r"\r?\n## 보존한 기존 상세 지침\r?\n")


def generated_text(form):
    """Render the original manager's generated body, without archived details."""
    text = (f"# {form['name']} — 뉴스 작성 기준\n\n종류: {form['kind']}\n주제: {form['topic']}\n"
            f"\n우선 출처\n" + "\n".join("- " + s for s in form["sources"]) +
            f"\n\n포함할 내용: {form['include'] or '주제 관련 핵심 근거'}\n제외할 내용: {form['exclude'] or '없음'}\n"
            f"독자의 선택적 맥락: {form['context'] or '지정하지 않음'}\n언어: {form['language']}\n읽는 분량: 약 {form['minutes']}분\n"
            "\n매 실행 실제 웹 검색, 공개 1차 출처 검증, 최신 공개일 확인, 이미 소개한 자료 제외를 수행합니다. "
            "확인하지 못한 사실은 만들지 않습니다. 사실·출처의 해석·적용 가설을 구분합니다. "
            "최대 3편, 각 기사 설명용 개념도 하나, 실제 작성일에 안전하게 발행합니다. "
            "적합한 최신 자료가 부족하면 같은 허용 출처의 학습 가치가 있는 과거 자료를 재발견으로 분리합니다. "
            "조사 자체 실패를 적합한 자료 없음으로 바꾸거나 옛 뉴스를 재발행하지 않습니다.\n")
    if form["kind"] == "research":
        text += ("논문의 DOI·제목·저널·주장을 대조하고 공개 초록/본문/SI의 읽은 범위를 밝힙니다. "
                 "출처 확장을 켠 경우에만 부족한 최신 연구를 최근 3년·공식 최신 JIF10 이상 저널에서 찾습니다. "
                 "확장 근거는 공통 OUTPUT_FORMAT.md의 journal_eligibility로 기록합니다.\n")
    else:
        text += ("지정한 사이트의 공개 자료만 기사 대상으로 사용합니다. DOI를 만들지 않습니다. "
                 "원문 URL·발표기관·공개일·확인 범위를 기록하고 source_history.json과 URL 중복을 확인합니다.\n")
    return text


def digest_bytes(content):
    """Hash exact on-disk bytes, including a BOM and original line endings."""
    return hashlib.sha256(content).hexdigest()


def _normalized(text):
    return text.replace("\r\n", "\n")


def _split_marked(text):
    """Return prefix, opener, managed body, closer and suffix, or None."""
    if _MARKER_TOKEN not in text:
        return None
    starts = list(re.finditer(r"(?m)^" + re.escape(BLOCK_START) + r"\r?\n", text))
    ends = list(re.finditer(r"(?m)^" + re.escape(BLOCK_END) + r"(?:\r?\n|\Z)", text))
    if (text.count(_MARKER_TOKEN) != 2 or len(starts) != 1 or len(ends) != 1
            or starts[0].end() > ends[0].start()):
        raise ValueError("RESEARCH_BRIEF.md의 자동 설정 시작·끝 표시가 손상되었습니다. "
                         "파일의 표시를 확인한 뒤 다시 저장하세요. 기존 지침은 변경하지 않았습니다.")
    start, end = starts[0], ends[0]
    return (text[:start.start()], start.group(), text[start.end():end.start()],
            end.group(), text[end.end():])


def _split_legacy(text):
    if not _LEGACY_PREFIX.match(text):
        return None
    separator = _LEGACY_CUSTOM.search(text)
    if separator:
        return text[:separator.start()], text[separator.start():]
    return text, ""


def snapshot(path, previous_form=None):
    """Read the actual document; missing/unreadable/invalid files are errors.

    ``text`` is UTF-8 decoded with an optional BOM removed. ``sha256`` always
    covers the exact bytes read, not a re-encoding of the displayed text.
    """
    content = Path(path).read_bytes()
    text = content.decode("utf-8-sig")
    marked = _split_marked(text)
    legacy = None if marked else _split_legacy(text)
    if marked:
        prefix, _, managed, _, suffix = marked
        custom = prefix + suffix
    elif legacy:
        managed, custom = legacy
    else:
        managed, custom = "", text
    extra = bool(custom.strip())
    if managed:
        extra = extra or previous_form is None or (
            _normalized(managed) != generated_text(previous_form)
        )
    return dict(text=text, sha256=digest_bytes(content), editable_in_form=False,
                has_extra_instructions=extra)


def _edits(base, changed):
    return [(a, b, changed[c:d]) for operation, a, b, c, d in
            SequenceMatcher(None, base, changed, autojunk=False).get_opcodes()
            if operation != "equal"]


def _overlap(left, right):
    a, b, _ = left
    c, d, _ = right
    if a == b and c == d:
        return a == c
    if a == b:
        return c < a < d
    if c == d:
        return a < c < b
    return max(a, c) < min(b, d)


def _merge(base_text, current_text, next_text):
    """Apply disjoint form and human edits to the same generated baseline."""
    if base_text == next_text:
        return current_text
    base = base_text.splitlines(keepends=True)
    current = _normalized(current_text).splitlines(keepends=True)
    following = next_text.splitlines(keepends=True)
    human_edits = _edits(base, current)
    form_edits = _edits(base, following)
    combined = list(human_edits)
    for form_edit in form_edits:
        for human_edit in human_edits:
            if human_edit != form_edit and _overlap(human_edit, form_edit):
                raise ValueError("RESEARCH_BRIEF.md에서 직접 수정한 줄과 이번 주제 설정 변경이 겹칩니다. "
                                 "파일의 직접 수정 내용을 자동 설정 영역 밖으로 옮기거나 해당 설정과 맞춘 뒤 "
                                 "다시 저장하세요. 기존 지침은 변경하지 않았습니다.")
        if form_edit not in combined:
            combined.append(form_edit)
    output = []
    position = 0
    for start, end, replacement in sorted(combined, key=lambda edit: (edit[0], edit[1])):
        output.extend(base[position:start])
        output.extend(replacement)
        position = end
    output.extend(base[position:])
    merged = "".join(output)
    # Preserve the existing section's line ending convention. Human text
    # outside the section is never normalized.
    return merged.replace("\n", "\r\n") if "\r\n" in current_text else merged


def render_update(current_text, previous_form, next_form):
    """Return a preserved document, rejecting ambiguous/overlapping changes.

    An existing managed document requires the form that produced its baseline.
    An unmarked custom document is retained in full outside a new managed block.
    """
    following = generated_text(next_form)
    if _MARKER_TOKEN in following:
        raise ValueError("주제 설정에 자동 설정 영역 표시를 넣을 수 없습니다.")
    marked = _split_marked(current_text)
    legacy = None if marked else _split_legacy(current_text)
    if marked or legacy:
        if previous_form is None:
            raise ValueError("이전 주제 설정을 확인할 수 없어 RESEARCH_BRIEF.md를 안전하게 갱신할 수 없습니다. "
                             "이전 설정을 복구한 뒤 다시 저장하세요. 기존 지침은 변경하지 않았습니다.")
        baseline = generated_text(previous_form)
        managed = marked[2] if marked else legacy[0]
        merged = _merge(baseline, managed, following)
        if marked:
            prefix, opener, _, closer, suffix = marked
            return prefix + opener + merged + closer + suffix
        custom = legacy[1]
    else:
        merged = following
        custom = "\n" + current_text if current_text else ""
    newline = "\r\n" if "\r\n" in current_text else "\n"
    merged = _normalized(merged).replace("\n", newline)
    if merged and not merged.endswith("\n"):
        merged += newline
    return BLOCK_START + newline + merged + BLOCK_END + newline + custom
