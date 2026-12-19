import { describe, expect, it } from "vitest";

import type { BoardItem } from "../../api/modules/boards";
import {
  addBoardItem,
  autoArrangeBoardLayout,
  BOARD_FALLBACK_ROW_HEIGHT,
  BOARD_MARGIN_Y,
  BOARD_MIN_ROW_HEIGHT,
  boardLayerPositions,
  fitBoardRowHeight,
  moveBoardItemLayer,
  nudgeBoardItem,
  placeBoardItem,
  raiseBoardItem,
} from "./boardLayout";

describe("fitBoardRowHeight", () => {
  it("stretches rows to fill the canvas exactly", () => {
    const height = fitBoardRowHeight(800, 4);
    expect(height * 4 + BOARD_MARGIN_Y * 3).toBeCloseTo(800);
    expect(height).toBeGreaterThan(BOARD_MIN_ROW_HEIGHT);
  });

  it("grows a sparse board instead of leaving a blank bottom", () => {
    expect(fitBoardRowHeight(900, 2)).toBe(444);
    expect(fitBoardRowHeight(900, 1)).toBe(900);
  });

  it("keeps a minimum row height, letting dense boards scroll", () => {
    expect(fitBoardRowHeight(120, 6)).toBe(BOARD_MIN_ROW_HEIGHT);
  });

  it("falls back before the canvas is measured", () => {
    expect(fitBoardRowHeight(0, 4)).toBe(BOARD_FALLBACK_ROW_HEIGHT);
    expect(fitBoardRowHeight(0, 0)).toBe(BOARD_FALLBACK_ROW_HEIGHT);
  });

  it("treats an empty layout as one row", () => {
    expect(fitBoardRowHeight(600, 0)).toBe(600);
  });

  it("floors fractional rows so the grid cannot overflow its scrollport", () => {
    // Regression: a fractional fit made the grid exactly as tall as the
    // canvas; with classic scrollbars the bar toggled on/off every frame and
    // the cells visibly twitched.
    const height = fitBoardRowHeight(620.64, 4);
    expect(Number.isInteger(height)).toBe(true);
    expect(height * 4 + BOARD_MARGIN_Y * 3).toBeLessThanOrEqual(620.64);
  });
});

function apps(count: number): BoardItem[] {
  return Array.from({ length: count }, (_, index) => ({
    app_id: `app_${index}`,
    x: index % 2,
    y: index * 2,
    w: 2,
    h: 2,
  }));
}

function cells(specs: Array<[id: string, w: number, h: number]>): BoardItem[] {
  return specs.map(([app_id, w, h], index) => ({
    app_id,
    x: 0,
    y: index * 2,
    w,
    h,
  }));
}

function expectNoOverlap(items: BoardItem[]): void {
  for (let left = 0; left < items.length; left += 1) {
    for (let right = left + 1; right < items.length; right += 1) {
      const a = items[left];
      const b = items[right];
      const overlap =
        a.x < b.x + b.w &&
        a.x + a.w > b.x &&
        a.y < b.y + b.h &&
        a.y + a.h > b.y;
      expect(overlap).toBe(false);
    }
  }
}

describe("autoArrangeBoardLayout", () => {
  it("keeps the chosen size of a single cell", () => {
    expect(
      autoArrangeBoardLayout([{ app_id: "app_0", x: 3, y: 2, w: 3, h: 2 }]),
    ).toEqual([{ app_id: "app_0", x: 0, y: 0, w: 3, h: 2 }]);
  });

  it("packs six 4×4 cells three per row", () => {
    const result = autoArrangeBoardLayout(
      cells(Array.from({ length: 6 }, (_, index) => [`app_${index}`, 4, 4])),
    );
    expect(result.map((item) => [item.x, item.y])).toEqual([
      [0, 0],
      [4, 0],
      [8, 0],
      [0, 4],
      [4, 4],
      [8, 4],
    ]);
  });

  it("preserves a mixed size layout instead of flattening it", () => {
    const result = autoArrangeBoardLayout(
      cells([
        ["wide", 8, 4],
        ["tall", 6, 3],
        ["square", 4, 4],
        ["small", 4, 2],
      ]),
    );
    const byId = Object.fromEntries(result.map((item) => [item.app_id, item]));
    expect([byId.wide.x, byId.wide.y]).toEqual([0, 0]);
    expect([byId.square.x, byId.square.y]).toEqual([8, 0]);
    expect([byId.tall.x, byId.tall.y]).toEqual([0, 4]);
    expect([byId.small.x, byId.small.y]).toEqual([6, 4]);
    expectNoOverlap(result);
  });

  it("keeps locked cells fixed while filling around them", () => {
    const result = autoArrangeBoardLayout([
      { app_id: "locked", x: 0, y: 0, w: 6, h: 4, locked: true },
      { app_id: "free", x: 0, y: 4, w: 4, h: 2 },
    ]);
    const locked = result.find((item) => item.app_id === "locked");
    const free = result.find((item) => item.app_id === "free");
    expect(locked).toEqual({
      app_id: "locked",
      x: 0,
      y: 0,
      w: 6,
      h: 4,
      locked: true,
    });
    expect(free).toEqual({ app_id: "free", x: 6, y: 0, w: 4, h: 2 });
  });
});

describe("addBoardItem", () => {
  it("fills a hole in the top row", () => {
    const result = addBoardItem(
      [
        { app_id: "a", x: 0, y: 0, w: 4, h: 4 },
        { app_id: "b", x: 8, y: 0, w: 4, h: 4 },
      ],
      "new",
    );
    expect(result.find((item) => item.app_id === "new")).toEqual({
      app_id: "new",
      x: 4,
      y: 0,
      w: 4,
      h: 4,
    });
  });

  it("starts a new row when the top band is full", () => {
    const items = [0, 4, 8].map((x, index) => ({
      app_id: `a${index}`,
      x,
      y: 0,
      w: 4,
      h: 4,
    }));
    expect(
      addBoardItem(items, "new").find((item) => item.app_id === "new"),
    ).toEqual({ app_id: "new", x: 0, y: 4, w: 4, h: 4 });
  });
});

describe("placeBoardItem", () => {
  it("resizes the cell in place when there is room", () => {
    const result = placeBoardItem(apps(1), "app_0", 6, 4);
    expect(result[0]).toEqual({ app_id: "app_0", x: 0, y: 0, w: 6, h: 4 });
  });

  it("grows in place even when the new size overlaps a neighbour", () => {
    const result = placeBoardItem(
      [
        { app_id: "a", x: 0, y: 0, w: 4, h: 4 },
        { app_id: "b", x: 4, y: 0, w: 4, h: 4 },
      ],
      "a",
      6,
      4,
    );
    expect(result[0]).toEqual({ app_id: "a", x: 0, y: 0, w: 6, h: 4 });
    expect(result[1]).toEqual({ app_id: "b", x: 4, y: 0, w: 4, h: 4 });
  });

  it("clamps a full-width cell back inside the grid", () => {
    const result = placeBoardItem(
      [{ app_id: "a", x: 8, y: 0, w: 3, h: 2 }],
      "a",
      12,
      3,
    );
    expect(result[0]).toEqual({ app_id: "a", x: 0, y: 0, w: 12, h: 3 });
  });
});

describe("raiseBoardItem", () => {
  it("puts the overlapping cell above every sibling", () => {
    const result = raiseBoardItem(
      [
        { app_id: "a", x: 0, y: 0, w: 6, h: 4, z: 2 },
        { app_id: "b", x: 2, y: 1, w: 6, h: 4 },
      ],
      "b",
    );
    expect(result.find((item) => item.app_id === "b")).toMatchObject({ z: 3 });
    expect(result.find((item) => item.app_id === "a")).toMatchObject({ z: 2 });
  });

  it("leaves a cell that touches nothing untouched", () => {
    const items = [
      { app_id: "a", x: 0, y: 0, w: 4, h: 4 },
      { app_id: "b", x: 4, y: 0, w: 4, h: 4 },
    ];
    expect(raiseBoardItem(items, "a")).toBe(items);
  });

  it("ignores unknown or missing app ids", () => {
    const items = [{ app_id: "a", x: 0, y: 0, w: 4, h: 4 }];
    expect(raiseBoardItem(items, "missing")).toBe(items);
    expect(raiseBoardItem(items, null)).toBe(items);
  });
});

describe("boardLayerPositions", () => {
  it("orders explicit z and falls back to the layout order", () => {
    const positions = boardLayerPositions([
      { app_id: "top", x: 0, y: 0, w: 4, h: 4, z: 5 },
      { app_id: "implicit", x: 1, y: 1, w: 4, h: 4 },
      { app_id: "middle", x: 2, y: 2, w: 4, h: 4, z: 2 },
    ]);
    expect(positions.get("implicit")).toBe(0);
    expect(positions.get("middle")).toBe(1);
    expect(positions.get("top")).toBe(2);
  });
});

describe("moveBoardItemLayer", () => {
  const stacked = [
    { app_id: "a", x: 0, y: 0, w: 4, h: 4, z: 0 },
    { app_id: "b", x: 1, y: 1, w: 4, h: 4, z: 1 },
    { app_id: "c", x: 2, y: 2, w: 4, h: 4, z: 2 },
  ];
  const byId = (items: BoardItem[]) =>
    Object.fromEntries(items.map((item) => [item.app_id, item]));

  it("raises a cell one layer above its neighbour", () => {
    const result = byId(moveBoardItemLayer(stacked, "b", 1));
    expect(result.c.z).toBeLessThan(result.b.z);
    expect(result.a.z).toBeLessThan(result.c.z);
  });

  it("lowers a cell one layer below its neighbour", () => {
    const result = byId(moveBoardItemLayer(stacked, "b", -1));
    expect(result.b.z).toBeLessThan(result.a.z);
    expect(result.a.z).toBeLessThan(result.c.z);
  });

  it("is a no-op at the top and bottom", () => {
    expect(moveBoardItemLayer(stacked, "c", 1)).toBe(stacked);
    expect(moveBoardItemLayer(stacked, "a", -1)).toBe(stacked);
  });

  it("treats missing z as implicit layers in layout order", () => {
    const result = byId(
      moveBoardItemLayer(
        [
          { app_id: "a", x: 0, y: 0, w: 4, h: 4 },
          { app_id: "b", x: 1, y: 1, w: 4, h: 4 },
        ],
        "b",
        -1,
      ),
    );
    expect(result.b.z).toBeLessThan(result.a.z);
  });
});

describe("nudgeBoardItem", () => {
  const cell = { app_id: "a", x: 2, y: 2, w: 4, h: 3 };

  it("moves one grid step and clamps inside the canvas", () => {
    expect(nudgeBoardItem([cell], "a", { x: 1 })[0]).toMatchObject({
      x: 3,
      y: 2,
      w: 4,
      h: 3,
    });
    expect(nudgeBoardItem([cell], "a", { y: -1 })[0]).toMatchObject({ y: 1 });

    const edge = [{ app_id: "edge", x: 8, y: 0, w: 4, h: 2 }];
    expect(nudgeBoardItem(edge, "edge", { x: 1 })[0].x).toBe(8);
    expect(nudgeBoardItem(edge, "edge", { y: -1 })[0].y).toBe(0);
  });

  it("resizes one grid step within the 12-column bounds", () => {
    expect(nudgeBoardItem([cell], "a", { w: 1 })[0].w).toBe(5);
    expect(nudgeBoardItem([cell], "a", { h: 1 })[0].h).toBe(4);

    const right = [{ app_id: "right", x: 8, y: 0, w: 4, h: 2 }];
    expect(nudgeBoardItem(right, "right", { w: 1 })[0].w).toBe(4);

    const min = [{ app_id: "min", x: 0, y: 0, w: 2, h: 2 }];
    expect(nudgeBoardItem(min, "min", { w: -1 })[0].w).toBe(2);
    expect(nudgeBoardItem(min, "min", { h: -1 })[0].h).toBe(2);
  });

  it("never grows a legacy cell below the current minimum", () => {
    const tiny = [{ app_id: "tiny", x: 0, y: 0, w: 1, h: 1 }];
    expect(nudgeBoardItem(tiny, "tiny", { w: -1 })[0].w).toBe(1);
    expect(nudgeBoardItem(tiny, "tiny", { h: -1 })[0].h).toBe(1);
  });

  it("leaves locked cells untouched", () => {
    const locked = [{ ...cell, locked: true }];
    expect(nudgeBoardItem(locked, "a", { x: 1 })).toBe(locked);
  });
});
