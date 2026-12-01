import logging
import os
import sys
import time
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("daily_books")


class ConfigError(Exception):
    """环境变量配置错误"""


class TelegramPushError(Exception):
    """Telegram 消息推送失败"""


def parse_bool(val: str) -> bool:
    return val.strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> dict[str, Any]:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    zlib_url = os.environ.get("ZLIB_URL", "https://z-library.sk").strip().rstrip("/")
    zlib_path = os.environ.get("ZLIB_PATH", "/").strip()
    if not zlib_path.startswith("/"):
        zlib_path = "/" + zlib_path
    zlib_cookie = os.environ.get("ZLIB_COOKIE", "").strip()
    raw_limit = os.environ.get("BOOK_LIMIT", "10").strip()
    test_mode = parse_bool(os.environ.get("TEST_MODE", "0"))

    if not token:
        raise ConfigError("缺少必填环境变量 TG_BOT_TOKEN")
    if not chat_id:
        raise ConfigError("缺少必填环境变量 TG_CHAT_ID")
    if not zlib_url.startswith(("http://", "https://")):
        raise ConfigError(f"ZLIB_URL 格式无效: {zlib_url}")

    try:
        book_limit = int(raw_limit)
        if book_limit <= 0:
            raise ValueError
    except ValueError as exc:
        raise ConfigError(f"BOOK_LIMIT 必须为正整数，当前值: {raw_limit}") from exc

    return {
        "tg_token": token,
        "tg_chat_id": chat_id,
        "zlib_url": zlib_url,
        "zlib_path": zlib_path,
        "zlib_cookie": zlib_cookie,
        "book_limit": book_limit,
        "test_mode": test_mode,
    }


def build_session(cookie: str = "", total_retries: int = 3, backoff_factor: float = 1.5) -> requests.Session:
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

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://z-library.sk/",
    }
    if cookie:
        headers["Cookie"] = cookie

    session.headers.update(headers)
    return session


def _clean_text(val: str | None) -> str:
    if not val:
        return ""
    return " ".join(val.split()).strip()


def _extract_from_card(card: Tag, base_url: str) -> dict[str, str] | None:
    """从单个书目卡片/行节点中提取书名、作者、格式与链接"""
    title_el = (
        card.select_one('[itemprop="name"]')
        or card.select_one('a[href*="/book/"]')
        or card.select_one('h3 a, h4 a, .book-title a, .title a')
    )
    title = _clean_text(title_el.get("title") or title_el.get_text() if title_el else "")
    if not title:
        title = _clean_text(card.get("title"))

    link_el = title_el if (isinstance(title_el, Tag) and title_el.name == "a" and title_el.get("href")) else (
        card.select_one('a[href*="/book/"]') or card.select_one("a[href]")
    )
    href = _clean_text(link_el.get("href") if isinstance(link_el, Tag) else "")
    full_url = urljoin(base_url + "/", href) if href else base_url

    author_el = (
        card.select_one('[itemprop="author"]')
        or card.select_one('a[href*="/author/"]')
        or card.select_one('.authors a, .author a, .book-author, .author')
    )
    author = _clean_text(author_el.get_text() if author_el else "")

    ext_el = (
        card.select_one('[itemprop="bookFormat"]')
        or card.select_one('.book-property__extension .property_value, .extension, .format, .badge-ext')
    )
    ext = _clean_text(ext_el.get_text() if ext_el else "").upper()
    if not ext:
        card_text = card.get_text(" ", strip=True).upper()
        for fmt in ("EPUB", "PDF", "MOBI", "AZW3", "DJVU", "FB2", "TXT"):
            if f" {fmt} " in f" {card_text} ":
                ext = fmt
                break

    if not title:
        return None

    return {
        "title": title,
        "author": author or "未知作者",
        "ext": ext,
        "url": full_url,
    }


def parse_books_html(html: str, base_url: str, limit: int) -> list[dict[str, str]]:
    """使用 BeautifulSoup 解析页面书目，支持多种常见列表容器"""
    soup = BeautifulSoup(html, "html.parser")

    page_title = _clean_text(soup.title.get_text() if soup.title else "")
    logger.info("页面标题: %s | HTML 字符长度: %d", page_title or "<无标题>", len(html))

    # 常见书目卡片/行选择器按优先级排列
    candidate_selectors = [
        "z-bookcard",
        ".resItemBox",
        ".book-item",
        ".book-card",
        '[data-book_id]',
        "table tr",
    ]

    matched_cards: list[Tag] = []
    used_selector = ""
    for sel in candidate_selectors:
        nodes = soup.select(sel)
        # 过滤掉纯表头行
        if sel == "table tr":
            nodes = [n for n in nodes if n.find("td") and n.find("a")]
        if nodes:
            matched_cards = nodes
            used_selector = sel
            break

    logger.info("匹配选择器: %s | 候选节点数: %d", used_selector or "<无匹配>", len(matched_cards))

    books: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str]] = set()

    for card in matched_cards:
        item = _extract_from_card(card, base_url)
        if not item:
            continue
        key = (item["title"], item["url"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        books.append(item)
        if len(books) >= limit:
            break

    # 若卡片容器未命中，尝试退化提取包含 /book/ 的链接
    if not books:
        book_links = soup.select('a[href*="/book/"]')
        logger.info("进入链接兜底解析，找到 /book/ 链接数: %d", len(book_links))
        for a_tag in book_links:
            t = _clean_text(a_tag.get("title") or a_tag.get_text())
            href = _clean_text(a_tag.get("href"))
            if not t or len(t) < 2 or not href:
                continue
            full_url = urljoin(base_url + "/", href)
            key = (t, full_url)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            books.append({"title": t, "author": "未知作者", "ext": "", "url": full_url})
            if len(books) >= limit:
                break

    logger.info("最终解析出有效书目数: %d", len(books))
    return books


def fetch_books(
    session: requests.Session,
    base_url: str,
    path: str,
    limit: int,
    has_cookie: bool,
) -> list[dict[str, str]]:
    target_url = f"{base_url}{path}"
    logger.info("正在请求书源站点: %s (目标数量: %d, 已带 Cookie: %s)", target_url, limit, has_cookie)

    try:
        resp = session.get(target_url, timeout=20, allow_redirects=True)
        logger.info(
            "响应状态: HTTP %d | 最终 URL: %s | 跳转次数: %d",
            resp.status_code,
            resp.url,
            len(resp.history),
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.error("请求书源站点失败: %s", exc)
        return []

    html = resp.text
    lower_html = html.lower()
    if any(k in lower_html for k in ("cf-browser-verification", "just a moment...", "challenge-platform", "sign in", "log in")):
        logger.warning("检测到疑似登录页、人机验证或拦截页提示，可能导致书目为空")

    books = parse_books_html(html, base_url, limit)
    if not books:
        snippet = " ".join(html[:600].split())
        logger.warning("未解析到任何书目，HTML 片段预览: %s", snippet)

    return books[:limit]


def escape_markdown_v2(text: str) -> str:
    """转义 Telegram MarkdownV2 保留字符"""
    special_chars = r"_*[]()~`>#+-=|{}.!"
    return "".join(f"\\{ch}" if ch in special_chars else ch for ch in text)


def build_message(books: list[dict[str, str]], use_markdown_v2: bool = False) -> str:
    if use_markdown_v2:
        header = f"📚 *今日书单推荐（{len(books)} 本）*\n"
        lines = [header]
        for idx, book in enumerate(books, start=1):
            title = escape_markdown_v2(book.get("title") or "未知书名")
            author = escape_markdown_v2(book.get("author") or "未知作者")
            ext = book.get("ext", "").strip()
            url = book.get("url") or "https://z-library.sk"
            tag = f" \\[{escape_markdown_v2(ext)}\\]" if ext else ""
            lines.append(f"{idx}\\. *{title}*{tag} — {author}\n{escape_markdown_v2(url)}")
        return "\n\n".join(lines)

    lines = [f"📚 今日书单推荐（{len(books)} 本）\n"]
    for idx, book in enumerate(books, start=1):
        title = book.get("title") or "未知书名"
        author = book.get("author") or "未知作者"
        ext = book.get("ext", "").strip()
        url = book.get("url") or "https://z-library.sk"
        tag = f" [{ext}]" if ext else ""
        lines.append(f"{idx}. {title}{tag} — {author}\n{url}")
    return "\n\n".join(lines)


def send_telegram_message(
    session: requests.Session,
    token: str,
    chat_id: str,
    text: str,
    parse_mode: str | None = None,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """
    发送 Telegram 消息，处理网络异常、HTTP 状态码、429 限流及 API 返回 ok=False 的情况。
    """
    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode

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

            try:
                data = resp.json()
            except ValueError as exc:
                raise TelegramPushError(f"Telegram 返回非 JSON 响应: {resp.text[:200]}") from exc

            if not data.get("ok"):
                description = data.get("description", "未知 API 错误")
                error_code = data.get("error_code", "N/A")
                raise TelegramPushError(f"Telegram API 拒绝请求 [code={error_code}]: {description}")

            logger.info("Telegram 消息发送成功 (message_id=%s)", data.get("result", {}).get("message_id"))
            return data

        except requests.Timeout as exc:
            last_error = exc
            logger.warning("请求 Telegram 超时 (%d/%d): %s", attempt, max_attempts, exc)
        except requests.RequestException as exc:
            last_error = exc
            logger.warning("请求 Telegram 网络异常 (%d/%d): %s", attempt, max_attempts, exc)
        except TelegramPushError as exc:
            last_error = exc
            if parse_mode and ("can't parse entities" in str(exc).lower() or "parse entities" in str(exc).lower()):
                logger.warning("Markdown 格式解析失败，切换为纯文本重试")
                payload.pop("parse_mode", None)
                parse_mode = None
                continue
            logger.error("Telegram 推送业务错误 (%d/%d): %s", attempt, max_attempts, exc)

        if attempt < max_attempts:
            sleep_sec = 2 * attempt
            time.sleep(sleep_sec)

    raise TelegramPushError(f"在 {max_attempts} 次尝试后仍未能推送消息") from last_error


def main() -> int:
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("配置校验失败: %s", exc)
        return 1

    session = build_session(cookie=cfg["zlib_cookie"])

    if cfg["test_mode"]:
        logger.info("TEST_MODE 已开启，使用示例书目测试 Telegram 推送")
        books = [
            {
                "title": "示例书目：深度工作",
                "author": "Cal Newport",
                "ext": "EPUB",
                "url": cfg["zlib_url"],
            }
        ]
    else:
        books = fetch_books(
            session=session,
            base_url=cfg["zlib_url"],
            path=cfg["zlib_path"],
            limit=cfg["book_limit"],
            has_cookie=bool(cfg["zlib_cookie"]),
        )

    if not books:
        logger.warning("本次未获取到可推送的书目，跳过发送")
        return 0

    message = build_message(books, use_markdown_v2=False)
    try:
        send_telegram_message(
            session=session,
            token=cfg["tg_token"],
            chat_id=cfg["tg_chat_id"],
            text=message,
            parse_mode=None,
            max_attempts=3,
        )
    except TelegramPushError as exc:
        logger.error("最终推送失败: %s", exc)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
