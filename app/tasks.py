"""Celery wiring. Tasks carry only row ids and call one function each; the database is the truth.

A lost task costs a delay, because `scan` finds the row again. No ETA or countdown tasks.
"""

from celery import Celery

from app import delivery, errand_types, schedules
from app.agent import loop
from app.config import settings

errand_types.load()  # here, not in a Celery signal: an exception in a signal does not stop the worker

celery = Celery("assistant", broker=settings.redis_url)
celery.conf.update(
    task_acks_late=False,
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "scan": {"task": "app.tasks.scan", "schedule": 30, "options": {"expires": 30}},
        "poll_inbound": {"task": "app.tasks.poll_inbound", "schedule": 180, "options": {"expires": 180}},
    },
)


@celery.task
def deliver(conversation_id: int) -> None:
    delivery.deliver(conversation_id)


@celery.task
def process_inbox(inbox_id: int) -> None:
    delivery.process_inbox(inbox_id)


@celery.task
def look_up(conversation_id: int) -> None:
    delivery.look_up(conversation_id)


@celery.task
def poll_inbound() -> None:
    delivery.poll_inbound()


@celery.task
def run_wakeup(wakeup_id: int) -> None:
    for conversation_id in loop.run_wakeup(wakeup_id) or []:  # sooner than the next scan would
        deliver.delay(conversation_id)


@celery.task
def scan() -> None:
    schedules.scan()
