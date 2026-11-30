import {
  ArrowUpRight,
  Bot,
  Folder,
  FolderOpen,
  Paperclip,
  Pencil,
  Puzzle,
  ShieldCheck,
  Workflow,
} from "lucide-react";
import type { SessionView } from "./types";
import { t } from "./i18n";

interface WorkbenchWelcomeProps {
  active?: SessionView;
  opening: boolean;
  openSession: () => void;
  setDraft: (prompt: string) => void;
}

export default function WorkbenchWelcome({ active, opening, openSession, setDraft }: WorkbenchWelcomeProps) {
  return (
    <div className="welcome">
      <div className="welcome-symbol">
        <Workflow size={32} />
      </div>
      <div className="eyebrow">YOUR LOCAL AGENT WORKSPACE</div>
      <h1>
        {active?.scope === "standalone"
          ? t("开始一个新会话。")
          : active
            ? t("今天想完成什么？")
            : t("从一个问题或任务开始。")}
      </h1>
      <p>
        {active?.scope === "standalone"
          ? t("直接开始对话；文件和命令任务使用此会话的专属工作目录。")
          : active
            ? t("描述你的任务，连接模型，让代理在这个项目里开始工作。")
            : t("连接模型即可开始；每个独立会话都有自己的工作目录，也可以打开项目资料。")}
      </p>
      {!active ? (
        <button className="primary open-project" disabled={opening} onClick={() => openSession()}>
          <FolderOpen size={17} />
          {opening ? t("正在打开…") : t("开始新会话")}
          <ArrowUpRight size={15} />
        </button>
      ) : (
        <>
          <div className="project-context">
            <Folder size={14} />
            <span title={active.project}>{active.project}</span>
          </div>
          <div className="starter-grid">
            {[
              {
                icon: Paperclip,
                title: t("阅读与总结资料"),
                text: t("提炼要点，保留来源和未读内容。"),
                prompt: t("请帮我总结资料，区分原文事实与推测，标明来源和无法读取的内容。先确认要处理的文件或链接。"),
              },
              {
                icon: Workflow,
                title: t("分析表格与数据"),
                text: t("核对数据口径，生成可复现结果。"),
                prompt: t("请帮我分析数据。先确认数据来源和分析问题，检查格式、字段及本机工具支持，保留原始数据，并验证关键计算。"),
              },
              {
                icon: Pencil,
                title: t("撰写或修改文档"),
                text: t("围绕读者、用途与已有材料写作。"),
                prompt: t("请帮我撰写或修改文档。先确认读者、用途、材料和输出格式；需要保存时明确产物位置，不编造事实和引用。"),
              },
            ].map(({ icon: Icon, title, text, prompt }) => (
              <button key={title} onClick={() => setDraft(prompt)}>
                <Icon size={19} />
                <strong>{title}</strong>
                <span>{text}</span>
                <ArrowUpRight size={14} />
              </button>
            ))}
          </div>
        </>
      )}
      {!active && (
        <div className="welcome-features">
          <span>
            <ShieldCheck size={14} />
            {t("项目保存在本地")}
          </span>
          <span>
            <Puzzle size={14} />
            {t("按需挂载 Skills")}
          </span>
          <span>
            <Bot size={14} />
            {t("独立子代理")}
          </span>
        </div>
      )}
    </div>
  );
}
