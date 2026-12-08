const MARK_PATHS = Object.freeze([
  'M14 95 C19.94 80.14 16.05 44.13 24.21 23.69 A17 17 0 1 1 55.79 36.31 C47.63 56.75 19.94 80.14 14 95 Z',
  'M66 95 C71.94 80.14 68.05 44.13 76.21 23.69 A17 17 0 1 1 107.79 36.31 C99.63 56.75 71.94 80.14 66 95 Z',
]);

// Center the visible path bounds (14..109, 13..95), keeping the V1 shape and scale.
// The original canvas center (65, 60) placed the drawing slightly up and left.
export const MARK_VIEWBOX = '-3.5 -6 130 120';

export function brandMark(className = '') {
  const safeClass = String(className).replace(/[^A-Za-z0-9 _-]/g, '');
  const classAttr = safeClass ? ` class="${safeClass}"` : '';
  return `<svg${classAttr} xmlns="http://www.w3.org/2000/svg" viewBox="${MARK_VIEWBOX}" aria-hidden="true"><path fill="currentColor" d="${MARK_PATHS[0]}"/><path fill="currentColor" d="${MARK_PATHS[1]}"/></svg>`;
}
