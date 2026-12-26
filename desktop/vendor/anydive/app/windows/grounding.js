function assistedModel(model) {
  return /(?:^|[/:])(?:deepseek(?:[-_.]|$)|kimi(?:[-_.\d]|$)|dsv4)/i.test(
    model,
  );
}
module.exports = { assistedModel };
