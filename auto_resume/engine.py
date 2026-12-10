"""Deterministic continuation controller with fresh included-usage preflight."""
import json
import threading
import time
import uuid
from dataclasses import replace

from . import __version__
from .domain import (CONNECTION_RETRY_REASON, DISARMED_REASON, Adapter, NotSentError, Observation,
                     Request, State, TransientError, UnsafeError)
from .policy import evaluate
from .store import Store
from .lifecycle import ControllerLock
from .checkpoints import CHECKPOINT_INSTRUCTIONS
from .native_schedule import schedule_status


class Engine:
    def __init__(self, store: Store, adapter: Adapter, clock=time.time, *, reserve=5,
                 verification_delay=5, max_attempts=3, max_retries=3, native_schedule_check=schedule_status):
        if not (type(verification_delay) is int and 1 <= verification_delay <= 300
                and type(max_attempts) is int and 1 <= max_attempts <= 10
                and type(max_retries) is int and 0 <= max_retries <= 5
                and type(reserve) is int and 0 <= reserve <= 99):
            raise ValueError("Invalid safety settings")
        self.store, self.adapter, self.clock = store, adapter, clock
        self.reserve, self.delay = reserve, verification_delay
        self.max_attempts, self.max_retries = max_attempts, max_retries
        self.lock = threading.Lock()
        self.last_quota_audit = 0
        self.last_reservation_audit = 0
        self.native_schedule_check = native_schedule_check

    def register(self, thread_id: str, *, recover_context=None, native_heartbeat=None, native_max_attempts=None,
                 start_idle=False, wait_for_limit=False, desktop_queue=None):
        # No context or private messages are copied from the original conversation.
        if not isinstance(thread_id, str) or not 1 <= len(thread_id) <= 128 or any(
                not (c.isalnum() or c in "-_") for c in thread_id):
            raise ValueError("Invalid conversation ID")
        generation = self.store.generation
        previous = self.store.get(thread_id)
        saved = json.loads(previous["context"]) if previous else {}
        if desktop_queue is None:
            desktop_queue = saved.get("desktop_queue", False)
        if any(type(value) is not bool for value in (start_idle, wait_for_limit, desktop_queue)):
            raise ValueError("Invalid conversation selection settings")
        if start_idle and wait_for_limit:
            raise ValueError("Choose either an immediate continue or arming ahead of the five-hour limit")
        if recover_context is None:
            recover_context = saved.get("recover_context", False)
        if native_heartbeat is None:
            native_heartbeat = saved.get("native_heartbeat")
        if wait_for_limit and native_heartbeat:
            raise ValueError("This chat uses a native recovery schedule. Use that schedule to monitor it.")
        if native_max_attempts is None:
            native_max_attempts = saved.get("native_max_attempts", 10)
        if type(recover_context) is not bool:
            raise ValueError("Context-budget recovery must be explicitly enabled or disabled")
        if native_heartbeat is not None and (not recover_context or not isinstance(native_heartbeat, str)
                or not 1 <= len(native_heartbeat) <= 128 or any(not (c.isalnum() or c in "-_") for c in native_heartbeat)):
            raise ValueError("A native heartbeat ID and explicit context recovery are required")
        if type(native_max_attempts) is not int or not 1 <= native_max_attempts <= 10:
            raise ValueError("Native recovery must be bounded to 1–10 work turns")
        native_status = None
        if native_heartbeat and getattr(self.adapter, "live_execution", False):
            native_status, native_reason = self.native_schedule_check(native_heartbeat, thread_id)
            if native_status not in ("ACTIVE", "PAUSED"):
                if previous:
                    self._pause(thread_id, native_reason)
                raise UnsafeError(native_reason)
        obs = self.adapter.observe(thread_id)
        reason = self._valid_observation(obs)
        if reason:
            raise UnsafeError(reason)
        context_stop = recover_context and obs.stop_reason == "context_budget" and obs.turn_status in ("completed", "failed")
        user_start = start_idle and (obs.turn_status == "completed" or (
            obs.turn_status == "failed" and obs.error_code == "usageLimitExceeded"))
        native_checkpoint = None
        # Explicit Arm can renew a stopped native recovery after a diagnostic
        # reply. Re-verify its exact acknowledged checkpoint; the latest turn
        # becomes the new user-authorized boundary for intervening activity.
        if (not context_stop and native_heartbeat and previous and not previous["eligible"]
                and previous["state"] != State.COMPLETED
                and saved.get("native_heartbeat") == native_heartbeat
                and previous["ack_turn"] and obs.turn_status == "completed"):
            verify = getattr(self.adapter, "confirmed_context_checkpoint", None)
            if verify and verify(thread_id, previous["ack_turn"]):
                native_checkpoint = previous["ack_turn"]
        idle_prearm = wait_for_limit and obs.turn_status == "completed"
        if not user_start and not idle_prearm and not context_stop and not native_checkpoint and not obs.external_unresolved and (obs.turn_status not in ("inProgress", "failed") or (
                obs.turn_status == "failed" and obs.error_code != "usageLimitExceeded")):
            raise UnsafeError("Only running tasks or structured usage-limit failures can be armed")
        finished = []
        # Only acknowledged, known-ended turns can release their reservation.
        # An unknown delivery outcome remains blocked, including after rearming.
        if previous and previous["ack_turn"] and previous["continuation_id"]:
            with self.store.lock:
                submission = self.store.db.execute(
                    "SELECT * FROM submissions WHERE id=? AND thread_id=? AND turn_id=? AND status IN ('running','uncertain')",
                    (previous["continuation_id"], thread_id, previous["ack_turn"])).fetchone()
            confirm = getattr(self.adapter, "confirmed_terminal_turn", None)
            if submission and confirm and confirm(thread_id, previous["ack_turn"]):
                finished.append((submission["id"], submission["turn_id"]))
        return self.store.register(obs, self.clock(), recover_context=recover_context,
                            native_heartbeat=native_heartbeat, native_max_attempts=native_max_attempts,
                            finished_submissions=finished, expected_generation=generation,
                            native_schedule_status=native_status, native_checkpoint=native_checkpoint,
                            user_start=user_start, wait_for_limit=wait_for_limit, desktop_queue=desktop_queue)

    def start_selected(self, thread_id):
        """Process one explicit UI selection; SQLite still protects all writers."""
        with self.lock:
            task = self.store.get(thread_id)
            if self.store.enabled and task and task["eligible"]:
                self._tick_task(task)
            return self.store.get(thread_id)

    def disarm(self, thread_id, reason=DISARMED_REASON):
        with self.store.transaction():
            t = self.store.get(thread_id)
            if t and t["state"] != State.COMPLETED:
                self.store.db.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='generation'")
                self.store.update(thread_id, State.PAUSED_FOR_USER, reason, self.clock(),
                                  eligible=False, next_check=None)

    def _valid_observation(self, obs: Observation):
        if not 0 <= self.clock() - obs.observed_at <= 30:
            return "Conversation state is stale or clock changed"
        if not obs.thread_id or not obs.turn_id or not obs.revision or not obs.config_hash:
            return "Conversation context is unavailable"
        if not obs.account_id or not obs.model:
            return "Account or model identity is unavailable"
        if not obs.history_available or not obs.project_exists:
            return "Original conversation history or project is unavailable"
        if obs.external_unresolved and (obs.turn_status != "unresolved" or obs.incomplete is not None
                                        or obs.error_code is not None):
            return "Unresolved conversation state is inconsistent"
        if obs.cancelled or obs.turn_status == "interrupted":
            return "Task was cancelled or interrupted by the user"
        if obs.approval_pending or obs.user_work_active:
            return "Waiting for user input, approval, or other user work"
        return None

    def _change(self, thread_id, state, reason, **values):
        with self.store.transaction():
            t = self.store.get(thread_id)
            if t and t["eligible"] and self.store.enabled:
                self.store.update(thread_id, state, reason, self.clock(), **values)

    def _pause(self, thread_id, reason, state=State.PAUSED_FOR_USER):
        self._change(thread_id, state, reason, eligible=False, next_check=None)

    def usage_changed(self, usage):
        """Accept only a complete authoritative snapshot from the adapter, not a sparse UI event."""
        for t in self.store.tasks():
            if not t["eligible"]:
                continue
            c = json.loads(t["context"])
            d = evaluate(usage, c["account_id"], tuple(c["bucket_ids"]), self.clock(), reserve=self.reserve)
            if d.kind == "weekly":
                self._pause(t["thread_id"], d.reason, State.WEEKLY_LIMIT_REACHED)

    def tick(self):
        # A second event is redundant. SQLite reservations also protect separate processes.
        if not self.lock.acquire(blocking=False):
            return
        try:
            if not self.store.enabled:
                return
            if self.clock() - self.last_reservation_audit >= 60:
                self._reconcile_terminal_reservations()
                self.last_reservation_audit = self.clock()
            if (getattr(self.adapter, "live_execution", False)
                    and self.clock() - self.last_quota_audit >= 300
                    and any(t["eligible"] for t in self.store.tasks())):
                self.last_quota_audit = self.clock()
                try:
                    self.usage_changed(self.adapter.usage())
                except (TransientError, UnsafeError):
                    pass
            for task in self.store.tasks():
                if not self.store.enabled:
                    return
                if task["eligible"]:
                    self._tick_task(task)
        finally:
            self.lock.release()

    def _reconcile_terminal_reservations(self):
        """Release only positively acknowledged turns proven terminal by Codex."""
        confirm = getattr(self.adapter, "confirmed_terminal_turn", None)
        if not confirm:
            return
        with self.store.lock:
            rows = self.store.db.execute("SELECT * FROM submissions WHERE status='running' AND turn_id IS NOT NULL").fetchall()
        for row in rows:
            task = self.store.get(row["thread_id"])
            if not task or (task["continuation_id"], task["ack_turn"]) != (row["id"], row["turn_id"]):
                continue
            try:
                ended = confirm(row["thread_id"], row["turn_id"])
            except (TransientError, UnsafeError):
                continue
            if ended:
                with self.store.transaction():
                    changed = self.store.db.execute("UPDATE submissions SET status='finished' WHERE id=? AND thread_id=? AND turn_id=? AND status='running'",
                        (row["id"], row["thread_id"], row["turn_id"])).rowcount
                    if changed:
                        self.store.log(row["thread_id"], State(task["state"]),
                            "Acknowledged automatic turn confirmed ended; reservation released without resending", self.clock())

    def _tick_task(self, task):
        # The desktop owns native scheduled turns. This controller only audits
        # quota for them; it must never start a competing App Server writer.
        selected_context = json.loads(task["context"])
        native_id = selected_context.get("native_heartbeat")
        selected_start = selected_context.get("user_start_pending") and not task["ack_turn"]
        if native_id and not selected_start:
            if getattr(self.adapter, "live_execution", False):
                status, reason = self.native_schedule_check(native_id, task["thread_id"])
                if status not in ("ACTIVE", "PAUSED"):
                    self._pause(task["thread_id"], reason)
                elif status == "PAUSED":
                    self._change(task["thread_id"], State.WAITING_FOR_SCHEDULE, reason, next_check=None)
                elif task["state"] == State.WAITING_FOR_SCHEDULE:
                    self._change(task["thread_id"], State.ARMED, "Native recovery schedule active; waiting for a native wake-up", next_check=None)
            return
        tid, now = task["thread_id"], self.clock()
        if task["next_check"] is not None and now < task["next_check"]:
            return
        generation = self.store.generation
        state = State(task["state"])
        if state not in (State.ARMED, State.RUNNING, State.WAITING_FOR_RESET, State.WAITING_FOR_GOAL):
            return
        try:
            obs = self.adapter.observe(tid)
            if self.store.generation != generation:
                return
            reason = self._valid_observation(obs)
            if reason:
                self._pause(tid, reason)
                return
            context = json.loads(task["context"])
            keys = ("thread_id", "account_id", "model", "cwd", "config_hash")
            if any(getattr(obs, key) != context[key] for key in keys) or tuple(context["bucket_ids"]) != obs.bucket_ids:
                self._pause(tid, "Conversation, account, model, project, or permissions changed")
                return
            if state == State.WAITING_FOR_GOAL:
                self._watch_usage_limited_goal(task, obs, context, generation)
                return
            if context.get("wait_for_limit") and not self._pin_prearmed_interruption(task, obs, context, generation):
                return
            expected_turn = task["ack_turn"] or context["turn_id"]
            if obs.turn_id != expected_turn:
                self._pause(tid, "A different turn started; the task may have been superseded")
                return
            if obs.external_unresolved:
                if state == State.WAITING_FOR_RESET:
                    self._pause(tid, "Unable to confirm the usage-limit failure; inspect the conversation")
                else:
                    self._change(tid, state, "Armed — waiting for a confirmed turn result", next_check=now + 30, retries=0)
                return
            goal_check = getattr(self.adapter, "goal_for_usage_recovery", None)
            if goal_check and not native_id and obs.turn_status == "failed" and obs.error_code == "usageLimitExceeded":
                goal_status, goal_identity = goal_check(tid)
                if goal_status == "usageLimited" and goal_identity:
                    if (selected_start or state == State.WAITING_FOR_RESET) and obs.revision != context["revision"]:
                        self._pause(tid, "Conversation changed while waiting; rearm after inspection")
                        return
                    self._finish_reservation(task)
                    context.update(turn_id=obs.turn_id, revision=obs.revision,
                                   waiting_goal_identity=goal_identity, user_start_pending=False)
                    self._watch_usage_limited_goal(task, obs, context, generation, goal=(goal_status, goal_identity))
                    return
                if goal_status not in (None, "active"):
                    self._pause(tid, "Check the original goal and its budget in Codex before continuing")
                    return
            if selected_start:
                if obs.revision != context["revision"]:
                    self._pause(tid, "The chat changed after selection; no continue was sent")
                    return
                goal = getattr(self.adapter, "goal_allows_continuation", None)
                if goal and not goal(tid):
                    self._pause(tid, "The chat's goal is paused, complete or out of budget")
                    return
                decision = evaluate(self.adapter.usage(), context["account_id"], tuple(context["bucket_ids"]), self.clock(), reserve=self.reserve)
                if decision.kind in ("weekly", "pause"):
                    self._pause(tid, decision.reason, State.WEEKLY_LIMIT_REACHED if decision.kind == "weekly" else State.PAUSED_FOR_USER)
                    return
                self._change(tid, State.VERIFYING_ALLOWANCE, "Checking included usage for the selected chat")
                if decision.kind == "wait":
                    self._change(tid, State.WAITING_FOR_RESET, "Selected chat will receive continue after included usage resets", next_check=decision.reset_at + self.delay)
                else:
                    self._submit(task, obs, generation, trigger="user_continue")
                return
            if context.get("recover_context") is True and obs.stop_reason == "context_budget":
                self._recover_context(task, obs, context, generation)
                return
            if obs.turn_status == "completed" or obs.incomplete is False:
                self._change(tid, State.COMPLETED,
                             "Codex turn ended; usage-limit monitoring stopped. The task may still be unfinished.",
                             eligible=False, next_check=None)
                self._finish_reservation(task)
                return
            if obs.incomplete is not True:
                self._pause(tid, "Unable to verify that the task remains unfinished")
                return
            if obs.turn_status == "inProgress":
                if state == State.WAITING_FOR_RESET:
                    self._pause(tid, "Codex is already working; automatic continuation cancelled")
                else:
                    self._change(tid, State.RUNNING, "Codex working", next_check=now + 30, retries=0)
                return
            if obs.turn_status != "failed" or obs.error_code != "usageLimitExceeded":
                self._pause(tid, "The interruption is not a structured included usage-limit failure")
                return
            if state == State.WAITING_FOR_RESET and obs.revision != context["revision"]:
                self._pause(tid, "Conversation changed while waiting; rearm after inspection")
                return
            usage = self.adapter.usage()
            if self.store.generation != generation:
                return
            decision = evaluate(usage, context["account_id"], tuple(context["bucket_ids"]),
                                self.clock(), reserve=self.reserve, for_resume=state == State.WAITING_FOR_RESET)
            if decision.kind == "weekly":
                self._pause(tid, decision.reason, State.WEEKLY_LIMIT_REACHED)
                self._finish_reservation(task)
                return
            if decision.kind == "pause":
                if state == State.WAITING_FOR_RESET and decision.reason.startswith((
                        "Usage still reports exhaustion after reset", "Quota windows have expired",
                        "Unable to verify usage: ordinary included usage")):
                    self._retry(tid, generation)
                    return
                self._pause(tid, decision.reason)
                self._finish_reservation(task)
                return
            if state != State.WAITING_FOR_RESET:
                if decision.kind != "wait":
                    self._pause(tid, "No confirmed 5h interruption to recover")
                    return
                self._finish_reservation(task)
                with self.store.transaction():
                    current = self.store.get(tid)
                    if not current["eligible"] or not self.store.enabled or self.store.generation != generation:
                        return
                    self.store.db.execute("UPDATE tasks SET context=?,ack_turn=NULL WHERE thread_id=?",
                                          (json.dumps({**obs.__dict__, "recover_context": context.get("recover_context", False), "desktop_queue": context.get("desktop_queue", False)}), tid))
                    self.store.update(tid, State.FIVE_HOUR_LIMIT_REACHED, decision.reason, now)
                    self.store.update(tid, State.WAITING_FOR_RESET, decision.reason, now,
                                      next_check=decision.reset_at + self.delay, retries=0)
                return
            self._change(tid, State.VERIFYING_ALLOWANCE, "Checking available usage")
            if decision.kind == "wait":
                self._change(tid, State.WAITING_FOR_RESET, decision.reason,
                             next_check=decision.reset_at + self.delay, retries=0)
                return
            if not (self.adapter.capabilities.safe or getattr(self.adapter, "live_execution", False)):
                self._pause(tid, "This adapter does not support continuation execution")
                return
            if task["attempts"] >= self.max_attempts:
                self._pause(tid, "Maximum automatic continuations reached")
                return
            self._submit(task, obs, generation)
        except TransientError:
            self._retry(tid, generation, connection=True)
        except (UnsafeError, ValueError, KeyError, TypeError):
            self._pause(tid, "Unable to verify usage or conversation safely; inspect diagnostics")

    def _pin_prearmed_interruption(self, task, obs, context, generation):
        """Follow manual turns until an eligible interruption pins one turn."""
        tid, now = task["thread_id"], self.clock()
        limit_failure = obs.turn_status == "failed" and obs.error_code == "usageLimitExceeded"
        checkpoint = (context["recover_context"] and obs.stop_reason == "context_budget"
                      and obs.turn_status in ("completed", "failed"))
        completed_at = obs.turn_completed_at
        # Codex records terminal times in whole UTC seconds. A different turn
        # must have ended since arming, including one in the same second.
        new_turn = (type(completed_at) in (int, float) and int(context["armed_at"]) <= completed_at <= now)
        with self.store.transaction():
            current = self.store.get(tid)
            if (not self.store.enabled or self.store.generation != generation or not current or not current["eligible"]
                    or current["state"] != State.ARMED or current["context"] != task["context"]):
                return False
            if (limit_failure or checkpoint) and (obs.turn_id == context["turn_id"] or new_turn):
                context.pop("wait_for_limit")
                context.update(turn_id=obs.turn_id, revision=obs.revision)
                self.store.db.execute("UPDATE tasks SET context=? WHERE thread_id=?", (json.dumps(context), tid))
                return True
            if not checkpoint and (obs.external_unresolved or obs.turn_status in ("inProgress", "completed")):
                self.store.update(tid, State.ARMED, "Armed ahead — watching for the five-hour limit", now,
                                  next_check=now + 30, retries=0)
            else:
                self.store.update(tid, State.PAUSED_FOR_USER,
                                  "Could not confirm a recoverable interruption for this arming", now,
                                  eligible=False, next_check=None)
        return False

    def _watch_usage_limited_goal(self, task, obs, context, generation, *, goal=None):
        tid, now = task["thread_id"], self.clock()
        status, identity = goal or self.adapter.goal_for_usage_recovery(tid)
        if not identity or identity != context["waiting_goal_identity"] or status not in ("usageLimited", "active"):
            self._pause(tid, "The original goal changed or stopped; inspect it in Codex")
            return
        state = State.WAITING_FOR_GOAL
        next_check = now + 30
        if status == "active" and obs.turn_id != context["turn_id"] and obs.turn_status in ("inProgress", "unresolved"):
            context.pop("waiting_goal_identity")
            context.update(turn_id=obs.turn_id, revision=obs.revision)
            state, reason = State.RUNNING, "Goal resumed in Codex; Auto-Resume is monitoring it"
        elif obs.turn_id != context["turn_id"] or obs.revision != context["revision"]:
            self._pause(tid, "Conversation changed while waiting for the goal; inspect it in Codex")
            return
        else:
            decision = evaluate(self.adapter.usage(), context["account_id"], tuple(context["bucket_ids"]),
                                self.clock(), reserve=self.reserve)
            if decision.kind == "weekly":
                self._pause(tid, decision.reason, State.WEEKLY_LIMIT_REACHED)
                return
            if decision.kind == "pause":
                if decision.reason.startswith(("Usage still reports exhaustion after reset", "Quota windows have expired",
                                               "Unable to verify usage: ordinary included usage")):
                    self._retry(tid, generation)
                else:
                    self._pause(tid, decision.reason)
                return
            if decision.kind == "wait":
                next_check = decision.reset_at + self.delay
                reason = "Goal hit the 5h limit; wait for included usage to reset"
            elif status == "usageLimited" and context.get("desktop_queue"):
                if task["attempts"] >= self.max_attempts:
                    self._pause(tid, "Maximum automatic continuations reached")
                    return
                state, reason = State.VERIFYING_ALLOWANCE, "Verifying allowance to resume the original goal"
            else:
                reason = "Included usage is available. Choose Resume goal in the original Codex chat."
        with self.store.transaction():
            current = self.store.get(tid)
            if not self.store.enabled or self.store.generation != generation or not current["eligible"]:
                return
            if state != current["state"]:
                self.store.db.execute("UPDATE tasks SET context=? WHERE thread_id=?", (json.dumps(context), tid))
            self.store.update(tid, state, reason, now, ack_turn=None, continuation_id=None,
                              next_check=next_check, retries=0)
        if state == State.VERIFYING_ALLOWANCE:
            self._submit(self.store.get(tid), obs, generation, trigger="goal_usage_limit")

    def _finish_reservation(self, task):
        if task["continuation_id"]:
            with self.store.transaction():
                self.store.db.execute("UPDATE submissions SET status='finished' WHERE id=? AND status='running'",
                                      (task["continuation_id"],))

    def _recover_context(self, task, obs, context, generation):
        tid, now = task["thread_id"], self.clock()
        state = State(task["state"])
        if obs.turn_status not in ("completed", "failed"):
            self._pause(tid, "Context checkpoint does not have a terminal turn result")
            return
        if state == State.WAITING_FOR_RESET and obs.revision != context["revision"]:
            self._pause(tid, "Context checkpoint changed while waiting; inspect before rearming")
            return
        decision = evaluate(self.adapter.usage(), context["account_id"], tuple(context["bucket_ids"]),
                            self.clock(), reserve=self.reserve)
        if self.store.generation != generation:
            return
        self._finish_reservation(task)
        if decision.kind in ("weekly", "pause"):
            if (state == State.WAITING_FOR_RESET and decision.kind == "pause"
                    and decision.reason.startswith(("Usage still reports exhaustion after reset",
                                                    "Quota windows have expired",
                                                    "Unable to verify usage: ordinary included usage"))):
                self._retry(tid, generation)
                return
            self._pause(tid, decision.reason,
                        State.WEEKLY_LIMIT_REACHED if decision.kind == "weekly" else State.PAUSED_FOR_USER)
            return
        if decision.kind == "wait":
            with self.store.transaction():
                current = self.store.get(tid)
                if not current["eligible"] or not self.store.enabled or self.store.generation != generation:
                    return
                self.store.db.execute("UPDATE tasks SET context=?,ack_turn=NULL WHERE thread_id=?",
                                      (json.dumps({**obs.__dict__, "recover_context": True, "desktop_queue": context.get("desktop_queue", False)}), tid))
                if state != State.WAITING_FOR_RESET:
                    self.store.update(tid, State.FIVE_HOUR_LIMIT_REACHED, decision.reason, now)
                self.store.update(tid, State.WAITING_FOR_RESET, decision.reason, now,
                                  next_check=decision.reset_at + self.delay, retries=0)
            return
        if not (self.adapter.capabilities.safe or getattr(self.adapter, "live_execution", False)):
            self._pause(tid, "This adapter does not support continuation execution")
            return
        if task["attempts"] >= self.max_attempts:
            self._pause(tid, "Maximum automatic continuations reached")
            return
        self._change(tid, State.VERIFYING_ALLOWANCE, "Verifying allowance for context-budget recovery")
        self._submit(task, obs, generation, trigger="context_budget")

    def _retry(self, thread_id, generation, *, connection=False):
        with self.store.transaction():
            task = self.store.get(thread_id)
            if not task or not task["eligible"] or not self.store.enabled or self.store.generation != generation:
                return
            now = self.clock()
            # Connection retries only repeat reads. Confirmed safety blocks and
            # any uncertain submission still require the user to intervene.
            reason = CONNECTION_RETRY_REASON if connection else "Awaiting a fresh usage snapshot"
            retries = min((task["retries"] if task["reason"] == reason else 0) + 1, 6)
            if not connection and retries > self.max_retries:
                self.store.update(thread_id, State.PAUSED_FOR_USER,
                                  "Unable to verify usage — paused after bounded retries", now,
                                  eligible=False, next_check=None)
                return
            state = State(task["state"])
            if state == State.VERIFYING_ALLOWANCE:
                state = State.WAITING_FOR_RESET
            self.store.update(thread_id, state, reason, now,
                              next_check=now + min(300, 15 * 2 ** (retries - 1)), retries=retries)

    def _submit(self, task, obs, generation, *, trigger="usage_limit"):
        tid, now = task["thread_id"], self.clock()
        cid = str(uuid.uuid4())
        with self.store.transaction():
            current = self.store.get(tid)
            if not self.store.enabled or self.store.generation != generation or not current["eligible"]:
                return
            if current["state"] != State.VERIFYING_ALLOWANCE:
                return
            if self.store.db.execute("SELECT 1 FROM submissions WHERE thread_id=? AND status IN ('reserved','running','uncertain')", (tid,)).fetchone():
                self.store.update(tid, State.PAUSED_FOR_USER, "This conversation already has an outstanding or uncertain submission; inspect it before retrying", now, eligible=False, next_check=None)
                return
            message = self.store.recovery_message(tid)
            self.store.db.execute("INSERT INTO submissions VALUES(?,?,?,NULL,?)", (cid, tid, "reserved", now))
            self.store.update(tid, State.RESUMING, "Resuming previous task", now,
                              continuation_id=cid, attempts=current["attempts"] + 1, next_check=None)
        # The durable reservation precedes the only submission. No automatic retries,
        # even if the process crashes before the call, or acknowledgement is lost.
        request = Request(cid, tid, obs.revision, obs.account_id, obs.model, obs.config_hash, obs.bucket_ids)
        context = json.loads(task["context"])
        request = replace(request, desktop_queue=context.get("desktop_queue", False))
        if trigger == "user_continue":
            request = replace(request, text="continue")
        else:
            text = message or request.text
            if context.get("recover_context") is True:
                text += CHECKPOINT_INSTRUCTIONS
            request = replace(request, text=text)
        request = replace(request, trigger=trigger, goal_identity=context.get("waiting_goal_identity"))
        try:
            if not self.store.enabled or not self.store.get(tid)["eligible"] or self.store.generation != generation:
                raise UnsafeError("Disarmed before dispatch")
            if getattr(self.adapter, "live_execution", False):
                self.adapter.check_enabled = lambda: (
                    self.store.enabled and self.store.generation == generation
                    and bool(self.store.get(tid)["eligible"])
                    and self.store.get(tid)["continuation_id"] == cid)
                self.adapter.on_dispatch_stage = lambda reason: self._change(tid, State.RESUMING, reason)
            turn_id = self.adapter.submit(request)
            if not isinstance(turn_id, str) or not turn_id:
                raise UnsafeError("Missing continuation acknowledgement")
        except NotSentError as exc:
            with self.store.transaction():
                self.store.db.execute("UPDATE submissions SET status='not_sent' WHERE id=?", (cid,))
                current = self.store.get(tid)
                if current["state"] != State.COMPLETED:
                    self.store.update(tid, State.PAUSED_FOR_USER, str(exc), self.clock(), eligible=False, next_check=None)
            return
        except Exception:
            with self.store.transaction():
                self.store.db.execute("UPDATE submissions SET status='uncertain' WHERE id=?", (cid,))
                current = self.store.get(tid)
                if current["state"] != State.COMPLETED:
                    self.store.update(tid, State.PAUSED_FOR_USER,
                                      "Continuation outcome uncertain; inspect the original conversation. No automatic retry.",
                                      self.clock(), eligible=False, next_check=None)
            return
        with self.store.transaction():
            changed = self.store.db.execute("UPDATE submissions SET status='running',turn_id=? WHERE id=? AND status IN ('reserved','running')", (turn_id, cid)).rowcount
            current = self.store.get(tid)
            if changed and current["eligible"] and self.store.enabled:
                self.store.update(tid, State.RUNNING, "Codex working", self.clock(), ack_turn=turn_id,
                                  retries=0, next_check=self.clock() + 30)


class Scheduler:
    """One idle thread. Re-evaluate wall time every 30s to tolerate sleep and clock changes."""
    def __init__(self, engine: Engine):
        self.engine = engine
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name="auto-resume-scheduler", daemon=True)
        self.last_error = None
        self.controller_lock = ControllerLock(engine.store.path)
        from .power import AwakeLease
        self.awake = AwakeLease(enabled=bool(getattr(engine.adapter, "live_execution", False)))

    def start(self):
        self.controller_lock.acquire()
        self.engine.store.recover(self.engine.clock())
        self.thread.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                armed = self.engine.store.enabled and any(t["eligible"] for t in self.engine.store.tasks())
                self.awake.update(armed)
                with self.engine.store.transaction():
                    self.engine.store.db.execute("UPDATE meta SET value=? WHERE key='power_status'", (self.awake.status,))
                    self.engine.store.db.execute("UPDATE meta SET value=? WHERE key='controller_heartbeat'", (str(self.engine.clock()),))
                    self.engine.store.db.execute("UPDATE meta SET value=? WHERE key='controller_version'", (__version__,))
                self.engine.tick()
            except Exception:
                # Unexpected failures stop scheduling, but leave Codex itself alone.
                self.last_error = "Background controller stopped after an unexpected error"
                self.engine.store.set_enabled(False, self.engine.clock())
                self.stopped.set()
            self.wake.wait(5)
            self.wake.clear()
        self.awake.close()

    def stop(self):
        self.stopped.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)
        if not self.thread.is_alive():
            self.awake.close()
            self.controller_lock.release()
