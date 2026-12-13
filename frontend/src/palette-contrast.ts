function luminance(color: string) {
  function linear(start: number) {
    const c = parseInt(color.slice(start, start + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  }
  return linear(1) * 0.2126 + linear(3) * 0.7152 + linear(5) * 0.0722;
}

export function contrast(fg: string, bg: string) {
  const a = luminance(fg),
    b = luminance(bg);
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}
