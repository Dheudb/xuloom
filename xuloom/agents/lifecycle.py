"""Session-owned, resumable workers. Host liveness is distinct from saved output."""
import asyncio
import copy
import json
import re
import time
import uuid

from xuloom.agents.tasks import cancelled_worker
from xuloom.tools.result import ToolErrorText


def concurrency_limit(context):
    from xuloom.agents.collaboration import policy
    registry = context.get("agent_registry")
    profile = context.get("collaboration")
    if profile is None:
        profile = policy("auto", registry.skills.settings() if registry else {})
    return profile["concurrency"]



class AgentLifecycle:
    def _remote_handle(self, row):
        from xuloom.agents.remote_worker import RemoteWorker
        backends = self.context["subagent_tasks"].backends
        handle = backends.setdefault(row["agent_id"], RemoteWorker(self, row["agent_id"]))
        handle.run_id = row["dispatch"]["remote"]["run_id"]
        return handle

    def _worker(self, identity):
        if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity):
            raise ValueError("A valid agent_id is required")
        row = next((r for r in self.context.get("subagent_registry", []) if r.get("agent_id") == identity), None)
        if row is None:
            raise ValueError("Unknown subagent in this conversation")
        return row

    def _inventory(self, identities=None):
        tasks = self.context["subagent_tasks"]
        rows = []
        for saved in self.context.get("subagent_registry", []):
            if identities is not None and saved["agent_id"] not in identities:
                continue
            # Do not copy a worker's dispatch context, mailbox or frozen role into tool output.
            row = copy.deepcopy({key: value for key, value in saved.items() if key not in {
                "role_definition", "dispatch", "api_base_url", "connection_binding", "pending_messages"}})
            task = tasks.tasks.get(row["agent_id"])
            row["pending"] = bool(task and not task.done()) or tasks.receipt_pending(row["agent_id"])
            row["executing"] = row["agent_id"] in tasks.running
            if row.get("status") == "running" and not row["pending"]:
                row["status"] = "interrupted"
            if row.get("status") == "queued" and not row["pending"]:
                row["phase"] = "awaiting_resume"
            row["pending_message_count"] = len(saved.get("pending_messages", []))
            commands = self.context.get("command_sessions")
            if row.get("executor", "local") == "local":
                row["running_commands"] = sum(r["owner"] == row["agent_id"] and r["status"] == "running" for r in commands.records.values()) if commands else 0
                legacy = self.context.get("shell_task_manager")
                if legacy:
                    row["running_commands"] += sum(r.get("owner") == row["agent_id"] and r["status"] == "running" for r in legacy.list_tasks())
            binding = saved.get("connection_binding")
            if binding:
                row["connection_id"] = binding["connection_id"]
            rows.append(row)
        return rows

    def _check_worker_connection(self, row):
        if row.get("executor", "local") != "local":
            from xuloom.agents.executors import profile
            profile(row["executor"], self.context, frozen=row["dispatch"]["remote"]["profile"])
            return None, None
        binding = row.get("connection_binding")
        if binding is not None:
            from xuloom.agents.connections import resolve_connection
            resolve_connection(binding["connection_id"], binding["model"], frozen=binding)
            if row.get("provider") != binding["provider"] or (row.get("api_base_url") or "") != binding["api_base_url"] or row.get("model") != binding["model"]:
                raise ValueError("Worker record does not match its frozen connection")
            return binding["provider"], binding["api_base_url"]
        if row.get("provider") != self.context.get("model_provider") or (row.get("api_base_url") or "") != (self.context.get("api_base_url") or ""):
            raise ValueError("Restore the worker's original provider and API address before continuing")
        return self.context.get("model_provider"), self.context.get("api_base_url")

    def _resume_state(self, row):
        provider, base = self._check_worker_connection(row)
        if row.get("executor", "local") != "local":
            return {}  # The execution host validates and loads its own checkpoint.
        manager = self.context.get("session_manager")
        if manager is None:
            raise ValueError("Subagent transcript storage is unavailable")
        raw = manager.load_subagent_transcript(row["agent_id"])
        if not isinstance(raw, dict) or not isinstance(raw.get("messages"), list):
            raise ValueError("Invalid subagent transcript")
        # Resolve from our own central storage, never a model-supplied path.
        owner = raw.get("session_id") or raw.get("metadata", {}).get("delegation", {}).get("owner_session_id")
        if owner and owner != self.context.get("session_id"):
            raise ValueError("Subagent belongs to a different conversation")
        runtime = raw.get("metadata", {}).get("model_runtime", {})
        for field, expected in (("provider", provider), ("api_base_url", base)):
            if field in runtime and (runtime[field] or "") != (expected or ""):
                raise ValueError("Restore the worker's original provider and API address before continuing")
        if row.get("connection_binding") is not None and runtime.get("primary_model") != row["model"]:
            raise ValueError("Worker transcript does not match its frozen model")
        return raw

    async def _manage_worker(self, action, agent_id, prompt, timeout_ms, agent_ids, run_in_background, wait_for="any"):
        tasks = self.context["subagent_tasks"]
        encode = lambda data: json.dumps(data, ensure_ascii=False)
        if action == "capacity":
            active = len(tasks.running)
            return encode({"limit": tasks.limit, "active": active, "available": None if tasks.limit is None else max(0, tasks.limit - active),
                           "queued": len(tasks.pending), "auto_queue": True, "queue_limit": tasks.queue_limit,
                           "max_batch_size": 10, "resume": True, "messages": True, "wait_timeout_ms": 60000, "collaboration": self.context.get("collaboration"),
                           "delegation_usage": self.context.get("collaboration_run")})
        if action == "list":
            return encode({"agents": self._inventory()})
        if action in {"wait", "resume_queue"}:
            if agent_id is not None:
                if agent_ids is not None or not agent_id.strip():
                    raise ValueError("Specify one nonempty agent_id or a list of agent_ids, never both")
                agent_ids = [agent_id]
            if agent_ids is not None and (not agent_ids or any(not item.strip() for item in agent_ids)):
                raise ValueError("agent_ids must be nonempty. Omit both ID fields to select all")
        if action == "resume_queue":
            return await self._resume_queue(agent_ids)
        if action == "wait":
            if wait_for not in {"any", "all"}:
                raise ValueError("wait_for must be any or all")
            registered = "subagent_registry" in self.context
            ids = list(dict.fromkeys(agent_ids if agent_ids is not None else
                [r["agent_id"] for r in self.context["subagent_registry"]] if registered else tasks.tasks))
            for identity in ids:
                if registered:
                    self._worker(identity)
                elif identity not in tasks.tasks:
                    raise ValueError("Unknown background subagent")
            live = [tasks.tasks[i] for i in ids if i in tasks.tasks and not tasks.tasks[i].done()]
            def snapshot():
                if registered:
                    inventory = {r["agent_id"]: r for r in self._inventory(set(ids))}
                else:
                    # Legacy standalone tools can own only transient task records.
                    # Never use this fallback to bypass a session's worker registry.
                    inventory = {i: {"agent_id": i, "status": "running", **tasks.results.get(i, {}),
                        "pending": not tasks.tasks[i].done() or tasks.receipt_pending(i), "executing": i in tasks.running} for i in ids}
                return [inventory[i] for i in ids]
            def finished(row):
                return row["status"] not in {"queued", "running"} and not row["pending"]
            def met(rows):
                return all(map(finished, rows)) if wait_for == "all" else any(map(finished, rows))
            rows = snapshot()
            if live and not met(rows):
                await asyncio.wait(live, timeout=timeout_ms / 1000,
                    return_when=asyncio.ALL_COMPLETED if wait_for == "all" else asyncio.FIRST_COMPLETED)
                rows = snapshot()
            tasks.delivered.update(r["agent_id"] for r in rows if finished(r))
            return encode({"agents": rows, "wait_for": wait_for, "condition_met": met(rows),
                "finished_agent_ids": [r["agent_id"] for r in rows if finished(r)],
                "pending_agent_ids": [r["agent_id"] for r in rows if not finished(r)],
                "timed_out": not met(rows) and any(not t.done() for t in live),
                "awaiting_resume": any(r.get("phase") == "awaiting_resume" for r in rows)})
        row = self._worker(agent_id)
        active = tasks.tasks.get(agent_id)
        running = bool(active and not active.done())
        # A saved queue entry has never been submitted. Opening its remote
        # session here can confuse a previous invocation with the queued one.
        status = row.get("status")
        remote = row.get("executor", "local") != "local"
        unsubmitted = status == "queued" or (status == "cancelled" and row.get("started_at", 1) is None
                                              and not row.get("outcome_unknown"))
        contact_host = remote and not unsubmitted and status != "closed"
        if action == "result":
            if not running and contact_host and (status != "completed" or row.get("outcome_unknown") or row.get("running_commands") != 0):
                await self._remote_handle(row).refresh()
            return encode(self._inventory({agent_id})[0])
        if action == "cancel":
            if running or tasks.receipt_pending(agent_id):
                await tasks.cancel(agent_id)
            elif contact_host:
                handle = self._remote_handle(row)
                stopped = await handle.stop()
                if stopped.get("worker"):
                    await handle.finish(stopped["worker"], unknown=not stopped.get("stopped"))
                elif not stopped.get("stopped"):
                    await handle.finish(unknown=True)
            if self.context.get("command_sessions"):
                await self.context["command_sessions"].close(owner=agent_id)
            if self.context.get("shell_task_manager"):
                await self.context["shell_task_manager"].close(owner=agent_id)
            current = self._worker(agent_id)
            if current.get("status") not in {"cancelled", "completed", "crashed", "closed"} and not current.get("outcome_unknown"):
                await self._write_subagent_registry_record({**cancelled_worker(agent_id), "finished_at": int(time.time() * 1000)})
            current = self._worker(agent_id)
            return encode({"agent_id": agent_id, "status": current["status"], "executing": False,
                **({"external_recovery": current["external_recovery"]} if current.get("external_recovery") else {})})
        tasks.check_receipt_settled(agent_id)
        if action == "close":
            if running:
                raise ValueError("Cannot close a running worker; cancel or wait first")
            if self.context.get("command_sessions"):
                await self.context["command_sessions"].close(owner=agent_id)
            if self.context.get("shell_task_manager"):
                await self.context["shell_task_manager"].close(owner=agent_id)
            if remote and agent_id in tasks.backends:
                await tasks.backends[agent_id].close()
                tasks.backends.pop(agent_id, None)
            await self._write_subagent_registry_record({"agent_id": agent_id, "status": "closed"})
            return encode({"agent_id": agent_id, "status": "closed", "history_retained": True})
        if action == "send":
            if not prompt.strip():
                raise ValueError("A message prompt is required")
            message = {"id": str(uuid.uuid4()), "text": prompt, "at": int(time.time() * 1000)}

            rejected = None

            def enqueue():
                nonlocal rejected
                current = self._worker(agent_id)
                if current.get("status") == "closed":
                    rejected = ToolErrorText("Worker is closed", error_code="worker_closed", execution_status="not_executed")
                    return None
                pending = list(current.get("pending_messages", []))
                if len(pending) >= 100:
                    rejected = ToolErrorText("Worker mailbox is full", error_code="mailbox_full", execution_status="not_executed")
                    return None
                # User instructions take precedence over a pending synthesis hint,
                # regardless of the order in which concurrent persistence checks finish.
                index = next((i for i, item in enumerate(pending) if item.get("kind") == "settle"), len(pending))
                pending.insert(index, message)
                return {"agent_id": agent_id, "pending_messages": pending, "pending_message_count": len(pending)}

            await self._write_subagent_registry_record(enqueue)
            if rejected is not None:
                return rejected
            signal = tasks.input_events.get(agent_id)
            if signal is not None:
                signal.set()
            active = tasks.tasks.get(agent_id)
            current_status = self._worker(agent_id).get("status")
            idle = active is None or active.done()
            awaiting_resume = idle and current_status == "queued"
            requires_followup = not awaiting_resume and (idle or current_status not in {"queued", "running"})
            delivery = "parent_inbox"
            if current_status != "queued" and agent_id in tasks.backends and tasks.backends[agent_id].opened and not tasks.backends[agent_id].client.closed:
                try:
                    delivered = await tasks.backends[agent_id].deliver()
                    delivery = "host_inbox"
                    requires_followup = requires_followup or bool(delivered and not delivered["running"] and tasks.backends[agent_id].submitted)
                except (ConnectionError, OSError, ValueError):
                    delivery, requires_followup = "unconfirmed", True
            return encode({"agent_id": agent_id, "message_id": message["id"], "queued": True,
                           "delivery": delivery, "executing": agent_id in tasks.running,
                           "awaiting_resume": awaiting_resume, "requires_followup": requires_followup})
        if action != "followup":
            raise ValueError("Unknown subagent action")
        if running:
            raise ValueError("Worker is running; use send to queue a message")
        if row.get("status") == "closed":
            raise ValueError("Worker is closed")
        if status == "queued":
            raise ValueError("Saved work is queued. Use resume_queue with this agent_id before followup.")
        if not prompt.strip():
            raise ValueError("A followup prompt is required")
        from xuloom.agents.collaboration import require_delegation
        require_delegation(self.context)
        tasks.check_capacity(1)
        state = self._resume_state(row)
        definition = row.get("role_definition") or state.get("metadata", {}).get("delegation", {}).get("role_definition")
        if not definition:
            raise ValueError("This legacy worker has no frozen role; start a new worker")
        from xuloom.agents.collaboration import admit
        admit(self.context, 1)
        record = {**row, "task": prompt[:240] + ("..." if len(prompt) > 240 else ""),
                  "receipt": {}, "result": "", "finished_at": None,
                  "turn": row.get("turn", 1) + 1, "background": run_in_background, "external_recovery": None}
        from xuloom.features.session_summary import human_turn
        record["owner_turn_id"] = (self.context.get("delegation") or {}).get("owner_turn_id") or human_turn(self.context.get("messages", []))
        record.update(status="queued", phase="queued", queued_at=int(time.time() * 1000), started_at=None,
            admission_run_id=self.context["collaboration_run"]["id"],
            dispatch={"task": prompt, "allowed_tools": definition.get("allowed_tools"), "inherit_context": False,
                "parent_depth": row.get("agent_depth", 1) - 1, "parent_agent_id": row.get("parent_agent_id"),
                "builtin_agent_def": definition, "model": row.get("model"), "background": run_in_background, "resume": True,
                "connection_binding": copy.deepcopy(row.get("connection_binding"))})
        if row.get("executor", "local") != "local":
            record["dispatch"]["remote"] = copy.deepcopy(row["dispatch"]["remote"])
            record["dispatch"]["remote"]["run_id"] = str(uuid.uuid4())
            record["outcome_unknown"] = False
        await self._write_subagent_registry_record(record)
        work = self._run_registered_subagent(record, task=prompt, allowed_tools=definition.get("allowed_tools"),
            inherit_context=False, parent_depth=row.get("agent_depth", 1) - 1,
            parent_agent_id=row.get("parent_agent_id"), builtin_agent_def=definition,
            model=row.get("model"), child_agent_id=agent_id, background=run_in_background,
            description=row.get("description", ""), resume_state=state, connection_binding=copy.deepcopy(row.get("connection_binding")))
        tasks.launch(agent_id, work, on_cancelled_before_start=self.context.get("register_subagent_record"))
        if not run_in_background:
            await tasks.join([agent_id])
        return encode(self._inventory({agent_id})[0])

    async def _resume_queue(self, identities=None):
        from xuloom.agents.collaboration import require_delegation, admit
        require_delegation(self.context)
        tasks = self.context["subagent_tasks"]
        if identities and len(identities) != len(set(identities)):
            raise ValueError("Queue identities must be unique")
        rows = [self._worker(identity) for identity in identities] if identities else [r for r in self.context.get("subagent_registry", []) if r.get("status") == "queued"]
        pending = []
        for row in rows:
            tasks.check_receipt_settled(row["agent_id"])
            live = tasks.tasks.get(row["agent_id"])
            if live and not live.done():
                continue
            if row.get("status") != "queued" or not row.get("dispatch"):
                raise ValueError("Only saved, never-started queued workers can be resumed; running/interrupted work is not replayed")
            self._check_worker_connection(row)
            arguments = copy.deepcopy(row["dispatch"])
            if arguments.get("connection_binding") != row.get("connection_binding"):
                raise ValueError("Queued dispatch does not match its frozen connection")
            if arguments.pop("resume", False):
                arguments["resume_state"] = self._resume_state(row)
            pending.append((row, arguments))
        tasks.check_capacity(len(pending))
        current = self.context.get("collaboration_run", {}).get("id")
        charge = sum(row.get("admission_run_id") != current for row, _ in pending)
        if charge:
            admit(self.context, charge)
        coroutines = {}
        try:
            for row, arguments in pending:
                await self._write_subagent_registry_record({"agent_id": row["agent_id"], "status": "queued", "phase": "queued",
                    "admission_run_id": self.context["collaboration_run"]["id"]})
                coroutines[row["agent_id"]] = self._run_registered_subagent(row, **arguments,
                    child_agent_id=row["agent_id"], description=row.get("description", ""))
            tasks.launch_batch(coroutines, on_cancelled_before_start=self.context.get("register_subagent_record"))
        except BaseException:
            for coroutine in coroutines.values():
                coroutine.close()
            raise
        ids = {r["agent_id"] for r in rows}
        return json.dumps({"agents": self._inventory(ids), "resumed": len(pending)}, ensure_ascii=False)

    async def _request_worker_summaries(self, identities):
        """One safe-boundary settlement request per native worker invocation."""
        for identity in identities:
            invocation = self._worker(identity).get("turn", 1)
            await self._write_subagent_registry_record(
                lambda identity=identity, invocation=invocation: self._settlement_record(identity, invocation)
            )

    def _settlement_record(self, identity, invocation):
        row = self._worker(identity)
        if (row.get("status") == "closed" or row.get("turn", 1) != invocation
                or row.get("backend", "native") != "native" or row.get("executor", "local") != "local"
                or row.get("settlement_requested_turn") == invocation):
            return None
        pending = list(row.get("pending_messages", []))
        if len(pending) >= 100:
            return None  # Never displace user instructions to make room.
        pending.append({"id": str(uuid.uuid4()), "kind": "settle", "at": int(time.time() * 1000),
            "text": "The parent has reached synthesis and is waiting for this assignment. "
                    "Finish the current operation safely, then return the findings and source references you have, "
                    "including unresolved gaps or blockers. Do not expand the scope into an exhaustive new investigation. "
                    "If more work is essential, explain specifically what remains."})
        return {"agent_id": identity, "pending_messages": pending,
            "pending_message_count": len(pending), "settlement_requested_turn": invocation}

    def _mailbox(self, identity):
        return copy.deepcopy(self._worker(identity).get("pending_messages", []))

    def _ack_mailbox(self, identity, message_ids):
        row = self._worker(identity)
        pending = [m for m in row.get("pending_messages", []) if m["id"] not in message_ids]
        writer = self.context.get("register_subagent_record")
        if writer:
            if writer({"agent_id": identity, "pending_messages": pending, "pending_message_count": len(pending)}) is False:
                from xuloom.core.run_result import PersistenceError
                raise PersistenceError("Could not persist native worker message acknowledgement")
