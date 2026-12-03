import logging
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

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

# 限定五大主题
ALLOWED_TOPICS = [
    "文学",
    "历史",
    "财经",
    "社科",
    "人文",
]

DEFAULT_DB_PATH = "./data/pushed_books.db"


class ConfigError(Exception):
    """环境变量配置错误"""


class TelegramPushError(Exception):
    """Telegram 消息推送失败"""


class HistoryStore:
    """基于 SQLite 的已推送书目历史记录存储"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        path_obj = Path(db_path)
        if path_obj.parent and str(path_obj.parent) not in ("", "."):
            path_obj.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pushed_books (
                    dedup_key TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    pushed_date TEXT NOT NULL,
                    pushed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pushed_date ON pushed_books(pushed_date)"
            )
            conn.commit()

    @staticmethod
    def make_dedup_key(title: str, author: str) -> str:
        norm_title = re.sub(r"[\s\W_]+", "", title.lower())
        norm_author = re.sub(r"[\s\W_]+", "", author.lower())
        return f"{norm_title}::{norm_author}"

    def is_pushed(self, title: str, author: str) -> bool:
        key = self.make_dedup_key(title, author)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM pushed_books WHERE dedup_key = ? LIMIT 1",
                (key,),
            ).fetchone()
        return row is not None

    def record_books(self, books: list[dict[str, str]]) -> None:
        if not books:
            return
        now = datetime.now(timezone.utc)
        pushed_date = now.strftime("%Y-%m-%d")
        pushed_at = now.isoformat(timespec="seconds")

        rows = [
            (
                self.make_dedup_key(b.get("title", ""), b.get("author", "")),
                b.get("title", ""),
                b.get("author", ""),
                b.get("topic", ""),
                pushed_date,
                pushed_at,
            )
            for b in books
            if b.get("title")
        ]
        if not rows:
            return

        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO pushed_books
                    (dedup_key, title, author, topic, pushed_date, pushed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
        logger.info("已将 %d 条书目写入历史去重库 (%s)", len(rows), self.db_path)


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
    db_path = os.environ.get("HISTORY_DB_PATH", DEFAULT_DB_PATH).strip() or DEFAULT_DB_PATH

    if not token:
        raise ConfigError("缺少必填环境变量 TG_BOT_TOKEN")
    if not chat_id:
        raise ConfigError("缺少必填环境变量 TG_CHAT_ID")

    if topic and topic not in ALLOWED_TOPICS:
        raise ConfigError(
            f"BOOK_TOPIC 仅支持以下限定主题: {', '.join(ALLOWED_TOPICS)}，当前值: {topic}"
        )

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
        "db_path": db_path,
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
            "User-Agent": "DailyBooksBot/1.2 (+https://github.com)",
            "Accept": "application/json, text/plain, */*",
        }
    )
    return session


def build_book_links(doc: dict[str, Any], title: str) -> dict[str, str]:
    key = (doc.get("key") or "").strip()
    ol_url = f"https://openlibrary.org{key}" if key else f"https://openlibrary.org/search?q={quote(title)}"

    ia_list = doc.get("ia") or []
    ia_id = next((str(item).strip() for item in ia_list if str(item).strip()), "")

    if ia_id:
        return {
            "primary_label": "下载/借阅页",
            "primary_url": f"https://archive.org/details/{quote(ia_id)}",
            "alt_label": "文件目录",
            "alt_url": f"https://archive.org/download/{quote(ia_id)}",
        }

    return {
        "primary_label": "书目详情",
        "primary_url": ol_url,
        "alt_label": "资源检索",
        "alt_url": f"https://archive.org/search?query={quote(title)}",
    }


def fetch_simplified_books(
    session: requests.Session,
    store: HistoryStore,
    limit: int,
    topic: str = "",
) -> list[dict[str, str]]:
    """
    从限定主题（文学、历史、财经、社科、人文）检索简体中文书目，
    过滤已推送历史记录，并生成直接下载或检索链接。
    """
    if topic:
        extra = [t for t in ALLOWED_TOPICS if t != topic]
        random.shuffle(extra)
        topics = [topic] + extra
    else:
        topics = ALLOWED_TOPICS.copy()
        random.shuffle(topics)

    books: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    skipped_history = 0

    for q in topics:
        if len(books) >= limit:
            break
        url = "https://openlibrary.org/search.json"
        params = {
            "q": q,
            "limit": 50,
            "fields": "key,title,author_name,first_publish_year,ia",
        }
        logger.info("正在检索限定主题 [%s] 获取简体中文书目...", q)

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

            if not title:
                continue
            if not is_simplified_chinese(title):
                continue
            if re.search(r"[\u4e00-\u9fff]", author) and not is_simplified_chinese(author):
                continue

            dedup_key = store.make_dedup_key(title, author)
            if dedup_key in seen_keys:
                continue
            if store.is_pushed(title, author):
                skipped_history += 1
                continue

            seen_keys.add(dedup_key)
            links = build_book_links(doc, title)
            books.append(
                {
                    "topic": q,
                    "title": title,
                    "author": author,
                    "ext": str(year) if year else "",
                    **links,
                }
            )
            if len(books) >= limit:
                break

    logger.info(
        "本次跳过历史已推 %d 本，最终筛选出新书目 %d 本",
        skipped_history,
        len(books),
    )
    return books[:limit]


def build_messages(books: list[dict[str, str]], max_len: int = 3900) -> list[str]:
    header = f"📚 今日简体中文书单（{len(books)} 本｜文学·历史·财经·社科·人文）"
    blocks: list[str] = []

    for idx, book in enumerate(books, start=1):
        title = book.get("title") or "未知书名"
        author = book.get("author") or "未知作者"
        topic = book.get("topic") or ""
        ext = book.get("ext", "").strip()
        year_tag = f" ({ext})" if ext else ""
        topic_tag = f"[{topic}] " if topic else ""

        p_label = book.get("primary_label", "详情")
        p_url = book.get("primary_url", "")
        a_label = book.get("alt_label", "检索")
        a_url = book.get("alt_url", "")

        block = (
            f"{idx}. {topic_tag}{title}{year_tag} — {author}\n"
            f"   🔗 {p_label}: {p_url}\n"
            f"   📥 {a_label}: {a_url}"
        )
        blocks.append(block)

    messages: list[str] = []
    current = header
    for block in blocks:
        candidate = f"{current}\n\n{block}"
        if len(candidate) > max_len and current != header:
            messages.append(current)
            current = block
        else:
            current = candidate

    if current:
        messages.append(current)
    return messages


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

    store = HistoryStore(cfg["db_path"])
    session = build_session()
    books = fetch_simplified_books(
        session=session,
        store=store,
        limit=cfg["book_limit"],
        topic=cfg["topic"],
    )

    if not books:
        logger.warning("本次未筛选出新的符合条件的简体中文书目，跳过推送")
        return 0

    messages = build_messages(books)
    try:
        for msg in messages:
            send_telegram_message(
                session=session,
                token=cfg["tg_token"],
                chat_id=cfg["tg_chat_id"],
                text=msg,
            )
    except TelegramPushError as exc:
        logger.error("推送失败，本次书目不计入历史去重库: %s", exc)
        return 1

    store.record_books(books)
    return 0


if __name__ == "__main__":
    sys.exit(main())
