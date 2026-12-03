import datetime as dt

import pytest
from sqlalchemy import func, select

from assistant.db.models import (
    OCC_CONFIRMED,
    OCC_DONE,
    OCC_MISSED,
    OCC_SKIPPED,
    REM_CANCELLED,
    REM_SCHEDULED,
    ROLE_CHILD,
    ROLE_PARENT,
    TASK_CANCELLED,
    TASK_DONE,
    ParentChildLink,
    Reminder,
    TaskOccurrence,
)
from assistant.services import recurrence, reminders, tasks, users
from assistant.services.users import UserError
from tests.conftest import NOW, texts_for


async def test_registration_links_parent_and_child(session, deps, family):
    parent, child = family
    assert parent.is_parent and child.is_child
    assert child.family_id == parent.family_id
    assert child.city == "Москва" and child.timezone == "Europe/Moscow"
    assert [p.id for p in await users.parents_of(session, child)] == [parent.id]


async def test_second_parent_and_second_child_are_linked_to_everyone(session, deps, family):
    parent, child = family
    code = (await users.create_invite(session, deps, parent, ROLE_PARENT)).code
    dad = await users.join_family(session, deps, 1002, "Папа", code)
    code = (await users.create_invite(session, deps, dad, ROLE_CHILD)).code
    sister = await users.join_family(session, deps, 2002, "Маша", code)

    links = await session.scalar(select(func.count(ParentChildLink.id)))
    assert links == 4  # 2 родителя x 2 ребёнка
    assert {p.name for p in await users.parents_of(session, sister)} == {"Мама", "Папа"}
    with pytest.raises(UserError, match="Уточните"):
        await users.resolve_child(session, parent, None)
    assert (await users.resolve_child(session, parent, "маша")).id == sister.id


async def test_invite_is_single_use(session, deps, family):
    parent, _ = family
    code = (await users.create_invite(session, deps, parent, ROLE_CHILD)).code
    await users.join_family(session, deps, 2002, "Маша", code)
    with pytest.raises(UserError):
        await users.join_family(session, deps, 2003, "Вася", code)


async def test_child_cannot_create_task(session, deps, family):
    _, child = family
    with pytest.raises(UserError):
        await tasks.create_task(session, deps, child, child, "поиграть")


async def test_one_time_task_flow_notifies_parent_and_child(session, deps, family):
    parent, child = family
    deadline = NOW + dt.timedelta(hours=7)  # 19:00 по Москве
    occurrence = await tasks.create_task(session, deps, parent, child, "помыть посуду", deadline)
    assert "Новое задание от Мама: помыть посуду (срок: сегодня в 19:00)" in texts_for(deps, child)[0]

    reminder = await session.scalar(select(Reminder).where(Reminder.ref == f"occ:{occurrence.id}"))
    assert reminder.fire_at == deadline - dt.timedelta(minutes=30)

    assert [o.id for o in await tasks.list_active(session, deps, child)] == [occurrence.id]

    deps.clock.advance(hours=6, minutes=42)  # 18:42
    await tasks.mark_done(session, deps, child, occurrence.id)
    assert occurrence.status == OCC_DONE and occurrence.task.status == TASK_DONE
    await session.refresh(reminder)
    assert reminder.status == REM_CANCELLED

    sent = [m for m in deps.notifier.sent if m.tg_id == parent.tg_id][-1]
    assert sent.text == "✅ Петя отметил(а) выполнение: помыть посуду, 18:42"
    assert sent.buttons[0][0][1] == f"occ_confirm:{occurrence.id}"
    assert await tasks.list_active(session, deps, child) == []

    with pytest.raises(UserError, match="уже отмечено"):
        await tasks.mark_done(session, deps, child, occurrence.id)

    await tasks.confirm_done(session, deps, parent, occurrence.id, "Молодец!")
    assert occurrence.status == OCC_CONFIRMED and occurrence.parent_comment == "Молодец!"
    assert "подтвердил(а) выполнение: помыть посуду\n💬 Молодец!" in texts_for(deps, child)[-1]


async def test_recurring_task_occurrences(session, deps, family):
    parent, child = family
    rule = recurrence.build_rule("daily")
    task = await tasks.create_recurring_task(session, deps, parent, child, "делать домашку", rule, "16:00")

    active = await tasks.list_active(session, deps, child)
    assert len(active) == 1 and active[0].due_date == dt.date(2026, 11, 27)
    # напоминание в заданное время: 16:00 Мск = 13:00 UTC
    reminder = await session.scalar(select(Reminder).where(Reminder.ref == f"occ:{active[0].id}"))
    assert reminder.fire_at == dt.datetime(2026, 11, 27, 13, 0) and reminder.status == REM_SCHEDULED

    await tasks.mark_done(session, deps, child, active[0].id)
    assert task.status == "active"  # серия продолжается

    # на следующий день — новый экземпляр со своим статусом
    deps.clock.advance(days=1)
    await tasks.materialize(session, deps)
    tomorrow = await tasks.list_active(session, deps, child)
    assert len(tomorrow) == 1 and tomorrow[0].due_date == dt.date(2026, 11, 28)
    assert tomorrow[0].id != active[0].id

    # не сделал — через день экземпляр помечается пропущенным
    deps.clock.advance(days=1)
    await tasks.materialize(session, deps)
    await session.refresh(tomorrow[0])
    assert tomorrow[0].status == OCC_MISSED


async def test_weekly_rule_only_on_selected_days(session, deps, family):
    parent, child = family
    rule = recurrence.build_rule("weekly", ["tue"])
    assert rule == "FREQ=WEEKLY;BYDAY=TU"
    await tasks.create_recurring_task(session, deps, parent, child, "выносить мусор", rule)
    assert await tasks.list_active(session, deps, child) == []  # сегодня пятница

    deps.clock.advance(days=4)  # вторник, 1 декабря
    active = await tasks.list_active(session, deps, child)
    assert [o.task.description for o in active] == ["выносить мусор"]
    assert recurrence.describe(rule, "18:00") == "по вт в 18:00"


async def test_skip_cancel_and_change_rule(session, deps, family):
    parent, child = family
    task = await tasks.create_recurring_task(
        session, deps, parent, child, "зарядка", recurrence.build_rule("daily"), "07:00"
    )
    deps.clock.advance(days=1, hours=-6)  # суббота, 06:00 Мск
    today = (await tasks.list_active(session, deps, child))[0]

    await tasks.skip_occurrence(session, deps, parent, today.id)
    assert today.status == OCC_SKIPPED
    assert await tasks.list_active(session, deps, child) == []

    await tasks.change_recurrence(session, deps, parent, task.id, recurrence.build_rule("weekly", ["mon", "wed"]), "07:30")
    assert task.recurrence_rule == "FREQ=WEEKLY;BYDAY=MO,WE" and task.time_of_day == "07:30"
    upcoming = await session.scalars(
        select(TaskOccurrence).where(
            TaskOccurrence.task_id == task.id,
            TaskOccurrence.status == "pending",
            TaskOccurrence.due_date >= dt.date(2026, 11, 28),
        )
    )
    assert list(upcoming) == []  # суббота и воскресенье под новое правило не попадают

    await tasks.cancel_task(session, deps, parent, task.id)
    assert task.status == TASK_CANCELLED
    assert "отменил(а) задание: зарядка" in texts_for(deps, child)[-1]


async def test_find_by_text_handles_word_forms(session, deps, family):
    parent, child = family
    dishes = await tasks.create_task(session, deps, parent, child, "помыть посуду")
    await tasks.create_task(session, deps, parent, child, "сделать домашку по русскому")
    assert [o.id for o in await tasks.find_by_text(session, deps, child, "Сделал: помыл посуду")] == [dishes.id]
    assert len(await tasks.find_by_text(session, deps, child, "домашка по русскому готова")) == 1
    assert await tasks.find_by_text(session, deps, child, "погулял с собакой") == []


async def test_reminders_fire_late_note_and_repeat(session, deps, family):
    _, child = family
    tz = __import__("zoneinfo").ZoneInfo("Europe/Moscow")
    once = await reminders.create(session, user_id=child.id, text="⏰ Кружок", fire_at=NOW + dt.timedelta(minutes=10))
    daily = await reminders.create(
        session,
        user_id=child.id,
        text="⏰ Будильник",
        fire_at=reminders.next_time("07:00", tz, NOW),
        rule="FREQ=DAILY",
        time_of_day="07:00",
        kind="alarm",
    )
    assert daily.fire_at == dt.datetime(2026, 11, 28, 4, 0)

    assert await reminders.send_due(session, deps) == 0
    deps.clock.advance(minutes=10)
    assert await reminders.send_due(session, deps) == 1
    assert once.status == "sent" and texts_for(deps, child)[-1] == "⏰ Кружок"

    # бот был выключен и включился через час после будильника
    deps.clock.now = dt.datetime(2026, 11, 28, 5, 0)
    assert await reminders.send_due(session, deps) == 1
    assert "с опозданием: было запланировано на 07:00" in texts_for(deps, child)[-1]
    assert daily.status == REM_SCHEDULED and daily.fire_at == dt.datetime(2026, 11, 29, 4, 0)
