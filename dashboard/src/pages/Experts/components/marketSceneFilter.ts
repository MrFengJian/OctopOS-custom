import type { TFunction } from "i18next";
import { MOBILE_SCENE_OPTIONS } from "../../../api/modules/mobileV2";

/** Sentinel scene key for market experts without a scene set. */
export const MARKET_SCENE_UNASSIGNED = "__unassigned__";
export const MARKET_SCENE_ALL = "";

export interface MarketSceneItem {
  scene?: string | null;
}

/** Normalized lowercase scene key, or the unassigned bucket for empty scenes. */
export function marketItemSceneKey(item: MarketSceneItem): string {
  const raw = (item.scene ?? "").trim().toLowerCase();
  return raw || MARKET_SCENE_UNASSIGNED;
}

/**
 * Scene keys present in the market list: mobile's four canonical scenes
 * first (in canonical order), then any extra scenes alphabetically, and
 * finally the unassigned bucket when at least one expert has no scene.
 */
export function orderedMarketSceneKeys(
  items: readonly MarketSceneItem[],
): string[] {
  const present = new Set<string>();
  let hasUnassigned = false;
  for (const item of items) {
    const key = marketItemSceneKey(item);
    if (key === MARKET_SCENE_UNASSIGNED) {
      hasUnassigned = true;
    } else {
      present.add(key);
    }
  }
  const knownOrder = MOBILE_SCENE_OPTIONS.map((option) => option.value);
  const known = knownOrder.filter((key) => present.has(key));
  const extra = [...present]
    .filter((key) => !knownOrder.includes(key))
    .sort((a, b) => a.localeCompare(b));
  return [
    ...known,
    ...extra,
    ...(hasUnassigned ? [MARKET_SCENE_UNASSIGNED] : []),
  ];
}

export function marketSceneLabel(sceneKey: string, t: TFunction): string {
  if (!sceneKey || sceneKey === MARKET_SCENE_ALL) {
    return t("experts.sceneAll", "全部");
  }
  if (sceneKey === MARKET_SCENE_UNASSIGNED) {
    return t("experts.sceneUnassigned", "未分组");
  }
  const mobile = MOBILE_SCENE_OPTIONS.find(
    (option) => option.value === sceneKey,
  );
  if (mobile) {
    return t(mobile.labelKey);
  }
  return t(`experts.scenes.${sceneKey}`, { defaultValue: sceneKey });
}

export function filterMarketExperts<
  T extends MarketSceneItem & {
    name?: string | null;
    description?: string | null;
    creator_username?: string | null;
  },
>(items: readonly T[], activeScene: string, query: string): T[] {
  const needle = query.trim().toLowerCase();
  return items.filter((item) => {
    if (activeScene && marketItemSceneKey(item) !== activeScene) {
      return false;
    }
    if (!needle) return true;
    return [item.name, item.description, item.creator_username].some((part) =>
      (part ?? "").toLowerCase().includes(needle),
    );
  });
}
