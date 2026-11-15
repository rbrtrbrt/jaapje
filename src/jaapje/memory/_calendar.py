"""The local calendar shared by memory domains (not the process timezone)."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

LOCAL_ZONE = ZoneInfo("Europe/Amsterdam")


def local_date(moment: datetime) -> date:
    return moment.astimezone(LOCAL_ZONE).date()
