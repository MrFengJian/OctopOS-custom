import { describe, expect, it } from "vitest";
import type { TFunction } from "i18next";
import {
  PUBLISHED_SCENE_ALL,
  PUBLISHED_SCENE_UNASSIGNED,
  filterPublishedExperts,
  orderedPublishedSceneKeys,
  publishedSceneLabel,
} from "./publishedSceneFilter";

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

describe("orderedPublishedSceneKeys", () => {
  it("orders mobile scenes first, extra scenes next, unassigned last", () => {
    expect(orderedPublishedSceneKeys(items)).toEqual([
      "finance",
      "sales",
      "ai",
      "marketing",
      PUBLISHED_SCENE_UNASSIGNED,
    ]);
  });

  it("omits unassigned and returns empty list when nothing is present", () => {
    expect(orderedPublishedSceneKeys([])).toEqual([]);
    expect(
      orderedPublishedSceneKeys([{ scene: "pr" }, { scene: " " }]),
    ).toEqual(["pr", PUBLISHED_SCENE_UNASSIGNED]);
  });
});

describe("publishedSceneLabel", () => {
  it("resolves mobile, unassigned, known hub and raw scene labels", () => {
    expect(publishedSceneLabel("finance", t)).toBe(
      "experts.mobileProfile.sceneFinance",
    );
    expect(publishedSceneLabel(PUBLISHED_SCENE_UNASSIGNED, t)).toBe("未分组");
    expect(publishedSceneLabel("pr", t)).toBe("experts.mobileProfile.scenePr");
    expect(publishedSceneLabel("marketing", t)).toBe("marketing");
    expect(publishedSceneLabel(PUBLISHED_SCENE_ALL, t)).toBe("全部");
  });
});

describe("filterPublishedExperts", () => {
  it("filters by canonical scene case-insensitively", () => {
    expect(
      filterPublishedExperts(items, "finance", "").map((i) => i.id),
    ).toEqual(["f1", "f2"]);
  });

  it("filters unassigned items via the sentinel key", () => {
    expect(
      filterPublishedExperts(items, PUBLISHED_SCENE_UNASSIGNED, "").map(
        (i) => i.id,
      ),
    ).toEqual(["none"]);
  });

  it("combines scene and keyword matching on name, description and creator", () => {
    expect(
      filterPublishedExperts(items, "finance", "税务").map((i) => i.id),
    ).toEqual(["f2"]);
    expect(filterPublishedExperts(items, "", "BOB").map((i) => i.id)).toEqual([
      "s1",
      "none",
    ]);
  });
});
