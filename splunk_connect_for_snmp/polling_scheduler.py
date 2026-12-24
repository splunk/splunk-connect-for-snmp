from redbeat import RedBeatScheduler

from .common import polling_jitter
from .common.polling_jitter import (
    ORDINARY_WALK,
    SCHEDULE_CONTEXT,
    WALK_REFRESH_DUE,
    WALK_TASK,
)


class PollingScheduler(RedBeatScheduler):
    def reserve(self, entry):
        """
        Reserve the entry and mark eligible WALKs for spread POLL refreshes.

        :param entry: Recurring entry selected for reservation

        :return: Outgoing entry for the reserved invocation
        """
        if entry.task != WALK_TASK:
            return super().reserve(entry)

        jitter_settings = polling_jitter.JITTER_SETTINGS
        refresh_due = entry.kwargs.get(WALK_REFRESH_DUE)
        ordinary_walk = (
            jitter_settings.enabled
            and jitter_settings.post_walk_refresh_seconds
            and entry.jitter_fingerprint
            and entry.total_run_count > 0
            and not entry.first_run_kwargs
            and (
                not entry._strtobool(entry.run_immediately)
                or (
                    refresh_due
                    and entry.last_run_at
                    and refresh_due
                    == (entry.last_run_at + entry.schedule.run_every).isoformat()
                )
            )
        )
        outgoing = super().reserve(entry)
        if ordinary_walk or WALK_REFRESH_DUE in outgoing.kwargs:
            outgoing.kwargs = dict(outgoing.kwargs)
            outgoing.kwargs.pop(WALK_REFRESH_DUE, None)
            if ordinary_walk:
                outgoing.kwargs[SCHEDULE_CONTEXT] = ORDINARY_WALK
        return outgoing
