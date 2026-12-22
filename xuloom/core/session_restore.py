"""Rollback only in-memory restore state; never copy clients, locks or processes."""


class RestoreSnapshot:
    def __init__(self, engine):
        self.containers = []
        seen = set()

        def remember(value):
            if id(value) in seen:
                return
            seen.add(id(value))
            if isinstance(value, dict):
                self.containers.append((value, value.copy()))
                for child in value.values():
                    remember(child)
            elif isinstance(value, (list, set)):
                self.containers.append((value, value.copy()))
                for child in value:
                    remember(child)
            elif isinstance(value, tuple):
                for child in value:
                    remember(child)

        remember(engine.__dict__)
        remember(engine.tool_context.checkpoint_slots())
        # These managers' loaders mutate their own state. Keep live handles by
        # identity and restore containers in place so tool/plugin references survive.
        names = ('session_manager', 'execution_sandbox', 'permission_manager', 'todo_manager', 'plan_manager',
                 'sandbox_manager', 'browser_manager', 'shell_task_manager', 'memory_file_manager',
                 'file_state_cache', 'artifact_tracker', 'incremental_write_queue', 'auto_commit_manager',
                 'content_replacement_manager', 'structured_output_manager', 'security_classifier',
                 'vcr_manager', 'team_manager', 'ultraplan_manager', 'cost_meter',
                 'session_memory_manager', 'memory_extractor')
        for name in names:
            manager = getattr(engine, name, None)
            if manager is not None:
                remember(manager.__dict__)
        remember(engine.tool_context['workflow_completion'].__dict__)
        self.input_ready = engine.user_input_event.is_set()

    def restore(self, engine):
        for target, value in reversed(self.containers):
            if isinstance(target, list):
                target[:] = value
            else:
                target.clear()
                target.update(value)
        if self.input_ready:
            engine.user_input_event.set()
        else:
            engine.user_input_event.clear()


def model_contract(engine, model):
    """Resolve changed models only in the host's explicit account, never from history credentials."""
    from xuloom.agents.connections import resolve_connection
    from xuloom.core.config import normalize_api_base_url
    identity = engine.config.model_connection_id
    if not identity:
        raise ValueError('Saved model differs from the explicit model contract; select its model connection before restoring.')
    binding, options = resolve_connection(identity, model)
    if (binding['provider'] != engine.model_provider or options['api_key'] != engine._api_key
            or binding['api_base_url'] != normalize_api_base_url(engine.model_provider, engine.api_base_url)):
        raise ValueError('Saved model connection no longer matches the current credentials; select the connection before restoring.')
    return binding['contract']
