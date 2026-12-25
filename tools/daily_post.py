# -*- coding: utf-8 -*-
"""식탁노트 24시간 무인 일일 포스팅 생성기 (GitHub Actions · 로컬 공용).

특징:
- 순수 Python 표준 라이브러리만 사용해 어디서든(PyYAML 미설치 환경 포함) 즉시 실행된다.
- KST 오늘 날짜 글이 이미 있으면 중복 발행하지 않는다 (`--force`로 우회 가능).
- 직전 최대 `order` 글의 카테고리를 확인해 아래 순서대로 하루 1편 순환한다:
    로컬 이야기 → 부엌 꿀팁 → 토박이마을 이야기 → 로컬 이야기
- 로컬 이야기·부엌 꿀팁은 Google Search grounding으로 최신 사실을 확인하고,
  `tools/gen_image.py`로 AI 대표 사진 + 저채도 감성 일러스트를 생성한다.
- 토박이마을 이야기는 `tools/tobaki_catalog.json`의 공식 원본 사진(`assets/photos/tobaki-*`)만
  바이너리 무변형으로 사용하고 `related_products` + `faq`를 필수로 포함한다.
- 금지어·조리법·표·그래프·요약·FAQ 검증을 통과하지 못하면 최대 1회 재시도 후 중단(exit 1)한다.

필수 환경변수:
- GEMINI_API_KEY (GitHub Actions Secret 또는 로컬 환경변수; 절대 로그에 출력하지 않음)
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONTENT = ROOT / "content"
PHOTOS = ROOT / "assets" / "photos"
CATALOG_PATH = ROOT / "tools" / "tobaki_catalog.json"

sys.path.insert(0, str(ROOT / "tools"))
from gen_image import generate_image  # noqa: E402

KST = datetime.timezone(datetime.timedelta(hours=9))
ROTATION = ["로컬 이야기", "부엌 꿀팁", "토박이마을 이야기"]
VALID_SECTIONS = ["떠나는 날", "그 지역의 맛", "옛이야기"]
FALLBACK_TEXT_MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-2.5-flash"]

HARD_BANNED = [
    "결론적으로",
    "정리하자면",
    "알아보았습니다",
    "요약하자면",
    "강판에 갈아",
    "빚어낸",
    "손으로 빚은",
    "굴려 빚은",
]


def kst_today() -> datetime.date:
    return datetime.datetime.now(KST).date()


def parse_existing_posts() -> list[dict]:
    posts = []
    for path in sorted(CONTENT.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---"):
            continue
        parts = text.split("---", 2)
        if len(parts) < 3:
            continue
        fm = parts[1]

        def field(key: str) -> str:
            m = re.search(rf"(?m)^{key}:\s*(.+?)\s*$", fm)
            if not m:
                return ""
            val = m.group(1).strip()
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                val = val[1:-1]
            return val

        order_raw = field("order")
        if not order_raw.isdigit():
            continue
        posts.append({
            "order": int(order_raw),
            "slug": field("slug"),
            "category": field("category"),
            "date": field("date"),
            "title": field("title"),
            "source": path.name,
        })
    posts.sort(key=lambda p: p["order"])
    return posts


def next_category(posts: list[dict], forced: str) -> str:
    if forced and forced != "auto":
        return forced
    if not posts:
        return ROTATION[0]
    last_cat = posts[-1]["category"]
    if last_cat in ROTATION:
        return ROTATION[(ROTATION.index(last_cat) + 1) % len(ROTATION)]
    return ROTATION[0]


def load_catalog() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def call_gemini_text(prompt: str, model: str, use_search: bool) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("환경변수 GEMINI_API_KEY가 설정되어 있지 않습니다.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7},
    }
    if use_search:
        payload["tools"] = [{"google_search": {}}]

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Gemini 텍스트 API 오류 ({model}, HTTP {err.code}): {detail}") from err

    texts = []
    for cand in data.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            if "text" in part and part["text"]:
                texts.append(part["text"])
    out = "\n".join(texts).strip()
    if not out:
        raise RuntimeError(f"Gemini 텍스트 응답이 비어 있습니다 ({model}).")
    return out


def generate_text_with_fallback(prompt: str, primary_model: str, use_search: bool) -> tuple[str, str]:
    models = [primary_model] + [m for m in FALLBACK_TEXT_MODELS if m != primary_model]
    last_err = None
    for model in models:
        try:
            print(f"[INFO] Trying text model: {model} (search={use_search})")
            return call_gemini_text(prompt, model, use_search), model
        except Exception as exc:
            last_err = exc
            print(f"[WARN] Model {model} failed: {exc}")
    raise RuntimeError(f"모든 Gemini 텍스트 모델 호출 실패: {last_err}")


def extract_json_object(raw: str) -> dict:
    m = re.search(r"```json\s*(\{.*?\})\s*```", raw, re.DOTALL | re.IGNORECASE)
    if m:
        return json.loads(m.group(1))
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        return json.loads(raw[start:end + 1])
    raise ValueError("응답에서 JSON 객체를 찾을 수 없습니다.")


def build_prompt(category: str, order: int, today_str: str, posts: list[dict], catalog: dict, feedback: str = "") -> str:
    month_key = today_str[5:7]
    season_note = catalog.get("seasonal_notes", {}).get(month_key, "")
    recent_titles = "\n".join(
        f"- #{p['order']} [{p['category']}] {p['title']} ({p['slug']})"
        for p in posts[-45:]
    )

    cat_specific = ""
    if category == "로컬 이야기":
        cat_specific = (
            f"오늘 카테고리는 **로컬 이야기**입니다.\n"
            f"- `section`은 반드시 `떠나는 날`, `그 지역의 맛`, `옛이야기` 중 하나를 고르세요.\n"
            f"- `region`은 예: `강원`, `충남`, `경기`, `전북`, `경북`, `제주`, `전국` 등.\n"
            f"- `떠나는 날`을 고르면 지금({today_str}) 기준으로 다가오는 실제 축제·계절 여행 코스를 Google 검색으로 공식 확인해 작성하세요. 미확인 요금·시간은 '공식 안내 확인 필요'로 솔직히 적으세요.\n"
            f"- `hero_photo_prompt`는 주제를 잘 보여주는 자연광 한국 에디토리얼 사진 묘사(영어, 텍스트/워터마크 금지).\n"
            f"- `illustration_prompt`는 글 분위기와 어울리는 따뜻하고 절제된 흑백 잉크·저채도 수채 감성 일러스트 묘사(영어, 텍스트 금지).\n"
            f"- `related_products`는 직접 관련이 있을 때만 최대 2개, 없으면 `[]`.\n"
            f"- `tobaki_photo`는 빈 문자열 `\"\"`.\n"
        )
    elif category == "부엌 꿀팁":
        cat_specific = (
            f"오늘 카테고리는 **부엌 꿀팁**입니다.\n"
            f"- `section`과 `region`은 빈 문자열 `\"\"`.\n"
            f"- 지금 계절({today_str[:7]})에 한국 가정에서 바로 써먹는 식재료 보관·손질·조리 원리를 다룹니다. 농촌진흥청·식약처 등 신뢰 가능한 자료를 Google 검색으로 참고하세요.\n"
            f"- `hero_photo_prompt`는 자연광 한국 부엌/식재료 에디토리얼 사진 묘사(영어, 텍스트/워터마크 금지).\n"
            f"- `illustration_prompt`는 주제와 어울리는 따뜻한 흑백 잉크·저채도 수채 감성 일러스트 묘사(영어, 텍스트 금지).\n"
            f"- `related_products`는 직접 관련이 있을 때만 최대 2개, 없으면 `[]`.\n"
            f"- `tobaki_photo`는 빈 문자열 `\"\"`.\n"
        )
    else:
        products_json = json.dumps(catalog["products"], ensure_ascii=False, indent=2)
        cat_specific = (
            f"오늘 카테고리는 **토박이마을 이야기**입니다.\n"
            f"- `section`과 `region`은 빈 문자열 `\"\"`.\n"
            f"- 아래 공식 상품 카탈로그(`tobaki_catalog.json`)에 있는 **실제 판매 상품과 공식 사진 파일명**만 사용하세요. 없는 가격·할인율·효능·특허 등록을 지어내지 마세요.\n"
            f"- `tobaki_photo`는 반드시 아래 `photo` 필드 중 하나를 정확히 복사해 넣으세요. (`hero_photo_prompt`와 `illustration_prompt`는 빈 문자열 `\"\"`로 두세요 — 공식 상품 사진은 AI로 생성·변형하지 않습니다.)\n"
            f"- `related_products`는 반드시 1~3개 포함하세요 (`name`, `url`, `reason`).\n"
            f"- 각 상품의 `cooking`과 `caution`을 반드시 지키세요.\n"
            f"### 공식 상품 카탈로그\n```json\n{products_json}\n```\n"
        )

    retry_block = f"\n### 직전 검수에서 발견된 오류 (반드시 수정하세요)\n{feedback}\n" if feedback else ""

    return f"""당신은 한국 음식·식문화·지역 정보 블로그 **식탁노트(siktaknote.com)**의 수석 에디터입니다.
오늘은 **{today_str} (KST)**이며, 이번 글 번호는 **#{order}**, 카테고리는 **{category}**입니다.
{f"시즌 메모: {season_note}" if season_note else ""}

{cat_specific}
### 이미 발행된 최근 글 (주제·슬러그 중복 절대 금지)
{recent_titles}

### 필수 작성 규칙 (`CLAUDE.md`)
1. **문체**: 해요체와 습니다체를 자연스럽게 섞으세요(습니다체 4~6할). 상황·공감·이유는 "~는데요/~죠/~거든요/~어요", 권유·사실·정리는 "~습니다/~것 같습니다/~좋겠습니다". 따뜻하고 담백하게 쓰고, 지어낸 1인칭 경험담은 금지합니다.
2. **숫자 규칙**:
   - `title`에 숫자 한 개를 자연스럽게 넣으세요(예: `3가지`, `4단계`, `3곳`, `5가지`).
   - **제목의 숫자와 본문 `###` 항목 수가 정확히 같아야** 합니다.
   - 서두 첫 문단 또는 마무리 문단에서 숫자를 한 번 더 자연스럽게 언급하세요.
   - 근거 없는 `TOP N`·순위 금지.
3. **금지어 (하나라도 포함되면 자동 탈락)**:
   - `결론적으로`, `정리하자면`, `알아보았습니다`, `요약하자면`
   - `강판에 갈아`, `빚어낸`, `손으로 빚은`, `굴려 빚은`
   - `손맛` (등록상표 `두메손맛` 외 금지), `수제` (상품명 `수제비`/`감자 수제비만두` 및 감자떡 맥락 외 금지)
   - 노밀가루 감자만두·옹심이·옹제비 글에서 `전자레인지`/`에어프라이어` 조리 추천 금지
   - 출원 중 특허를 `등록`으로 표기 금지
4. **필수 구성 요소 (본문 `body_markdown`)**:
   - 본문 길이 **공백 포함 1,200자 이상**.
   - **Markdown 비교·정리 표(`| ... |`)** 1개 이상 포함.
   - 흑백 미니멀 시각 블록 **`.sn-chart`** (막대 비교 차트) 또는 **`.sn-timeline`** (단계/동선 타임라인) 중 **최소 1개** 포함.
     - `.sn-chart` 예시:
       `<div class="sn-chart" role="img" aria-label="..."><p class="sn-chart-title">...</p><ul class="sn-bar-list"><li class="sn-bar-row"><span class="sn-bar-label">항목</span><span class="sn-bar-track"><span class="sn-bar-fill" style="width:80%"></span></span><span class="sn-bar-val">값</span></li></ul><p class="sn-chart-note">※ ...</p></div>`
     - `.sn-timeline` 예시:
       `<ul class="sn-timeline"><li><strong>1단계</strong> — 설명</li></ul>`
   - `summary`: 핵심 3줄 요약 (배열 길이 정확히 3).
   - `faq`: 실제 독자가 궁금해할 질문·답변 3개 (`[{{"q": "...", "a": "..."}}]`).
   - `keywords`: 검색 키워드 4~6개 배열.
   - `slug`: 영문 소문자·숫자·하이픈(`-`)만, 3~6단어, 기존 슬러그와 중복 금지.
   - `info`: 행사·일정·핵심 요약 박스가 필요하면 `{{rows: [{{label, value}}], links: [{{label, url}}], checked: "{today_str}", note: "..."}}`, 불필요하면 `null`.
   - `body_markdown` 안에는 `<h1>`·`##` 제목, YAML front matter, 이미지 태그를 직접 넣지 마세요(이미지는 스크립트가 안전하게 배치합니다). 소제목은 `###`를 사용하세요.
{retry_block}
### 출력 형식
다른 설명 없이 **반드시 아래 JSON 객체 하나만 ```json ... ``` 코드블록으로 출력**하세요.
```json
{{
  "slug": "example-slug-3-tips",
  "title": "제목",
  "description": "검색 결과용 한두 문장 설명 (60~120자)",
  "section": "",
  "region": "",
  "keywords": ["키워드1", "키워드2", "키워드3", "키워드4"],
  "summary": ["요약1", "요약2", "요약3"],
  "info": null,
  "faq": [
    {{"q": "질문1", "a": "답변1"}},
    {{"q": "질문2", "a": "답변2"}},
    {{"q": "질문3", "a": "답변3"}}
  ],
  "related_products": [],
  "tobaki_photo": "",
  "hero_alt": "대표 사진 설명(한국어)",
  "hero_photo_prompt": "Natural editorial photo prompt in English or empty",
  "illustration_prompt": "Minimalist ink illustration prompt in English or empty",
  "illustration_alt": "감성 일러스트 설명(한국어)",
  "illustration_caption": "감성 일러스트 캡션(AI 이미지 안내 포함)",
  "body_markdown": "본문 마크다운..."
}}
```
"""


def validate_post(data: dict, category: str, existing_slugs: set[str], catalog: dict) -> list[str]:
    errs = []
    slug = str(data.get("slug") or "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{4,70}[a-z0-9]", slug):
        errs.append(f"slug 형식 오류: {slug!r} (영소문자·숫자·하이픈만 허용)")
    if slug in existing_slugs:
        errs.append(f"slug 중복: {slug}")

    title = str(data.get("title") or "").strip()
    desc = str(data.get("description") or "").strip()
    body = str(data.get("body_markdown") or "").strip()
    if len(title) < 8:
        errs.append("title이 너무 짧습니다.")
    if len(desc) < 35:
        errs.append("description이 너무 짧습니다 (35자 이상).")
    if len(body) < 800:
        errs.append(f"body_markdown이 너무 짧습니다 ({len(body)}자 < 800자).")

    if category == "로컬 이야기":
        if data.get("section") not in VALID_SECTIONS:
            errs.append(f"로컬 이야기 section 오류: {data.get('section')!r}")

    summary = data.get("summary") or []
    if not isinstance(summary, list) or len(summary) != 3:
        errs.append("summary는 정확히 3개 항목이어야 합니다.")

    faq = data.get("faq") or []
    if not isinstance(faq, list) or len(faq) < 2:
        errs.append("faq는 최소 2개 이상이어야 합니다.")

    has_md_table = bool(re.search(r"(?m)^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", body))
    has_html_table = "<table" in body.lower()
    if not (has_md_table or has_html_table):
        errs.append("본문에 Markdown 비교·정리 표(|---|)가 없습니다.")
    if "sn-chart" not in body and "sn-timeline" not in body:
        errs.append("본문에 .sn-chart 또는 .sn-timeline 시각 블록이 없습니다.")

    full_text = "\n".join([title, desc, body, json.dumps(summary, ensure_ascii=False), json.dumps(faq, ensure_ascii=False)])
    for w in HARD_BANNED:
        if w in full_text:
            errs.append(f"금지어 포함: {w!r}")

    stripped_sonmat = full_text.replace("두메손맛", "")
    if "손맛" in stripped_sonmat:
        errs.append("금지어 포함: '손맛' (두메손맛 외 금지)")

    stripped_suje = full_text.replace("수제비", "")
    if "수제" in stripped_suje and "감자떡" not in title:
        errs.append("금지어 포함: '수제' (수제비·감자떡 외 금지)")

    is_nomil_mandu = any(k in title for k in ("감자만두", "옹심이", "옹제비"))
    if is_nomil_mandu:
        for bad_cook in ("전자레인지", "에어프라이어"):
            if bad_cook in body and "금지" not in body and "피하" not in body and "권장하지" not in body:
                errs.append(f"노밀가루 감자만두/옹심이/옹제비 조리 금지어 포함: {bad_cook}")

    if category == "토박이마을 이야기":
        valid_photos = {p["photo"] for p in catalog["products"]}
        tp = str(data.get("tobaki_photo") or "").strip()
        if tp not in valid_photos or not (PHOTOS / tp).exists():
            errs.append(f"토박이마을 이야기 공식 사진 오류: {tp!r}")
        rp = data.get("related_products") or []
        if not isinstance(rp, list) or len(rp) < 1:
            errs.append("토박이마을 이야기는 related_products가 1개 이상 필수입니다.")
    else:
        if not str(data.get("hero_photo_prompt") or "").strip():
            errs.append("로컬 이야기/부엌 꿀팁은 hero_photo_prompt가 필요합니다.")

    return errs


def yaml_q(val: str) -> str:
    s = str(val).replace("\r", " ").replace("\n", " ").strip()
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_front_matter(order: int, category: str, today_str: str, data: dict, hero_file: str, hero_credit: str) -> str:
    lines = [
        "---",
        f"order: {order}",
        f"slug: {data['slug'].strip()}",
        f"category: {category}",
    ]
    if category == "로컬 이야기":
        lines.append(f"section: {data['section']}")
        if data.get("region"):
            lines.append(f"region: {str(data['region']).strip()}")
    lines += [
        f"date: {today_str}",
        f"title: {yaml_q(data['title'])}",
        f"description: {yaml_q(data['description'])}",
        "keywords: [" + ", ".join(yaml_q(k) for k in (data.get("keywords") or [])) + "]",
        "hero:",
        f"  file: {hero_file}",
        f"  alt: {yaml_q(data.get('hero_alt') or data['title'])}",
        f"  credit: {yaml_q(hero_credit)}",
        "summary:",
    ]
    for s in data.get("summary") or []:
        lines.append(f"  - {yaml_q(s)}")

    info = data.get("info")
    if isinstance(info, dict) and info.get("rows"):
        lines.append("info:")
        lines.append("  rows:")
        for row in info["rows"]:
            lines.append(f"    - label: {yaml_q(row.get('label', ''))}")
            lines.append(f"      value: {yaml_q(row.get('value', ''))}")
        if info.get("links"):
            lines.append("  links:")
            for lk in info["links"]:
                lines.append(f"    - label: {yaml_q(lk.get('label', ''))}")
                lines.append(f"      url: {yaml_q(lk.get('url', ''))}")
        lines.append(f"  checked: {today_str}")
        if info.get("note"):
            lines.append(f"  note: {yaml_q(info['note'])}")

    faq = data.get("faq") or []
    if faq:
        lines.append("faq:")
        for item in faq:
            lines.append(f"  - q: {yaml_q(item.get('q', ''))}")
            lines.append(f"    a: {yaml_q(item.get('a', ''))}")

    rp = data.get("related_products") or []
    if rp:
        lines.append("related_products:")
        for item in rp:
            if item.get("name") and item.get("url"):
                lines.append(f"  - name: {yaml_q(item['name'])}")
                lines.append(f"    url: {yaml_q(item['url'])}")
                if item.get("reason"):
                    lines.append(f"    reason: {yaml_q(item['reason'])}")

    lines.append("---")
    return "\n".join(lines)


def write_github_output(kv: dict) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as f:
        for k, v in kv.items():
            f.write(f"{k}={v}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="식탁노트 일일 자동 포스팅 생성기")
    parser.add_argument("--category", default="auto", choices=["auto"] + ROTATION)
    parser.add_argument("--text-model", default=FALLBACK_TEXT_MODELS[0])
    parser.add_argument("--image-model", default="gemini-3.1-flash-image")
    parser.add_argument("--force", action="store_true", help="오늘 글이 이미 있어도 새로 생성")
    parser.add_argument("--dry-run", action="store_true", help="파일 저장 없이 생성·검증만 수행")
    parser.add_argument("--skip-images", action="store_true", help="AI 이미지 생성을 건너뜀")
    args = parser.parse_args()

    today_str = kst_today().isoformat()
    posts = parse_existing_posts()
    existing_slugs = {p["slug"] for p in posts}

    if not args.force and any(p["date"] == today_str for p in posts):
        print(f"SKIP_ALREADY_PUBLISHED_TODAY ({today_str})")
        write_github_output({"published": "false", "reason": "already_published"})
        return 0

    order = (posts[-1]["order"] + 1) if posts else 1
    category = next_category(posts, args.category)
    catalog = load_catalog()
    use_search = category != "토박이마을 이야기"

    print(f"[INFO] date={today_str} order={order} category={category}")

    data = None
    used_model = ""
    feedback = ""
    for attempt in (1, 2):
        prompt = build_prompt(category, order, today_str, posts, catalog, feedback=feedback)
        raw, used_model = generate_text_with_fallback(prompt, args.text_model, use_search)
        try:
            candidate = extract_json_object(raw)
        except Exception as exc:
            feedback = f"JSON 파싱 실패: {exc}"
            print(f"[WARN] Attempt {attempt} JSON parse error: {exc}")
            continue
        errs = validate_post(candidate, category, existing_slugs, catalog)
        if not errs:
            data = candidate
            print(f"[OK] Validation passed on attempt {attempt} (model={used_model})")
            break
        feedback = "\n".join(f"- {e}" for e in errs)
        print(f"[WARN] Attempt {attempt} validation errors:\n{feedback}")

    if data is None:
        print("[ERROR] 검증을 통과한 글을 생성하지 못했습니다. 중단합니다.")
        write_github_output({"published": "false", "reason": "validation_failed"})
        return 1

    slug = data["slug"].strip()
    body = data["body_markdown"].strip()

    if category == "토박이마을 이야기":
        hero_file = data["tobaki_photo"].strip()
        hero_credit = "사진: 토박이마을 공식 상품 원본 이미지 (무변형)"
        illus_file = ""
    else:
        hero_file = f"ai-{slug}-hero.jpg"
        hero_credit = (
            "AI로 만든 이미지예요. 실제 장소 사진이 아니에요."
            if category == "로컬 이야기"
            else "AI로 만든 이미지예요."
        )
        illus_file = f"illus-{slug}.jpg" if str(data.get("illustration_prompt") or "").strip() else ""

    if args.dry_run:
        print(json.dumps({
            "dry_run": True,
            "order": order,
            "slug": slug,
            "category": category,
            "title": data["title"],
            "hero_file": hero_file,
            "illus_file": illus_file,
            "body_len": len(body),
            "model": used_model,
        }, ensure_ascii=False, indent=2))
        write_github_output({"published": "false", "reason": "dry_run"})
        return 0

    if category != "토박이마을 이야기" and not args.skip_images:
        PHOTOS.mkdir(parents=True, exist_ok=True)
        hero_bytes, hero_mime = generate_image(data["hero_photo_prompt"], "photo", args.image_model, "16:9")
        (PHOTOS / hero_file).write_bytes(hero_bytes)
        print(f"[OK] Saved hero {hero_file} ({len(hero_bytes)} bytes, {hero_mime})")

        if illus_file:
            try:
                illus_bytes, illus_mime = generate_image(
                    data["illustration_prompt"], "illustration", args.image_model, "16:9"
                )
                (PHOTOS / illus_file).write_bytes(illus_bytes)
                print(f"[OK] Saved illustration {illus_file} ({len(illus_bytes)} bytes, {illus_mime})")
                cap = str(data.get("illustration_caption") or "").strip()
                if "AI" not in cap:
                    cap = (cap + " " if cap else "") + "AI로 만든 감성 일러스트예요."
                if category == "로컬 이야기" and "실제 장소" not in cap:
                    cap += " 실제 장소 사진이 아니에요."
                alt = str(data.get("illustration_alt") or f"{data['title']} 감성 일러스트").strip()
                illus_html = (
                    f'<figure class="illus-fig">\n'
                    f'  <img src="../assets/photos/{illus_file}" alt="{alt}" loading="lazy">\n'
                    f'  <figcaption>{cap}</figcaption>\n'
                    f'</figure>'
                )
                if illus_file not in body:
                    marker = body.find('<ul class="sn-timeline">')
                    if marker != -1:
                        body = body[:marker].rstrip() + "\n\n" + illus_html + "\n\n" + body[marker:]
                    else:
                        body = body + "\n\n" + illus_html
            except Exception as exc:
                print(f"[WARN] Illustration generation skipped: {exc}")

    fm = build_front_matter(order, category, today_str, data, hero_file, hero_credit)
    out_file = CONTENT / f"{order}-{slug}.md"
    out_file.write_text(fm + "\n\n" + body + "\n", encoding="utf-8", newline="\n")
    print(f"CREATED_POST={out_file.name}")
    print(json.dumps({
        "published": True,
        "order": order,
        "slug": slug,
        "category": category,
        "title": data["title"],
        "date": today_str,
        "model": used_model,
    }, ensure_ascii=False))

    write_github_output({
        "published": "true",
        "order": str(order),
        "slug": slug,
        "category": category,
        "title": data["title"].replace("\n", " "),
        "date": today_str,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
