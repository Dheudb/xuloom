import { useEffect, useState } from "react";
import { Search, ArrowUpRight } from "lucide-react";
import type { ModelConfig } from "./types";
import { t, tServer } from "./i18n";

type Service = { baseUrl: string; readerUrl: string; networkMode: string; hasKey: boolean };
type Settings = { selected: string; services: Record<string, Service> };
const NAMES: Record<string, string> = { jina: "Jina", brave: "Brave", tavily: "Tavily", openai: "OpenAI", "openai-chat": "OpenAI", anthropic: "Anthropic", deepseek: "DeepSeek", qwen: "Qwen" };

export default function SearchSettings({ connection, editConnection }: { connection?: ModelConfig; editConnection: () => void }) {
  const [config, setConfig] = useState<Settings>();
  const [savedSelection, setSavedSelection] = useState("");
  const [key, setKey] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  useEffect(() => { let live = true;
    window.xuloom.invoke<Settings>("config.webSearch", {}).then(value => { if (live) { setConfig(value); setSavedSelection(value.selected); } }).catch(e => { if (live) setError(String(e)); });
    return () => { live = false; };
  }, []);
  const provider = config?.selected || "follow";
  const row = config?.services[provider];
  const backend = connection?.nativeSearch?.backend || "builtin";
  const native = !["builtin", "service"].includes(backend);
  const effective = native ? (NAMES[backend] || backend) : NAMES[savedSelection] || (backend === "service" ? t("尚未选择") : "DDGS");
  function change(patch: Partial<Service>) { if (config && row) { setConfig({ ...config, services: { ...config.services, [provider]: { ...row, ...patch } } }); setSaved(false); } }
  return <section className="search-settings-page">
    <div className="settings-page-heading"><h3>{t("网页搜索")}</h3><p>{t("选择搜索服务，模型会通过它查找网页。")}</p></div>
    <div className="search-current-route"><Search size={18} /><div><small>{t("当前连接")}{connection?.connectionName ? <span> · {connection.connectionName}</span> : null}</small><strong>{config && connection ? (native ? t("使用 {name} 原生搜索", { name: effective }) : t("使用 {name}", { name: effective })) : t("加载中…")}</strong></div><button className="text-button" onClick={editConnection}>{t("修改连接搜索")}<ArrowUpRight size={14} /></button></div>
    <section className="search-service-settings">
      <p className="search-service-description">{native ? t("此选择不会改变上方的原生搜索。") : t("没有单独设置搜索的连接，将使用下方服务。")}</p>
      {config && <fieldset disabled={busy}>
        <label className="search-provider-field">{t("通用搜索")}<select aria-label={t("通用搜索")} value={provider} onChange={e => { setConfig({ ...config, selected: e.target.value }); setKey(""); setSaved(false); setError(""); }}>
          <option value="follow">{t("沿用连接设置")}</option><option value="builtin">{t("DDGS（无需 Key）")}</option><option value="jina">Jina</option><option value="brave">Brave</option><option value="tavily">Tavily</option>
        </select></label>
        {row && <div className="search-key-field"><label>{t("搜索 API Key")}<input aria-label={t("搜索 API Key")} type="password" autoComplete="new-password" value={key} placeholder={row.hasKey ? t("已保存，留空保留") : t("填写 {name} 的 API Key", { name: NAMES[provider] })} onChange={e => { setKey(e.target.value); setSaved(false); }} /></label><span className={"search-key-state" + (row.hasKey ? " ready" : "")}>{row.hasKey ? t("Key 已保存") : t("需要 API Key")}</span></div>}
        {row && <details className="search-service-endpoints"><summary>{t("高级设置")}</summary><div className="search-service-grid"><label>{t("搜索连接方式")}<select aria-label={t("搜索连接方式")} value={row.networkMode} onChange={e => change({ networkMode: e.target.value })}><option value="auto">{t("自动")}</option><option value="system">{t("系统代理")}</option><option value="direct">{t("直接连接")}</option></select></label>
          <label>{t("搜索 API 地址")}<input aria-label={t("搜索 API 地址")} value={row.baseUrl} onChange={e => change({ baseUrl: e.target.value })} /></label>
          {provider !== "brave" && <label>{t("网页读取 API 地址")}<input aria-label={t("网页读取 API 地址")} value={row.readerUrl} onChange={e => change({ readerUrl: e.target.value })} /></label>}
          <p className="fine-print">{t("使用默认地址即可；自建服务需兼容所选服务。")}</p>
        </div></details>}
        <div className="search-service-actions"><button className="primary" onClick={async () => { setBusy(true); setError(""); setSaved(false); try { const value = await window.xuloom.invoke<Settings>("config.webSearch", { selected: provider, ...(row ? { provider, ...row, apiKey: key } : {}) }); setConfig(value); setSavedSelection(value.selected); setKey(""); setSaved(true); } catch (e) { setError(String(e)); } finally { setBusy(false); } }}>{busy ? t("保存中…") : t("保存搜索设置")}</button>
          {saved && <span role="status">{t("已保存，下次搜索生效")}</span>}</div>
      </fieldset>}
      {!config && !error && <p role="status">{t("加载中…")}</p>}
      {error && <p role="alert">{tServer(error)}</p>}
    </section>
  </section>;
}
