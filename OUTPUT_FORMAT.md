# 뉴스 파일 형식 v1

앱 코드는 Python, 뉴스 데이터는 JSON/Markdown, 그림은 SVG/PNG/JPG/WebP로 분리합니다. 기사마다 .py를 실행하지 않습니다.

## 단일 파일 가져오기
UTF-8 JSON 하나를 `뉴스 파일 가져오기`로 선택하거나 다음처럼 실행합니다.

```sh
python app.py --import-issue "/path/to/research_news_2026-11-04.json"
```

필수 최상위 키:
- `schema_version`: 숫자 1
- `date`: `YYYY-MM-DD` (발행 날짜; 권호 발행일이 아님)
- `title`: 호 제목
- `summary`: 날짜 슬롯에 표시할 한 문장
- `intro_md`: 오늘의 핵심, Markdown
- `closing_md`: 마지막 연구 판단/질문, Markdown
- `articles`: 기사 객체 0~3개

권장 `provenance`: `{"kind":"web_researched","note":"실제 웹 확인 범위와 중복 검사의 범위","checked_at":"2026-11-04"}`. 이 필드는 작성자의 기록이며 앱이 사실을 자동 검증하지 않습니다.

학술 연구 기사 필수 키(`kind` 생략 또는 `research`):
`id` (예: "01"), `title`, `paper_title`, `journal`, `published`, `read_scope`, `doi`, `body_md`.

기사 선택 키:
`category`, `tags` (문자열 배열), `sources` (label/url 객체 배열), `illustration_alt`, `illustration_caption`, `repeat_reason`, `journal_eligibility` (아래 확장 선정 기록).

`body_md`에는 기사 전체를 넣습니다. 축약해서 원문을 잃지 않습니다. 메타데이터는 별도 필드로 표시되므로 본문에 같은 표를 반복하지 않아도 됩니다. Markdown은 문단, 제목, 굵게/기울임, 목록, 간단한 표, HTTPS 링크, 코드 블록을 지원합니다. raw HTML은 실행되지 않고 문자로 표시됩니다.

DOI는 `10.…/…` 형태입니다. 출처에는 실제 확인한 HTTPS URL을 넣습니다. `turn...` 같은 대화 내부 인용 토큰은 앱에서 열 수 없으므로 사용하지 않습니다. DOI 문법 검사는 논문 실재성·주장 검증이 아닙니다.

### 일반 뉴스 형식

일반 뉴스 보관함은 `profile.json`의 `kind`를 `general`로 설정하고, 호의 최상위에도 `"kind": "general"`을 넣습니다. 기사에 `kind`를 적는다면 호와 같아야 합니다. 위 공통 최상위 키와 기사 0~3개 규칙은 그대로 사용합니다.

- 기사 필수 키: `id`, `title`, `source_title`(실제 원출처 제목), `publisher`(발행 기관·매체), `source_url`(실제 확인한 HTTPS 원문 주소), `published`, `read_scope`, `body_md`.
- 공통 선택 키 `category`, `tags`, `sources`, `illustration_alt`, `illustration_caption`, `repeat_reason`을 사용할 수 있습니다. `sources`는 실제 확인한 추가 근거의 label/url 배열입니다. `illustration_svg`에는 설명용 정적 SVG를 넣으며, 자동 생성 발행은 기사마다 그림을 요구합니다.
- 일반 뉴스에 가짜 DOI·논문명·저널을 채우지 않습니다. 학술용 `doi`, `paper_title`, `journal`, `journal_eligibility` 대신 위 원출처 필드를 사용합니다. 아래 저널·JIF 확장 규칙은 학술 기사에 적용합니다.
- 새 가져오기는 `profile.allowed_sources`에 등록한 HTTPS 출처를 따릅니다. 호스트 이름은 정확히 일치해야 하며 `www.`만 동등하게 취급합니다. `/news/`처럼 경로를 지정하면 그 경로와 하위 경로만 허용하며, 다른 하위 도메인·유사 이름 도메인·다른 포트는 자동 허용하지 않습니다. 저장된 호는 이후 허용 목록이 달라져도 당시 기사 데이터를 읽을 수 있습니다.
- 중복은 보관함의 `source_history.json`에 기록한 정규화 원출처 URL로 확인합니다. 추적 매개변수·프래그먼트 등을 정리한 URL을 사용하며 학술 `doi_history.json`에는 일반 기사를 넣지 않습니다. 서로 다른 보관함의 이력은 합치지 않습니다.

`published`에는 실제 원출처의 공개일을, `read_scope`에는 확인한 본문·요약 등의 범위를 기록합니다. 출처 URL과 형식 검사를 통과했다는 사실이 보도 내용의 정확성을 보증하지는 않습니다.

### 우선 저널과 최근 고영향력 저널 확장
설정한 우선 저널을 우선 조사합니다. 최신 적합 논문이 부족할 때는 최근 3년 이내 최초 온라인 공개된 논문 중 연구 관련성이 높고, 확인 가능한 최신 공식 **Journal Impact Factor(JIF)가 10 이상**인 다른 저널의 논문을 선정할 수 있습니다. JIF는 이 확장 경로의 자격 기준이며 논문 내용의 품질·관련성을 보장하지 않습니다. CiteScore 등 다른 지표로 대체하지 않습니다.

확장 허용 여부는 `profile.json`의 선택 설정으로 제어합니다. v1의 기간·하한은 각각 3년과 10으로 고정합니다. `enabled`는 불리언이어야 하고 설정 객체를 쓰면 세 키를 모두 넣습니다. 객체 전체를 생략하면 기존 동작과 같이 확장이 비활성입니다.

```json
"journal_expansion": {"enabled": true, "years": 3, "min_jif": 10}
```

우선 목록 밖 기사에는 다음 `journal_eligibility` 객체가 필수입니다. 아래 값은 **형식 예시**이며 실제 확인 기록이 아닙니다. 기사별 실제 출판사·공식 지표 근거로 바꿉니다.

```json
"journal_eligibility": {
  "route": "recent_high_impact",
  "first_online_date": "2025-06-12",
  "publication_date_source_url": "https://example.org/paper-publication-record",
  "relevance_note": "현재 연구에 직접 도움이 되는 구체적인 이유와 질문",
  "priority_search_note": "설정한 우선 저널을 조사한 범위와 최신 적합 논문이 부족한 이유",
  "impact_factor": {
    "metric": "Journal Impact Factor",
    "value": 10.0,
    "year": 2025,
    "source_url": "https://example.org/official-journal-metrics",
    "checked_at": "2026-11-04"
  }
}
```

- 모든 키는 필수입니다. `route`와 `metric`은 예시의 정확한 문자열을 사용하고, 두 설명은 비어 있지 않은 문자열로 적습니다. 두 근거 URL은 인증정보 없는 HTTPS 주소여야 합니다.
- `first_online_date`는 권호 연도가 아닌 실제 최초 온라인 공개일입니다. 발행일에서 **달력상 3년 전부터 발행일까지 양 끝을 포함**합니다. 예를 들어 2026-11-04 호는 2023-11-04~2026-11-04를 허용합니다. 발행일이 2028-02-29이면 시작일은 2025-02-28로 보정합니다. 미래 날짜는 허용하지 않습니다.
- `impact_factor.value`는 불리언이 아닌 10 이상의 유한한 숫자입니다. `year`는 불리언이 아닌 정수이며 **지표 대상 연도**를 기록합니다. 프로그램은 호 발행 연도의 1~2년 전만 허용합니다(2026년 호: 2024 또는 2025). 이는 미래·당해 연도·오래된 지표를 막는 형식 검사입니다. 두 연도가 모두 허용되어도 작성자는 조사일에 이용 가능한 **최신 공식 JIF**를 확인해야 하며, 프로그램은 최신 공개 여부를 판정하지 않습니다.
- `checked_at`은 실제 확인일을 `YYYY-MM-DD`로 쓰고 호 발행일과 일치해야 합니다. 앱이 웹 확인을 수행했다는 뜻이 아닙니다. 날짜가 달라지면 실제로 다시 확인하고 기록합니다.

우선 목록 안의 기사에는 이 객체가 필요 없습니다. 다만 객체를 넣었다면 동일하게 검사하며, 잘못된 값을 무시하지 않습니다. 기존 기사·보관본에는 새 메타데이터를 소급해서 요구하지 않습니다. 가져올 때 현재 활성 설정을 적용하고, 저장된 확장 기사를 읽을 때는 확장을 꺼도 위 v1 고정 기준(3년·JIF 10)과 **그 호의 발행일**로 근거를 검사합니다. 이 동작은 임의의 과거 정책 설정을 보존·증명한다는 뜻이 아닙니다.

가져오기 과정은 자격 기록을 `issue.json`에 그대로 보존하고 `original.md`에 경로·날짜·JIF 연도·확인일·관련성·우선 검색 기록·출처 링크를 표시합니다. **프로그램은 네트워크 조회 없이 메타데이터의 형식·범위만 검사합니다. 논문 실재성, 저널의 진짜 JIF, 출처의 공식성, 최신 지표 여부, 설명의 사실성은 작성자가 웹에서 검증해야 합니다.**

### 단일 JSON에 개념도 포함하기
각 기사의 `illustration_svg`에 SVG 원문 문자열을 넣습니다. JSON의 큰따옴표와 줄바꿈은 표준 JSON 방식으로 이스케이프합니다. `json.dumps`를 사용하면 안전합니다.

그림의 내용·시각 품질 기준은 `ILLUSTRATION_GUIDE.md`와 `templates/illustration_reference.svg`를 따릅니다. 단순 텍스트 요약 카드 대신 대상, 관계, 흐름 또는 차이를 직접 그립니다. 참고 도식의 구성 원리를 사용하되 그 안의 예시를 논문 결과처럼 재사용하지 않습니다.

가져오면 앱이 SVG를 검증해 `illustrations/<id>.svg`로 분리 저장하고, issue.json에는 `illustration` 상대 경로를 남깁니다. 가져온 JSON의 `illustration_svg` 문자열은 저장된 issue.json에서 제거되어 파일이 불필요하게 커지지 않습니다.

SVG 허용: svg, g, path, rect, circle, ellipse, line, polyline, polygon, text, tspan, title, desc, defs, marker, linearGradient, radialGradient, stop, clipPath.
SVG 금지: script, style, foreignObject, image, href, on* 이벤트, DTD/ENTITY, 외부 URL. CSS 대신 요소별 fill/stroke/font-size 속성을 사용합니다. 참조는 `url(#내부ID)`만 허용합니다.

이미지가 빠졌을 때는 앱이 그림을 꾸며 만들지 않고 '아직 저장되지 않음'을 표시합니다. 그림을 만들 수 없는 실행환경에서는 본문을 정상 보존하고 제한을 밝힙니다.

## 폴더 방식 / 로컬 자동 작성

```text
newsletters/
  2026-11-04/
    issue.json
    original.md
    illustrations/
      01.svg
      02.svg
      03.svg
  doi_history.json
```

폴더 방식에서는 `illustration`에 `illustrations/01.svg` 등 **해당 날짜 폴더 기준 상대 경로**를 지정합니다. PNG/JPG/WebP도 이 방식으로 추가할 수 있습니다. 로컬 자동 작성은 `AUTOMATION_RUNBOOK.md`에 따라 `generation.py begin`과 `complete`를 사용합니다. 완전히 검사한 뒤 임시 폴더를 날짜 폴더로 옮기고 DOI 색인과 실행 결과를 기록합니다. 저장 후 `python -X utf8 app.py --validate`를 실행합니다. 열린 화면의 목록은 15초마다 자동으로 갱신됩니다.

`issue.json`이 화면의 기준입니다. JSON 본문을 바꾸면 Markdown 보관본도 동기화해야 합니다. `original.md`만 바꿔서는 화면 내용이 바뀌지 않습니다.

## 중복·정정
같은 날짜는 덮어쓰지 않습니다. 새 기사 DOI가 이전 기사/시범호 제외 목록과 같으면 가져오기를 중단합니다. 중요한 후속 증거 또는 정정 때문에 필요한 경우에만 해당 기사의 `repeat_reason`에 구체적인 사유를 적습니다. DOI를 본문에서 참고 인용하는 것과 기사 주제로 재수록하는 것은 구분합니다.

사용자가 발행 후 그림 수정을 명시적으로 요청한 경우에는 원본 그림을 남기고 `illustrations/01-v2.svg`처럼 새 버전을 저장합니다. 수정 전 JSON/Markdown을 백업하고 `revisions/`에 사유·시각·변경 파일을 기록합니다. `issue.json`의 그림 경로·설명만 바꾸고 `original.md`를 동기화하며, 기사 본문과 DOI는 보존합니다. 이 절차는 일반 예약 실행의 덮어쓰기 허용을 뜻하지 않습니다.

`doi_history.json`은 저장된 기사와 지정된 제외 DOI만 기록합니다. 이 파일에 없는 과거 뉴스까지 대조했다고 주장하지 않습니다.

## 파일 크기·보안
JSON 최대 8 MB, 각 내장 SVG 최대 512 KB. 로컬 상대 경로만 허용합니다. 서버는 127.0.0.1에만 열리고, 가져오기는 실행 시 생성되는 토큰과 출처 검사로 보호합니다. 개인 PC용이며 공용 인터넷 서버로 배포하는 제품이 아닙니다.
