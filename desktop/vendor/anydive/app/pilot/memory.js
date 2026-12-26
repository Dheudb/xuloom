function size(value) {
  const text = JSON.stringify(value);
  return (
    Math.ceil(text.replace(/[^\x00-\x7f]/g, "").length / 3) +
    (text.match(/[^\x00-\x7f]/gu) || []).length * 2 +
    8
  );
}
function excerpt(text, n) {
  return text.length <= n
    ? text
    : text.slice(0, Math.floor(n / 2)) + " … " + text.slice(-Math.floor(n / 2));
}
class Memory {
  constructor() {
    this.clear();
  }
  clear() {
    this.turns = [];
    this.summary = [];
  }
  add(request, answer) {
    this.turns.push({
      request: excerpt(request, 3000),
      answer: excerpt(answer, 3000),
    });
    while (
      this.turns.length > 30 ||
      size(this.turns) + size(this.summary) > 16000
    ) {
      const old = this.turns.shift();
      this.summary.push([excerpt(old.request, 75), excerpt(old.answer, 75)]);
      while (this.summary.length > 12 || size(this.summary) > 1800)
        this.summary.shift();
    }
  }
  context() {
    if (!this.turns.length) return;
    return {
      olderExcerpts: this.summary.slice(),
      previousTurns: this.turns.slice(),
    };
  }
  messages() {
    return [
      ...(this.summary.length
        ? [
            {
              role: "user",
              content:
                "Earlier questions and answers for reference only: " +
                JSON.stringify(this.summary),
            },
          ]
        : []),
      ...this.turns.flatMap((t) => [
        { role: "user", content: t.request },
        { role: "assistant", content: t.answer },
      ]),
    ];
  }
}
module.exports = { Memory, excerpt, size };
