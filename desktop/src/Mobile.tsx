import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { QRCodeSVG } from "qrcode.react";
import { Smartphone, X } from "lucide-react";
import { t } from "./i18n";
import { mobileRequest, title, type MobileContext, type MobileRequest } from "./mobileSession";
import "./mobile.css";

type Status = {
  phase: "off" | "starting" | "scan" | "pending" | "online";
  url?: string; origin?: string; ids?: string[]; expires?: number; code?: string; error?: string;
};
export type MobileEvent = { type: "status"; status: Status } | { type: "request"; request: MobileRequest; id: string };

export function Mobile(props: MobileContext) {
  const latest = useRef(props);
  latest.current = props;
  const [status, setStatus] = useState<Status>({ phase: "off" });
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [origin, setOrigin] = useState("");
  const [fixed, setFixed] = useState(false);
  const [error, setError] = useState("");
  const [now, setNow] = useState(Date.now());
  const dialog = useRef<HTMLDialogElement>(null);
  const available = props.sessions.filter(s => !s.remote && !s.disconnected);
  const ids = selected.filter(id => available.some(s => s.id === id));
  const off = status.phase === "off";
  useEffect(() => window.xuloom?.onMobile?.(event => {
    if (event.type === "status") {
      setStatus(event.status);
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
    void window.xuloom.invoke("mobile." + method, params).catch(() => setError(t("连接失败，请检查域名和会话后重试。")));
  }
  const seconds = Math.max(0, Math.ceil(((status.expires || 0) - now) / 1000));
  return <>
    <button className="sidebar-action" onClick={() => {
      setSelected([props.activeId]); setOpen(true); setError("");
    }}>
      <Smartphone size={16}/>{t("手机远控")}
      {!off && <span className="mobile-live">{status.phase === "online" ? t("已连接") : t("配对中")}</span>}
    </button>
    {open && createPortal(<dialog className="mobile-link" ref={dialog} aria-label={t("手机远控")}
      onCancel={() => setOpen(false)}>
      <header><Smartphone size={19}/><strong>{t("手机远控")}</strong>
        <button className="icon-button" aria-label={t("关闭")} onClick={() => setOpen(false)}><X size={18}/></button>
      </header>
      {off ? <>
        <p>{t("选择可在手机上查看和操作的本地会话。电脑需保持运行。")}</p>
        <div className="mobile-list">
          {!available.length && <p>{t("请先在电脑上打开一个本地会话。")}</p>}
          {available.map(s => <label key={s.id}>
            <input type="checkbox" checked={ids.includes(s.id)} onChange={e =>
              setSelected(e.target.checked ? [...ids, s.id] : ids.filter(id => id !== s.id))}/>
            <span>{s.sideChat && !title(s).startsWith(t("侧聊")) && t("侧聊 · ")}{title(s)}</span>
            <small>{s.permissionMode === "full" ? t("完全访问") : t("按需审批")}</small>
          </label>)}
        </div>
        <label className="mobile-custom"><input type="checkbox" checked={fixed} onChange={e => setFixed(e.target.checked)}/>
          {t("使用自己的 HTTPS 域名")}</label>
        {fixed ? <>
          <input type="url" placeholder="https://mobile.example.com" value={origin} onChange={e => setOrigin(e.target.value)}/>
          <p>{t("请先将域名反向代理到 127.0.0.1:18371，并保留 Host 和 Origin。")}</p>
        </> : <p>{t("通过系统 OpenSSH 连接 localhost.run。免费地址会变化，服务商提供手机网页并终止 HTTPS，请仅在信任该服务时开启。")}</p>}
        <p className="mobile-warning">{t("手机可阅读近期消息并发起真实任务，沿用会话权限。完全访问可能直接执行命令。请勿分享二维码。")}</p>
      </> : <div className="mobile-center">
        {status.phase === "starting" && <p>{t("正在建立外网通道…")}</p>}
        {status.phase === "scan" && <>
          <QRCodeSVG value={status.url!} size={208} marginSize={4} level="M"/>
          <strong>{t("用手机相机扫码，在浏览器中打开")}</strong>
          <p>{t("二维码将在 {seconds} 秒后失效", { seconds })}</p>
        </>}
        {status.phase === "pending" && <>
          <p>{t("仅当手机也显示以下数字时，才允许连接。")}</p>
          <strong className="mobile-code">{status.code}</strong>
          <p>{t("确认剩余 {seconds} 秒", { seconds })}</p>
        </>}
        {status.phase === "online" && <>
          <strong>{t("手机已连接")}</strong>
          <p>{t("授权至 {time}，关闭此窗口可继续使用。", { time: new Date(status.expires!).toLocaleTimeString() })}</p>
        </>}
        <small>{status.origin}</small>
        {available.filter(s => status.ids?.includes(s.id)).map(s =>
          <small key={s.id}>{title(s)} · {s.permissionMode === "full" ? t("完全访问") : t("按需审批")}</small>)}
      </div>}
      {(status.error || error) && <p role="alert">{error || status.error}</p>}
      <footer>
        {off ? <button className="primary" disabled={!ids.length || (fixed && !origin.trim())}
          onClick={() => run("start", { ids, origin: fixed ? origin.trim().replace(/\/$/, "") : "" })}>{t("开启外网远控")}</button> :
          <button onClick={() => run("stop")}>{status.phase === "pending" ? t("拒绝并关闭") : t("关闭远控")}</button>}
        {status.phase === "pending" && <button className="primary" onClick={() => run("approve", { code: status.code })}>{t("确认连接")}</button>}
      </footer>
    </dialog>, document.body)}
  </>;
}
