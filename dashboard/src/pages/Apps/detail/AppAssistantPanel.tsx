import { lazy, Suspense, useEffect, useRef, useState } from "react";
import { Button, Input, Space, Spin, Tooltip, Typography } from "antd";
import {
  AlignCenterHorizontal,
  ChevronsLeft,
  ChevronsRight,
  Maximize2,
  PanelRight,
  Sparkles,
  X,
} from "lucide-react";
import { useTranslation } from "react-i18next";

import {
  appsApi,
  askAppAssistant,
  type AppAssistantChart,
  type AppAssistantMessage,
  type AppAssistantProcessStep,
} from "../../../api/modules/apps";
import Markdown from "../../../components/Markdown";
import { useIsMobile } from "../../../hooks/useIsMobile";
import { apiErrorMessage } from "../../../utils/apiError";
import { message } from "../../../utils/antdMessage";
import AppAssistantProcess from "./AppAssistantProcess";
import styles from "./AppAssistantPanel.module.less";

const { Text } = Typography;

const AssistantChart = lazy(() => import("../AssistantChart"));

/** Drawer width presets, kept from the original assistant drawer. */
const drawerMinWidth = () => Math.floor(window.innerWidth * 0.35);
const drawerMaxWidth = () =>
  Math.max(drawerMinWidth(), Math.floor(window.innerWidth * 0.9));
/** Docked pane keeps at least 40% of the page for the MiniApp views. */
const dockMinWidth = () => Math.min(320, window.innerWidth);
const dockMaxWidth = () =>
  Math.max(dockMinWidth(), Math.floor(window.innerWidth * 0.6));
const defaultDockWidth = () =>
  Math.max(
    dockMinWidth(),
    Math.min(360, Math.floor(window.innerWidth * 0.3)),
  );

interface Props {
  appId: string;
  onClose: () => void;
  onOpenCitation: (table: string) => void;
}

export default function AppAssistantPanel({
  appId,
  onClose,
  onOpenCitation,
}: Props) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [assistantMsgs, setAssistantMsgs] = useState<AppAssistantMessage[]>([]);
  const [assistantLoading, setAssistantLoading] = useState(false);
  const [assistantBusy, setAssistantBusy] = useState(false);
  const [assistantError, setAssistantError] = useState("");
  const [assistantInput, setAssistantInput] = useState("");
  const [popped, setPopped] = useState(false);
  const [panelWidth, setPanelWidth] = useState(defaultDockWidth);
  const [resizing, setResizing] = useState(false);
  const [resizeHover, setResizeHover] = useState(false);
  const resizeStart = useRef({ x: 0, width: 0 });
  const assistantListRef = useRef<HTMLDivElement>(null);

  const clampWidth = (value: number, asPopped = popped) => {
    const min = asPopped ? drawerMinWidth() : dockMinWidth();
    const max = asPopped ? drawerMaxWidth() : dockMaxWidth();
    return Math.min(Math.max(value, min), max);
  };

  const popOut = () => {
    setPanelWidth((width) => clampWidth(width, true));
    setPopped(true);
  };

  const dockBack = () => {
    setPanelWidth((width) => clampWidth(width, false));
    setPopped(false);
  };

  const setDrawerPreset = (width: number) =>
    setPanelWidth(clampWidth(width, true));

  useEffect(() => {
    let cancelled = false;
    setAssistantLoading(true);
    appsApi
      .assistantHistory(appId)
      .then((data) => {
        if (!cancelled) setAssistantMsgs(data.messages);
      })
      .catch((err) => {
        if (!cancelled) {
          message.error(apiErrorMessage(err, t("apps.assistantLoadFailed"), t));
        }
      })
      .finally(() => {
        if (!cancelled) setAssistantLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [appId, t]);

  /** Patch the streaming assistant turn (the last message). */
  const updateStreamingAssistant = (
    updater: (message: AppAssistantMessage) => AppAssistantMessage,
  ) => {
    setAssistantMsgs((prev) => {
      const next = [...prev];
      const last = next[next.length - 1];
      if (last?.role !== "assistant") return prev;
      next[next.length - 1] = updater(last);
      return next;
    });
  };

  const appendProcessStep = (step: AppAssistantProcessStep) => {
    updateStreamingAssistant((last) => ({
      ...last,
      process: [...(last.process ?? []), step],
    }));
  };

  const sendAssistant = async () => {
    const question = assistantInput.trim();
    // History may still be loading; let it land before appending a new turn,
    // otherwise the fetch would overwrite the just-sent messages.
    if (!question || assistantBusy || assistantLoading) return;
    setAssistantInput("");
    setAssistantError("");
    setAssistantBusy(true);
    setAssistantMsgs((prev) => [
      ...prev,
      { role: "user", content: question, created_at: 0 },
      { role: "assistant", content: "", created_at: 0, process: [] },
    ]);
    try {
      await askAppAssistant(appId, question, (event) => {
        if (event.type === "token") {
          updateStreamingAssistant((last) => ({
            ...last,
            content: last.content + event.text,
          }));
        } else if (event.type === "thinking") {
          appendProcessStep({ kind: "thinking", text: event.text });
        } else if (event.type === "tool_start") {
          appendProcessStep({
            kind: "tool",
            call_id: event.call_id,
            name: event.name,
            arguments: event.arguments,
            status: "running",
          });
        } else if (event.type === "tool_end") {
          updateStreamingAssistant((last) => ({
            ...last,
            process: (last.process ?? []).map((step) =>
              step.kind === "tool" && step.call_id === event.call_id
                ? { ...step, result: event.result, status: event.status }
                : step,
            ),
          }));
        } else if (event.type === "chart") {
          updateStreamingAssistant((last) => ({
            ...last,
            charts: [...(last.charts ?? []), event.chart],
          }));
        } else if (event.type === "done") {
          const citations = event.citations ?? [];
          const charts = event.charts;
          updateStreamingAssistant((last) => ({
            ...last,
            citations,
            // `done` carries the authoritative list; chart events are for
            // rendering while the answer is still streaming.
            ...(charts ? { charts } : {}),
          }));
        } else if (event.type === "error") {
          setAssistantError(event.message);
        }
      });
    } catch (err) {
      setAssistantError(
        apiErrorMessage(err, t("apps.assistantRequestFailed"), t),
      );
    } finally {
      setAssistantBusy(false);
    }
  };

  // Drag the left-edge handle to resize in both docked and popped modes.
  // Pointer capture keeps the drag alive outside the handle.
  const startResize = (e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    resizeStart.current = { x: e.clientX, width: panelWidth };
    setResizing(true);
    e.currentTarget.setPointerCapture(e.pointerId);
  };
  const moveResize = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!resizing) return;
    setPanelWidth(
      clampWidth(resizeStart.current.width + (resizeStart.current.x - e.clientX)),
    );
  };
  const endResize = (e: React.PointerEvent<HTMLDivElement>) => {
    setResizing(false);
    e.currentTarget.releasePointerCapture(e.pointerId);
  };

  const openCitation = (table: string) => {
    if (popped) setPopped(false);
    onOpenCitation(table);
  };

  useEffect(() => {
    const el = assistantListRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [assistantMsgs]);

  return (
    <>
      {popped && (
        <div
          className={styles.backdrop}
          aria-hidden
          onClick={dockBack}
        />
      )}
      <div
        className={styles.panel}
        data-popped={popped ? "true" : "false"}
        style={{
          width: panelWidth,
          transition: resizing ? "none" : undefined,
        }}
      >
        <div className={styles.header}>
          <Space size={8}>
            <Sparkles size={16} />
            <Text strong>{t("apps.assistantTitle")}</Text>
          </Space>
          <Space size={0}>
            {popped ? (
              <>
                <Tooltip title={t("apps.assistantWidthMax")}>
                  <Button
                    type="text"
                    size="small"
                    aria-label={t("apps.assistantWidthMax")}
                    icon={<ChevronsLeft size={14} />}
                    onClick={() => setDrawerPreset(drawerMaxWidth())}
                  />
                </Tooltip>
                <Tooltip title={t("apps.assistantWidthMid")}>
                  <Button
                    type="text"
                    size="small"
                    aria-label={t("apps.assistantWidthMid")}
                    icon={<AlignCenterHorizontal size={14} />}
                    onClick={() =>
                      setDrawerPreset(Math.floor(window.innerWidth * 0.5))
                    }
                  />
                </Tooltip>
                <Tooltip title={t("apps.assistantWidthMin")}>
                  <Button
                    type="text"
                    size="small"
                    aria-label={t("apps.assistantWidthMin")}
                    icon={<ChevronsRight size={14} />}
                    onClick={() => setDrawerPreset(drawerMinWidth())}
                  />
                </Tooltip>
                <Tooltip title={t("apps.assistantDockBack")}>
                  <Button
                    type="text"
                    size="small"
                    aria-label={t("apps.assistantDockBack")}
                    icon={<PanelRight size={14} />}
                    onClick={dockBack}
                  />
                </Tooltip>
              </>
            ) : (
              !isMobile && (
                <Tooltip title={t("apps.assistantPopOut")}>
                  <Button
                    type="text"
                    size="small"
                    aria-label={t("apps.assistantPopOut")}
                    icon={<Maximize2 size={14} />}
                    onClick={popOut}
                  />
                </Tooltip>
              )
            )}
            <Tooltip title={t("common.close")}>
              <Button
                type="text"
                size="small"
                aria-label={t("common.close")}
                icon={<X size={14} />}
                onClick={onClose}
              />
            </Tooltip>
          </Space>
        </div>
        <div ref={assistantListRef} className={styles.messageList}>
          {assistantLoading ? (
            <div className={styles.loading}>
              <Spin />
            </div>
          ) : (
            <>
              {assistantMsgs.length === 0 && (
                <Text type="secondary" className={styles.empty}>
                  {t("apps.assistantEmpty")}
                </Text>
              )}
              {assistantMsgs.map((item, index) => {
                const isUser = item.role === "user";
                const hasCharts = Boolean(item.charts?.length);
                const streaming =
                  assistantBusy && index === assistantMsgs.length - 1;
                if (isUser) {
                  return (
                    <div key={index} className={styles.userRow}>
                      <div className={`${styles.bubble} ${styles.userBubble}`}>
                        {item.content}
                      </div>
                    </div>
                  );
                }
                return (
                  <div key={index} className={styles.assistantRow}>
                    <span className={styles.avatar} aria-hidden>
                      <Sparkles size={14} />
                    </span>
                    <div className={styles.messageColumn}>
                      <AppAssistantProcess
                        steps={item.process ?? []}
                        streaming={streaming}
                      />
                      <div
                        className={`${styles.bubble} ${styles.assistantBubble}`}
                      >
                        {item.content ? (
                          <Markdown
                            content={item.content}
                            isStreaming={streaming}
                          />
                        ) : streaming ? (
                          <Spin size="small" />
                        ) : hasCharts ? null : (
                          "…"
                        )}
                      </div>
                      {hasCharts ? (
                        <div className={styles.charts}>
                          {item.charts?.map(
                            (chart: AppAssistantChart, chartIndex) => (
                              <Suspense
                                key={`${chart.title}-${chartIndex}`}
                                fallback={<Spin size="small" />}
                              >
                                <AssistantChart chart={chart} />
                              </Suspense>
                            ),
                          )}
                        </div>
                      ) : null}
                      {item.citations?.length ? (
                        <div className={styles.citations}>
                          <Text type="secondary">
                            {t("apps.assistantCitations")}:
                          </Text>
                          {item.citations.slice(0, 5).map((citation) => (
                            <a
                              key={`${citation.table}-${citation.row_id}`}
                              onClick={() => openCitation(citation.table)}
                            >
                              {citation.row_id}
                            </a>
                          ))}
                        </div>
                      ) : null}
                    </div>
                  </div>
                );
              })}
              {assistantError && (
                <Text type="danger" className={styles.error}>
                  {assistantError}
                </Text>
              )}
            </>
          )}
        </div>
        <div className={styles.composer}>
          <Space.Compact style={{ width: "100%" }}>
            <Input
              value={assistantInput}
              onChange={(event) => setAssistantInput(event.target.value)}
              placeholder={t("apps.assistantPlaceholder")}
              maxLength={4000}
              disabled={assistantBusy || assistantLoading}
              onPressEnter={() => void sendAssistant()}
            />
            <Button
              type="primary"
              loading={assistantBusy}
              disabled={assistantLoading || !assistantInput.trim()}
              onClick={() => void sendAssistant()}
            >
              {t("apps.assistantSend")}
            </Button>
          </Space.Compact>
          <Text type="secondary" className={styles.hint}>
            {t("apps.assistantHint")}
          </Text>
        </div>
        <div
          className={styles.resizeHandle}
          data-active={resizeHover || resizing ? "true" : "false"}
          onPointerDown={startResize}
          onPointerMove={moveResize}
          onPointerUp={endResize}
          onPointerCancel={endResize}
          onMouseEnter={() => setResizeHover(true)}
          onMouseLeave={() => setResizeHover(false)}
        />
      </div>
    </>
  );
}
