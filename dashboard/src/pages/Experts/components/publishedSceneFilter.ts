import type { TFunction } from "i18next";
import { MOBILE_SCENE_OPTIONS } from "../../../api/modules/mobileV2";

/** Sentinel scene key for published templates without a scene set. */
export const PUBLISHED_SCENE_UNASSIGNED = "__unassigned__";
export const PUBLISHED_SCENE_ALL = "";

export interface PublishedSceneItem {
  scene?: string | null;
}

/** Normalized lowercase scene key, or the unassigned bucket for empty scenes. */
export function publishedItemSceneKey(item: PublishedSceneItem): string {
  const raw = (item.scene ?? "").trim().toLowerCase();
  return raw || PUBLISHED_SCENE_UNASSIGNED;
}

/**
 * Scene keys present in the published list: mobile's four canonical scenes
 * first (in canonical order), then any extra scenes alphabetically, and
 * finally the unassigned bucket when at least one template has no scene.
 */
export function orderedPublishedSceneKeys(
  items: readonly PublishedSceneItem[],
): string[] {
  const present = new Set<string>();
  let hasUnassigned = false;
  for (const item of items) {
    const key = publishedItemSceneKey(item);
    if (key === PUBLISHED_SCENE_UNASSIGNED) {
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
    ...(hasUnassigned ? [PUBLISHED_SCENE_UNASSIGNED] : []),
  ];
}

export function publishedSceneLabel(sceneKey: string, t: TFunction): string {
  if (!sceneKey || sceneKey === PUBLISHED_SCENE_ALL) {
    return t("experts.sceneAll", "全部");
  }
  if (sceneKey === PUBLISHED_SCENE_UNASSIGNED) {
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

export function filterPublishedExperts<
  T extends PublishedSceneItem & {
    name?: string | null;
    description?: string | null;
    creator_username?: string | null;
  },
>(items: readonly T[], activeScene: string, query: string): T[] {
  const needle = query.trim().toLowerCase();
  return items.filter((item) => {
    if (activeScene && publishedItemSceneKey(item) !== activeScene) {
      return false;
    }
    if (!needle) return true;
    return [item.name, item.description, item.creator_username].some((part) =>
      (part ?? "").toLowerCase().includes(needle),
    );
  });
}
