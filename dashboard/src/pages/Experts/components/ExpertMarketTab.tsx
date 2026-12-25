import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Button, Drawer, Input, Modal, Result, Select, Spin, Tag } from "antd";
import { message } from "@/utils/antdMessage";
import { Download, Layers, Plus, RefreshCw, Search } from "lucide-react";
import { useTranslation } from "react-i18next";
import cx from "classnames";

import PillScroller from "../../../components/PillScroller";
import {
  marketExpertsApi,
  type MarketExpert,
  type MarketExpertDetail,
  type MarketExpertSort,
  type MarketQuickPrompt,
} from "../../../api/modules/marketExperts";
import type { OctopAgent } from "../../../context/AgentContext";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { apiErrorMessage } from "../../../utils/apiError";
import { isCatalogNetworkError } from "../../../utils/networkError";
import { pickLocale } from "../../../utils/localizedText";
import { pastelIconBackground } from "../../../utils/pastelIconBackground";
import { OctopEmptyMascot } from "../../../components/EmptyState";
import { CardSkeleton } from "../../../components/Skeleton";
import Markdown from "../../../components/Markdown/LazyMarkdown";
import { MarketExpertCard } from "./MarketExpertCard";
import MarketExpertDrawer from "./MarketExpertDrawer";
import { iconForName } from "./iconForName";
import {
  MARKET_SCENE_ALL,
  filterMarketExperts,
  marketSceneLabel,
  orderedMarketSceneKeys,
} from "./marketSceneFilter";
import styles from "../index.module.less";

interface ExpertMarketTabProps {
  lang: "zh" | "en";
  installedExpertIds: Set<string>;
  agents: OctopAgent[];
  onRequestCreate: (expert: MarketExpert) => void;
  /**
   * Sub-tab switcher rendered in the toolbar's leading slot (the
   * "expert market / shared by users" pair of the original page).
   */
  sourceTabs?: ReactNode;
}

const SORT_OPTIONS: MarketExpertSort[] = ["default", "latest", "hot"];

function promptText(
  prompt: MarketQuickPrompt,
  lang: "zh" | "en",
  field: "title" | "description",
): string {
  return pickLocale(prompt[field], lang);
}

export default function ExpertMarketTab({
  lang,
  installedExpertIds,
  agents,
  onRequestCreate,
  sourceTabs,
}: ExpertMarketTabProps) {
  const { t } = useTranslation();
  const currentUser = useCurrentUser();
  const isAdmin = currentUser?.role === "admin";

  const [items, setItems] = useState<MarketExpert[]>([]);
  const [sort, setSort] = useState<MarketExpertSort>("default");
  const [activeScene, setActiveScene] = useState(MARKET_SCENE_ALL);
  const [keyword, setKeyword] = useState("");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [networkFailure, setNetworkFailure] = useState(false);
  const [catalogReady, setCatalogReady] = useState(false);
  const [selected, setSelected] = useState<MarketExpert | null>(null);
  const [detail, setDetail] = useState<MarketExpertDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [drawerState, setDrawerState] = useState<
    { mode: "create" } | { mode: "edit"; expert: MarketExpert } | null
  >(null);
  const reqGen = useRef(0);

  const loadMarket = useCallback(
    async (nextSort: MarketExpertSort, force = false) => {
      const gen = ++reqGen.current;
      if (force) setRefreshing(true);
      else if (!catalogReady) setLoading(true);
      try {
        const rows = await marketExpertsApi.list({ sort: nextSort });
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
    void loadMarket(sort);
    // Every sort change refetches; loadMarket identity changes with catalogReady
    // which we intentionally don't want to retrigger, so depend on sort only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sort]);

  const reloadMarket = useCallback(() => {
    void loadMarket(sort, true);
  }, [loadMarket, sort]);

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

  const openDetail = useCallback(
    async (expert: MarketExpert) => {
      setSelected(expert);
      setDetail(null);
      setDetailLoading(true);
      try {
        const data = await marketExpertsApi.get(expert.id);
        setDetail(data);
      } catch (err) {
        message.error(
          apiErrorMessage(err, t("experts.marketDetailLoadFailed"), t),
        );
      } finally {
        setDetailLoading(false);
      }
    },
    [t],
  );

  const handleDelete = useCallback(
    (expert: MarketExpert) => {
      Modal.confirm({
        title: t("experts.marketAdmin.deleteConfirmTitle", {
          name: expert.name,
        }),
        content: t("experts.marketAdmin.deleteConfirm"),
        okText: t("experts.marketAdmin.delete"),
        okButtonProps: { danger: true },
        cancelText: t("common.cancel"),
        onOk: async () => {
          try {
            await marketExpertsApi.remove(expert.id);
            message.success(t("experts.marketAdmin.deleteSuccess"));
            if (selected?.id === expert.id) setSelected(null);
            await loadMarket(sort, true);
          } catch (err) {
            message.error(
              apiErrorMessage(err, t("experts.marketAdmin.deleteFailed"), t),
            );
          }
        },
      });
    },
    [loadMarket, selected?.id, sort, t],
  );

  const hasFilters =
    Boolean(keyword.trim()) || activeScene !== MARKET_SCENE_ALL;
  const detailData = detail ?? selected;
  const detailTaskFiles = useMemo(
    () => Object.entries(detail?.file_contents ?? {}),
    [detail],
  );

  return (
    <div className={styles.marketContainer}>
      <div className={cx(styles.gridToolbar, styles.marketSourceRow)}>
        <div className={styles.gridToolbarLeft}>
          {sourceTabs ?? (
            <span className={styles.gridCount}>
              {t("experts.marketTotal", { count: items.length })}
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
          <Select<MarketExpertSort>
            size="middle"
            value={sort}
            aria-label={t("experts.marketSortLabel")}
            options={SORT_OPTIONS.map((value) => ({
              value,
              label: t(`experts.marketSort.${value}`),
            }))}
            onChange={setSort}
          />
          <button
            className={styles.toolbarIconBtn}
            disabled={refreshing}
            onClick={reloadMarket}
            type="button"
            aria-label={t("common.refresh")}
          >
            <RefreshCw
              size={14}
              className={refreshing ? styles.spinning : undefined}
            />
          </button>
          {isAdmin ? (
            <button
              className={styles.toolbarBtnPrimary}
              type="button"
              onClick={() => setDrawerState({ mode: "create" })}
            >
              <Plus size={14} />
              {t("experts.marketAdmin.create")}
            </button>
          ) : null}
        </div>
      </div>

      {sceneOptions.length > 1 && catalogReady && !loadFailed ? (
        <div className={styles.marketSceneRow}>
          {sourceTabs ? (
            <span className={styles.gridCount}>
              {t("experts.marketTotal", { count: items.length })}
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
                onClick={reloadMarket}
              >
                {t("common.retry")}
              </Button>
            }
          />
        </div>
      ) : (
        <>
          {refreshing && items.length === 0 ? (
            <div className={styles.loadingSkeleton}>
              <CardSkeleton
                count={6}
                containerStyle={{
                  gridTemplateColumns: "repeat(auto-fill, minmax(320px, 1fr))",
                  rowGap: 16,
                  columnGap: 12,
                  padding: "20px 0 24px",
                }}
              />
            </div>
          ) : visibleItems.length === 0 ? (
            <div className={styles.emptyState}>
              <Layers size={48} style={{ color: "var(--fn-text-tertiary)" }} />
              <div className={styles.emptyTitle}>
                {hasFilters
                  ? t("experts.filterEmpty")
                  : t("experts.emptyMarket")}
              </div>
              <div className={styles.emptyHint}>
                {hasFilters
                  ? t("experts.emptyMarketHint")
                  : t("experts.marketAdmin.emptyMarketHint")}
              </div>
            </div>
          ) : (
            <div className={styles.cardGrid}>
              {visibleItems.map((expert) => (
                <MarketExpertCard
                  key={expert.id}
                  expert={expert}
                  installed={installedExpertIds.has(expert.id)}
                  isAdmin={isAdmin}
                  onOpen={(item) => void openDetail(item)}
                  onRecruit={onRequestCreate}
                  onEdit={(item) =>
                    setDrawerState({ mode: "edit", expert: item })
                  }
                  onDelete={handleDelete}
                />
              ))}
            </div>
          )}
        </>
      )}

      <Drawer
        open={!!selected}
        width={560}
        styles={{ wrapper: { maxWidth: "100vw" } }}
        destroyOnHidden
        onClose={() => {
          setSelected(null);
          setDetail(null);
        }}
        title={selected?.name ?? ""}
        footer={
          detailData ? (
            <Button
              type="primary"
              size="large"
              block
              icon={<Download size={14} />}
              onClick={() => onRequestCreate(detailData)}
            >
              {installedExpertIds.has(detailData.id)
                ? t("experts.createAgainFromMarket")
                : t("experts.createFromMarket")}
            </Button>
          ) : null
        }
      >
        {detailData && (
          <div className={styles.marketDrawerBody}>
            <WelcomeAndDescription
              welcome={pickLocale(detailData.welcome_message, lang)}
              description={detailData.description}
            />
            {detailData.person || detailData.title ? (
              <div className={styles.marketMetaRow}>
                {[detailData.person, detailData.title]
                  .filter(Boolean)
                  .join(" · ")}
              </div>
            ) : null}
            {detailData.tags && detailData.tags.length > 0 ? (
              <div className={styles.marketTagRow}>
                {detailData.tags.map((tag) => (
                  <Tag key={tag} bordered={false}>
                    {tag}
                  </Tag>
                ))}
              </div>
            ) : null}
            <div className={styles.marketDrawerStats}>
              <span className={styles.marketMeta}>
                <Layers size={13} />
                {t("experts.marketSkillCount", {
                  count: detailData.skill_count ?? 0,
                })}
              </span>
              <span className={styles.marketMeta}>
                {t("experts.marketInstallCount", {
                  count: detailData.install_count ?? 0,
                })}
              </span>
            </div>

            <div>
              <div className={styles.marketSectionTitle}>
                {t("experts.marketQuickPrompts")}
              </div>
              {detailLoading ? (
                <Spin size="small" />
              ) : detailData.quick_prompts &&
                detailData.quick_prompts.length > 0 ? (
                <div className={styles.marketQuickPromptList}>
                  {detailData.quick_prompts.map((card, idx) => {
                    const title = promptText(card, lang, "title");
                    return (
                      <div
                        key={`${title}-${idx}`}
                        className={styles.marketQuickPromptCard}
                      >
                        <div
                          className={styles.marketQuickPromptIcon}
                          style={{
                            background: pastelIconBackground(card.color, idx),
                          }}
                        >
                          {iconForName(card.icon_name || "zap", 16)}
                        </div>
                        <div>
                          <div className={styles.marketQuickPromptTitle}>
                            {title}
                          </div>
                          <div className={styles.marketQuickPromptDesc}>
                            {promptText(card, lang, "description")}
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className={styles.marketWorkflowPreview}>
                  {t("experts.marketQuickPromptsEmpty")}
                </div>
              )}
            </div>

            {detailLoading ? null : detailTaskFiles.length > 0 ? (
              <div>
                <div className={styles.marketSectionTitle}>
                  {t("experts.marketAdmin.promptFilesSection")}
                </div>
                {detailTaskFiles.map(([name, content]) => (
                  <div key={name} className={styles.marketWorkflowPanel}>
                    <div className={styles.marketWorkflowMetaTitle}>{name}</div>
                    <div className={styles.marketWorkflowPreview}>
                      <Markdown
                        content={content}
                        className={styles.marketWorkflowMarkdown}
                      />
                    </div>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        )}
      </Drawer>

      <MarketExpertDrawer
        open={!!drawerState}
        mode={drawerState?.mode ?? "create"}
        expert={drawerState?.mode === "edit" ? drawerState.expert : null}
        agents={agents}
        onClose={() => setDrawerState(null)}
        onSaved={(saved) => {
          if (drawerState?.mode === "edit") {
            setItems((prev) =>
              prev.map((item) => (item.id === saved.id ? saved : item)),
            );
          }
          void loadMarket(sort, true);
        }}
      />
    </div>
  );
}

function WelcomeAndDescription({
  welcome,
  description,
}: {
  welcome: string;
  description: string;
}) {
  const { t } = useTranslation();
  return (
    <>
      <p className={styles.marketDrawerDesc}>
        {description || t("experts.noMarketDescription")}
      </p>
      {welcome ? (
        <div className={styles.marketWorkflowPanel}>
          <div className={styles.marketWorkflowMetaTitle}>
            {t("experts.welcomeMessageTitle")}
          </div>
          <div className={styles.marketWorkflowPreview}>{welcome}</div>
        </div>
      ) : null}
    </>
  );
}
