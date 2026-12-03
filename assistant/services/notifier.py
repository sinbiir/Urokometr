"""Отправка уведомлений пользователям с записью в журнал."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from assistant.db.models import Notification, User

log = logging.getLogger(__name__)

# Ряды кнопок: (подпись, callback_data)
Buttons = list[list[tuple[str, str]]]


class Notifier:
    async def send(
        self,
        session: AsyncSession,
        recipient: User,
        text: str,
        kind: str,
        buttons: Buttons | None = None,
    ) -> bool:
        try:
            delivered = await self._deliver(recipient.tg_id, text, buttons)
        except Exception:  # noqa: BLE001 - сбой доставки не должен ломать бизнес-операцию
            log.exception("Не удалось доставить уведомление пользователю %s", recipient.id)
            delivered = False
        session.add(
            Notification(
                family_id=recipient.family_id,
                recipient_id=recipient.id,
                kind=kind,
                text=text,
                delivered=delivered,
            )
        )
        return delivered

    async def _deliver(self, tg_id: int, text: str, buttons: Buttons | None) -> bool:
        raise NotImplementedError


@dataclass
class SentMessage:
    tg_id: int
    text: str
    buttons: Buttons | None


class MemoryNotifier(Notifier):
    """Копит сообщения в памяти — для тестов и запуска без Telegram."""

    def __init__(self) -> None:
        self.sent: list[SentMessage] = []

    async def _deliver(self, tg_id: int, text: str, buttons: Buttons | None) -> bool:
        self.sent.append(SentMessage(tg_id, text, buttons))
        return True
