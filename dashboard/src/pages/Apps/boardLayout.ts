import type { BoardItem } from "../../api/modules/boards";

/** Grid geometry shared by the board canvas and its tests. */
export const BOARD_GRID_COLS = 12;
/** Smallest cell allowed by dragging, resizing and keyboard nudging. */
export const BOARD_MIN_ITEM_W = 2;
export const BOARD_MIN_ITEM_H = 2;
export const BOARD_MARGIN_Y = 12;
export const BOARD_MIN_ROW_HEIGHT = 48;
/** Row height before the canvas has been measured (also the jsdom default). */
export const BOARD_FALLBACK_ROW_HEIGHT = 64;

/**
 * Pixel height of one grid row so `rowCount` rows (plus the gaps between
 * them) fill `fillHeight` exactly — the board leaves no blank strip at the
 * bottom. Very dense boards clamp to a readable minimum and scroll instead.
 */
export function fitBoardRowHeight(
  fillHeight: number,
  rowCount: number,
): number {
  if (fillHeight <= 0) return BOARD_FALLBACK_ROW_HEIGHT;
  const rows = Math.max(1, rowCount);
  // Whole pixels, floored: an exact fractional fit makes the grid as tall as
  // the scrollport, so the native scrollbar appears, shaves the measured
  // height, the grid shrinks until the bar disappears, and the ResizeObserver
  // loop repeats every frame (the board visibly twitches). Floored rows keep
  // the content strictly inside the port, so the bar never toggles.
  return Math.max(
    BOARD_MIN_ROW_HEIGHT,
    Math.floor((fillHeight - (rows - 1) * BOARD_MARGIN_Y) / rows),
  );
}

/** Quick size choices offered per cell. Labels live in the dashboard locale. */
export interface BoardSizePreset {
  key: string;
  w: number;
  h: number;
}

export const BOARD_SIZE_PRESETS: readonly BoardSizePreset[] = [
  { key: "small", w: 3, h: 2 },
  { key: "medium", w: 4, h: 3 },
  { key: "large", w: 6, h: 4 },
  { key: "wide", w: 12, h: 3 },
  { key: "tall", w: 3, h: 6 },
];

function overlaps(left: BoardItem, right: BoardItem): boolean {
  return (
    left.x < right.x + right.w &&
    left.x + left.w > right.x &&
    left.y < right.y + right.h &&
    left.y + left.h > right.y
  );
}

function sortByPosition(items: BoardItem[]): BoardItem[] {
  return [...items].sort(
    (left, right) =>
      left.y - right.y ||
      left.x - right.x ||
      left.app_id.localeCompare(right.app_id),
  );
}

/**
 * Resize one cell to a preset in place. Cells may overlap, so a larger
 * rectangle is allowed to cover its neighbours instead of being pushed down;
 * {@link raiseBoardItem} then brings the resized cell to the front.
 */
export function placeBoardItem(
  items: BoardItem[],
  appId: string,
  w: number,
  h: number,
): BoardItem[] {
  const target = items.find((item) => item.app_id === appId);
  if (!target) return items;
  const nextW = Math.min(BOARD_GRID_COLS, Math.max(1, Math.round(w)));
  const nextH = Math.min(BOARD_GRID_COLS, Math.max(1, Math.round(h)));
  const x = Math.max(0, Math.min(target.x, BOARD_GRID_COLS - nextW));
  return items.map((item) =>
    item.app_id === appId ? { ...item, x, w: nextW, h: nextH } : item,
  );
}

/**
 * Bring one cell to the front when it overlaps a neighbour. Boards allow
 * overlap, so the stacking order is part of the layout: the raised cell gets
 * a z above every sibling. A cell that sits alone is left untouched, so a
 * plain click does not rewrite the board.
 */
export function raiseBoardItem(
  items: BoardItem[],
  appId: string | null | undefined,
): BoardItem[] {
  if (!appId) return items;
  const target = items.find((item) => item.app_id === appId);
  if (!target) return items;
  const covered = items.some(
    (other) => other.app_id !== appId && overlaps(target, other),
  );
  if (!covered) return items;
  const top = items.reduce((max, item) => Math.max(max, item.z ?? 0), 0);
  return items.map((item) =>
    item.app_id === appId ? { ...item, z: top + 1 } : item,
  );
}

/** Bottom-to-top paint order: z first, then the layout's own cell order. */
function stackOrder(items: BoardItem[]): BoardItem[] {
  const indexById = new Map(items.map((item, index) => [item.app_id, index]));
  return [...items].sort(
    (left, right) =>
      (left.z ?? 0) - (right.z ?? 0) ||
      (indexById.get(left.app_id) ?? 0) - (indexById.get(right.app_id) ?? 0),
  );
}

/** Layer position per cell (0 = bottom), used to enable the layer menu. */
export function boardLayerPositions(items: BoardItem[]): Map<string, number> {
  return new Map(
    stackOrder(items).map((item, position) => [item.app_id, position]),
  );
}

/**
 * Move one cell a single layer up (+1) or down (-1). The cell swaps places
 * with its immediate neighbour in the stacking order. The result normalizes
 * every cell to an explicit z (0 = bottom) so the new order survives a save
 * even when the old layout mixed explicit and implicit layers.
 */
export function moveBoardItemLayer(
  items: BoardItem[],
  appId: string,
  direction: 1 | -1,
): BoardItem[] {
  const ordered = stackOrder(items);
  const index = ordered.findIndex((item) => item.app_id === appId);
  const nextIndex = index + direction;
  if (index < 0 || nextIndex < 0 || nextIndex >= ordered.length) return items;
  [ordered[index], ordered[nextIndex]] = [ordered[nextIndex], ordered[index]];
  const nextZ = new Map(
    ordered.map((item, position) => [item.app_id, position] as const),
  );
  return items.map((item) => ({ ...item, z: nextZ.get(item.app_id) ?? 0 }));
}

function clampSize(item: BoardItem): BoardItem {
  return {
    ...item,
    w: Math.min(BOARD_GRID_COLS, Math.max(1, item.w)),
    h: Math.min(BOARD_GRID_COLS, Math.max(1, item.h)),
  };
}

/** Add a new cell at the first free slot instead of the very bottom. */
export function addBoardItem(
  items: BoardItem[],
  appId: string,
  w = 4,
  h = 4,
): BoardItem[] {
  if (items.some((item) => item.app_id === appId)) return items;
  const nextW = Math.min(BOARD_GRID_COLS, Math.max(1, w));
  const nextH = Math.min(BOARD_GRID_COLS, Math.max(1, h));
  const spot = firstFreeSpot(items, nextW, nextH);
  return [...items, { app_id: appId, ...spot, w: nextW, h: nextH }];
}

/** First free rectangle scanning top-to-bottom, then left-to-right. */
function firstFreeSpot(
  placed: BoardItem[],
  w: number,
  h: number,
): { x: number; y: number } {
  const maxY = placed.reduce((max, item) => Math.max(max, item.y + item.h), 0);
  for (let y = 0; y <= maxY; y += 1) {
    for (let x = 0; x <= BOARD_GRID_COLS - w; x += 1) {
      const candidate = { app_id: "", x, y, w, h };
      if (!placed.some((other) => overlaps(candidate, other))) {
        return { x, y };
      }
    }
  }
  return { x: 0, y: maxY };
}

/**
 * Pack every cell at its chosen size. Locked cells are anchors; unlocked
 * cells are placed largest-first into the first free rectangle, so a user's
 * small/large mix survives the arrange instead of being flattened to a
 * uniform grid. The result is undoable from the toolbar.
 */
export function autoArrangeBoardLayout(items: BoardItem[]): BoardItem[] {
  if (items.length === 0) return [];
  const placed = sortByPosition(
    items.filter((item) => item.locked).map(clampSize),
  );
  const unlocked = items
    .filter((item) => !item.locked)
    .map(clampSize)
    .sort(
      (left, right) =>
        right.w * right.h - left.w * left.h ||
        left.y - right.y ||
        left.x - right.x ||
        left.app_id.localeCompare(right.app_id),
    );
  for (const item of unlocked) {
    placed.push({ ...item, ...firstFreeSpot(placed, item.w, item.h) });
  }
  return sortByPosition(placed);
}

/** One keyboard nudge step; omitted fields stay unchanged. */
export interface BoardItemDelta {
  x?: number;
  y?: number;
  w?: number;
  h?: number;
}

/**
 * Apply one keyboard step to a cell, clamped to the 12-column grid. Locked
 * cells never move. Overlap is allowed, so nudging neither pushes neighbours
 * nor changes the stacking order — use the layer menu for that.
 */
export function nudgeBoardItem(
  items: BoardItem[],
  appId: string,
  delta: BoardItemDelta,
): BoardItem[] {
  const target = items.find((item) => item.app_id === appId);
  if (!target || target.locked) return items;
  // Legacy cells may be smaller than the current minimum; a shrink step must
  // never grow them just to hit the minimum.
  const minW = Math.min(BOARD_MIN_ITEM_W, target.w);
  const minH = Math.min(BOARD_MIN_ITEM_H, target.h);
  const w = Math.min(
    Math.max(minW, target.w + (delta.w ?? 0)),
    BOARD_GRID_COLS - target.x,
  );
  const h = Math.min(
    Math.max(minH, target.h + (delta.h ?? 0)),
    BOARD_GRID_COLS,
  );
  const x = Math.min(
    Math.max(0, target.x + (delta.x ?? 0)),
    BOARD_GRID_COLS - w,
  );
  const y = Math.max(0, target.y + (delta.y ?? 0));
  if (x === target.x && y === target.y && w === target.w && h === target.h) {
    return items;
  }
  return items.map((item) =>
    item.app_id === appId ? { ...item, x, y, w, h } : item,
  );
}
