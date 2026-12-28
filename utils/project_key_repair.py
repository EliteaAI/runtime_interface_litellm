#!/usr/bin/python3
# coding=utf-8

#   Copyright 2025 EPAM Systems
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.

""" Background repair of one project's missing LLM key """

import contextlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from pylon.core.tools import log  # pylint: disable=E0611,E0401,W0611


WORKERS = 2
RETRY_DELAYS = (5, 30)  # seconds before the 2nd and 3rd attempt
COOLDOWN_SECONDS = 300
LOCK_SECONDS = 600  # renewed per attempt; bounds a lock left by a killed process

_KEY_PREFIX = "elitea:llm_key_repair"
# Deletes the lock only while it is still ours
_RELEASE_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


class ProjectKeyRepairs:
    """ Repairs only the project it is asked for; never looks for broken projects """

    def __init__(self, ensure_key, get_redis):
        self._ensure_key = ensure_key
        self._get_redis = get_redis
        self._pool = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="llm-key-repair")
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._active = set()
        self._failed_until = {}

    def request(self, project_id):
        """ Start a repair unless one is running or just failed; return the text for the user """
        project_id = int(project_id)
        if self._cooling_down(project_id):
            return (
                f"LLM key setup failed for project {project_id}. Try again in a few minutes, "
                f"or ask an administrator to run the seed_llm_keys task with project_ids={project_id}."
            )
        with self._lock:
            if project_id not in self._active and not self._stop.is_set():
                self._pool.submit(self._run, project_id)
                self._active.add(project_id)
        return f"The LLM key for project {project_id} is being set up. Try again shortly."

    def run_now(self, project_id, force=False):
        """ One attempt in the caller's thread, for admin tasks; False when a repair already runs """
        with self._project_lock(project_id) as lock_key:
            if lock_key is None:
                return False
            self._ensure_key(project_id, force=force)
            return True

    def stop(self):
        """ Drop queued repairs; the next LLM call of those projects starts them again """
        with self._lock:
            self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    @contextlib.contextmanager
    def _project_lock(self, project_id):
        """ Yields the lock key, or None when another repair of the project holds it """
        lock_key, token = f"{_KEY_PREFIX}:lock:{project_id}", uuid.uuid4().hex
        # A None answer means Redis is unavailable: go on without the shared lock
        if self._redis("set", lock_key, token, nx=True, ex=LOCK_SECONDS, missed=False) is False:
            log.info("LLM key repair of project %s already runs elsewhere", project_id)
            yield None
            return
        try:
            yield lock_key
        finally:
            self._redis("eval", _RELEASE_SCRIPT, 1, lock_key, token)

    def _run(self, project_id):
        try:
            with self._project_lock(project_id) as lock_key:
                # Another replica may have failed while this repair was queued
                if lock_key is not None and not self._cooling_down(project_id):
                    self._repair(project_id, lock_key)
        except Exception:  # pylint: disable=W0703
            log.exception("LLM key repair of project %s crashed", project_id)
        finally:
            with self._lock:
                self._active.discard(project_id)

    def _repair(self, project_id, lock_key):
        attempts = len(RETRY_DELAYS) + 1
        for attempt in range(1, attempts + 1):
            self._redis("expire", lock_key, LOCK_SECONDS)
            try:
                self._ensure_key(project_id)
                log.info("LLM key of project %s is ready (attempt %s)", project_id, attempt)
                return
            except Exception as exc:  # pylint: disable=W0703
                step = getattr(exc, "step", "unknown")
                if attempt == attempts:
                    self._start_cooldown(project_id)
                    log.exception(
                        "LLM key setup failed for project %s after %s attempts, failed step: %s",
                        project_id, attempts, step,
                    )
                    return
                log.warning(
                    "LLM key setup attempt %s/%s failed for project %s, failed step: %s (%s)",
                    attempt, attempts, project_id, step, exc,
                )
            if self._stop.wait(RETRY_DELAYS[attempt - 1]):
                return

    def _start_cooldown(self, project_id):
        self._failed_until[project_id] = time.monotonic() + COOLDOWN_SECONDS
        self._redis("set", f"{_KEY_PREFIX}:failed:{project_id}", "1", ex=COOLDOWN_SECONDS)

    def _cooling_down(self, project_id):
        if self._failed_until.get(project_id, 0) > time.monotonic():
            return True
        self._failed_until.pop(project_id, None)
        return bool(self._redis("exists", f"{_KEY_PREFIX}:failed:{project_id}"))

    def _redis(self, command, *args, missed=None, **kwargs):
        """ Run a Redis command; None when Redis is unavailable, ``missed`` when it answers nothing """
        try:
            client = self._get_redis()
            if client is None:
                return None
            result = getattr(client, command)(*args, **kwargs)
        except Exception:  # pylint: disable=W0703
            log.warning("LLM key repair: Redis %s failed", command)
            return None
        return missed if result is None else result
