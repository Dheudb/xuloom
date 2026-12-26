const traceView = (() => {
  const panel = $("trace"),
    live = $("traceLive"),
    list = $("traceRows");
  let turns = 0,
    total = 0;
  function clear() {
    panel.hidden = true;
    panel.open = false;
    live.hidden = true;
    live.textContent = "";
    list.replaceChildren();
    $("traceSummary").textContent = "";
    turns = total = 0;
  }
  function add(row) {
    const previous = list.lastElementChild;
    const update = previous?.dataset.frame === String(row.frame);
    if (update) total -= Number(previous.dataset.completed);
    else turns++;
    total += row.completed;
    const entry = document.createElement("article");
    entry.dataset.frame = row.frame;
    entry.dataset.completed = row.completed;
    entry.dataset.state = row.state;
    const append = (tag, text) => {
      const el = document.createElement(tag);
      el.textContent = text;
      entry.append(el);
      return el;
    };
    const state = tr(
      {
        answer: "Answer",
        rejected: "Rejected",
        retry: "Rejected · Retrying",
        replan: "Replanning",
        interrupted: "Interrupted",
        failed: "Failed",
        running: "Running",
        executed: "Executed",
      }[row.state],
    );
    const counts = row.requested
      ? " " + row.completed + "/" + row.requested
      : "";
    append(
      "strong",
      ["#" + turns, state + counts, row.elapsed + " ms", row.model].join(
        "  ·  ",
      ),
    );
    function lines(value, offset = 0) {
      const code = append("pre", "");
      // Even malformed output is untrusted text. Never render it as HTML.
      for (const [index, text] of value.split(/\r?\n/, 17).entries()) {
        const line = document.createElement("span");
        line.dataset.number = offset + index + 1;
        if (offset + index + 1 === row.line) line.classList.add("invalid");
        line.textContent = text || " ";
        code.append(line);
      }
      if (value.split("\n", 18).length > 17) append("p", "…");
      return code;
    }
    if (row.commands) lines(row.commands);
    if (row.discarded) {
      append("p", tr("Skipped after the screen check"));
      lines(row.discarded, row.commands.split("\n").length).classList.add(
        "skipped",
      );
    }
    if (row.answer) append("div", row.answer).dir = "auto";
    if (row.partial)
      append("p", tr("{count} characters typed", { count: row.partial }));
    if (row.detail)
      append(
        "p",
        (row.line ? tr("Line {line}", { line: row.line }) + " · " : "") +
          tr(row.detail) +
          (row.win32Error ? " (Win32 " + row.win32Error + ")" : ""),
      );
    if (update) previous.replaceWith(entry);
    else list.append(entry);
    if (list.childElementCount > 32) list.firstElementChild.remove();
    const summary = [
      tr(turns === 1 ? "1 turn" : "{count} turns", { count: turns }),
      tr(total === 1 ? "1 action" : "{count} actions", { count: total }),
    ].join(" · ");
    $("traceSummary").textContent =
      turns > 32 ? summary + " · " + tr("Last 32 shown") : summary;
    // Keep the activity strip passive. Clicking to expand while running
    // would transfer focus and interrupt the task.
    live.hidden = !["running", "executed", "retry", "replan"].includes(
      row.state,
    );
    if (!live.hidden) {
      live.textContent =
        row.state === "retry" || row.state === "replan"
          ? [summary, state].join(" · ")
          : [
              summary,
              row.commands
                .split("\n")
                .map((line) => line.trim().split(" ")[0])
                .join(" → "),
            ].join(" · ");
    }
    panel.hidden = false;
  }
  panel.ontoggle = () => {
    if (panel.open) list.scrollTop = list.scrollHeight;
  };
  return { add, clear };
})();
