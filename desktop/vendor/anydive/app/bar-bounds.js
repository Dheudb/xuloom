const compact = { width: 360, height: 62 };

class BarBounds {
  place(area, current, height, settings = false, mode) {
    const width = Math.min(
      area.width,
      settings
        ? 480
        : mode === "composer"
          ? 720
          : mode === "activity"
            ? 466
            : mode === "replies"
              ? compact.width + 118
              : mode === "mac"
                ? compact.width + 38
                : compact.width,
    );
    height = Math.min(
      area.height,
      670,
      Math.max(compact.height, Math.ceil(height)),
    );
    if (!current) {
      this.center = area.x + area.width / 2;
      this.top = area.y + 12;
    } else if (current.x !== this.last?.x || current.y !== this.last?.y) {
      this.center = current.x + current.width / 2;
      this.top = current.y;
    }
    const x = Math.max(
      area.x,
      Math.min(
        Math.round(this.center - width / 2),
        area.x + area.width - width,
      ),
    );
    const y = Math.max(
      area.y,
      Math.min(this.top, area.y + area.height - height),
    );
    this.last = { x, y, width, height };
    return this.last;
  }
}
module.exports = { compact, BarBounds };
