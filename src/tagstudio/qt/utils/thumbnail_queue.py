# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections.abc import Callable
from queue import Queue


def discard_thumbnail_jobs(
    jobs: Queue, *, keep: Callable[[object], bool] | None = None, limit: int = 0
) -> None:
    """Remove pending work while leaving jobs already claimed by workers outstanding."""
    with jobs.mutex:
        queued = len(jobs.queue)
        if queued <= limit:
            return
        surviving = [job for job in jobs.queue if keep(job)] if keep is not None else []
        jobs.queue.clear()
        jobs.queue.extend(surviving)
        jobs.unfinished_tasks -= queued - len(surviving)
        if jobs.unfinished_tasks == 0:
            jobs.all_tasks_done.notify_all()
        jobs.not_full.notify_all()


def wait_for_thumbnail_jobs(jobs: Queue, timeout: float) -> bool:
    with jobs.all_tasks_done:
        return jobs.all_tasks_done.wait_for(lambda: jobs.unfinished_tasks == 0, timeout)
