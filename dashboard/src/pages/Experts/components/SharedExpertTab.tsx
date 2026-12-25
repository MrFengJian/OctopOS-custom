import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Button, Input, Result, Spin } from "antd";
import { message } from "@/utils/antdMessage";
import { Layers, RefreshCw, Search } from "lucide-react";
import { useTranslation } from "react-i18next";
import cx from "classnames";

import PillScroller from "../../../components/PillScroller";
import {
  mobileV2Api,
  type MobilePublishedExpert,
} from "../../../api/modules/mobileV2";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { apiErrorMessage } from "../../../utils/apiError";
import { isCatalogNetworkError } from "../../../utils/networkError";
import { OctopEmptyMascot } from "../../../components/EmptyState";
import { PublishedExpertCard } from "./PublishedExpertCard";
import {
  MARKET_SCENE_ALL,
  filterMarketExperts,
  marketSceneLabel,
  orderedMarketSceneKeys,
} from "./marketSceneFilter";
import styles from "../index.module.less";

interface SharedExpertTabProps {
  onRequestInstall: (expert: MobilePublishedExpert) => void;
  /**
   * Sub-tab switcher rendered in the toolbar's leading slot (the
   * "expert market / shared by users" pair of the original page).
   */
  sourceTabs?: ReactNode;
}

/**
 * "Shared by users" market tab.
 *
 * Backed by the v2 share-template surface (`/api/v2/experts/published`),
 * which is isolated from the admin-curated market (`/api/v2/market/experts`).
 * Listing is open to every logged-in user; admins can additionally refresh a
 * template snapshot so it picks up the source agent's latest workspace.
 */
export default function SharedExpertTab({
  onRequestInstall,
  sourceTabs,
}: SharedExpertTabProps) {
  const { t } = useTranslation();
  const currentUser = useCurrentUser();
  const isAdmin = currentUser?.role === "admin";

  const [items, setItems] = useState<MobilePublishedExpert[]>([]);
  const [activeScene, setActiveScene] = useState(MARKET_SCENE_ALL);
  const [keyword, setKeyword] = useState("");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [networkFailure, setNetworkFailure] = useState(false);
  const [catalogReady, setCatalogReady] = useState(false);
  const reqGen = useRef(0);

  const loadPublished = useCallback(
    async (force = false) => {
      const gen = ++reqGen.current;
      if (force) setRefreshing(true);
      else if (!catalogReady) setLoading(true);
      try {
        const rows = await mobileV2Api.listPublished();
        if (gen !== reqGen.current) return;
        setItems(rows);
        setLoadFailed(false);
        setNetworkFailure(false);
        setCatalogReady(true);
      } catch (err) {
        if (gen !== reqGen.current) return;
        const network = isCatalogNetworkError(err, "NETWORK_ERROR");
        setNetworkFailure(network);
        if (!catalogReady) setLoadFailed(true);
        else {
          message.error(
            network
              ? t("apiErrors.NETWORK_ERROR")
              : t("experts.marketUnavailable"),
          );
        }
      } finally {
        if (gen === reqGen.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [catalogReady, t],
  );

  useEffect(() => {
    void loadPublished();
    // loadPublished identity changes with catalogReady, which we intentionally
    // don't want to retrigger the initial fetch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const sceneKeys = useMemo(() => orderedMarketSceneKeys(items), [items]);
  useEffect(() => {
    if (
      activeScene !== MARKET_SCENE_ALL &&
      sceneKeys.length > 0 &&
      !sceneKeys.includes(activeScene)
    ) {
      setActiveScene(MARKET_SCENE_ALL);
    }
  }, [activeScene, sceneKeys]);

  const sceneOptions = useMemo(
    () => [
      { value: MARKET_SCENE_ALL, label: marketSceneLabel(MARKET_SCENE_ALL, t) },
      ...sceneKeys.map((scene) => ({
        value: scene,
        label: marketSceneLabel(scene, t),
      })),
    ],
    [sceneKeys, t],
  );

  const visibleItems = useMemo(
    () => filterMarketExperts(items, activeScene, keyword),
    [activeScene, items, keyword],
  );

  const handleRefreshSnapshot = useCallback(
    async (expert: MobilePublishedExpert) => {
      try {
        await mobileV2Api.refreshPublished(expert.id);
        message.success(t("experts.published.updateSuccess"));
        await loadPublished(true);
      } catch (err) {
        message.error(
          apiErrorMessage(err, t("experts.published.updateFailed"), t),
        );
      }
    },
    [loadPublished, t],
  );

  const hasFilters =
    Boolean(keyword.trim()) || activeScene !== MARKET_SCENE_ALL;

  return (
    <div className={styles.marketContainer}>
      <div className={cx(styles.gridToolbar, styles.marketSourceRow)}>
        <div className={styles.gridToolbarLeft}>
          {sourceTabs ?? (
            <span className={styles.gridCount}>
              {t("experts.published.listTitle", { count: items.length })}
            </span>
          )}
        </div>
        <div className={cx(styles.gridToolbarRight, styles.marketToolbarRight)}>
          <Input
            className={styles.marketSearch}
            prefix={<Search size={14} />}
            allowClear
            value={keyword}
            placeholder={t("experts.marketSearchPlaceholder")}
            onChange={(e) => setKeyword(e.target.value)}
          />
          <button
            className={styles.toolbarIconBtn}
            disabled={refreshing}
            onClick={() => void loadPublished(true)}
            type="button"
            aria-label={t("common.refresh")}
          >
            <RefreshCw
              size={14}
              className={refreshing ? styles.spinning : undefined}
            />
          </button>
        </div>
      </div>

      {sceneOptions.length > 1 && catalogReady && !loadFailed ? (
        <div className={styles.marketSceneRow}>
          {sourceTabs ? (
            <span className={styles.gridCount}>
              {t("experts.published.listTitle", { count: items.length })}
            </span>
          ) : null}
          <div className={styles.marketSceneRowPills}>
            <PillScroller
              options={sceneOptions}
              active={activeScene}
              onSelect={setActiveScene}
              prevLabel={t("experts.marketScenePrev")}
              nextLabel={t("experts.marketSceneNext")}
            />
          </div>
        </div>
      ) : null}

      {loading && !catalogReady ? (
        <div className={styles.marketStage}>
          <Spin />
        </div>
      ) : loadFailed && !catalogReady ? (
        <div className={styles.marketStage}>
          <Result
            className={styles.marketLoadResult}
            icon={<OctopEmptyMascot size={120} />}
            title={t("experts.marketLoadFailed")}
            subTitle={
              networkFailure
                ? t("apiErrors.NETWORK_ERROR")
                : t("experts.marketUnavailable")
            }
            extra={
              <Button
                type="primary"
                loading={refreshing}
                onClick={() => void loadPublished(true)}
              >
                {t("common.retry")}
              </Button>
            }
          />
        </div>
      ) : visibleItems.length === 0 ? (
        <div className={styles.emptyState}>
          <Layers size={48} style={{ color: "var(--fn-text-tertiary)" }} />
          <div className={styles.emptyTitle}>
            {hasFilters ? t("experts.filterEmpty") : t("experts.emptyMarket")}
          </div>
          <div className={styles.emptyHint}>
            {hasFilters
              ? t("experts.emptyMarketHint")
              : t("experts.published.emptyHint")}
          </div>
        </div>
      ) : (
        <div className={styles.cardGrid}>
          {visibleItems.map((expert) => (
            <PublishedExpertCard
              key={expert.id}
              expert={expert}
              onInstall={onRequestInstall}
              onDeleted={() => void loadPublished(true)}
              onRefresh={
                isAdmin ? (item) => void handleRefreshSnapshot(item) : undefined
              }
            />
          ))}
        </div>
      )}
    </div>
  );
}
