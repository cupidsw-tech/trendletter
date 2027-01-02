"""AI 인사이트: 주요 AI(챗GPT·제미나이·클로드·메타 등)의 최근 24시간 변화/뉴스를
수집 → GPT로 1회 요약 → '🤖 AI 인사이트'를 매일 아침 텔레그램으로 별도 발송.

[설계]
- 트렌드레터 본문(소스 크롤)과 독립. '나의 다짐'처럼 신규 글 유무와 무관하게 매일 1회.
- 소스는 코드에 고정(AI_FEEDS). 공식 블로그 RSS(변화/기술) + 구글뉴스 RSS(키워드 뉴스·한국어).
  · Claude(Anthropic)·Gemini·Meta는 공식 RSS가 없어 구글뉴스 RSS(when:1d)로 커버.
- GPT 호출은 하루 1회(gpt-4o-mini) — 개별 기사 요약이 아니라 '오늘의 AI 핵심' 다이제스트.
- env AI_INSIGHT_ENABLED=0 이면 전체 OFF (기본 ON).

[비용] 하루 1회 요약 + 피드 파싱뿐 — Neon/비용 영향 미미.
"""
import calendar
import html
import logging
import os
import time
from datetime import datetime
from urllib.parse import quote

import feedparser
import requests

from sqlalchemy.orm import Session

from core.models import User
from src.telegram_sender import send_message as tg_send

logger = logging.getLogger("trend-letter")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
}
FEED_TIMEOUT = 15          # 피드 1개당 네트워크 타임아웃(초)
WINDOW_HOURS = 24          # 수집 시간창
MAX_PER_FEED = 5           # 피드당 최대 수집
MAX_HEADLINES = 28         # GPT에 넘기는 총 헤드라인 수
MAX_LINKS = 8              # 메시지 하단 '더 읽기' 링크 수


def _gnews(query: str) -> str:
    """구글뉴스 RSS(한국어, 최근 1일) URL. 공식 RSS 없는 AI도 키워드로 커버."""
    q = quote(f"{query} when:1d")
    return f"https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"


# (라벨, 피드URL) — 라벨은 수집 항목 그룹 표시용
AI_FEEDS = [
    # 공식 블로그 RSS (변화/기술 발표 원문)
    ("OpenAI", "https://openai.com/news/rss.xml"),
    ("Google DeepMind", "https://deepmind.google/blog/rss.xml"),
    ("Google AI", "https://blog.google/technology/ai/rss/"),
    ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
    # 구글뉴스 키워드 RSS (한국어 뉴스·24h)
    ("챗GPT/OpenAI", _gnews("ChatGPT OR OpenAI")),
    ("제미나이(구글)", _gnews("Google Gemini")),
    ("클로드(Anthropic)", _gnews("Anthropic Claude")),
    ("메타 AI", _gnews("Meta AI OR Llama")),
    # 기타 AI 툴(그록·퍼플렉시티·피클·Suno·Mistral 등) — 2개로 나눠 담아 한쪽이 독식 않게
    ("기타 AI 툴", _gnews("Grok OR xAI OR Perplexity OR Pickle OR 피클")),
    ("기타 AI 툴", _gnews("Suno OR Mistral OR Midjourney OR Runway OR Pika")),
    ("AI 전반", _gnews("AI 인공지능 생성형")),
]


def _clean_title(title: str) -> str:
    """구글뉴스 제목 끝의 ' - 매체명' 꼬리 제거."""
    t = (title or "").strip()
    if " - " in t:
        t = t.rsplit(" - ", 1)[0].strip()
    return t


def _entry_ts(entry) -> float | None:
    """발행 시각(UTC epoch). 없으면 None."""
    for key in ("published_parsed", "updated_parsed"):
        st = getattr(entry, key, None)
        if st:
            try:
                return calendar.timegm(st)
            except Exception:
                pass
    return None


def gather_ai_news(window_hours: int = WINDOW_HOURS) -> list[dict]:
    """AI_FEEDS에서 최근 window_hours 내 항목 수집 → dict 리스트.

    반환: [{label, title, url, source}], 제목 기준 중복 제거.
    """
    cutoff = time.time() - window_hours * 3600
    seen: set[str] = set()
    items: list[dict] = []

    for label, feed_url in AI_FEEDS:
        try:
            resp = requests.get(feed_url, headers=HEADERS, timeout=FEED_TIMEOUT)
            feed = feedparser.parse(resp.content)
        except Exception as e:
            logger.warning(f"[AI인사이트] 피드 실패({label}): {e}")
            continue

        picked = 0
        for entry in feed.entries:
            if picked >= MAX_PER_FEED:
                break
            ts = _entry_ts(entry)
            # 날짜 있으면 24h 필터. 구글뉴스(when:1d)는 이미 최신이라 날짜불명도 허용.
            if ts is not None and ts < cutoff:
                continue

            title = _clean_title(entry.get("title", ""))
            url = entry.get("link", "")
            if not title or len(title) < 8 or not url:
                continue

            key = title.lower()[:60]
            if key in seen:
                continue
            seen.add(key)

            src = ""
            if getattr(entry, "source", None):
                src = getattr(entry.source, "title", "") or ""

            items.append({"label": label, "title": title, "url": url, "source": src})
            picked += 1

    logger.info(f"[AI인사이트] {len(items)}건 수집(24h)")
    return items[:MAX_HEADLINES]


def _build_digest(items: list[dict]) -> str | None:
    """수집 헤드라인 → GPT 1회로 '오늘의 AI 핵심' 다이제스트(한국어). 실패 시 None."""
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        logger.warning("[AI인사이트] OPENAI_API_KEY 없음 — 요약 없이 헤드라인만")
        return None

    lines = [f"- [{it['label']}] {it['title']}" for it in items]
    headlines = "\n".join(lines)

    system = (
        "당신은 AI 업계를 매일 브리핑하는 애널리스트입니다.\n"
        "입력은 최근 24시간 AI 관련 헤드라인 목록입니다(챗GPT/OpenAI, 제미나이/Google, "
        "클로드/Anthropic, 메타, 그리고 그록·퍼플렉시티·피클·Suno 등 '기타 AI 툴').\n"
        "아침에 빠르게 읽고 'AI 공부'에 쓰는 다이제스트를 작성하세요.\n"
        "규칙:\n"
        "1) 제일 위에 '오늘의 한 줄' 1문장 (가장 중요한 변화).\n"
        "2) 회사/모델별로 묶어 핵심만 불릿으로. 주요 AI 다음에 '기타 AI 툴' 그룹으로 "
        "그록·퍼플렉시티·피클 등 이슈가 있으면 묶어 주세요. 실제 변화·신기능·출시·가격·"
        "벤치마크 위주, 홍보/루머/주가 잡음은 과감히 생략.\n"
        "3) 새로 배울 거리(신기술·용어)가 있으면 '📌 공부 포인트'로 1~3개.\n"
        "4) 전체 12줄 이내, 간결한 한국어. 링크·번호 매기지 말 것(링크는 따로 붙음).\n"
        "5) 헤드라인에 의미있는 내용이 거의 없으면 솔직히 '오늘은 큰 변화 없음'이라고 쓰세요."
    )

    try:
        from openai import OpenAI
        client = OpenAI(api_key=key)
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": headlines},
            ],
            temperature=0.3,
            max_tokens=1100,
        )
        return (resp.choices[0].message.content or "").strip() or None
    except Exception as e:
        logger.error(f"[AI인사이트] GPT 요약 실패: {e}")
        return None


def _etext(s: str) -> str:
    """텔레그램 HTML '본문 텍스트'용 이스케이프.

    텔레그램 HTML은 &lt; &gt; &amp; &quot; 만 지원하고 &#x27;(작은따옴표) 같은
    숫자 엔티티는 해석하지 못해 화면에 그대로 보인다. 따라서 따옴표는
    이스케이프하지 않는다(본문 텍스트에선 &,<,>만 escape하면 충분).
    """
    return html.escape(s or "", quote=False)


def _render_message(digest: str | None, items: list[dict]) -> str:
    """텔레그램 HTML 메시지 조립: 헤더 + 다이제스트 + 더 읽기 링크."""
    today = datetime.now().strftime("%Y.%m.%d")
    out = [f"🤖 <b>AI 인사이트</b> · {today}", "━━━━━━━━━━━━━━━━━━"]

    if digest:
        out.append(_etext(digest))
    else:
        # GPT 없을 때 폴백: 라벨별 헤드라인 그대로
        out.append("<i>(요약 미생성 — 오늘의 AI 헤드라인)</i>")
        cur_label = None
        for it in items:
            if it["label"] != cur_label:
                cur_label = it["label"]
                out.append(f"\n<b>{_etext(cur_label)}</b>")
            out.append(f"• {_etext(it['title'])}")

    if items:
        out.append("\n🔗 <b>더 읽기 (원문)</b>")
        for it in items[:MAX_LINKS]:
            src = f" · {_etext(it['source'])}" if it.get("source") else ""
            # href 속성값은 따옴표 이스케이프 유지(quote=True)
            out.append(f'• <a href="{html.escape(it["url"])}">{_etext(it["title"])}</a>{src}')

    return "\n".join(out)


def deliver_ai_insight(db: Session, user: User):
    """'🤖 AI 인사이트'를 매일 아침 텔레그램으로 1회 발송(다짐과 별개 메시지).

    - env AI_INSIGHT_ENABLED=0 이면 스킵.
    - 텔레그램 ON + chat_id 있을 때만.
    """
    if os.getenv("AI_INSIGHT_ENABLED", "1") == "0":
        return
    if not (user.deliver_telegram and user.telegram_chat_id):
        return

    try:
        items = gather_ai_news()
    except Exception as e:
        logger.error(f"[AI인사이트] 수집 단계 실패: {e}")
        return

    if not items:
        logger.info(f"  [{user.email}] AI 인사이트: 24h 신규 없음 — 스킵")
        return

    digest = _build_digest(items)
    msg = _render_message(digest, items)

    if tg_send(msg, user.telegram_chat_id, parse_mode="HTML"):
        logger.info(f"  [{user.email}] AI 인사이트 발송 완료({len(items)}건)")
    else:
        logger.warning(f"  [{user.email}] AI 인사이트 발송 실패")
