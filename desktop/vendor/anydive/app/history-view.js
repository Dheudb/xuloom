async function showControlHistory(operation) {
  const zh = uiLanguage.startsWith("zh");
  const word = (cn, en) => (zh ? cn : en);
  const rows = $("historyRows");
  const add = (parent, tag, value = "", cls = "") => {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = value;
    parent.append(el);
    return el;
  };
  const names = {
    done: ["已结束", "Finished"],
    request: ["发给视觉模型", "Vision request"],
    running: ["运行中", "Running"],
    answer: ["回复", "Reply"],
    failed: ["失败", "Failed"],
    preview: ["预览", "Preview"],
    interrupted: ["中断", "Interrupted"],
    paused: ["已暂停", "Paused"],
    retry: ["重试", "Retry"],
    executed: ["已执行", "Executed"],
    replan: ["重新规划", "Replan"],
    rejected: ["未通过", "Rejected"],
    unverified: ["待核实", "Unverified"],
    queued: ["等待空闲", "Queued"],
    preempted: ["已让位给前台", "Yielded to foreground"],
    cancelled: ["已取消", "Cancelled"],
    timeout: ["超时", "Timed out"],
    invalid: ["结果未通过校验", "Invalid result"],
    success: ["成功", "Succeeded"],
  };
  const state = (s) => (names[s] ? word(...names[s]) : s);
  const elapsed = (ms) =>
    ms < 1000 ? ms + " ms" : (ms / 1000).toFixed(1) + " s";
  const stamp = (time) =>
    new Date(time).toLocaleTimeString(zh ? "zh-CN" : "en-GB", {
      hour12: false,
    });
  const join = (fields) => fields.filter(Boolean).join(" · ");
  const toggle = $("recordToggle"),
    clear = $("clearHistory");
  const panel = $("cachePanel"),
    notice = $("cacheNotice"),
    remove = $("deleteRecords"),
    confirm = $("confirmClear");
  panel.hidden = notice.hidden = true;
  try {
    toggle.disabled = clear.disabled = true;
    const data = await anydive.invoke("history", operation);
    if (page !== "History") return;
    const memory = data.memory;
    if (memory) {
      const panel = $("memoryPanel"),
        minutes = $("memoryMinutes"),
        summary = $("memorySummary"),
        restore = $("memoryRestore");
      panel.hidden = false;
      panel.ontoggle = () => resizeBar();
      $("memoryLabel").textContent = word("对话记忆", "Conversation memory");
      $("memoryCount").textContent =
        (memory.count ?? 0) + "/30 · " + memory.minutes + word(" 分钟", " min");
      $("minutesLabel").textContent = word(
        "空闲保留时间",
        "Remember while idle",
      );
      $("summaryLabel").textContent = word(
        "智能记忆与摘要",
        "Working memory & summaries",
      );
      $("restoreLabel").textContent = word(
        "重启后恢复最近会话",
        "Restore recent chat on restart",
      );
      minutes.value = String(memory.minutes);
      summary.checked = memory.summarize;
      restore.checked = memory.restore;
      minutes.disabled = summary.disabled = false;
      restore.disabled = !data.enabled || !data.durable;
      $("memoryInfo").textContent = join([
        word(
          "空闲 90 秒后断开连接。看屏任务可携带最近 10 张历史截图，客户端上下文目标为 256K，实际受模型限制。开启智能记忆后，当前模型还会在任务中单独读取截图，回答后整理脱敏文本。截图可能包含隐私，多图和后台请求会增加用量。",
          "Idle connections close after 90 seconds. Vision tasks can include up to 10 past screens within a 256K client target, subject to model limits. Working memory sends separate screenshots to this model during tasks and redacted text after replies. Screens may contain private information. Images and extra requests increase usage.",
        ),
        word(
          "恢复仅使用本机加密快照，不自动操作。",
          "Restore uses an encrypted local snapshot. Actions never run on startup.",
        ),
        restore.disabled &&
          word(
            "恢复需要启用本机加密记录。",
            "Restore requires encrypted history.",
          ),
        memory.unavailable &&
          word(
            "会话存储不可用，仅使用内存。",
            "Storage unavailable. Using memory only.",
          ),
        memory.referenceCalls > 0 &&
          word("指代整理 ", "Reference updates ") + memory.referenceCalls,
        memory.tokens > 0 &&
          word("记忆用量 ", "Memory usage ") +
            (memory.estimatedTokens ? "≈" : "") +
            memory.tokens +
            " tokens",
      ]);
      minutes.onchange =
        summary.onchange =
        restore.onchange =
          () => {
            minutes.disabled = summary.disabled = restore.disabled = true;
            showControlHistory({
              memory: {
                minutes: Number(minutes.value),
                summarize: summary.checked,
                restore: restore.checked,
              },
            });
          };
    }
    $("historyTitle").textContent =
      word("控制记录", "Pilot history") + "  " + data.rows.length;
    $("historyNote").textContent = join([
      data.durable
        ? word(
            "本机加密保存最近 50 条",
            "Last 50 tasks encrypted on this device",
          )
        : word("仅本次运行可见", "In memory only"),
      word(
        "含指令、动作和回复，不存音频或截图",
        "Includes instructions, actions and replies. No audio or screenshots.",
      ),
    ]);
    toggle.disabled = false;
    clear.disabled = false;
    if (operation === "cache" || operation === "clear") {
      prefs.performance = [];
      $("pilotStats").textContent = tr(
        "Complete a vision task to see statistics.",
      );
      notice.textContent =
        operation === "clear"
          ? word(
              "已清空会话缓存和本机控制记录",
              "Session cache and saved records cleared.",
            )
          : word(
              "已清空会话缓存，保留本机控制记录",
              "Session cache cleared. Saved records kept.",
            );
      notice.hidden = false;
    }
    toggle.textContent = data.enabled
      ? word("暂停记录", "Pause logging")
      : word("恢复记录", "Resume logging");
    toggle.onclick = () => showControlHistory(!data.enabled);
    clear.textContent = word("清空记忆与缓存", "Clear memory & cache");
    clear.setAttribute("aria-controls", "cachePanel");
    clear.setAttribute("aria-expanded", "false");
    const hide = () => {
      panel.hidden = true;
      clear.setAttribute("aria-expanded", "false");
      clear.focus();
    };
    clear.onclick = () => {
      if (!panel.hidden) return hide();
      notice.hidden = true;
      $("cacheTitle").textContent = word("重置会话", "Reset session");
      $("cacheInfo").textContent = word(
        "清除对话上下文、操作进度和用量统计。模型设置和密钥会保留。",
        "Clear context, task progress and usage statistics. Keep model settings and keys.",
      );
      remove.checked = false;
      $("deleteLabel").textContent = word(
        "同时永久删除本机控制记录",
        "Also permanently delete saved records",
      );
      $("cancelClear").textContent = word("取消", "Cancel");
      $("cancelClear").onclick = hide;
      remove.onchange = () => {
        confirm.textContent = remove.checked
          ? word("清空并删除记录", "Clear and delete records")
          : word("清空缓存", "Clear cache");
        confirm.classList.toggle("danger", remove.checked);
      };
      remove.onchange();
      confirm.onclick = () =>
        showControlHistory(remove.checked ? "clear" : "cache");
      panel.hidden = false;
      clear.setAttribute("aria-expanded", "true");
      $("cancelClear").focus();
    };
    rows.replaceChildren();
    if (!data.rows.length)
      add(
        rows,
        "p",
        data.enabled
          ? word(
              "使用 Pilot 后，在这里查看每一步。",
              "Your next Pilot task will appear here.",
            )
          : word("记录已暂停", "Logging paused"),
        "historyEmpty",
      );
    for (const row of data.rows) {
      const box = add(rows, "details"),
        title = add(box, "summary");
      const tokens = row.events.reduce(
        (n, e) => n + e.tokens,
        row.memory?.visual?.tokens ?? 0,
      );
      const inklingTurns = row.events.filter((e) => e.inklingMode || e.timing);
      const cacheCounts = inklingTurns.filter(
        (e) => e.cachedTokens != null && e.inputTokens != null,
      );
      const reads = cacheCounts.reduce((sum, e) => sum + e.cachedTokens, 0);
      const input = cacheCounts.reduce((sum, e) => sum + e.inputTokens, 0);
      const reported = inklingTurns.filter((e) => e.reasoningTokens != null);
      const reasoning = reported.reduce((sum, e) => sum + e.reasoningTokens, 0);
      const partial = row.truncated || reported.length < inklingTurns.length;
      const count = row.events.reduce((n, e) => n + (e.completed || 0), 0);
      const when = new Date(row.time);
      const time =
        when.getMonth() + 1 + "/" + when.getDate() + " " + stamp(row.time);
      const head = add(
        title,
        "div",
        join([
          time,
          row.source === "voice" ? word("语音", "Voice") : word("文字", "Text"),
        ]),
        "historyMeta",
      );
      add(head, "b", state(row.state), row.state);
      add(
        title,
        "strong",
        row.input || word("未收到有效转写", "No transcript"),
      );
      add(
        title,
        "div",
        join([
          row.model,
          row.elapsed != null && elapsed(row.elapsed),
          row.events.some((e) => (e.inklingMode || e.timing) && !e.tokens) &&
            word("部分用量未知", "Partial usage"),
          count ? count + word(" 步", count === 1 ? " step" : " steps") : "",
          tokens
            ? (row.memory?.visual?.estimated ||
              row.events.some((e) => e.estimated)
                ? "≈"
                : "") +
              tokens +
              " tokens"
            : "",
          input > 0 &&
            word("已报告缓存命中 ", "Reported cache hits ") +
              Math.round((100 * reads) / input) +
              "%",
          reported.length > 0 &&
            (partial
              ? word("已知推理 ", "Reported reasoning ")
              : word("其中推理 ", "Of which reasoning ")) + reasoning,
        ]),
        "historyMeta",
      );
      const body = add(box, "div", "", "historyBody");
      if (
        row.resumable &&
        data.enabled &&
        ["paused", "failed", "interrupted", "unverified", "rejected"].includes(
          row.state,
        )
      )
        add(
          body,
          "p",
          word(
            "用相同的视觉模型，在控制模式输入“恢复上次任务”。将重新看屏，不会自动重放动作。",
            "In Control with the same vision connection, type “resume last task”. Pilot checks a fresh screen without replaying old actions.",
          ),
        );
      if (row.input.length > 26) add(body, "p", row.input);
      if (row.voiceModel) add(body, "small", row.voiceModel);
      if (row.voice) {
        const v = row.voice;
        add(
          body,
          "div",
          join([
            v.segments +
              word(" 段", v.segments === 1 ? " segment" : " segments"),
            word("首字 ", "First caption ") + elapsed(v.caption),
            word("语音总计 ", "Speech ") + elapsed(v.total),
            v.reconnects && word("重连 ", "Reconnects ") + v.reconnects,
          ]),
        );
        for (const r of v.retries)
          add(
            body,
            "p",
            "#" + r.part + " · " + state("retry") + " · " + tr(r.reason),
          );
      }
      if (row.memory) {
        const { context, references, summary, visual } = row.memory;
        if (context)
          add(
            body,
            "div",
            join([
              word("本轮注入指代 ", "References sent ") + context.references,
              word("注入摘要 ", "Notes sent ") + context.notes,
            ]),
          );
        for (const [label, job] of [
          [word("后台视觉记忆", "Visual memory"), visual],
          [word("后台指代整理", "Reference update"), references],
          [word("旧对话摘要", "Earlier summary"), summary],
        ]) {
          if (!job) continue;
          add(
            body,
            "div",
            join([
              label,
              state(job.status),
              job.elapsed != null && elapsed(job.elapsed),
              job.count != null && word("保留 ", "Kept ") + job.count,
              job.tokens && (job.estimated ? "≈" : "") + job.tokens + " tokens",
            ]),
          );
        }
      }
      if (row.truncated)
        add(body, "p", word("仅显示最后 80 条事件", "Last 80 events shown"));
      for (const e of row.events) {
        const part = add(body, "div", "", "historyEvent");
        add(
          part,
          "b",
          join([
            stamp(e.time),
            e.frame != null && "#" + e.frame,
            state(e.state),
            e.requested != null &&
              (e.state === "executed" ? "" : word("执行 ", "Executed ")) +
                e.completed +
                "/" +
                e.requested,
            e.elapsed != null && elapsed(e.elapsed),
            e.inklingMode === "fallback" &&
              word("非流式重试", "Non-streaming retry"),
            e.tokens && (e.estimated ? "≈" : "") + e.tokens + " tokens",
            (e.inklingMode || e.timing) &&
              !e.tokens &&
              word("用量未知", "Usage unavailable"),
            e.inputTokens != null && word("输入 ", "In ") + e.inputTokens,
            e.outputTokens != null && word("输出 ", "Out ") + e.outputTokens,
            e.cachedTokens != null &&
              word("缓存读取 ", "Cache read ") + e.cachedTokens,
            e.writtenTokens != null &&
              word("缓存写入 ", "Cache write ") + e.writtenTokens,
            (e.inklingMode || e.timing) &&
              (e.reasoningTokens != null
                ? word("其中推理 ", "Of which reasoning ") + e.reasoningTokens
                : word("推理用量未知", "Reasoning unavailable")),
          ]),
          e.state,
        );
        if (e.timing) {
          const t = e.timing;
          const duration = (key, cn, en) =>
            t[key] != null && word(cn, en) + " " + elapsed(t[key]);
          const chain = {
            delta: word("增量续接", "Delta"),
            checkpoint: word("完整上下文", "Checkpoint"),
            periodic: word("定期重建", "Periodic rebuild"),
            changed: word("上下文变化", "Context changed"),
            expired: word("续接失效", "Chain expired"),
            http: word("HTTP 重建", "HTTP rebuild"),
          };
          const lines = [
            [
              t.revision && "v" + t.revision,
              t.round && word("轮次 ", "Round ") + t.round,
              t.attempt && word("尝试 ", "Attempt ") + t.attempt,
              t.transport,
              chain[t.chain],
              t.attempts > 1 &&
                word("传输次数 ", "Transmissions ") + t.attempts,
              t.bytes && Math.ceil(t.bytes / 1024) + " KiB",
              duration("retryMs", "退避", "Backoff"),
            ],
            [
              duration("capture", "取帧", "Capture"),
              duration("encode", "含编码", "incl. encoding"),
              duration("settle", "含转场", "incl. settling"),
              duration("firstPacket", "首包", "First packet"),
              duration("firstCommand", "首条命令", "First command"),
              duration("modelMs", "模型往返", "Model"),
              duration("execution", "执行", "Execution"),
              duration("overlap", "并行重叠", "Overlap"),
            ],
            [
              duration("firstInput", "首个输入", "First input"),
              duration("firstEffect", "首个非移动输入", "First non-move"),
              duration("keyAgeMs", "距键盘事件", "Keyboard event age"),
              duration("sinceAutoKeyMs", "距自动按键", "Since automated key"),
              t.dispatch === "unknown" &&
                word("输入效果未知", "Effect uncertain"),
              t.dispatch === "sent" &&
                word("动作已下发，效果待核实", "Dispatched, effect unverified"),
            ],
            [
              t.afterFrame && word("对比帧 #", "Compared to #") + t.afterFrame,
              t.pastImages > 0 &&
                word("历史截图 ", "Past screens ") + t.pastImages,
              t.visualFacts > 0 &&
                word("视觉记忆条数 ", "Visual facts ") + t.visualFacts,
              t.changeScore != null &&
                word("灰度差 ", "Difference ") + t.changeScore,
              t.screenChanged != null &&
                (t.screenChanged
                  ? word("画面变化", "Screen changed")
                  : word("变化较小", "Little change")),
              t.repeatedCycles &&
                word("重复操作序列 ×", "Repeated sequences ×") +
                  t.repeatedCycles,
              t.stalledScrolls &&
                word("滚动后画面未变化 ×", "Scroll without visible change ×") +
                  t.stalledScrolls,
              t.similarClicks &&
                word("相近点击 ×", "Nearby clicks ×") + t.similarClicks,
              t.overlappingCrops &&
                word("重叠放大 ×", "Overlapping crops ×") + t.overlappingCrops,
            ],
          ];
          for (const line of lines.map(join))
            if (line) add(part, "div", line, "historyMeta");
        }
        if (e.commands) add(part, "pre", e.commands);
        if (e.partial)
          add(
            part,
            "p",
            word("已输入字符数 ", "Characters entered ") + e.partial,
          );
        if (e.discarded)
          add(part, "p", word("已丢弃 ", "Discarded ") + e.discarded);
        if (e.detail)
          add(
            part,
            "p",
            join([e.line && word("行 ", "Line ") + e.line, e.detail]),
          );
        if (e.answer && e.answer !== row.result) add(part, "p", e.answer);
      }
      if (row.result) add(body, "p", row.result, "historyResult");
    }
  } catch {
    rows.replaceChildren();
    add(
      rows,
      "p",
      word(
        "无法读取或修改记录，请重新打开设置。",
        "Could not access history. Reopen settings.",
      ),
    );
  }
  resizeBar();
}
