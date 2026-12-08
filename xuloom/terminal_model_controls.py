"""Small terminal menus over the existing model and search configuration."""
import copy

from xuloom.terminal_actions import require_idle

NAMES = {'deepseek': 'DeepSeek', 'openai': 'OpenAI Responses', 'openai-chat': 'OpenAI Chat',
         'anthropic': 'Anthropic', 'qwen': 'Qwen', 'jina': 'Jina', 'brave': 'Brave', 'tavily': 'Tavily', 'builtin': 'DDGS'}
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
    from xuloom.tools.native_search import normalize
    options = engine.tool_context['native_search_options']()
    backend = normalize(options.get('profile'))['backend']
    general = cfg.get('web_search_default', 'follow')
    effective = backend if backend not in {'builtin', 'service'} else general
    display = NAMES.get(effective, '尚未选择 / Not selected' if backend == 'service' else 'DDGS')
    console.print('当前搜索 / Current search: ' + display + (' · 原生 / native' if backend not in {'builtin', 'service'} else ' · 通用 / general'), markup=False)


async def search_command(engine, text, tui, console):
    from xuloom.core.config import load_config, update_config
    from xuloom.core.model_catalog import connections
    from xuloom.tools.native_search import normalize, BACKENDS
    from xuloom.tools.search_services import DEFAULTS, save
    cfg = load_config()
    parts = text.split()[1:]
    if parts == ['status']:
        search_status(engine, cfg, console)
        return
    if len(parts) > 1:
        raise ValueError('Use /search or /search jina|brave|tavily|deepseek|openai|follow|builtin')
    picked = parts[0] if parts else ''
    if not parts:
        search_status(engine, cfg, console)
        picked = tui.choose_menu(title='Web search / 网页搜索',
            body_lines=['选择即保存；不发起搜索请求 / Saves locally without a search request'], options=[
                {'value': 'native', 'label': '连接原生搜索 / Native provider search'},
                {'value': 'follow', 'label': '跟随通用设置 / Follow general settings'},
                *[{'value': n, 'label': NAMES[n] + ' · 通用服务 / general service'} for n in DEFAULTS],
                {'value': 'builtin', 'label': 'DDGS · 无需 Key / no key required'}, {'value': '', 'label': '取消 / Cancel'}],
            prompt_label='Search', default_value='')
        if picked == 'native':
            picked = tui.choose_menu(title='Native search / 原生搜索', body_lines=['复用当前连接的 Key；接口需支持该协议。 / Uses this connection; API support is required.'],
                options=[{'value': n, 'label': NAMES[n]} for n in ('deepseek', 'openai', 'openai-chat', 'anthropic', 'qwen')] + [{'value': '', 'label': '取消 / Cancel'}],
                prompt_label='Provider', default_value='')
    if not picked:
        return
    if picked not in (BACKENDS - {'service'}) | set(DEFAULTS) | {'follow'}:
        raise ValueError('Unknown search service / 未知搜索服务')
    require_idle(engine)
    if engine.tool_context.get('delegation', {}).get('authority_required') or engine._model_contract is not None:
        raise ValueError('请通过原主代理修改受控任务 / Change owned task settings through its controller')
    identity = engine.config.model_connection_id or (getattr(engine, 'model_selection', None) or {}).get('connectionId')
    if not any(row['id'] == identity for row in connections(cfg)):
        raise ValueError('请先用 /model 选择已保存的连接 / Select a saved connection with /model first')
    supplied_key = ''
    if picked in DEFAULTS and not cfg.get('web_services', {}).get(picked, {}).get('api_key'):
        with tui.suspend_streaming():
            supplied_key = console.input(NAMES[picked] + ' API Key: ', password=True).strip()
        if not supplied_key:
            raise ValueError('API Key 未填写；设置未修改 / No API key; settings unchanged')
    def change(latest):
        rows = connections(latest)
        row = next((r for r in rows if r['id'] == identity), None)
        if not row:
            raise ValueError('连接已删除 / Connection was removed')
        native = picked if picked in BACKENDS - {'builtin', 'service'} else 'builtin'
        previous = normalize(row.get('native_search'))
        row['native_search'] = previous if previous['backend'] == native else normalize({'backend': native})
        result = {**latest, 'model_connections': [row if r['id'] == identity else r for r in rows]}
        if picked in DEFAULTS or picked == 'builtin':
            result = save(result, {'selected': picked, **({'provider': picked, 'apiKey': supplied_key} if picked in DEFAULTS else {})})
        return result
    cfg = update_config(change)
    engine._sync_model_runtime_context()
    search_status(engine, cfg, console)
    console.print('已保存，下次搜索生效 / Saved for the next search.', markup=False)
