import { useEffect, useState } from "react";
import type { ModelConfig } from "./types";
import { t, tServer } from "./i18n";

type Service = { baseUrl: string; readerUrl: string; protocol: string; networkMode: string; hasKey: boolean };
type Settings = { selected: string; choice: string; effective: string; detectedNative?: string; connectionId: string | null; nativeSearch: NonNullable<ModelConfig["nativeSearch"]>; services: Record<string, Service> };
const NAMES: Record<string, string> = { jina: "Jina", brave: "Brave", tavily: "Tavily", openai: "OpenAI", "openai-chat": "OpenAI", anthropic: "Anthropic", deepseek: "DeepSeek", qwen: "Qwen" };

export default function SearchSettings({ connection, invoke, onSaved }: {
  connection?: ModelConfig;
  invoke: (method: string, params: Record<string, unknown>) => Promise<Settings>;
  onSaved: () => Promise<void>;
}) {
  const [targetId, setTargetId] = useState(connection?.model ? connection.connectionId || "" : "");
  const targets = (connection?.connections?.length ? connection.connections : connection?.connectionId ? [connection] : []).filter(item => item.model || item.models?.length);
  const target = targets.find(item => item.connectionId === targetId);
  useEffect(() => {
    if (targetId && !targets.some(item => item.connectionId === targetId)) setTargetId(targets.find(item => item.connectionId === connection?.connectionId)?.connectionId || targets[0]?.connectionId || "");
  }, [connection?.connectionId, connection?.connections, targetId]);
  const [config, setConfig] = useState<Settings>();
  const [choice, setChoice] = useState("");
  const [nativeBackend, setNativeBackend] = useState("");
  const [nativeProfile, setNativeProfile] = useState({ model: "", baseUrl: "" });
  const [row, setRow] = useState<Service>();
  const [key, setKey] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [saved, setSaved] = useState(false);
  function adopt(value: Settings) { setNativeProfile({ model: value.nativeSearch.model || "", baseUrl: value.nativeSearch.baseUrl || "" }); if (NAMES[value.nativeSearch.backend] && !["jina", "brave", "tavily"].includes(value.nativeSearch.backend)) setNativeBackend(value.nativeSearch.backend); setConfig(value); setChoice(value.choice); setRow(value.services[value.choice]); setKey(""); setDirty(false); }
  useEffect(() => { let live = true;
    setConfig(undefined); setKey(""); setError(""); setSaved(false); setDirty(false); setNativeBackend("");
    invoke("config.webSearch", { connectionId: targetId || undefined }).then(value => { if (live) adopt(value); }).catch(e => { if (live) setError(String(e)); });
    return () => { live = false; };
  }, [targetId]);
  const declared = config?.nativeSearch?.backend || target?.nativeSearch?.backend || "builtin";
  const native = NAMES[declared] && !["jina", "brave", "tavily"].includes(declared) ? declared : config?.detectedNative || "";
  const isNative = choice === "native" || !!NAMES[choice] && !config?.services[choice];
  function edited() { setDirty(true); setSaved(false); }
  function select(value: string) { if (value === "native") setNativeBackend(target?.provider === "anthropic" ? "anthropic" : "openai"); else if (NAMES[value] && !config?.services[value]) setNativeBackend(value); setChoice(value); setRow(config?.services[value]); setKey(""); setError(""); edited(); }
  function change(patch: Partial<Service>) { if (row) { setRow({ ...row, ...patch }); edited(); } }
  return <section className="search-settings-page">
    <div className="settings-page-heading"><h3>{t("网页搜索")}</h3><p>{targetId ? t("为 {name} 选择搜索服务。", { name: target?.connectionName || target?.model || "API" }) : t("未单独设置的连接共用默认搜索。")}</p></div>
    <section className="search-service-settings">
      {targets.length > 0 && <label>{t("配置对象")}<select aria-label={t("配置对象")} value={targetId} disabled={busy} onChange={e => {
        const next = e.target.value;
        if (dirty && !window.confirm(t("切换连接将放弃未保存的搜索设置，继续？"))) return;
        setConfig(undefined); setTargetId(next);
      }}><option value="">{t("默认搜索（全局）")}</option>{targets.map(item => <option key={item.connectionId} value={item.connectionId}>{item.connectionName || item.model}</option>)}</select></label>}
      {config && <fieldset disabled={busy}>
        <label>{t("搜索服务")}<select aria-label={t("搜索服务")} value={choice} onChange={e => select(e.target.value)}>
          {config.connectionId && <option value="auto">{t("自动（优先模型自带，否则用默认搜索）")}</option>}
          {native ? <option value={native}>{t("{name}（模型自带）", { name: NAMES[native] })}</option> : config.connectionId ? <option value="native">{t("模型自带搜索")}</option> : null}
          <option value="jina">Jina</option><option value="brave">Brave</option><option value="tavily">Tavily</option>
          <option value="builtin">{t("免费网页搜索（无需 Key）")}</option><option value="custom">{t("自定义")}</option>
        </select></label>
        {choice === "auto" && <p className="search-service-description">{t("当前使用：{name}", { name: NAMES[config.effective] || (config.effective === "builtin" ? t("免费网页搜索（无需 Key）") : t("自定义")) })}</p>}
        {choice === "custom" && row && <>
          <label>{t("搜索 API 地址")}<input aria-label={t("搜索 API 地址")} placeholder="https://example.com/search" value={row.baseUrl} onChange={e => change({ baseUrl: e.target.value })} /></label>
          <label>{t("接口格式")}<select aria-label={t("接口格式")} value={row.protocol} onChange={e => change({ protocol: e.target.value })}>
            <option value="json">{t("通用 JSON")}</option><option value="jina">{t("兼容 Jina")}</option><option value="brave">{t("兼容 Brave")}</option><option value="tavily">{t("兼容 Tavily")}</option>
          </select></label>
        </>}
        {row && <label>{choice === "custom" ? t("API Key（可选）") : t("API Key")}<input aria-label={t("搜索 API Key")} type="password" autoComplete="new-password" value={key} placeholder={row.hasKey ? t("已保存，留空保留") : "API Key"} onChange={e => { setKey(e.target.value); edited(); }} /></label>}
        {isNative && <p className="search-service-description">{t("复用模型连接的 Key；需接口支持联网。")}</p>}
        {isNative && <details className="search-service-endpoints" open={choice === "native"}><summary>{t("高级设置")}</summary><div className="search-service-grid">
          <label>{t("联网接口格式")}<select aria-label={t("联网接口格式")} value={nativeBackend || choice} onChange={e => { setNativeBackend(e.target.value); edited(); }}>
            <option value="deepseek">DeepSeek</option><option value="openai">OpenAI Responses</option><option value="openai-chat">OpenAI Chat</option><option value="anthropic">Anthropic</option><option value="qwen">Qwen Responses</option>
          </select></label>
          <label>{t("搜索 API 根地址（可选）")}<input aria-label={t("搜索 API 根地址")} value={nativeProfile.baseUrl} placeholder={t("留空复用上面的 API 地址")} onChange={e => { setNativeProfile({ ...nativeProfile, baseUrl: e.target.value }); edited(); }} /></label>
          {(nativeBackend || choice) !== "deepseek" && <label>{t("搜索模型（可选）")}<input aria-label={t("搜索模型")} value={nativeProfile.model} placeholder={t("留空使用当前模型")} onChange={e => { setNativeProfile({ ...nativeProfile, model: e.target.value }); edited(); }} /></label>}
        </div></details>}
        {row && <details className="search-service-endpoints"><summary>{t("高级设置")}</summary><div className="search-service-grid">
          <label>{t("搜索连接方式")}<select aria-label={t("搜索连接方式")} value={row.networkMode} onChange={e => change({ networkMode: e.target.value })}><option value="auto">{t("自动")}</option><option value="system">{t("系统代理")}</option><option value="direct">{t("直接连接")}</option></select></label>
          {choice !== "custom" && <label>{t("搜索 API 地址")}<input aria-label={t("搜索 API 地址")} value={row.baseUrl} onChange={e => change({ baseUrl: e.target.value })} /></label>}
          {(choice !== "brave" && row.protocol !== "brave") && <label>{t("网页读取地址（可选）")}<input aria-label={t("网页读取 API 地址")} value={row.readerUrl} onChange={e => change({ readerUrl: e.target.value })} /></label>}
          {choice === "custom" && <div className="search-api-example"><p>{row.protocol === "json" ? t("通用 JSON：GET 请求使用 q 和 max_results 参数，返回下方结构。") : t("地址必须兼容所选服务的请求和返回格式。")}</p>{row.protocol === "json" && <pre>{'{"results":[{"title":"Example","url":"https://example.com","snippet":"..."}]}'}</pre>}</div>}
        </div></details>}
        <div className="search-service-actions"><button className="primary" disabled={busy || !choice || choice === "custom" && !row?.baseUrl.trim()} onClick={async () => {
          setBusy(true); setError(""); setSaved(false);
          try {
            const value = await invoke("config.webSearch", { connectionId: config.connectionId, choice: isNative ? nativeBackend || choice : choice,
              ...(isNative ? { nativeSearch: { backend: nativeBackend || choice, ...nativeProfile } } : {}),
              ...(row ? { provider: choice, ...row, apiKey: key } : {}) });
            adopt(value); await onSaved(); setSaved(true);
          } catch (e) { setError(String(e)); } finally { setBusy(false); }
        }}>{busy ? t("保存中…") : t("保存搜索设置")}</button>
          {saved ? <span role="status">{t("已保存，下次搜索生效")}</span> : dirty ? <small className="muted">{t("有未保存的更改")}</small> : null}</div>
      </fieldset>}
      {!config && !error && <p role="status">{t("加载中…")}</p>}
      {error && <p role="alert">{tServer(error)}</p>}
    </section>
  </section>;
}
