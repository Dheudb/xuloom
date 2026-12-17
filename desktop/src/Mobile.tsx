import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { QRCodeSVG } from "qrcode.react";
import { Smartphone, X } from "lucide-react";
import { t } from "./i18n";
import { mobileRequest, type MobileContext, type MobileRequest } from "./mobileSession";
import "./mobile.css";

type Status = {
  phase: "off" | "starting" | "checking" | "scan" | "pending" | "online";
  synced?: boolean; setup?: string; url?: string; origin?: string; ids?: string[]; expires?: number; code?: string; error?: string;
};
export type MobileEvent = { type: "status"; status: Status } | { type: "request"; request: MobileRequest; id: string };

export function Mobile(props: MobileContext) {
  const latest = useRef(props);
  latest.current = props;
  const [status, setStatus] = useState<Status>({ phase: "off" });
  const [open, setOpen] = useState(false);
  const [extra, setExtra] = useState<string[]>([]);
  async function addFolder() {
    try {
      const folder = await window.xuloom.invoke<string | null>("project.choose");
      if (folder) setExtra(old => [...new Set([...old, folder])]);
    } catch { setError(t("无法打开文件夹选择器")); }
  }
  const [origin, setOrigin] = useState("");
  const [route, setRoute] = useState("temporary");
  const fixed = route === "custom";
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState("");
  const [now, setNow] = useState(Date.now());
  const dialog = useRef<HTMLDialogElement>(null);
  const available = useMemo(() => {
    if (!open) return [];
    const rows = [
      ...(props.catalog.standalone || []).map(s => ({ ...s, group: t("独立会话") })),
      ...props.catalog.projects.filter(p => !p.archived && !p.error && !p.remote)
        .flatMap(p => p.sessions.map(s => ({ ...s, group: p.name }))),
    ];
    return rows.filter(s => !s.remote && !s.archived && !s.error)
      .sort((a, b) => Number(b.id === props.activeId) - Number(a.id === props.activeId) || b.updated - a.updated);
  }, [props.catalog, props.activeId, open]);
  const grants = new Set(status.ids);
  const shared = available.filter(s => grants.has(s.id));
  const off = status.phase === "off";
  useEffect(() => window.xuloom?.onMobile?.(event => {
    if (event.type === "status") {
      setStatus(event.status);
      setCopied(false);
      if (event.status.phase === "pending") setOpen(true);
      return;
    }
    const { request, id } = event;
    void mobileRequest(id, request, () => latest.current)
      .catch(() => ({ error: t("未能确认操作结果，请先在电脑上核对。") }))
      .then(value => window.xuloom.invoke("mobile.reply", { id, value })).catch(() => {});
  }), []);
  useEffect(() => {
    if (!open) return;
    dialog.current?.showModal();
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [open]);
  function run(method: string, params = {}) {
    setError("");
    void window.xuloom.invoke("mobile." + method, params)
      .then(() => { if (method === "copy") setCopied(true); }).catch(() => setError(t("连接失败，请检查域名和会话后重试。")));
  }
  const seconds = Math.max(0, Math.ceil(((status.expires || 0) - now) / 1000));
  return <>
    <button className="sidebar-action" onClick={() => {
      setOpen(true); setError("");
    }}>
      <Smartphone size={16}/>{t("手机远控")}
      {!off && <span className="mobile-live">{status.synced ? t("已连接") : t("配对中")}</span>}
    </button>
    {open && createPortal(<dialog className="mobile-link" ref={dialog} aria-label={t("手机远控")}
      onCancel={() => setOpen(false)}>
      <header><Smartphone size={19}/><strong>{t("手机远控")}</strong>
        <button className="icon-button" aria-label={t("关闭")} onClick={() => setOpen(false)}><X size={18}/></button>
      </header>
      {off ? <>
        <p><strong>{t("连接整个本地工作区")}</strong></p>
        <p>{t("手机可访问现有和新增的本地项目、独立对话与侧聊。归档、异常和 SSH 会话除外。")}</p>
        <div className="mobile-selection">
          <strong>{t("项目文件夹")}</strong>
          <button onClick={addFolder}>{t("添加共享文件夹")}</button>
        </div>
        <small>{t("可浏览默认工作目录和本地项目目录，在其中创建项目与对话。")}</small>
        {extra.map(folder => <div className="mobile-selection" key={folder}>
          <small>{folder}</small>
          <button aria-label={t("移除")} onClick={() => setExtra(old => old.filter(item => item !== folder))}><X size={14}/></button>
        </div>)}
        <label className="mobile-custom">{t("连接方式")}
          <select value={route} onChange={e => { setRoute(e.target.value); setError(""); }}>
            <option value="temporary">{t("临时网址 · localhost.run")}</option>
            <option value="funnel">{t("固定公网网址 · Tailscale Funnel")}</option>
            <option value="custom">{t("使用自己的 HTTPS 域名")}</option>
          </select>
        </label>
        {fixed ? <>
          <input type="url" placeholder="https://mobile.example.com" value={origin} onChange={e => setOrigin(e.target.value)}/>
          <p>{t("请先将域名反向代理到 127.0.0.1:18371，并保留 Host 和 Origin。")}</p>
        </> : route === "funnel" ?
          <p>{t("仅电脑需登录 Tailscale。首次使用需在浏览器授权 Funnel，将配对页公开到互联网。手机无需安装客户端。")}</p>
        : <p>{t("通过系统 OpenSSH 连接 localhost.run。免费地址会变化，服务商提供手机网页并终止 HTTPS，请仅在信任该服务时开启。")}</p>}
        <p className="mobile-warning">{t("手机可阅读近期消息并发起真实任务，沿用会话权限。完全访问可能直接执行命令。请勿分享二维码。")}</p>
      </> : <div className="mobile-center">
        {status.phase === "starting" && <p>{status.setup ? t("请复制授权链接到电脑浏览器，核对并同意启用 Funnel 后返回。") : t("正在建立外网通道…")}</p>}
        {status.phase === "checking" && <p>{t("正在通过 HTTPS 检查公网地址…")}</p>}
        {status.phase === "scan" && <>
          <QRCodeSVG value={status.url!} size={208} marginSize={4} level="M"/>
          <strong>{t("用手机相机扫码，在浏览器中打开")}</strong>
          <p>{t("二维码将在 {seconds} 秒后失效", { seconds })}</p>
          <small>{t("打不开时请用系统浏览器打开完整配对链接。若手机网络超时，请关闭远控，换一种连接方式。")}</small>
        </>}
        {status.phase === "pending" && <>
          <p>{t("仅当手机也显示以下数字时，才允许连接。")}</p>
          <strong className="mobile-code">{status.code}</strong>
          <p>{t("确认剩余 {seconds} 秒", { seconds })}</p>
        </>}
        {status.phase === "online" && <>
          <strong>{status.synced ? t("手机已连接") : t("已确认，等待手机同步")}</strong>
          {!status.synced && <small>{t("若手机仍在等待，请点手机上的「我已确认，立即检查」。")}</small>}
          <p>{t("授权至 {time}，关闭此窗口可继续使用。", { time: new Date(status.expires!).toLocaleTimeString() })}</p>
        </>}
        <small>{status.origin}</small>
        <small>{t("授权 {count} 个聊天，其中 {full} 个完全访问", { count: shared.length,
          full: shared.filter(s => s.permissionMode === "full").length })}</small>
        <small>{t("包括之后新增的本地聊天。手机可在共享目录中创建项目，并按会话权限执行任务。")}</small>
        {extra.map(folder => <small key={folder}>{folder}</small>)}
      </div>}
      {(status.error || error) && <p role="alert">{error || status.error}</p>}
      <footer>
        {off ? <button className="primary" disabled={fixed && !origin.trim()}
          onClick={() => run("start", { extra, funnel: route === "funnel", origin: fixed ? origin.trim().replace(/\/$/, "") : "" })}>{t("开启外网远控")}</button> :
          <button onClick={() => run("stop")}>{status.phase === "pending" ? t("拒绝并关闭") : t("关闭远控")}</button>}
        {(status.url || status.setup) && <button onClick={() => run("copy")}>
          {copied ? t("已复制，请勿分享") : status.setup ? t("复制授权链接") : t("复制配对链接")}</button>}
        {status.phase === "pending" && <button className="primary" onClick={() => run("approve", { code: status.code })}>{t("确认连接")}</button>}
      </footer>
    </dialog>, document.body)}
  </>;
}
