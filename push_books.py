import logging
import os
import random
import re
import sys
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("daily_books_bot")

# 常见繁体字特征集，用于尽量筛出简体中文书名/作者
TRADITIONAL_CHARS = set(
    "國萬與專業學書點體開關東門馬龍鳳華慶實讓說請讀論觀類際這從對時機後戰業進發種裡邊處餘備圖館網路軟體硬體資料庫"
)

DEFAULT_TOPICS = [
    "计算机",
    "人工智能",
    "历史",
    "心理学",
    "经济学",
    "文学",
    "科学",
    "哲学",
    "传记",
    "数学",
]


class ConfigError(Exception):
    """环境变量配置错误"""


class TelegramPushError(Exception):
    """Telegram 消息推送失败"""


def is_simplified_chinese(text: str) -> bool:
    if not text:
        return False
    if not re.search(r"[\u4e00-\u9fff]", text):
        return False
    trad_count = sum(1 for ch in text if ch in TRADITIONAL_CHARS)
    return trad_count == 0


def load_config() -> dict[str, Any]:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    raw_limit = os.environ.get("BOOK_LIMIT", "5").strip()
    topic = os.environ.get("BOOK_TOPIC", "").strip()

    if not token:
        raise ConfigError("缺少必填环境变量 TG_BOT_TOKEN")
    if not chat_id:
        raise ConfigError("缺少必填环境变量 TG_CHAT_ID")

    try:
        limit = int(raw_limit)
        if limit <= 0:
            raise ValueError
    except ValueError as exc:
        raise ConfigError(f"BOOK_LIMIT 必须为正整数，当前值: {raw_limit}") from exc

    return {
        "tg_token": token,
        "tg_chat_id": chat_id,
        "book_limit": limit,
        "topic": topic,
    }


def build_session(total_retries: int = 3, backoff_factor: float = 1.5) -> requests.Session:
    session = requests.Session()
    retry_strategy = Retry(
        total=total_retries,
        connect=total_retries,
        read=total_retries,
        status=total_retries,
        backoff_factor=backoff_factor,
        status_forcelist=[408, 429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET", "POST"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": "DailyBooksBot/1.0 (+https://github.com)",
            "Accept": "application/json, text/plain, */*",
        }
    )
    return session


def fetch_simplified_books(session: requests.Session, limit: int, topic: str = "") -> list[dict[str, str]]:
    """
    通过公开书目检索接口获取中文图书记录，并过滤出简体中文书目。
    若指定主题未凑够 limit 本，会自动补充其他主题。
    """
    topics = [topic] if topic else random.sample(DEFAULT_TOPICS, k=min(4, len(DEFAULT_TOPICS)))
    if topic:
        extra = [t for t in DEFAULT_TOPICS if t != topic]
        random.shuffle(extra)
        topics.extend(extra[:3])

    books: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    for q in topics:
        if len(books) >= limit:
            break
        url = "https://openlibrary.org/search.json"
        params = {"q": q, "limit": 30}
        logger.info("正在检索主题 [%s] 获取中文书目...", q)

        try:
            resp = session.get(url, params=params, timeout=20)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            logger.warning("请求书目接口失败 (主题=%s): %s", q, exc)
            continue
        except ValueError as exc:
            logger.warning("解析书目 JSON 失败 (主题=%s): %s", q, exc)
            continue

        docs = data.get("docs") or []
        for doc in docs:
            title = (doc.get("title") or "").strip()
            authors = doc.get("author_name") or []
            author = ", ".join(str(a).strip() for a in authors[:2] if str(a).strip()) or "未知作者"
            year = doc.get("first_publish_year")
            key = (doc.get("key") or "").strip()
            book_url = f"https://openlibrary.org{key}" if key else "https://openlibrary.org"

            if not title or title in seen_titles:
                continue
            if not is_simplified_chinese(title):
                continue

            seen_titles.add(title)
            ext = str(year) if year else ""
            books.append(
                {
                    "title": title,
                    "author": author,
                    "ext": ext,
                    "url": book_url,
                }
            )
            if len(books) >= limit:
                break

    logger.info("最终筛选出简体中文书目数: %d", len(books))
    return books[:limit]


def build_message(books: list[dict[str, str]]) -> str:
    lines = [f"📚 今日简体中文书单（{len(books)} 本）\n"]
    for idx, book in enumerate(books, start=1):
        title = book.get("title") or "未知书名"
        author = book.get("author") or "未知作者"
        ext = book.get("ext", "").strip()
        url = book.get("url") or "https://openlibrary.org"
        tag = f" ({ext})" if ext else ""
        lines.append(f"{idx}. {title}{tag} — {author}\n{url}")
    return "\n\n".join(lines)


def send_telegram_message(
    session: requests.Session,
    token: str,
    chat_id: str,
    text: str,
    max_attempts: int = 3,
) -> dict[str, Any]:
    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    last_error: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.post(endpoint, json=payload, timeout=20)
            if resp.status_code == 429:
                retry_after = 5
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
                except ValueError:
                    pass
                logger.warning("触发 Telegram 限流 (429)，%d 秒后重试 (%d/%d)", retry_after, attempt, max_attempts)
                time.sleep(retry_after)
                continue

            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                raise TelegramPushError(
                    f"Telegram API 错误 [code={data.get('error_code', 'N/A')}]: {data.get('description', '未知错误')}"
                )
            logger.info("Telegram 消息发送成功 (message_id=%s)", data.get("result", {}).get("message_id"))
            return data
        except (requests.RequestException, ValueError, TelegramPushError) as exc:
            last_error = exc
            logger.warning("推送尝试 (%d/%d) 失败: %s", attempt, max_attempts, exc)
            if attempt < max_attempts:
                time.sleep(2 * attempt)

    raise TelegramPushError(f"重试 {max_attempts} 次后仍推送失败") from last_error


def main() -> int:
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("配置错误: %s", exc)
        return 1

    session = build_session()
    books = fetch_simplified_books(session=session, limit=cfg["book_limit"], topic=cfg["topic"])

    if not books:
        logger.warning("本次未筛选出符合条件的简体中文书目，跳过推送")
        return 0

    message = build_message(books)
    try:
        send_telegram_message(
            session=session,
            token=cfg["tg_token"],
            chat_id=cfg["tg_chat_id"],
            text=message,
        )
    except TelegramPushError as exc:
        logger.error("推送失败: %s", exc)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
