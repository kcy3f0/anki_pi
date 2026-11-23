# notifiers/discord_notifier.py
from __future__ import annotations
import logging
import queue
import re
import threading
from datetime import timedelta, timezone
from urllib.parse import urlparse

import requests
from domain.events import (
    NotificationEvent,
    CardReviewedEvent,
    ProgressResetEvent,
    DataClearedEvent,
    CardsImportedEvent,
    ExamCreatedEvent,
    ExamDeletedEvent,
    ExamsImportedEvent,
)

logger = logging.getLogger(__name__)
_TAIPEI_TZ = timezone(timedelta(hours=8))


class DiscordNotifier:
    """Discord Webhook 通知發送器（單一背景工作執行緒 + 有界佇列）。"""

    MAX_QUEUE_SIZE = 100

    def __init__(self, webhook_url: str):
        self.webhook_url = self._validate_webhook_url(webhook_url)
        self._queue: queue.Queue[str] = queue.Queue(maxsize=self.MAX_QUEUE_SIZE)
        self._worker_lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def _validate_webhook_url(self, url: str) -> str:
        """驗證 Discord Webhook URL 格式。"""
        if not url:
            raise ValueError("Discord Webhook URL 不能為空")

        parsed = urlparse(url)
        if not (parsed.scheme in ("http", "https") and parsed.netloc):
            raise ValueError("無效的 Discord Webhook URL 格式")

        # 驗證是否為 Discord 官方網域（安全性檢查）
        if not re.match(r".*discord(app)?\.com.*webhook.*", url, re.I):
            logger.warning("Webhook URL 似乎不是 Discord 官方網域: %s", url)

        return url

    def _ensure_worker(self) -> None:
        with self._worker_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._run_worker,
                    name="discord-notifier",
                    daemon=True,
                )
                self._worker.start()

    def _run_worker(self) -> None:
        while True:
            content = self._queue.get()
            try:
                requests.post(self.webhook_url, json={"content": content}, timeout=5)
            except requests.RequestException as e:
                logger.error("Discord Webhook 發送失敗: %s", e, exc_info=True)
            except Exception as e:
                logger.error("Discord Webhook 未知錯誤: %s", e, exc_info=True)
            finally:
                self._queue.task_done()

    def notify(self, event: NotificationEvent) -> None:
        if not self.webhook_url:
            return

        content = self._format_event(event)
        if not content:
            return

        self._ensure_worker()
        try:
            self._queue.put_nowait(content)
        except queue.Full:
            logger.warning("Discord 通知佇列已滿，略過通知。")

    def _format_event(self, event: NotificationEvent) -> str | None:
        if isinstance(event, CardReviewedEvent):
            rating_map = {
                1: "忘記 (Again)",
                2: "困難 (Hard)",
                3: "普通 (Good)",
                4: "簡單 (Easy)",
            }
            if hasattr(event.next_review, "astimezone"):
                next_rev_str = event.next_review.astimezone(_TAIPEI_TZ).strftime(
                    "%Y/%m/%d %H:%M"
                )
            else:
                next_rev_str = str(event.next_review or "")
            return f"🧠 記憶卡複習通知：\n- 單字：{event.front}\n- 評分：{rating_map.get(event.rating, '未知')}\n- 牌組：{', '.join(event.deck_names)}\n- 下次複習時間：{next_rev_str}"
        elif isinstance(event, ProgressResetEvent):
            return "⚠️ 所有記憶卡的學習進度已重置！"
        elif isinstance(event, DataClearedEvent):
            return "🔥 所有卡片、牌組與資料夾的資料已被清空！"
        elif isinstance(event, CardsImportedEvent):
            return f"📋 批次匯入成功！\n- 新增單字卡：{event.imported} 張\n- 合併重複卡：{event.merged} 張"
        elif isinstance(event, ExamCreatedEvent):
            if event.date and hasattr(event.date, "astimezone"):
                date_str = event.date.astimezone(_TAIPEI_TZ).strftime("%Y/%m/%d")
            else:
                date_str = str(event.date or "")
            return f"📅 新增考試行程通知：\n- 考試：{event.name}\n- 日期：{date_str}"
        elif isinstance(event, ExamDeletedEvent):
            return f"🗑️ 考試行程已刪除：{event.name}"
        elif isinstance(event, ExamsImportedEvent):
            return f"📋 批次匯入考試行程成功！共匯入 {event.count} 筆考試。"
        return None
