"""Схема данных.

Все datetime — наивный UTC (см. assistant.timeutil).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from assistant.timeutil import utcnow

ROLE_PARENT = "parent"
ROLE_CHILD = "child"

TASK_ONE_TIME = "one_time"
TASK_RECURRING = "recurring"
TASK_ACTIVE = "active"
TASK_DONE = "done"
TASK_CANCELLED = "cancelled"

OCC_PENDING = "pending"
OCC_DONE = "done"
OCC_CONFIRMED = "confirmed"
OCC_SKIPPED = "skipped"
OCC_MISSED = "missed"

ITEM_ACTIVE = "active"
ITEM_BOUGHT = "bought"
ITEM_REMOVED = "removed"

REM_SCHEDULED = "scheduled"
REM_SENT = "sent"
REM_CANCELLED = "cancelled"
REM_MISSED = "missed"

HW_EXPLAINING = "explaining"
HW_AWAITING = "awaiting_answers"
HW_EVALUATED = "evaluated"

APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_REJECTED = "rejected"

CAL_SCHOOL = "school"
CAL_FAMILY = "family"

CLAIM_PENDING = "pending"
CLAIM_APPROVED = "approved"
CLAIM_REJECTED = "rejected"

PREP_ACTIVE = "active"
PREP_DONE = "done"
PREP_CANCELLED = "cancelled"

PLACE_SCHOOL = "school"
PLACE_HOME = "home"
PLACE_ON_THE_WAY = "on_the_way"


class Base(DeclarativeBase):
    pass


class Family(Base):
    __tablename__ = "family"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class User(Base):
    """Профиль пользователя: роль, класс, город и часовой пояс."""

    __tablename__ = "user"

    id: Mapped[int] = mapped_column(primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    role: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(64))
    grade: Mapped[str | None] = mapped_column(String(16), default=None)
    city: Mapped[str | None] = mapped_column(String(128), default=None)
    # Координаты нужны только сервису погоды и в LLM не передаются.
    latitude: Mapped[float | None] = mapped_column(Float, default=None)
    longitude: Mapped[float | None] = mapped_column(Float, default=None)
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Moscow")
    digest_time: Mapped[str | None] = mapped_column(String(5), default=None)
    last_digest_date: Mapped[dt.date | None] = mapped_column(Date, default=None)
    # Вечернее сообщение «что взять завтра» (ребёнку) и воскресный отчёт (родителю); None — выключено.
    evening_time: Mapped[str | None] = mapped_column(String(5), default=None)
    last_evening_date: Mapped[dt.date | None] = mapped_column(Date, default=None)
    weekly_time: Mapped[str | None] = mapped_column(String(5), default=None)
    last_weekly_date: Mapped[dt.date | None] = mapped_column(Date, default=None)
    # Ученик в электронном дневнике и последняя оценка, о которой уже сообщили родителям.
    diary_student_id: Mapped[int | None] = mapped_column(Integer, default=None)
    last_grade_id: Mapped[int | None] = mapped_column(Integer, default=None)
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def is_parent(self) -> bool:
        return self.role == ROLE_PARENT

    @property
    def is_child(self) -> bool:
        return self.role == ROLE_CHILD


class ParentChildLink(Base):
    __tablename__ = "parent_child_link"
    __table_args__ = (UniqueConstraint("parent_id", "child_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    child_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)


class InviteCode(Base):
    __tablename__ = "invite_code"

    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"))
    role: Mapped[str] = mapped_column(String(16))
    created_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    used_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)


class Task(Base):
    """Задание от родителя ребёнку (TaskList из ТЗ)."""

    __tablename__ = "task_list"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    description: Mapped[str] = mapped_column(Text)
    assignee_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    creator_id: Mapped[int] = mapped_column(ForeignKey("user.id"))
    deadline: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    status: Mapped[str] = mapped_column(String(16), default=TASK_ACTIVE)
    type: Mapped[str] = mapped_column(String(16), default=TASK_ONE_TIME)
    recurrence_rule: Mapped[str | None] = mapped_column(String(64), default=None)
    time_of_day: Mapped[str | None] = mapped_column(String(5), default=None)
    start_date: Mapped[dt.date | None] = mapped_column(Date, default=None)
    remind: Mapped[bool] = mapped_column(Boolean, default=True)
    # Сколько звёзд ребёнок получает за выполнение.
    stars: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    assignee: Mapped[User] = relationship(foreign_keys=[assignee_id], lazy="joined")
    creator: Mapped[User] = relationship(foreign_keys=[creator_id], lazy="joined")


class TaskOccurrence(Base):
    """Экземпляр задания. У разового задания он один, у повторяющегося — по одному на дату."""

    __tablename__ = "task_occurrence"
    __table_args__ = (UniqueConstraint("task_id", "due_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("task_list.id"), index=True)
    due_date: Mapped[dt.date | None] = mapped_column(Date, default=None, index=True)
    due_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    status: Mapped[str] = mapped_column(String(16), default=OCC_PENDING, index=True)
    done_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    confirmed_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    parent_comment: Mapped[str | None] = mapped_column(Text, default=None)

    task: Mapped[Task] = relationship(lazy="joined")


class ShoppingItem(Base):
    """Пункт общего списка покупок (ShoppingList из ТЗ)."""

    __tablename__ = "shopping_list"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    title: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default=ITEM_ACTIVE)
    added_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    bought_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    bought_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class CalendarEvent(Base):
    """Событие встроенного календаря — используется, пока не привязан Google Календарь."""

    __tablename__ = "calendar_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    calendar: Mapped[str] = mapped_column(String(16))
    child_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    title: Mapped[str] = mapped_column(String(256))
    start_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    end_at: Mapped[dt.datetime] = mapped_column(DateTime)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class GoogleAccount(Base):
    """OAuth-токены Google. Значения зашифрованы ключом SECRET_KEY."""

    __tablename__ = "google_account"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), unique=True)
    label: Mapped[str | None] = mapped_column(String(256), default=None)
    refresh_token_enc: Mapped[str] = mapped_column(Text)
    access_token_enc: Mapped[str | None] = mapped_column(Text, default=None)
    access_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class CalendarBinding(Base):
    """Привязка календаря семьи (школьный календарь ребёнка или семейный) к календарю Google."""

    __tablename__ = "calendar_binding"
    __table_args__ = (UniqueConstraint("family_id", "kind", "child_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    child_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    google_account_id: Mapped[int] = mapped_column(ForeignKey("google_account.id"))
    google_calendar_id: Mapped[str] = mapped_column(String(256))
    title: Mapped[str | None] = mapped_column(String(256), default=None)

    account: Mapped[GoogleAccount] = relationship(lazy="joined")


class OAuthState(Base):
    __tablename__ = "oauth_state"

    state: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)


class EventRef(Base):
    """Короткий номер события для инструментов LLM вместо длинного идентификатора Google."""

    __tablename__ = "event_ref"
    __table_args__ = (UniqueConstraint("family_id", "calendar", "child_id", "provider", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    calendar: Mapped[str] = mapped_column(String(16))
    child_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    provider: Mapped[str] = mapped_column(String(16))
    external_id: Mapped[str] = mapped_column(String(512))


class Reminder(Base):
    __tablename__ = "reminder"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="reminder")
    text: Mapped[str] = mapped_column(Text)
    fire_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    rule: Mapped[str | None] = mapped_column(String(64), default=None)
    time_of_day: Mapped[str | None] = mapped_column(String(5), default=None)
    status: Mapped[str] = mapped_column(String(16), default=REM_SCHEDULED, index=True)
    # Ключ для связи с заданием или событием: по нему напоминание отменяется и не дублируется.
    ref: Mapped[str | None] = mapped_column(String(256), default=None, index=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class HomeworkSession(Base):
    __tablename__ = "homework_session"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    child_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    topic: Mapped[str] = mapped_column(String(256))
    subject: Mapped[str | None] = mapped_column(String(64), default=None)
    grade: Mapped[str | None] = mapped_column(String(16), default=None)
    status: Mapped[str] = mapped_column(String(24), default=HW_EXPLAINING)
    questions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    answers: Mapped[list[str]] = mapped_column(JSON, default=list)
    evaluation: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # Если сессия — занятие в рамках подготовки к контрольной.
    prep_id: Mapped[int | None] = mapped_column(Integer, default=None, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    report_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)


class Approval(Base):
    """Запрос ребёнка на перенос или отмену события, которое создал не он."""

    __tablename__ = "approval"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    requester_id: Mapped[int] = mapped_column(ForeignKey("user.id"))
    kind: Mapped[str] = mapped_column(String(24))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default=APPROVAL_PENDING)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Notification(Base):
    """Журнал уведомлений: что, кому и когда отправил бот."""

    __tablename__ = "notification"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    text: Mapped[str] = mapped_column(Text)
    delivered: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class ChatMessage(Base):
    """История диалога с LLM (сообщения в формате chat completions)."""

    __tablename__ = "chat_message"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class StarEntry(Base):
    """Движение звёзд ребёнка: начисления и списания. Баланс — сумма amount."""

    __tablename__ = "star_entry"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    child_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    amount: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(256))
    # За что именно: occ:12, hw:3, claim:5 — чтобы не начислить дважды и уметь отменить.
    ref: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class Reward(Base):
    """Награда, которую родитель предлагает за звёзды."""

    __tablename__ = "reward"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    title: Mapped[str] = mapped_column(String(128))
    cost: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class RewardClaim(Base):
    """Запрос ребёнка на награду. Звёзды списываются сразу и возвращаются, если родитель отказал."""

    __tablename__ = "reward_claim"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    reward_id: Mapped[int] = mapped_column(ForeignKey("reward.id"))
    child_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    title: Mapped[str] = mapped_column(String(128))
    cost: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default=CLAIM_PENDING)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"), default=None)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class TestPrep(Base):
    """Подготовка к контрольной: тема, дата и ежедневные занятия до неё."""

    __tablename__ = "test_prep"
    __test__ = False  # не тестовый класс для pytest

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    child_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    topic: Mapped[str] = mapped_column(String(256))
    subject: Mapped[str | None] = mapped_column(String(64), default=None)
    test_date: Mapped[dt.date] = mapped_column(Date)
    practice_time: Mapped[str] = mapped_column(String(5), default="17:00")
    status: Mapped[str] = mapped_column(String(16), default=PREP_ACTIVE)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class CheckIn(Base):
    """Отметка ребёнка «я в школе / дома / в пути». Геолокация не используется — только нажатие или фраза."""

    __tablename__ = "checkin"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    child_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    place: Mapped[str] = mapped_column(String(16))
    # Дорога домой: когда ребёнок обещал прийти, напомнили ли ему и предупредили ли родителей.
    eta_minutes: Mapped[int | None] = mapped_column(Integer, default=None)
    expected_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    nudged_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    alerted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=None)
    closed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PhotoTask(Base):
    """Задача, которую разбирали по фото: распознанный текст для истории диалога и отчётов."""

    __tablename__ = "photo_task"

    id: Mapped[int] = mapped_column(primary_key=True)
    family_id: Mapped[int] = mapped_column(ForeignKey("family.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    transcript: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
