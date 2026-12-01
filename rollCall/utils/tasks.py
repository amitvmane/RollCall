"""Fire-and-forget tasks that can't vanish mid-run.

The event loop keeps only weak references to tasks, so a bare
task started without keeping its result can be garbage-collected
before it finishes (Python docs, asyncio.create_task). ``spawn`` keeps each
task in a set until it is done and logs any exception it raised.
"""
import asyncio
import logging

_tasks: set = set()


def _done(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logging.error("Background task failed", exc_info=exc)


def spawn(coro, loop=None) -> asyncio.Task:
    """Schedule ``coro`` on the running loop (or ``loop``), keep it alive
    until it finishes, and log its exception if it fails."""
    task = (loop or asyncio.get_running_loop()).create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_done)
    return task
