from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger


def parse_hhmm(value: str) -> tuple[int, int]:
    hour_text, minute_text = value.split(":", maxsplit=1)
    return int(hour_text), int(minute_text)


class BotScheduler:
    def __init__(self, timezone_name: str) -> None:
        self.timezone = ZoneInfo(timezone_name)
        self._scheduler = BackgroundScheduler(timezone=self.timezone)

    def start(self) -> None:
        self._scheduler.start()

    def shutdown(self) -> None:
        self._scheduler.shutdown(wait=False)

    def now(self) -> datetime:
        return datetime.now(self.timezone)

    def schedule_weekly(
        self,
        job_id: str,
        day_of_week: str,
        time_text: str,
        callback: Callable[[], None],
    ) -> None:
        hour, minute = parse_hhmm(time_text)
        trigger = CronTrigger(
            day_of_week=day_of_week[:3].lower(),
            hour=hour,
            minute=minute,
            timezone=self.timezone,
        )
        self._scheduler.add_job(
            callback,
            trigger=trigger,
            id=job_id,
            replace_existing=True,
        )

    def schedule_monthly(
        self,
        job_id: str,
        day_of_month: int,
        time_text: str,
        callback: Callable[[], None],
    ) -> None:
        hour, minute = parse_hhmm(time_text)
        trigger = CronTrigger(
            day=max(1, min(31, day_of_month)),
            hour=hour,
            minute=minute,
            timezone=self.timezone,
        )
        self._scheduler.add_job(
            callback,
            trigger=trigger,
            id=job_id,
            replace_existing=True,
        )

    def schedule_one_off(
        self,
        job_id: str,
        run_at: datetime,
        callback: Callable[[], None],
    ) -> None:
        trigger = DateTrigger(run_date=run_at, timezone=self.timezone)
        self._scheduler.add_job(
            callback,
            trigger=trigger,
            id=job_id,
            replace_existing=True,
        )

    def schedule_interval_minutes(
        self,
        job_id: str,
        minutes: int,
        callback: Callable[[], None],
    ) -> None:
        trigger = IntervalTrigger(minutes=minutes, timezone=self.timezone)
        self._scheduler.add_job(
            callback,
            trigger=trigger,
            id=job_id,
            replace_existing=True,
        )

    def remove_job(self, job_id: str) -> None:
        if self._scheduler.get_job(job_id) is not None:
            self._scheduler.remove_job(job_id)

    def combine_local(self, local_date: date, time_text: str) -> datetime:
        hour, minute = parse_hhmm(time_text)
        combined = datetime.combine(local_date, time(hour=hour, minute=minute))
        return combined.replace(tzinfo=self.timezone)
