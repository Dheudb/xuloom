"""Small terminal menus over the existing model and search configuration."""
import copy

from xuloom.terminal_actions import require_idle

NAMES = {'deepseek': 'DeepSeek', 'openai': 'OpenAI Responses', 'openai-chat': 'OpenAI Chat',
         'anthropic': 'Anthropic', 'qwen': 'Qwen', 'jina': 'Jina', 'brave': 'Brave', 'tavily': 'Tavily', 'builtin': 'Free web search / 免费网页搜索', 'custom': 'Custom / 自定义'}
LEVELS = {'none': '关闭思考', 'minimal': '最低', 'low': '低', 'medium': '中', 'high': '高', 'xhigh': '极高', 'max': '最高', 'default': '默认'}


def thinking_status(engine, console):
    p = engine.reasoning_profile or {}
    state = p.get('thinking', 'default')
    effort = p.get('effort', engine.reasoning_effort or 'default')
    console.print(f"{engine.primary_model} · Thinking / 思考: {state} · Effort / 强度: {effort}", markup=False)


async def thinking_command(engine, text, tui, console):
    parts = text.split()[1:]
    if parts == ['status']:
        thinking_status(engine, console)
        return
    only_effort = text.split()[0] == '/effort'
    p = engine.reasoning_profile
    if not parts:
        thinking_status(engine, console)
        if not p:
            console.print('此模型未声明推理能力；请先在模型设置中配置。 / Model reasoning capabilities are not configured.', markup=False)
            return
        choices = []
        if not only_effort and p['adapter'] != 'openai':
            choices.append({'value': 'thinking:enabled', 'label': '开启思考 / Thinking on'})
            if p['canDisable']:
                choices.append({'value': 'thinking:disabled', 'label': '关闭思考 / Thinking off'})
        choices += [{'value': 'effort:' + level, 'label': '强度 / Effort: ' + LEVELS[level] + ' · ' + level}
                    for level in ['default', *p['efforts']]]
        picked = tui.choose_menu(title='Thinking / 思考与强度', body_lines=['仅修改当前会话 / Applies to this conversation'],
                                 options=choices + [{'value': '', 'label': '取消 / Cancel'}], prompt_label='Setting', default_value='')
        if not picked:
            return
        name, value = picked.split(':', 1)
    elif only_effort and len(parts) == 1:
        name, value = 'effort', parts[0]
    elif len(parts) == 1 and not only_effort:
        name, value = 'thinking', parts[0]
    elif len(parts) == 2 and parts[0] == 'effort':
        name, value = parts
    else:
        raise ValueError('Use /thinking enabled|disabled|status or /effort <level>')
    if name == 'thinking' and p and p['adapter'] == 'openai' and 'none' in p['efforts'] and value in {'enabled', 'disabled'}:
        name, value = 'effort', 'none' if value == 'disabled' else 'default'
    require_idle(engine)
    before = copy.deepcopy((engine.reasoning_profile, engine.reasoning_effort, getattr(engine, 'model_selection', None), engine.messages))
    try:
        result = engine.set_reasoning_options(**{name: value})
        selection = copy.deepcopy(getattr(engine, 'model_selection', None) or {})
        identity = selection.get('connectionId') or engine.config.model_connection_id
        if identity:
            selection.update(connectionId=identity, model=engine.primary_model)
            chosen = {k: result[k] for k in ('thinking', 'effort') if k in result}
            selection.setdefault('reasoning', {}).setdefault(identity, {})[engine.primary_model] = chosen
            selection.update(chosen)
            engine.model_selection = selection
        if not engine.persist_session_state():
            raise OSError('Thinking settings could not be saved / 思考设置保存失败')
    except Exception:
        engine.reasoning_profile, engine.reasoning_effort, engine.model_selection, engine.messages = before
        engine._sync_model_runtime_context()
        engine._sync_message_context()
        raise
    thinking_status(engine, console)


def search_status(engine, cfg, console):
    from xuloom.tools.search_services import effective_choice
    from xuloom.tools.search_routing import default_choice
    options = engine.tool_context['native_search_options']()
    effective = effective_choice(cfg, options.get('profile'))
    console.print('默认搜索 / Default search: ' + NAMES.get(default_choice(cfg), default_choice(cfg)), markup=False)
    console.print('当前搜索 / Current search: ' + NAMES.get(effective, effective), markup=False)


async def search_command(engine, text, tui, console):
    from xuloom.core.config import load_config, update_config
    from xuloom.core.model_catalog import connections
    from xuloom.tools.native_search import BACKENDS
    from xuloom.tools.search_services import DEFAULTS, SERVICES, choose, public
    cfg = load_config()
    parts = text.split()[1:]
    if parts == ['status']:
        search_status(engine, cfg, console)
        return
    identity = engine.config.model_connection_id or (getattr(engine, 'model_selection', None) or {}).get('connectionId')
    rows = connections(cfg)
    if not parts:
        search_status(engine, cfg, console)
        scope = tui.choose_menu(title='Configure search / 配置搜索', body_lines=[], options=[
            {'value': 'default', 'label': 'Default search (global) / 默认搜索（全局）'},
            *[{'value': 'connection:' + r['id'], 'label': r.get('name') or r.get('model') or r['id']} for r in rows],
            {'value': '', 'label': '取消 / Cancel'}], prompt_label='Scope', default_value='connection:' + identity if identity else 'default')
        if not scope: return
        identity = None if scope == 'default' else scope.removeprefix('connection:')
        picked = ''
    elif parts[0] == 'default' and len(parts) <= 2:
        identity, picked = None, parts[1] if len(parts) == 2 else ''
    elif parts[0] == 'connection' and 2 <= len(parts) <= 3:
        identity, picked = parts[1], parts[2] if len(parts) == 3 else ''
    elif len(parts) == 1:
        picked = parts[0]
    else:
        raise ValueError('Use /search [default|connection <id>] [auto|jina|brave|tavily|custom|builtin|deepseek|openai]')
    if identity and not any(row['id'] == identity for row in rows):
        raise ValueError('请先用 /model 选择已保存的连接 / Select a saved connection with /model first')
    if not identity and parts and parts[0] not in {'default'}:
        raise ValueError('请选择已保存的连接，或使用 /search default / Select a connection or use /search default')
    current = public(cfg, identity)
    if not picked:
        native = current.get('detectedNative')
        if current['choice'] in BACKENDS - {'builtin', 'service', 'auto'}: native = current['choice']
        picked = tui.choose_menu(title='Web search / 网页搜索', body_lines=[], options=[
            *([{'value': 'auto', 'label': 'Automatic (native, then default) / 自动（原生优先，否则默认）'}] if identity else []),
            *([{'value': native, 'label': NAMES[native] + ' · 模型自带 / native'}] if native and identity else []),
            *[{'value': n, 'label': NAMES[n]} for n in DEFAULTS],
            {'value': 'builtin', 'label': NAMES['builtin']}, {'value': 'custom', 'label': NAMES['custom']},
            {'value': '', 'label': '取消 / Cancel'}], prompt_label='Search', default_value=current['choice'])
    if not picked: return
    if picked == 'follow': picked = 'auto' if identity else 'builtin'
    if picked not in (BACKENDS - {'service'}) | set(SERVICES):
        raise ValueError('Unknown search service / 未知搜索服务')
    require_idle(engine)
    if engine.tool_context.get('delegation', {}).get('authority_required') or engine._model_contract is not None:
        raise ValueError('请通过原主代理修改受控任务 / Change owned task settings through its controller')
    fields = {}
    if picked == 'custom':
        row = cfg.get('web_services', {}).get('custom', {})
        with tui.suspend_streaming():
            endpoint = console.input('Search API address / 搜索 API 地址 [' + row.get('base_url', '') + ']: ').strip() or row.get('base_url', '')
            from xuloom.tools.search_services import address
            address(endpoint)
            protocol = tui.choose_menu(title='API format / 接口格式', body_lines=[], options=[
                {'value': n, 'label': 'Generic JSON / 通用 JSON' if n == 'json' else n + ' compatible / 兼容格式'} for n in ('json', *DEFAULTS)] + [{'value': '', 'label': '取消 / Cancel'}], prompt_label='Format', default_value=row.get('protocol', 'json'))
            if not protocol: return
            supplied_key = console.input('API Key (optional; leave blank to keep) / 可选，留空保留: ', password=True).strip()
        fields = {'provider': 'custom', 'protocol': protocol, 'baseUrl': endpoint, 'apiKey': supplied_key}
    elif picked in DEFAULTS and not cfg.get('web_services', {}).get(picked, {}).get('api_key'):
        with tui.suspend_streaming():
            supplied_key = console.input(NAMES[picked] + ' API Key: ', password=True).strip()
        if not supplied_key:
            raise ValueError('API Key 未填写；设置未修改 / No API key; settings unchanged')
        fields = {'provider': picked, 'apiKey': supplied_key}
    cfg = update_config(lambda latest: choose(latest, picked, connection_id=identity, settings=fields))
    engine._sync_model_runtime_context()
    search_status(engine, cfg, console)
    console.print('已保存，下次搜索生效 / Saved for the next search.', markup=False)
