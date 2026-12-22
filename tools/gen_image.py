"""식탁노트용 Google AI Studio(Gemini) 이미지·감성 일러스트 생성 도구.

중요 원칙:
- 토박이마을 공식 상품 사진은 절대 AI로 생성하거나 변형하지 마세요.
  (`토박이마을 먹거리` 글에는 mytobaki.com 공식 원본 assets/photos/tobaki-* 만 사용)
- 본 도구는 `로컬 이야기` / `부엌 꿀팁` 글의 보조 사진이나 감성 에디토리얼 일러스트가
  필요할 때만 사용합니다. 생성된 이미지는 반드시 캡션에 AI 이미지임을 밝히세요.

실행 환경:
- TLS 지원 Python 필요 (이 PC에서는 `py -3.12` 권장)
- 환경변수 `GEMINI_API_KEY` 필수

예시:
  py -3.12 tools/gen_image.py "김장 배추를 절이는 따뜻한 한국 부엌 풍경" --style photo --out assets/photos/ai-kimchi-prep.jpg
  py -3.12 tools/gen_image.py "눈 오는 강원 산골 마을의 김 모락모락 나는 만둣국 그릇" --style illustration --out assets/photos/illus-winter-mandu.jpg
"""
import argparse
import base64
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_MODEL = "gemini-3.1-flash-image"

STYLE_PRESETS = {
    "photo": (
        "Natural editorial food and lifestyle photography in Korea, soft daylight, "
        "authentic everyday kitchen or seasonal local atmosphere, subtle muted color grading, "
        "clean minimalist composition, sharp natural textures, no text, no letters, no logo, no watermark. "
    ),
    "illustration": (
        "Warm minimalist Korean editorial illustration, delicate monochrome ink linework "
        "with very subtle low-saturation warm wash tones on off-white textured paper, "
        "calm literary magazine aesthetic matching a black-and-white minimal food blog, "
        "plenty of breathing room, no text, no letters, no logo, no watermark. "
    ),
}


def generate_image(prompt: str, style: str, model: str, aspect_ratio: str) -> tuple[bytes, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("환경변수 GEMINI_API_KEY가 설정되어 있지 않습니다.")

    full_prompt = STYLE_PRESETS[style] + prompt.strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": full_prompt}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": aspect_ratio},
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Gemini API 오류 ({err.code}): {detail}") from err

    for cand in data.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                return base64.b64decode(inline["data"]), mime
    raise RuntimeError(f"응답에 이미지 데이터가 없습니다: {json.dumps(data, ensure_ascii=False)[:400]}")


def main() -> int:
    parser = argparse.ArgumentParser(description="식탁노트 AI 이미지·감성 일러스트 생성기")
    parser.add_argument("prompt", help="생성할 장면 설명 (한국어/영어)")
    parser.add_argument("--style", choices=sorted(STYLE_PRESETS), default="photo", help="스타일 프리셋")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Gemini 이미지 모델 (기본: {DEFAULT_MODEL})")
    parser.add_argument("--aspect-ratio", default="16:9", help="비율 (예: 16:9, 4:3, 1:1)")
    parser.add_argument("--out", required=True, help="저장 경로 (예: assets/photos/ai-sample.jpg)")
    args = parser.parse_args()

    out_path = pathlib.Path(args.out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)

    img_bytes, mime = generate_image(args.prompt, args.style, args.model, args.aspect_ratio)
    out_path.write_bytes(img_bytes)
    print(f"SAVED {out_path} ({len(img_bytes)} bytes, {mime}, style={args.style}, model={args.model})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
