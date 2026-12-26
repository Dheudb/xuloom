function primarySource(sources, display) {
  return (
    sources.find((source) => source.display_id === String(display.id)) ??
    (sources.length === 1 && !sources[0].display_id ? sources[0] : null)
  );
}

async function screenFrame(capturer, display) {
  const { width, height } = display.bounds;
  const scale = Math.min(
    display.scaleFactor || 1,
    1440 / Math.max(width, height),
  );
  const thumbnailSize = {
    width: Math.max(1, Math.round(width * scale)),
    height: Math.max(1, Math.round(height * scale)),
  };
  const sources = await capturer.getSources({
    types: ["screen"],
    thumbnailSize,
  });
  const image = primarySource(sources, display)?.thumbnail;
  if (!image || image.isEmpty())
    throw Error("Could not capture the main display.");
  const jpeg = image.toJPEG(78);
  if (!jpeg.length) throw Error("Could not encode the screen image.");
  return "data:image/jpeg;base64," + jpeg.toString("base64");
}
module.exports = { screenFrame, primarySource };
