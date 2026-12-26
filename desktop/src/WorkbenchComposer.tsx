import { useRef, type RefObject } from "react";
import {
  ArrowUp,
  CornerUpRight,
  Box,
  Check,
  ChevronRight,
  Lightbulb,
  LoaderCircle,
  Play,
  ShieldCheck,
  Square,
  Target,
  X,
} from "lucide-react";
import type { Attachment, ModelConfig, PermissionMode, SessionView } from "./types";
import Attachments from "./Attachments";
import ComposerMenu from "./ComposerMenu";
import GoalStrip from "./GoalStrip";
import CommandActivity from "./CommandActivity";
import { ReasoningControls } from "./ReasoningControls";
import SkillInput from "./SkillInput";
import { CORE } from "./edition";
import ModelPicker from "./ModelPicker";
import AnyDiveControl from "./AnyDiveControl";
import VoiceControl, { type VoiceController } from "./VoiceControl";
import { t, tServer, tx } from "./i18n";

interface WorkbenchComposerProps {
  active?: SessionView;
  activeId: string;
  selectedModel?: ModelConfig;
  paused: boolean;
  resumeAvailable: boolean;
  opening: boolean;
  importing: boolean;
  importRemote: boolean;
  cancelRemoteImport: () => void;
  modelChanging: boolean;
  permissionChanging: boolean;
  collaborationChanging: boolean;
  steeringSending: boolean;
  runningWorkers: number;
  runningCommands: number;
  enabledSkillsCount: number;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  fileInputRef: RefObject<HTMLInputElement | null>;
  invoke: (method: string, params?: Record<string, unknown>) => Promise<any>;
  update: (patch: Partial<SessionView>, id?: string) => void;
  onError: (error: unknown) => void;
  openSettings: (tab?: string) => void;
  openActivityPanel: () => void;
  openAgentsPanel: () => void;
  openGoalDetails: () => void;
  importFiles: (files: File[]) => Promise<void>;
  openAttachment: (item: Attachment) => Promise<void>;
  composerAction: (name: string) => void;
  setPermissionMode: (mode: PermissionMode) => Promise<void>;
  setCollaborationMode: (mode: SessionView["collaborationMode"]) => Promise<void>;
  selectModel: (value: string) => Promise<void>;
  selectReasoning: (value: { thinking?: "default" | "enabled" | "disabled"; effort?: string }) => Promise<void>;
  appendInput: (takeover?: boolean, queued?: {id:string; text:string}) => Promise<boolean>;
  submitVoice: (text: string, requestId: string) => Promise<boolean>;
  send: () => Promise<void>;
  editLastPrompt: () => void;
}

export default function WorkbenchComposer({
  active,
  activeId,
  selectedModel,
  paused,
  resumeAvailable,
  opening,
  importing,
  importRemote,
  cancelRemoteImport,
  modelChanging,
  permissionChanging,
  collaborationChanging,
  steeringSending,
  runningWorkers,
  runningCommands,
  enabledSkillsCount,
  inputRef,
  fileInputRef,
  invoke,
  update,
  onError,
  openSettings,
  openActivityPanel,
  openAgentsPanel,
  openGoalDetails,
  importFiles,
  openAttachment,
  composerAction,
  setPermissionMode,
  setCollaborationMode,
  selectModel,
  selectReasoning,
  appendInput,
  submitVoice,
  send,
  editLastPrompt,
}: WorkbenchComposerProps) {
  const voice = useRef<VoiceController>(null);
  const cancelVoice = () => voice.current?.cancel();
  const append = async (takeover = false, queued?: {id:string; text:string}) => {
    cancelVoice();
    return appendInput(takeover, queued);
  };
  const sendText = async () => { cancelVoice(); await send(); };
  const stop = () => { cancelVoice(); void invoke("stop").catch(onError); };
  const canTakeOver = active?.busy && active.steering && !active.stopping && !active.controlledExecution &&
    !active.disconnected && !active.contextCompacting && active.goal?.status !== "active";
  const canAppend = !!(active?.busy && active.steering && !active.stopping && active.draft.trim());
  return (
    <div className="composer-area">
      {active && (active.disconnected || active.error && (!paused || active.error !== "任务已停止，已收到的内容保留。")) && (
        <div className="session-error" role="alert">
          {active.disconnected ? t("会话引擎已断开。请重新连接；已有结果保留，不会自动重放任务。") : tServer(active.error || "")}
          {active.disconnected && <button disabled={opening} onClick={() => void invoke("session.select", { id: active.id }).catch(onError)}>{t("重新连接")}</button>}
          {active.errorAction && (
            <button
              onClick={() => {
                if (active.errorAction === "settings") openSettings();
                else openActivityPanel();
              }}
            >
              {active.errorAction === "settings" ? t("检查模型设置") : t("查看活动")}
            </button>
          )}
          <button aria-label={t("清除会话提示")} onClick={() => update({ error: "" })}>
            <X size={13} />
          </button>
        </div>
      )}
      {active && runningWorkers > 0 && (
        <button className="worker-strip" onClick={openAgentsPanel}>
          <LoaderCircle size={13} className="spin" />
          {tx("{runningWorkers} 个子代理执行或排队中", { runningWorkers })}
          <ChevronRight size={13} />
        </button>
      )}
      {active && <CommandActivity commands={active.commands || {}} inspect={openActivityPanel} />}
      {!!runningCommands && !active?.busy && (
        <button className="worker-strip" onClick={stop}>
          <Square size={13} />
          {tx("{runningCommands} 个后台命令正在运行 · 停止所有后台任务", { runningCommands })}
        </button>
      )}
      {!!active?.pendingInputs?.length && (
        <div className="pending-inputs" aria-label={t("等待送达的补充要求")}>
          {active.pendingInputs.map((item) => (
            <div key={item.id}>
              <span>
                <small>{active.busy ? t("等待当前步骤结束后送达") : t("已保存，继续原任务后送达")}</small>
                {item.text}
              </span>
              {canTakeOver && !canAppend && item === active.pendingInputs?.at(-1) &&
                <button className="takeover-button" disabled={steeringSending} title={t("中断当前任务并立即处理待送达的指令")}
                  onClick={() => void append(true, item)}><CornerUpRight size={14} />{t("立即接管")}</button>}
              <button
                disabled={steeringSending || active.stopping}
                aria-label={t("取消补充要求")}
                title={t("取消尚未送达的消息")}
                onClick={() => void window.xuloom.invoke("prompt.withdraw", { session: active.id, requestId: item.id }).catch(onError)}
              >
                <X size={13} />
              </button>
            </div>
          ))}
        </div>
      )}
      {active?.goal && (
        <GoalStrip key={active.id} goal={active.goal} busy={active.busy} invoke={invoke} onError={onError} details={openGoalDetails} />
      )}
      {active?.controlledExecution && (
        <p className="fine-print" role="status">
          {t("此子代理由原主会话控制。可以查看历史和文件，或从消息创建独立分支；继续执行请返回主会话。")}
        </p>
      )}
      {active?.goalMode && (
        <details className="goal-limits">
          <summary>{t("可选运行上限 · 留空则持续运行")}</summary>
          <div>
            {(
              [
                ["seconds", t("累计执行秒数"), 604800],
                ["output_tokens", t("累计输出 tokens"), 10000000],
                ["rounds", t("最多执行轮数"), 10000],
              ] as const
            ).map(([key, label, max]) => (
              <label key={key}>
                {label}
                <input
                  aria-label={label}
                  type="number"
                  min={1}
                  max={max}
                  step={1}
                  disabled={active.busy}
                  value={active.goalLimits?.[key] ?? ""}
                  placeholder={t("不限")}
                  onChange={(e) => {
                    const limits = { ...active.goalLimits };
                    if (e.target.value === "") delete limits[key];
                    else limits[key] = Number(e.target.value);
                    update({ goalLimits: limits });
                  }}
                />
              </label>
            ))}
          </div>
          <p className="fine-print">{t("主任务、子代理及摘要共用输出预算；这是运行限制，不是供应商账单金额保证。")}</p>
        </details>
      )}
      <div
        className={"composer " + (!active ? "disabled" : "")}
        onInput={(event) => { if ((event.target as HTMLElement).tagName === "TEXTAREA") cancelVoice(); }}
        onPaste={(event) => {
          if (event.clipboardData.files.length) {
            event.preventDefault();
            void importFiles(Array.from(event.clipboardData.files));
          }
        }}
      >
        {active?.editingId && (
          <div className="editing-prompt">
            <span>{t("编辑上一条提示词 · 发送后重新执行，已修改的文件保留")}</span>
            <button
              aria-label={t("取消编辑提示词")}
              disabled={active.busy}
              onClick={() =>
                update({
                  editingId: undefined,
                  draft: active.draftBeforeEdit || "",
                  draftBeforeEdit: undefined,
                  attachments: active.attachmentsBeforeEdit || [],
                  attachmentsBeforeEdit: undefined,
                })
              }
            >
              <X size={13} />
            </button>
          </div>
        )}
        {active && (
          <Attachments
            items={active.attachments}
            open={openAttachment}
            remote={!!active.remote}
            disabled={importing || active.busy}
            remove={(id) => update({ attachments: active.attachments.filter((item) => item.id !== id) })}
          />
        )}
        {importing && (
          <div className="attachment-loading" role="status">
            <LoaderCircle size={13} className="spin" />
            {tx("正在添加附件…{value}", {
              value: importRemote && (
                <button className="text-button" onClick={cancelRemoteImport}>
                  {t("取消附件传输")}
                </button>
              ),
            })}
          </div>
        )}
        <div className={"composer-input " + (active?.selected.length ? "has-skills" : "")}>
          {active && active.selected.length > 0 && (
            <div className="selected-skills">
              {active.selected.map((name) => (
                <span className="selected-skill" key={name} title={t("已选择技能：{name} · 在输入开头按 Backspace 移除", { name })}>
                  <Box size={15} />
                  {name}
                </span>
              ))}
            </div>
          )}
          <SkillInput
            key={activeId}
            sessionId={activeId}
            draft={active?.draft || ""}
            selected={active?.selected || []}
            capabilities={active?.capabilities}
            placeholder={
              active?.controlledExecution
                ? t("子代理历史 · 请返回主会话继续执行")
                : active?.busy && active.steering && !active.stopping
                  ? canTakeOver ? t("Enter 追加指令，或选择立即接管…") : t("补充要求，将在当前步骤结束后送达…")
                  : undefined
            }
            allowSkills={!active?.busy}
            disabled={opening || !active || (active.busy && (!active.steering || active.stopping)) || !!active.controlledExecution}
            inputRef={inputRef}
            update={update}
            send={sendText}
            editPrevious={editLastPrompt}
          />
        </div>
        <div className="composer-toolbar">
          <div className="composer-options">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              hidden
              aria-label={t("选择附件文件")}
              onChange={(event) => {
                const files = Array.from(event.target.files || []);
                event.target.value = "";
                void importFiles(files);
              }}
            />
            <ComposerMenu
              sessionId={activeId}
              disabled={opening || importing || !active || active.busy || !!active.controlledExecution}
              plan={active?.mode === "plan"}
              action={composerAction}
            />
            <select
              className={"permission-picker " + (active?.permissionMode === "full" ? "full-access" : "")}
              aria-label={t("访问权限")}
              title={
                active?.permissionMode === "full"
                  ? t("默认自动执行；显式权限规则、Plan 限制和中断恢复确认仍然生效")
                  : t("文件修改、命令和需要审批的外部工具会请求批准")
              }
              disabled={opening || !active || permissionChanging || !!active.controlledExecution}
              value={active?.permissionMode || "ask"}
              onChange={(event) => void setPermissionMode(event.target.value as PermissionMode)}
            >
              <option value="ask">{t("请求批准")}</option>
              <option value="full">{t("完全访问")}</option>
            </select>
            {active?.mode === "plan" && (
              <button
                className="composer-mode-chip"
                aria-label={t("退出计划模式")}
                title={t("计划模式 · 点击退出")}
                onClick={() => update({ mode: "normal" })}
                disabled={active.busy}
              >
                <Lightbulb size={14} />
                {t("计划")}
                <X size={11} />
              </button>
            )}
            {active?.goalMode && (
              <button
                className="composer-goal-mode"
                aria-label={t("取消目标模式")}
                title={t("目标模式：输入目标并发送 · 点击取消")}
                disabled={active.busy}
                onClick={() => update({ goalMode: false })}
              >
                <Target size={15} className="goal-mode-icon" />
                <X size={15} className="goal-mode-remove" />
                <span>{t("目标")}</span>
              </button>
            )}
          </div>
          <div className="send-options">
            <select
              className="collaboration-picker"
              aria-label={t("协作档位")}
              title={
                CORE
                  ? t("Auto · 自动")
                  : t("Solo 单代理完成；Auto 按需委派；Ultra 主动并行探索、实现与验证。简单任务直接回答，不强凑子代理数量；与推理强度、权限和宿主限制独立。")
              }
              disabled={opening || !active || collaborationChanging || active.busy || !!runningWorkers || !!runningCommands || !!active.controlledExecution}
              value={active?.collaborationMode || "auto"}
              onChange={(event) => void setCollaborationMode(event.target.value as SessionView["collaborationMode"])}
            >
              <option value="solo">{t("Solo · 独立")}</option>
              <option value="auto">{t("Auto · 自动")}</option>
              {!CORE && <option value="ultra">{t("Ultra · 增强")}</option>}
            </select>
            {active?.controlledExecution ? (
              <span className="model-button">{active.controlledModel || t("子代理历史")}</span>
            ) : (
              <ModelPicker config={selectedModel} label={t("选择模型")}
                disabled={opening || modelChanging || !!active?.busy || !!runningWorkers || !!runningCommands}
                select={selectModel} openSettings={openSettings} />
            )}
            {!active?.controlledExecution && (
              <ReasoningControls
                profile={selectedModel?.modelReasoning?.[selectedModel.model]}
                disabled={opening || modelChanging || !!active?.busy || !!runningWorkers || !!runningCommands}
                change={(value) => void selectReasoning(value)}
              />
            )}
            {active?.loaded.length ? (
              <span className="loaded-indicator" title={active.loaded.join(", ")}>
                <Check size={12} />
                {active.loaded.length} Skills
              </span>
            ) : null}
            {!CORE && active && !active.remote && !active.sideChat && !active.controlledExecution && !active.disconnected &&
              navigator.platform.startsWith("Win") && <AnyDiveControl key={"pilot-" + active.id} session={active} update={update}
                disabled={opening || importing || modelChanging || permissionChanging || collaborationChanging} />}
            {!CORE && <VoiceControl key={activeId} active={active} controllerRef={voice} submit={submitVoice} onError={onError}
              disabled={opening || importing || modelChanging || permissionChanging || collaborationChanging || !!active?.disconnected ||
                !!active?.remote || !!active?.sideChat || !!active?.controlledExecution || !!active?.contextCompacting || !!active?.goalMode || !!active?.editingId} />}
            {canAppend && canTakeOver &&
              <button className="takeover-button" disabled={steeringSending} title={t("中断当前任务并立即处理新指令")}
                onClick={() => void append(true)}><CornerUpRight size={14} />{t("立即接管")}</button>}
            {canAppend && (
              <button
                className="send-button"
                aria-label={t("追加指令")}
                title={t("保存并在下一个安全边界送达")}
                disabled={steeringSending}
                onClick={() => void append()}
              >
                <ArrowUp size={19} />
              </button>
            )}
            {active?.busy ? !canAppend && (
              <button className="send-button stop" title={active.stopping ? t("停止清理尚未完成，可再次点击停止重试") : t("停止任务")} aria-label={t("停止任务")} onClick={stop}>
                <Square size={15} fill="currentColor" />
              </button>
            ) : (
              <button
                className={"send-button" + (resumeAvailable ? " resume" : "")}
                aria-label={resumeAvailable ? t("继续执行") : t("发送任务")}
                title={resumeAvailable ? t("继续原任务，不新增消息") : t("发送任务")}
                disabled={
                  opening ||
                  importing ||
                  modelChanging ||
                  permissionChanging ||
                  collaborationChanging ||
                  !!active?.disconnected ||
                  !!active?.controlledExecution ||
                  !!active?.contextCompacting ||
                  !!active?.attachments.some((item) => item.available === false) ||
                  (!resumeAvailable && !active?.draft.trim() && !active?.attachments.length)
                }
                onClick={() => void sendText()}
              >
                {resumeAvailable ? <Play size={16} fill="currentColor" /> : <ArrowUp size={19} />}
              </button>
            )}
          </div>
        </div>
      </div>
      <div className="composer-caption">
        <span>
          <ShieldCheck size={12} />
          {active?.executionMode === "workspace"
            ? t("系统隔离 · 工具进程仅可写工作目录，禁止网络")
            : active?.permissionMode === "full"
              ? t("宿主执行 · 完全访问：遵守显式权限规则")
              : t("宿主执行 · 请求批准：需要审批的工具会先确认")}
        </span>
        <span>
          <span className="capability-count">
            {tx("{length} Skills 可用 · {value} 代理角色", {
              length: enabledSkillsCount,
              value: active?.capabilities.agents.filter((agent) => agent.valid && !agent.shadowed).length || 0,
            })}
          </span>
          {canAppend && <button className="text-button" aria-label={t("停止任务")} onClick={stop}>
            <Square size={12} />{t("停止任务")}
          </button>}
          <span className="shortcut-hint">{t("Enter 发送 · Shift Enter 换行")}</span>
        </span>
      </div>
    </div>
  );
}
