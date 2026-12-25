import { describe, expect, it } from "vitest";
import type { TFunction } from "i18next";
import {
  MARKET_SCENE_ALL,
  MARKET_SCENE_UNASSIGNED,
  filterMarketExperts,
  marketSceneLabel,
  orderedMarketSceneKeys,
} from "./marketSceneFilter";

const t = ((key: string, opts?: string | { defaultValue?: string }) => {
  if (typeof opts === "string") return opts;
  if (opts && typeof opts === "object" && opts.defaultValue)
    return opts.defaultValue;
  return key;
}) as TFunction;

const items = [
  {
    id: "s1",
    name: "Alpha",
    description: "财报分析",
    creator_username: "bob",
    scene: "sales",
  },
  {
    id: "f1",
    name: "Beta",
    description: "预算规划",
    creator_username: "ann",
    scene: "finance",
  },
  {
    id: "none",
    name: "Gamma",
    description: "其他分享",
    creator_username: "bob",
    scene: null,
  },
  {
    id: "f2",
    name: "Delta",
    description: "税务",
    creator_username: "cid",
    scene: "FINANCE",
  },
  {
    id: "x1",
    name: "Extra",
    description: "市场",
    creator_username: "ann",
    scene: "marketing",
  },
  {
    id: "ai1",
    name: "Bot",
    description: "办公提效",
    creator_username: "ann",
    scene: "ai",
  },
];

describe("orderedMarketSceneKeys", () => {
  it("orders mobile scenes first, extra scenes next, unassigned last", () => {
    expect(orderedMarketSceneKeys(items)).toEqual([
      "finance",
      "sales",
      "ai",
      "marketing",
      MARKET_SCENE_UNASSIGNED,
    ]);
  });

  it("omits unassigned and returns empty list when nothing is present", () => {
    expect(orderedMarketSceneKeys([])).toEqual([]);
    expect(orderedMarketSceneKeys([{ scene: "pr" }, { scene: " " }])).toEqual([
      "pr",
      MARKET_SCENE_UNASSIGNED,
    ]);
  });
});

describe("marketSceneLabel", () => {
  it("resolves mobile, unassigned, known hub and raw scene labels", () => {
    expect(marketSceneLabel("finance", t)).toBe(
      "experts.mobileProfile.sceneFinance",
    );
    expect(marketSceneLabel(MARKET_SCENE_UNASSIGNED, t)).toBe("未分组");
    expect(marketSceneLabel("pr", t)).toBe("experts.mobileProfile.scenePr");
    expect(marketSceneLabel("marketing", t)).toBe("marketing");
    expect(marketSceneLabel(MARKET_SCENE_ALL, t)).toBe("全部");
  });
});

describe("filterMarketExperts", () => {
  it("filters by canonical scene case-insensitively", () => {
    expect(filterMarketExperts(items, "finance", "").map((i) => i.id)).toEqual([
      "f1",
      "f2",
    ]);
  });

  it("filters unassigned items via the sentinel key", () => {
    expect(
      filterMarketExperts(items, MARKET_SCENE_UNASSIGNED, "").map((i) => i.id),
    ).toEqual(["none"]);
  });

  it("combines scene and keyword matching on name, description and creator", () => {
    expect(
      filterMarketExperts(items, "finance", "税务").map((i) => i.id),
    ).toEqual(["f2"]);
    expect(filterMarketExperts(items, "", "BOB").map((i) => i.id)).toEqual([
      "s1",
      "none",
    ]);
  });
});
