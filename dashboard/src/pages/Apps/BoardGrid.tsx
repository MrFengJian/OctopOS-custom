import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { Button, Dropdown, Popover, Tooltip, Typography } from "antd";
import {
  AppWindow,
  ArrowDown,
  ArrowUp,
  ExternalLink,
  Layers,
  Lock,
  MoveDiagonal2,
  Unlock,
  X,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import ReactGridLayout, { type Layout } from "react-grid-layout/legacy";
import "react-grid-layout/css/styles.css";
import "react-resizable/css/styles.css";

import MiniAppFrame from "../../components/MiniAppFrame";
import type { AppSummary } from "../../api/modules/apps";
import type { BoardItem } from "../../api/modules/boards";
import {
  BOARD_FALLBACK_ROW_HEIGHT,
  BOARD_GRID_COLS,
  BOARD_MARGIN_Y,
  BOARD_MIN_ITEM_H,
  BOARD_MIN_ITEM_W,
  BOARD_SIZE_PRESETS,
  boardLayerPositions,
  fitBoardRowHeight,
  raiseBoardItem,
  type BoardItemDelta,
  type BoardSizePreset,
} from "./boardLayout";
import styles from "./index.module.less";
import "./boardGrid.css";

const { Text } = Typography;

const MARGIN: readonly [number, number] = [12, BOARD_MARGIN_Y];
/** Below this width the 12-column grid is too dense; stack cells instead. */
const NARROW_PX = 640;

interface Props {
  items: BoardItem[];
  apps: AppSummary[];
  editable?: boolean;
  /** Fired as the grid moves or resizes, before anything is persisted. */
  onLayoutChange?: (items: BoardItem[]) => void;
  /** Fired when a drag or resize gesture finishes. */
  onCommit?: (items: BoardItem[]) => void;
  /** Fired before a drag or resize gesture starts (for undo snapshots). */
  onEditStart?: () => void;
  onResizeApp?: (appId: string, w: number, h: number) => void;
  onToggleLock?: (appId: string) => void;
  /** Move one cell a single layer in the stacking order. */
  onMoveLayer?: (appId: string, direction: 1 | -1) => void;
  /** Move or resize one cell by a keyboard step. */
  onNudge?: (appId: string, delta: BoardItemDelta) => void;
  onOpenApp?: (appId: string) => void;
  onRemoveApp?: (appId: string) => void;
  onComposeMessage?: (agentId: string, text: string) => void;
  /** Extra class for the outer container (presentation mode). */
  className?: string;
}

function toLayout(items: BoardItem[]): Layout {
  return items.map((item) => ({
    i: item.app_id,
    x: item.x,
    y: item.y,
    w: item.w,
    h: item.h,
    minW: BOARD_MIN_ITEM_W,
    minH: BOARD_MIN_ITEM_H,
    static: Boolean(item.locked),
  }));
}

function fromLayout(
  layout: Layout,
  locked: Set<string>,
  zById: Map<string, number>,
): BoardItem[] {
  return layout.map((item) => {
    const z = zById.get(item.i);
    return {
      app_id: item.i,
      x: item.x,
      y: item.y,
      w: item.w,
      h: item.h,
      ...(locked.has(item.i) ? { locked: true } : {}),
      ...(z !== undefined ? { z } : {}),
    };
  });
}

const SIZE_FALLBACKS: Record<string, string> = {
  small: "Small 3×2",
  medium: "Medium 4×3",
  large: "Large 6×4",
  wide: "Full width 12×3",
  tall: "Tall 3×6",
};

function sizeLabel(
  preset: BoardSizePreset,
  t: ReturnType<typeof useTranslation>["t"],
): string {
  return t(
    `apps.board.size${preset.key[0].toUpperCase()}${preset.key.slice(1)}`,
    SIZE_FALLBACKS[preset.key] ?? `${preset.w}×${preset.h}`,
  );
}

function BoardCell({
  app,
  w,
  h,
  locked,
  editable,
  canMoveUp = false,
  canMoveDown = false,
  onResize,
  onToggleLock,
  onMoveLayer,
  onNudge,
  onOpenApp,
  onRemoveApp,
  onComposeMessage,
}: {
  app: AppSummary;
  w: number;
  h: number;
  locked: boolean;
  editable: boolean;
  canMoveUp?: boolean;
  canMoveDown?: boolean;
  onResize?: (appId: string, w: number, h: number) => void;
  onToggleLock?: (appId: string) => void;
  onMoveLayer?: (appId: string, direction: 1 | -1) => void;
  onNudge?: (appId: string, delta: BoardItemDelta) => void;
  onOpenApp?: (appId: string) => void;
  onRemoveApp?: (appId: string) => void;
  onComposeMessage?: (agentId: string, text: string) => void;
}) {
  const { t } = useTranslation();
  const [sizeOpen, setSizeOpen] = useState(false);
  const cellStatic = !editable || locked;
  // Arrow keys move a focused cell by one grid step; Shift+arrows resize it.
  // Header buttons keep their own keyboard behaviour.
  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!onNudge || !editable || locked) return;
    if (event.target !== event.currentTarget) return;
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    let delta: BoardItemDelta;
    switch (event.key) {
      case "ArrowLeft":
        delta = event.shiftKey ? { w: -1 } : { x: -1 };
        break;
      case "ArrowRight":
        delta = event.shiftKey ? { w: 1 } : { x: 1 };
        break;
      case "ArrowUp":
        delta = event.shiftKey ? { h: -1 } : { y: -1 };
        break;
      case "ArrowDown":
        delta = event.shiftKey ? { h: 1 } : { y: 1 };
        break;
      default:
        return;
    }
    event.preventDefault();
    onNudge(app.app_id, delta);
  };
  const sizeMenu = (
    <div className={styles.sizeMenu}>
      {BOARD_SIZE_PRESETS.map((preset) => {
        const active = preset.w === w && preset.h === h;
        return (
          <button
            key={preset.key}
            type="button"
            className={[
              styles.sizeOption,
              active ? styles.sizeOptionActive : "",
            ]
              .filter(Boolean)
              .join(" ")}
            aria-pressed={active}
            onClick={() => {
              onResize?.(app.app_id, preset.w, preset.h);
              setSizeOpen(false);
            }}
          >
            {sizeLabel(preset, t)}
          </button>
        );
      })}
    </div>
  );
  return (
    <div
      className={styles.cell}
      data-app-id={app.app_id}
      tabIndex={editable && !locked && onNudge ? 0 : undefined}
      onKeyDown={handleKeyDown}
    >
      <span
        className={[styles.notchZone, cellStatic ? styles.notchZoneStatic : ""]
          .filter(Boolean)
          .join(" ")}
        aria-hidden
        title={
          locked
            ? t("apps.board.locked", "Locked")
            : t("apps.board.moveHint", "Drag to move")
        }
        data-testid="board-notch"
      />
      <div
        className={[styles.cellHead, cellStatic ? styles.cellHeadStatic : ""]
          .filter(Boolean)
          .join(" ")}
        title={app.name}
        data-testid="board-head"
      >
        <AppWindow size={13} className={styles.cellIcon} />
        <Text ellipsis className={styles.cellTitle}>
          {app.name}
        </Text>
        {editable && onResize && !locked && (
          <Popover
            content={sizeMenu}
            trigger="click"
            placement="bottomRight"
            open={sizeOpen}
            onOpenChange={setSizeOpen}
          >
            <Button
              type="text"
              size="small"
              aria-label={t("apps.board.size", "Size")}
              icon={<MoveDiagonal2 size={13} />}
            />
          </Popover>
        )}
        {editable && onMoveLayer && (
          <Dropdown
            trigger={["click"]}
            placement="bottomRight"
            menu={{
              items: [
                {
                  key: "up",
                  icon: <ArrowUp size={13} />,
                  label: t("apps.board.layerUp", "Move up one layer"),
                  disabled: !canMoveUp,
                },
                {
                  key: "down",
                  icon: <ArrowDown size={13} />,
                  label: t("apps.board.layerDown", "Move down one layer"),
                  disabled: !canMoveDown,
                },
              ],
              onClick: ({ key }) =>
                onMoveLayer(app.app_id, key === "up" ? 1 : -1),
            }}
          >
            <Button
              type="text"
              size="small"
              aria-label={t("apps.board.layer", "Layer")}
              icon={<Layers size={13} />}
            />
          </Dropdown>
        )}
        {editable && onToggleLock && (
          <Tooltip
            title={
              locked
                ? t("apps.board.unlock", "Unlock")
                : t("apps.board.lock", "Lock position and size")
            }
          >
            <Button
              type="text"
              size="small"
              aria-label={
                locked
                  ? t("apps.board.unlock", "Unlock")
                  : t("apps.board.lock", "Lock position and size")
              }
              icon={
                locked ? (
                  <Lock size={13} style={{ color: "var(--fn-color-brand)" }} />
                ) : (
                  <Unlock size={13} />
                )
              }
              onClick={() => onToggleLock(app.app_id)}
            />
          </Tooltip>
        )}
        {onOpenApp && (
          <Tooltip title={t("apps.board.open", "Open detail")}>
            <Button
              type="text"
              size="small"
              aria-label={t("apps.board.open", "Open detail")}
              icon={<ExternalLink size={13} />}
              onClick={() => onOpenApp(app.app_id)}
            />
          </Tooltip>
        )}
        {editable && onRemoveApp && (
          <Tooltip title={t("apps.board.remove", "Remove from board")}>
            <Button
              type="text"
              size="small"
              aria-label={t("apps.board.remove", "Remove from board")}
              icon={<X size={13} />}
              onClick={() => onRemoveApp(app.app_id)}
            />
          </Tooltip>
        )}
      </div>
      <div className={styles.cellBody}>
        <MiniAppFrame
          appId={app.app_id}
          title={app.name}
          fill
          capabilities={app.capabilities}
          onComposeMessage={
            onComposeMessage
              ? (text) => onComposeMessage(app.agent_id, text)
              : undefined
          }
        />
      </div>
    </div>
  );
}

/** A board canvas: react-grid-layout on desktop, a simple stack on phones. */
export default function BoardGrid({
  items,
  apps,
  editable = false,
  onLayoutChange,
  onCommit,
  onEditStart,
  onResizeApp,
  onToggleLock,
  onMoveLayer,
  onNudge,
  onOpenApp,
  onRemoveApp,
  onComposeMessage,
  className,
}: Props) {
  const { t } = useTranslation();
  const byId = new Map(apps.map((app) => [app.app_id, app]));
  const cells = items
    .map((item) => ({ item, app: byId.get(item.app_id) }))
    .filter(
      (entry): entry is { item: BoardItem; app: AppSummary } =>
        entry.app !== undefined,
    );
  const lockedIds = useMemo(
    () =>
      new Set(items.filter((item) => item.locked).map((item) => item.app_id)),
    [items],
  );
  // 0 = bottom layer. Used to enable the per-cell layer menu.
  const layerPositions = useMemo(() => boardLayerPositions(items), [items]);

  const canvasRef = useRef<HTMLDivElement | null>(null);
  const [fill, setFill] = useState({ width: 0, height: 0 });

  // Stacking order per cell. Drag callbacks run between renders, so keep the
  // latest map in a ref: a commit may raise a cell before the parent applies
  // the new items.
  const zById = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of items) {
      if (item.z !== undefined) map.set(item.app_id, item.z);
    }
    return map;
  }, [items]);
  const zByIdRef = useRef(zById);
  zByIdRef.current = zById;
  const activeIdRef = useRef<string | null>(null);

  useEffect(() => {
    const element = canvasRef.current;
    if (!element) return;
    const measure = (rect?: { width: number; height: number }) => {
      const next = rect ?? element.getBoundingClientRect();
      setFill({ width: next.width, height: next.height });
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (rect) measure(rect);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const handleLayoutChange = useCallback(
    (layout: Layout) =>
      onLayoutChange?.(fromLayout(layout, lockedIds, zByIdRef.current)),
    [lockedIds, onLayoutChange],
  );

  // A drag, resize or plain click on a cell header raises the cell when it
  // overlaps a neighbour. Running the raise on stop keeps the persisted
  // stacking order in sync with the final rectangle.
  const handleEditStart = useCallback(
    (appId: string | null | undefined) => {
      activeIdRef.current = appId ?? null;
      onEditStart?.();
    },
    [onEditStart],
  );

  const handleEditStop = useCallback(
    (layout: Layout) => {
      const next = raiseBoardItem(
        fromLayout(layout, lockedIds, zByIdRef.current),
        activeIdRef.current,
      );
      activeIdRef.current = null;
      const nextZ = new Map<string, number>();
      for (const item of next) {
        if (item.z !== undefined) nextZ.set(item.app_id, item.z);
      }
      zByIdRef.current = nextZ;
      onCommit?.(next);
    },
    [lockedIds, onCommit],
  );

  const narrow = fill.width > 0 && fill.width < NARROW_PX;
  const gridWidth = fill.width > 0 ? fill.width : 1280;
  // Stretch the row height so the occupied rows fill the page exactly; a
  // dense board keeps a readable minimum and scrolls instead.
  const rowCount = cells.reduce(
    (max, cell) => Math.max(max, cell.item.y + cell.item.h),
    1,
  );
  const rowHeight =
    fill.height > 0
      ? fitBoardRowHeight(fill.height, rowCount)
      : BOARD_FALLBACK_ROW_HEIGHT;

  return (
    <div
      className={[styles.boardRoot, className].filter(Boolean).join(" ")}
      data-board-root
    >
      <div ref={canvasRef} className={styles.boardFill}>
        {narrow ? (
          <div className={styles.boardStack}>
            {cells.map(({ item, app }) => (
              <div key={app.app_id} className={styles.stackCell}>
                <BoardCell
                  app={app}
                  w={item.w}
                  h={item.h}
                  locked={Boolean(item.locked)}
                  editable={editable}
                  onResize={onResizeApp}
                  onToggleLock={onToggleLock}
                  onOpenApp={onOpenApp}
                  onRemoveApp={onRemoveApp}
                  onComposeMessage={onComposeMessage}
                />
              </div>
            ))}
          </div>
        ) : (
          <ReactGridLayout
            width={gridWidth}
            cols={BOARD_GRID_COLS}
            rowHeight={rowHeight}
            margin={MARGIN}
            containerPadding={[0, 0]}
            layout={toLayout(cells.map((cell) => cell.item))}
            // Free canvas: cells may cover each other; `z` keeps the stacking
            // order, so overlapping does not push neighbours away.
            allowOverlap
            compactType="vertical"
            isDraggable={editable}
            isResizable={editable}
            // Not bounded to the auto-sized grid: vertical growth must be
            // possible, otherwise a cell in the last row cannot get taller.
            resizeHandles={["se"]}
            draggableHandle={`.${styles.notchZone}, .${styles.cellHead}`}
            draggableCancel="button,a,input,textarea,select"
            onLayoutChange={handleLayoutChange}
            onDragStart={(_layout, oldItem) => handleEditStart(oldItem?.i)}
            onResizeStart={(_layout, oldItem) => handleEditStart(oldItem?.i)}
            onDragStop={handleEditStop}
            onResizeStop={handleEditStop}
          >
            {cells.map(({ item, app }) => (
              <div
                key={app.app_id}
                style={item.z !== undefined ? { zIndex: item.z } : undefined}
              >
                <BoardCell
                  app={app}
                  w={item.w}
                  h={item.h}
                  locked={Boolean(item.locked)}
                  editable={editable}
                  canMoveUp={
                    items.length > 1 &&
                    (layerPositions.get(app.app_id) ?? 0) < items.length - 1
                  }
                  canMoveDown={
                    items.length > 1 &&
                    (layerPositions.get(app.app_id) ?? 0) > 0
                  }
                  onResize={onResizeApp}
                  onToggleLock={onToggleLock}
                  onMoveLayer={items.length > 1 ? onMoveLayer : undefined}
                  onNudge={onNudge}
                  onOpenApp={onOpenApp}
                  onRemoveApp={onRemoveApp}
                  onComposeMessage={onComposeMessage}
                />
              </div>
            ))}
          </ReactGridLayout>
        )}
      </div>
      {editable && !narrow && cells.length > 0 && (
        <div className={styles.boardHint}>
          {t(
            "apps.board.dragHint",
            "Drag a cell header to move it; drag its corner to resize.",
          )}
        </div>
      )}
    </div>
  );
}
