import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  Alert,
  Button,
  Drawer,
  Dropdown,
  Empty,
  Form,
  Input,
  Modal,
  Segmented,
  Select,
  Space,
  Spin,
  Tag,
  Tooltip,
  Typography,
  Upload,
} from "antd";
import type { UploadFile } from "antd";
import {
  AppWindow,
  ArchiveRestore,
  Bot,
  ChevronLeft,
  Clock,
  Grid2x2,
  LayoutGrid,
  Maximize2,
  MessageSquareText,
  MoreHorizontal,
  Pencil,
  Plus,
  Share2,
  Table2,
  Trash2,
  Undo2,
  User,
} from "lucide-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { message } from "../../utils/antdMessage";
import { fullscreenContainer } from "../../utils/overlayContainer";

import {
  appsApi,
  appPreviewPath,
  type AppSummary,
  type RestorePreflight,
} from "../../api/modules/apps";
import { getAppsScope } from "../../api";
import {
  boardsApi,
  type BoardDetail,
  type BoardItem,
  type BoardSummary,
} from "../../api/modules/boards";
import PageShell from "../../layouts/PageShell";
import CreateMiniAppModal from "./CreateMiniAppModal";
import AllAppsGallery from "./AllAppsGallery";
import BoardGallery from "./BoardGallery";
import BoardGrid from "./BoardGrid";
import DesktopGrid from "./DesktopGrid";
import {
  addBoardItem,
  autoArrangeBoardLayout,
  placeBoardItem,
} from "./boardLayout";
import {
  APP_BOARD_SPANS,
  DEFAULT_APP_BOARD_SIZE,
  clearAppBoard,
  loadAppBoard,
  type AppBoardSize,
} from "./appBoard";
import { apiErrorMessage, parseApiError } from "../../utils/apiError";
import { formatServerDateTime } from "../../utils/formatMessageTime";
import { useServerTimezone } from "../../hooks/useServerTimezone";
import { useIsMobile } from "../../hooks/useIsMobile";
import { usePreviewImage } from "../../hooks/usePreviewImage";
import { useAgent } from "../../context/AgentContext";
import { useWorkspace } from "../../context/WorkspaceContext";
import styles from "./index.module.less";

const { Text } = Typography;
type AppsView = "board" | "all" | "desktop";

type BoardDialog = { mode: "create" } | { mode: "rename"; board: BoardSummary };

function legacyBoardItems(
  order: string[],
  sizes: Record<string, AppBoardSize>,
): BoardItem[] {
  let x = 0;
  let y = 0;
  let rowHeight = 0;
  return order.map((appId) => {
    const span = APP_BOARD_SPANS[sizes[appId] ?? DEFAULT_APP_BOARD_SIZE];
    const w = Math.min(12, span.cols * 2);
    const h = Math.min(12, span.rows);
    if (x + w > 12) {
      x = 0;
      y += rowHeight;
      rowHeight = 0;
    }
    const item = { app_id: appId, x, y, w, h };
    x += w;
    rowHeight = Math.max(rowHeight, h);
    return item;
  });
}

function sameLayout(left: BoardItem[], right: BoardItem[]): boolean {
  if (left.length !== right.length) return false;
  const signature = (item: BoardItem) =>
    `${item.app_id}:${item.x}:${item.y}:${item.w}:${item.h}:${
      item.locked ? 1 : 0
    }`;
  return (
    left.map(signature).sort().join("|") ===
    right.map(signature).sort().join("|")
  );
}

function permissionLabel(
  permission: AppSummary["permission"],
  t: TFunction<"translation", undefined>,
): string {
  if (permission === "edit_structure") return t("apps.editStructure", "Owner");
  if (permission === "edit_data") return t("apps.editData", "Can append rows");
  return t("apps.viewOnly", "View only");
}

function MiniAppThumb({ app }: { app: AppSummary }) {
  const url = usePreviewImage(
    app.has_preview ? appPreviewPath(app.app_id) : null,
  );
  if (!url) {
    return (
      <div className={styles.thumbEmpty}>
        <AppWindow size={18} strokeWidth={1.4} />
      </div>
    );
  }
  return (
    <img className={styles.thumb} src={url} alt={app.name} draggable={false} />
  );
}

function MetaItem({
  icon,
  children,
}: {
  icon: ReactNode;
  children: ReactNode;
}) {
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 4,
        fontSize: 12,
        color: "var(--fn-text-tertiary)",
        whiteSpace: "nowrap",
      }}
    >
      <span style={{ display: "inline-flex", alignItems: "center" }}>
        {icon}
      </span>
      {children}
    </span>
  );
}

export default function AppsPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { boardId: routeBoardId } = useParams();
  const timeZone = useServerTimezone();
  const isMobile = useIsMobile();
  const { agents } = useAgent();
  const { workspaces } = useWorkspace();
  const portalReadOnly = Boolean(getAppsScope());

  const [apps, setApps] = useState<AppSummary[]>([]);
  const [appsLoading, setAppsLoading] = useState(true);
  const [boards, setBoards] = useState<BoardSummary[]>([]);
  const [boardsLoading, setBoardsLoading] = useState(!portalReadOnly);
  const [activeId, setActiveId] = useState<string | null>(routeBoardId ?? null);
  const [board, setBoard] = useState<BoardDetail | null>(null);
  const [items, setItems] = useState<BoardItem[]>([]);
  const [detailLoading, setDetailLoading] = useState<boolean>(
    Boolean(routeBoardId),
  );
  const [bootReady, setBootReady] = useState(false);
  const [saving, setSaving] = useState(false);
  const [undoDepth, setUndoDepth] = useState(0);
  const [boardPreviews, setBoardPreviews] = useState<
    Record<string, BoardDetail>
  >({});
  const allAppsVisible = location.pathname === "/apps/all";
  const desktopVisible = location.pathname === "/apps/desktop";
  const viewValue: AppsView = allAppsVisible
    ? "all"
    : desktopVisible
    ? "desktop"
    : "board";
  const changeView = useCallback(
    (next: AppsView) => {
      if (next === "all") navigate("/apps/all");
      else if (next === "desktop") navigate("/apps/desktop");
      else navigate("/apps");
    },
    [navigate],
  );

  const boardRef = useRef<BoardDetail | null>(null);
  const itemsRef = useRef<BoardItem[]>([]);
  /** Snapshots for the last layout edits, newest last (max 20). */
  const historyRef = useRef<BoardItem[][]>([]);
  /** Apps the caller can currently open; stale board cells are dropped. */
  const availableAppsRef = useRef<Set<string>>(new Set());
  const pendingRef = useRef<BoardItem[] | null>(null);
  const savingRef = useRef(false);
  const bootedRef = useRef(false);

  const [catalogOpen, setCatalogOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [restoreOpen, setRestoreOpen] = useState(false);
  const [restoreFiles, setRestoreFiles] = useState<UploadFile[]>([]);
  const [restoreSaving, setRestoreSaving] = useState(false);
  const [restoreReport, setRestoreReport] = useState<RestorePreflight | null>(
    null,
  );
  const [restoreForm] = Form.useForm<{ agent_id: string }>();
  const [dialog, setDialog] = useState<BoardDialog | null>(null);
  const [dialogSaving, setDialogSaving] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);
  const [shareWorkspaceId, setShareWorkspaceId] = useState<string | null>(null);
  const [shareSaving, setShareSaving] = useState(false);
  const [boardForm] = Form.useForm<{ name: string; description?: string }>();
  const teamWorkspaces = workspaces.filter(
    (workspace) => workspace.kind === "team" && workspace.status === "active",
  );
  const sharedWorkspace = workspaces.find(
    (workspace) => workspace.workspace_id === board?.workspace_id,
  );

  const applyBoard = useCallback((detail: BoardDetail) => {
    const items = detail.layout.items.filter((item) =>
      availableAppsRef.current.has(item.app_id),
    );
    const clean: BoardDetail = {
      ...detail,
      layout: { ...detail.layout, items },
    };
    boardRef.current = clean;
    setBoard(clean);
    itemsRef.current = items;
    setItems(items);
    setBoardPreviews((prev) => ({ ...prev, [detail.board_id]: clean }));
    setBoards((prev) =>
      prev.map((item) =>
        item.board_id === detail.board_id ? { ...detail } : item,
      ),
    );
  }, []);

  const flush = useCallback(async () => {
    const current = boardRef.current;
    if (!current || savingRef.current) return;
    savingRef.current = true;
    setSaving(true);
    try {
      for (;;) {
        // Re-read on every pass: the user may switch boards while a save is
        // in flight, and the queued items then belong to the new board.
        const boardNow = boardRef.current;
        if (!boardNow) break;
        const next = pendingRef.current;
        if (!next) break;
        pendingRef.current = null;
        if (sameLayout(next, boardNow.layout.items)) continue;
        try {
          const saved = await boardsApi.setLayout(boardNow.board_id, {
            version: boardNow.version,
            items: next,
          });
          // The user may have switched boards while the save was in flight.
          if (boardRef.current?.board_id === boardNow.board_id) {
            applyBoard(saved);
          }
        } catch (err) {
          pendingRef.current = null;
          const parsed = parseApiError(err);
          if (parsed?.code === "BOARD_CONFLICT") {
            message.warning(
              t(
                "apps.board.conflict",
                "This board changed elsewhere; reloaded the latest layout.",
              ),
            );
            try {
              const latest = await boardsApi.get(boardNow.board_id);
              if (boardRef.current?.board_id === boardNow.board_id) {
                applyBoard(latest);
              }
            } catch {
              /* the next reload will retry */
            }
          } else {
            message.error(
              apiErrorMessage(
                err,
                t("apps.board.saveFailed", "Could not save the board"),
                t,
              ),
            );
          }
          break;
        }
      }
    } finally {
      savingRef.current = false;
      setSaving(false);
      // An edit queued between the last loop check and this point still
      // needs a save.
      if (pendingRef.current) void flush();
    }
  }, [applyBoard, t]);

  const queueSave = useCallback(
    (next: BoardItem[]) => {
      // A deleted app (or one whose access was revoked) must not block the
      // rest of the layout from saving — the API rejects unknown app ids.
      pendingRef.current = next.filter((item) =>
        availableAppsRef.current.has(item.app_id),
      );
      void flush();
    },
    [flush],
  );

  // Boot: load the catalog and boards, create the first board, and move any
  // browser-local pins from the pre-server workbench onto it.
  useEffect(() => {
    if (bootedRef.current) return;
    bootedRef.current = true;
    let alive = true;
    (async () => {
      try {
        const [appList, boardList] = portalReadOnly
          ? [await appsApi.list(), [] as BoardSummary[]]
          : await Promise.all([appsApi.list(), boardsApi.list()]);
        if (!alive) return;
        availableAppsRef.current = new Set(
          appList.apps.map((app) => app.app_id),
        );
        setApps(appList.apps);
        let list = boardList;
        if (!portalReadOnly && list.length === 0) {
          const created = await boardsApi.create({
            name: t("apps.board.defaultName", "My board"),
          });
          if (!alive) return;
          list = [created];
          const legacy = loadAppBoard();
          const available = new Set(appList.apps.map((app) => app.app_id));
          const pinned = legacy.order.filter((appId) => available.has(appId));
          if (pinned.length > 0) {
            try {
              const saved = await boardsApi.setLayout(created.board_id, {
                version: created.version,
                items: legacyBoardItems(pinned, legacy.sizes),
              });
              clearAppBoard();
              list = [saved];
            } catch {
              /* an empty board is still usable; pins can be re-added */
            }
          }
        }
        if (!alive) return;
        setBoards(list);
        // Landing on /apps shows the gallery; only an explicit board route
        // (or a card click) selects a board.
      } catch (err) {
        if (alive) {
          message.error(apiErrorMessage(err, t("apps.loadFailed"), t));
        }
      } finally {
        if (alive) {
          setAppsLoading(false);
          setBoardsLoading(false);
          setBootReady(true);
        }
      }
    })();
    return () => {
      alive = false;
    };
  }, [portalReadOnly, t]);

  // Each board has a stable URL so multiple tabs (or a shared link) can open
  // different boards side by side. /apps itself is the gallery.
  useEffect(() => {
    if (routeBoardId) {
      if (routeBoardId !== activeId) setActiveId(routeBoardId);
      return;
    }
    if (activeId !== null) {
      setActiveId(null);
      boardRef.current = null;
      setBoard(null);
      setItems([]);
      setDetailLoading(false);
    }
  }, [routeBoardId, activeId]);

  const selectBoard = useCallback(
    (value: string) => {
      setActiveId(value);
      navigate(`/apps/boards/${encodeURIComponent(value)}`);
    },
    [navigate],
  );

  const openBoardGallery = useCallback(() => {
    navigate("/apps");
  }, [navigate]);

  const galleryVisible = !routeBoardId && !allAppsVisible && !desktopVisible;
  const boardDetailVisible = Boolean(routeBoardId);

  // Gallery thumbnails need each board's real layout. Fetch them lazily once
  // the gallery is visible; failures leave a plain empty canvas on the card.
  useEffect(() => {
    if (!bootReady || !galleryVisible) return;
    const pending = boards.filter((item) => !boardPreviews[item.board_id]);
    if (pending.length === 0) return;
    let alive = true;
    void Promise.all(
      pending.map(async (item) => {
        try {
          return [item.board_id, await boardsApi.get(item.board_id)] as const;
        } catch {
          return null;
        }
      }),
    ).then((entries) => {
      if (!alive) return;
      const loaded: Record<string, BoardDetail> = {};
      for (const entry of entries) {
        if (entry) loaded[entry[0]] = entry[1];
      }
      if (Object.keys(loaded).length > 0) {
        setBoardPreviews((prev) => ({ ...prev, ...loaded }));
      }
    });
    return () => {
      alive = false;
    };
  }, [boardPreviews, boards, bootReady, galleryVisible]);

  // Load the selected board. A board just created is already in `boardRef`,
  // so skip the redundant fetch.
  useEffect(() => {
    // Wait for the catalog first: applyBoard drops cells whose app is not
    // loaded yet, and a board URL can resolve before the app list arrives.
    if (!bootReady) return;
    pendingRef.current = null;
    historyRef.current = [];
    setUndoDepth(0);
    if (!activeId) {
      boardRef.current = null;
      setBoard(null);
      setItems([]);
      setDetailLoading(false);
      return;
    }
    if (boardRef.current?.board_id === activeId) {
      setDetailLoading(false);
      return;
    }
    let alive = true;
    setDetailLoading(true);
    boardsApi
      .get(activeId)
      .then((detail) => {
        if (alive) applyBoard(detail);
      })
      .catch((err) => {
        if (!alive) return;
        message.error(
          apiErrorMessage(
            err,
            t("apps.board.loadFailed", "Could not load this board"),
            t,
          ),
        );
        boardRef.current = null;
        setBoard(null);
        setItems([]);
      })
      .finally(() => {
        if (alive) setDetailLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [activeId, applyBoard, bootReady, t]);

  const openApp = useCallback(
    (appId: string) => navigate(`/apps/${appId}`),
    [navigate],
  );

  const composeMessage = useCallback(
    (agentId: string, text: string) => {
      if (!text.trim()) return;
      navigate(`/chat/${encodeURIComponent(agentId)}`, {
        state: { prefillInput: text },
      });
    },
    [navigate],
  );

  const snapshot = useCallback(() => {
    historyRef.current = [
      ...historyRef.current.slice(-19),
      itemsRef.current.map((item) => ({ ...item })),
    ];
    setUndoDepth(historyRef.current.length);
  }, []);

  const undoLayout = useCallback(() => {
    const previous = historyRef.current.pop();
    setUndoDepth(historyRef.current.length);
    if (!previous) return;
    itemsRef.current = previous;
    setItems(previous);
    queueSave(previous);
    message.success(t("apps.board.undoDone", "Undid the last layout change"));
  }, [queueSave, t]);

  const pinApp = useCallback(
    (appId: string) => {
      const current = boardRef.current;
      if (!current) return;
      if (itemsRef.current.some((item) => item.app_id === appId)) return;
      snapshot();
      const next = addBoardItem(itemsRef.current, appId);
      itemsRef.current = next;
      setItems(next);
      queueSave(next);
    },
    [queueSave, snapshot],
  );

  const unpinApp = useCallback(
    (appId: string) => {
      if (!boardRef.current) return;
      snapshot();
      const next = itemsRef.current.filter((item) => item.app_id !== appId);
      itemsRef.current = next;
      setItems(next);
      queueSave(next);
    },
    [queueSave, snapshot],
  );

  const onGridLayoutChange = useCallback((next: BoardItem[]) => {
    itemsRef.current = next;
    setItems(next);
  }, []);

  const onGridCommit = useCallback(
    (next: BoardItem[]) => {
      itemsRef.current = next;
      setItems(next);
      queueSave(next);
    },
    [queueSave],
  );

  const applySizePreset = useCallback(
    (appId: string, w: number, h: number) => {
      if (!boardRef.current) return;
      const target = itemsRef.current.find((item) => item.app_id === appId);
      if (!target || target.locked) return;
      snapshot();
      const next = placeBoardItem(itemsRef.current, appId, w, h);
      itemsRef.current = next;
      setItems(next);
      queueSave(next);
    },
    [queueSave, snapshot],
  );

  const toggleAppLock = useCallback(
    (appId: string) => {
      if (!boardRef.current) return;
      snapshot();
      const next = itemsRef.current.map((item) =>
        item.app_id === appId
          ? { ...item, locked: item.locked ? undefined : true }
          : item,
      );
      itemsRef.current = next;
      setItems(next);
      queueSave(next);
    },
    [queueSave, snapshot],
  );

  const arrangeBoard = useCallback(() => {
    if (!boardRef.current || itemsRef.current.length === 0) return;
    snapshot();
    const next = autoArrangeBoardLayout(itemsRef.current);
    itemsRef.current = next;
    setItems(next);
    queueSave(next);
    message.success(
      t("apps.board.arrangeDone", "Board arranged; undo it from the toolbar"),
    );
  }, [queueSave, snapshot, t]);

  const openCreateBoard = () => {
    boardForm.resetFields();
    setDialog({ mode: "create" });
  };

  const openRenameBoard = () => {
    const current = boardRef.current;
    if (!current) return;
    boardForm.setFieldsValue({
      name: current.name,
      description: current.description,
    });
    setDialog({ mode: "rename", board: current });
  };

  const submitBoardDialog = async () => {
    if (!dialog) return;
    const values = await boardForm.validateFields();
    setDialogSaving(true);
    try {
      if (dialog.mode === "create") {
        const created = await boardsApi.create({
          name: values.name.trim(),
          description: (values.description ?? "").trim(),
        });
        setBoards((prev) => [created, ...prev]);
        setBoardPreviews((prev) => ({
          ...prev,
          [created.board_id]: created,
        }));
        setActiveId(created.board_id);
        applyBoard(created);
        navigate(`/apps/boards/${encodeURIComponent(created.board_id)}`);
      } else {
        const updated = await boardsApi.update(dialog.board.board_id, {
          name: values.name.trim(),
        });
        applyBoard(updated);
      }
      setDialog(null);
      boardForm.resetFields();
    } catch (err) {
      message.error(
        apiErrorMessage(
          err,
          t("apps.board.saveFailed", "Could not save the board"),
          t,
        ),
      );
    } finally {
      setDialogSaving(false);
    }
  };

  const openShareBoard = () => {
    const current = boardRef.current;
    if (!current) return;
    setShareWorkspaceId(
      current.workspace_id ?? teamWorkspaces[0]?.workspace_id ?? null,
    );
    setShareOpen(true);
  };

  const submitShareBoard = async () => {
    const current = boardRef.current;
    if (!current || !shareWorkspaceId) return;
    setShareSaving(true);
    try {
      applyBoard(await boardsApi.share(current.board_id, shareWorkspaceId));
      setShareOpen(false);
      message.success(
        t("apps.board.shareDone", "Board shared with the workspace"),
      );
    } catch (err) {
      message.error(
        apiErrorMessage(
          err,
          t("apps.board.shareFailed", "Could not share the board"),
          t,
        ),
      );
    } finally {
      setShareSaving(false);
    }
  };

  const submitUnshareBoard = async () => {
    const current = boardRef.current;
    if (!current) return;
    setShareSaving(true);
    try {
      applyBoard(await boardsApi.unshare(current.board_id));
      setShareOpen(false);
      message.success(t("apps.board.unshareDone", "Board is private again"));
    } catch (err) {
      message.error(
        apiErrorMessage(
          err,
          t("apps.board.shareFailed", "Could not share the board"),
          t,
        ),
      );
    } finally {
      setShareSaving(false);
    }
  };

  const confirmDeleteBoard = () => {
    const current = boardRef.current;
    if (!current) return;
    Modal.confirm({
      getContainer: fullscreenContainer,
      title: t("apps.board.delete", "Delete board"),
      content: t(
        "apps.board.deleteConfirm",
        "Delete “{{name}}”? The MiniApps on it are kept.",
        { name: current.name },
      ),
      okText: t("common.delete", "Delete"),
      okButtonProps: { danger: true },
      cancelText: t("common.cancel", "Cancel"),
      onOk: async () => {
        try {
          await boardsApi.remove(current.board_id);
          const rest = boards.filter(
            (item) => item.board_id !== current.board_id,
          );
          setBoards(rest);
          setBoardPreviews((prev) => {
            const next = { ...prev };
            delete next[current.board_id];
            return next;
          });
          const nextId =
            activeId === current.board_id
              ? rest[0]?.board_id ?? null
              : activeId;
          setActiveId(nextId);
          navigate(
            nextId ? `/apps/boards/${encodeURIComponent(nextId)}` : "/apps",
            { replace: true },
          );
        } catch (err) {
          message.error(
            apiErrorMessage(
              err,
              t("apps.board.deleteFailed", "Could not delete the board"),
              t,
            ),
          );
          throw err;
        }
      },
    });
  };

  const openPresent = () => {
    const current = boardRef.current;
    if (!current || itemsRef.current.length === 0) return;
    window.open(
      `/apps/boards/${encodeURIComponent(current.board_id)}/view`,
      "_blank",
      "noopener,noreferrer",
    );
  };

  const openRestore = () => {
    setRestoreOpen(true);
    setRestoreFiles([]);
    setRestoreReport(null);
    restoreForm.resetFields();
    const first = agents[0]?.agent_id;
    if (first) restoreForm.setFieldsValue({ agent_id: first });
  };

  const submitRestore = async () => {
    const values = await restoreForm.validateFields();
    const file = restoreFiles[0]?.originFileObj;
    if (!file) {
      message.warning(t("apps.restoreFileRequired"));
      return;
    }
    setRestoreSaving(true);
    setRestoreReport(null);
    try {
      const report = await appsApi.preflightRestore(values.agent_id, file);
      setRestoreReport(report);
      if (!report.can_restore) {
        message.error(
          t("apps.restoreCheckBlocked", { count: report.error_count }),
        );
        return;
      }
      const finish = async () => {
        setRestoreSaving(true);
        try {
          const detail = await appsApi.restore(values.agent_id, file);
          setRestoreOpen(false);
          navigate(`/apps/${detail.app_id}`);
        } catch (err) {
          message.error(apiErrorMessage(err, t("apps.loadFailed"), t));
        } finally {
          setRestoreSaving(false);
        }
      };
      if (report.warning_count > 0) {
        setRestoreSaving(false);
        Modal.confirm({
          title: t("apps.restoreWarningsConfirmTitle"),
          content: (
            <div>
              <p>
                {t("apps.restoreWarningsConfirm", {
                  count: report.warning_count,
                })}
              </p>
              <ul style={{ margin: 0, paddingInlineStart: 18 }}>
                {report.issues.map((issue, index) => (
                  <li key={`${issue.code}-${issue.name}-${index}`}>
                    {issue.component}
                    {issue.name ? ` / ${issue.name}` : ""}: {issue.message}
                    {issue.action ? ` — ${issue.action}` : ""}
                  </li>
                ))}
              </ul>
            </div>
          ),
          okText: t("apps.restoreAnyway"),
          cancelText: t("common.cancel", "Cancel"),
          onOk: finish,
        });
        return;
      }
      await finish();
    } catch (err) {
      message.error(apiErrorMessage(err, t("apps.loadFailed"), t));
    } finally {
      setRestoreSaving(false);
    }
  };

  const boardMenu = {
    items: [
      {
        key: "new",
        icon: <Plus size={14} />,
        label: t("apps.board.new", "New board"),
      },
      {
        key: "rename",
        icon: <Pencil size={14} />,
        label: t("apps.board.rename", "Rename board"),
        disabled: !board,
      },
      {
        key: "share",
        icon: <Share2 size={14} />,
        label: t("apps.board.share", "Share with workspace"),
        disabled: !board || teamWorkspaces.length === 0,
      },
      {
        key: "delete",
        icon: <Trash2 size={14} />,
        label: t("apps.board.delete", "Delete board"),
        danger: true,
        disabled: !board,
      },
      { type: "divider" as const },
      {
        key: "arrange",
        icon: <Grid2x2 size={14} />,
        label: t("apps.board.arrange", "Auto-arrange"),
        disabled: items.length === 0,
      },
      {
        key: "undo",
        icon: <Undo2 size={14} />,
        label: t("apps.board.undo", "Undo the last layout change"),
        disabled: undoDepth === 0,
      },
    ],
    onClick: ({ key }: { key: string }) => {
      if (key === "new") openCreateBoard();
      else if (key === "rename") openRenameBoard();
      else if (key === "share") openShareBoard();
      else if (key === "delete") confirmDeleteBoard();
      else if (key === "arrange") arrangeBoard();
      else if (key === "undo") undoLayout();
    },
  };

  const loading =
    appsLoading ||
    (!allAppsVisible && !desktopVisible && boardsLoading && !galleryVisible);
  const pinned = new Set(items.map((item) => item.app_id));
  const moreMenu = {
    items: [
      {
        key: "restore",
        icon: <ArchiveRestore size={14} />,
        label: t("apps.restoreBackup", "Restore backup"),
      },
    ],
    onClick: ({ key }: { key: string }) => {
      if (key === "restore") openRestore();
    },
  };

  return (
    <PageShell
      flush
      fill
      title={t("apps.title", "Workbench")}
      subtitle={t("apps.subtitle", "MiniApps built by your agents")}
      actions={
        portalReadOnly ? undefined : (
          <Space wrap size={12} align="center">
            <Segmented
              value={viewValue}
              onChange={(value) => changeView(value as AppsView)}
              options={[
                {
                  label: t("apps.viewMode.board", "Board"),
                  value: "board",
                },
                {
                  label: t("apps.viewMode.all", "All MiniApps"),
                  value: "all",
                },
                {
                  label: t("apps.viewMode.desktop", "Desktop"),
                  value: "desktop",
                },
              ]}
            />
            <Button type="primary" onClick={() => setCreateOpen(true)}>
              {t("apps.create.button", "New MiniApp")}
            </Button>
            <Dropdown menu={moreMenu} trigger={["click"]}>
              <Button
                type="text"
                aria-label={t("common.more", "More")}
                icon={<MoreHorizontal size={16} />}
              />
            </Dropdown>
          </Space>
        )
      }
    >
      {boardDetailVisible && (
        <div className={styles.boardToolbar}>
          <Space.Compact>
            <Tooltip title={t("apps.board.backToBoards", "Back to boards")}>
              <Button
                aria-label={t("apps.board.backToBoards", "Back to boards")}
                icon={<ChevronLeft size={16} />}
                onClick={openBoardGallery}
              >
                {isMobile
                  ? null
                  : t("apps.board.backToBoards", "Back to boards")}
              </Button>
            </Tooltip>
            {boards.length > 0 && (
              <Select
                aria-label={t("apps.board.select", "Switch board")}
                value={activeId ?? undefined}
                style={{
                  minWidth: isMobile ? 120 : 160,
                  maxWidth: isMobile ? 160 : 240,
                }}
                options={boards.map((item) => ({
                  value: item.board_id,
                  label: item.name,
                }))}
                onChange={selectBoard}
              />
            )}
          </Space.Compact>
          <Space size={6} align="center">
            {saving && (
              <Text className={styles.savingHint}>
                {t("apps.board.saving", "Saving…")}
              </Text>
            )}
            <Tooltip
              title={t(
                "apps.board.presentHint",
                "Open fullscreen in a new tab",
              )}
            >
              <Button
                icon={<Maximize2 size={16} />}
                aria-label={t("apps.board.present", "Fullscreen")}
                disabled={items.length === 0}
                onClick={openPresent}
              >
                {isMobile ? null : t("apps.board.present", "Fullscreen")}
              </Button>
            </Tooltip>
            <Button
              icon={<LayoutGrid size={16} />}
              aria-label={t("apps.board.addExisting", "Add existing")}
              onClick={() => setCatalogOpen(true)}
            >
              {isMobile ? null : t("apps.board.addExisting", "Add existing")}
            </Button>
            <Dropdown menu={boardMenu} trigger={["click"]}>
              <Button
                type="text"
                aria-label={t("apps.board.menu", "Board menu")}
                icon={<MoreHorizontal size={16} />}
              />
            </Dropdown>
          </Space>
        </div>
      )}
      {loading ? (
        <div className={styles.boardState}>
          <Spin />
        </div>
      ) : allAppsVisible ? (
        apps.length === 0 ? (
          <div className={styles.boardState}>
            <Empty
              image={<AppWindow size={48} strokeWidth={1.2} opacity={0.45} />}
              description={t("apps.empty", "No MiniApps yet.")}
            >
              {!portalReadOnly && (
                <Button type="primary" onClick={() => setCreateOpen(true)}>
                  {t("apps.create.button", "Create MiniApp")}
                </Button>
              )}
            </Empty>
          </div>
        ) : (
          <AllAppsGallery apps={apps} timeZone={timeZone} onOpen={openApp} />
        )
      ) : desktopVisible ? (
        <DesktopGrid apps={apps} autoFullscreen />
      ) : galleryVisible ? (
        <BoardGallery
          boards={boards}
          apps={apps}
          previews={boardPreviews}
          loading={boardsLoading}
          timeZone={timeZone}
          onOpen={selectBoard}
          onCreate={openCreateBoard}
        />
      ) : apps.length === 0 ? (
        <div className={styles.boardState}>
          <Empty
            image={<AppWindow size={48} strokeWidth={1.2} opacity={0.45} />}
            description={
              <Space direction="vertical" size={4}>
                <Text>{t("apps.empty", "No MiniApps yet.")}</Text>
                <Text type="secondary">
                  {t(
                    "apps.emptyHint",
                    'Try: "make a reading list with title, author and status"',
                  )}
                </Text>
              </Space>
            }
          >
            {!portalReadOnly && (
              <Space>
                <Button type="primary" onClick={() => setCreateOpen(true)}>
                  {t("apps.create.button", "Create MiniApp")}
                </Button>
                <Button
                  icon={<MessageSquareText size={16} />}
                  onClick={() => navigate("/chat")}
                >
                  {t("apps.openChat", "Open chat")}
                </Button>
              </Space>
            )}
          </Empty>
        </div>
      ) : !board ? (
        detailLoading ? (
          <div className={styles.boardState}>
            <Spin />
          </div>
        ) : (
          <div className={styles.boardEmpty}>
            <Space direction="vertical" size={12}>
              <Text>{t("apps.board.none", "No board yet.")}</Text>
              <Button type="primary" onClick={openCreateBoard}>
                {t("apps.board.new", "New board")}
              </Button>
            </Space>
          </div>
        )
      ) : items.length === 0 ? (
        <div className={styles.boardEmpty}>
          {t(
            "apps.board.empty",
            "No MiniApp on the board yet. Open “All MiniApps” at the top right to pin some.",
          )}
        </div>
      ) : (
        <BoardGrid
          items={items}
          apps={apps}
          editable
          onLayoutChange={onGridLayoutChange}
          onCommit={onGridCommit}
          onEditStart={snapshot}
          onResizeApp={applySizePreset}
          onToggleLock={toggleAppLock}
          onOpenApp={openApp}
          onRemoveApp={unpinApp}
          onComposeMessage={composeMessage}
        />
      )}

      <Drawer
        title={t("apps.all.title", "Add MiniApps")}
        open={catalogOpen}
        onClose={() => setCatalogOpen(false)}
        width="min(560px, 100vw)"
        styles={{ body: { padding: 12 } }}
        extra={
          <Button
            type="text"
            size="small"
            icon={<ArchiveRestore size={14} />}
            onClick={() => {
              setCatalogOpen(false);
              openRestore();
            }}
          >
            {t("apps.restoreBackup", "Restore backup")}
          </Button>
        }
      >
        <div className={styles.list}>
          {apps.map((app) => {
            const onBoard = pinned.has(app.app_id);
            return (
              <div key={app.app_id} className={styles.listRow}>
                <MiniAppThumb app={app} />
                <div className={styles.listMain}>
                  <Space size={8} align="start">
                    <Text strong ellipsis={{ tooltip: app.name }}>
                      {app.name}
                    </Text>
                    {app.permission !== "edit_structure" && (
                      <Tag color="blue" style={{ marginInlineEnd: 0 }}>
                        {permissionLabel(app.permission, t)}
                      </Tag>
                    )}
                  </Space>
                  <Text
                    type="secondary"
                    ellipsis={{ tooltip: app.description }}
                    style={{ fontSize: 12 }}
                  >
                    {app.description || "—"}
                  </Text>
                  <Space size={12} wrap className={styles.listMeta}>
                    <MetaItem
                      icon={<User size={12} color="var(--fn-color-brand)" />}
                    >
                      {t("apps.createdBy", "Created by {{name}}", {
                        name: app.owner_username || "—",
                      })}
                    </MetaItem>
                    <MetaItem
                      icon={<Bot size={12} color="var(--fn-color-info)" />}
                    >
                      {app.agent_name || app.agent_id}
                    </MetaItem>
                    <MetaItem
                      icon={<Table2 size={12} color="var(--fn-color-info)" />}
                    >
                      {t("apps.rows", "{{count}} rows", {
                        count: app.row_count,
                      })}
                    </MetaItem>
                    <MetaItem icon={<Clock size={12} />}>
                      {formatServerDateTime(app.updated_at, timeZone)}
                    </MetaItem>
                  </Space>
                </div>
                <Space>
                  {onBoard ? (
                    <Button onClick={() => unpinApp(app.app_id)}>
                      {t("apps.board.remove", "Remove from board")}
                    </Button>
                  ) : (
                    <Button
                      type="primary"
                      disabled={!board}
                      onClick={() => pinApp(app.app_id)}
                    >
                      {t("apps.board.add", "Pin to board")}
                    </Button>
                  )}
                  <Button onClick={() => openApp(app.app_id)}>
                    {t("apps.board.open", "Open detail")}
                  </Button>
                </Space>
              </div>
            );
          })}
        </div>
      </Drawer>

      <Modal
        title={
          dialog?.mode === "create"
            ? t("apps.board.createTitle", "New board")
            : t("apps.board.renameTitle", "Rename board")
        }
        open={dialog !== null}
        onCancel={() => {
          setDialog(null);
          boardForm.resetFields();
        }}
        onOk={() => void submitBoardDialog()}
        okText={
          dialog?.mode === "create"
            ? t("apps.board.new", "New board")
            : t("common.save", "Save")
        }
        cancelText={t("common.cancel", "Cancel")}
        confirmLoading={dialogSaving}
        destroyOnHidden
      >
        <Form form={boardForm} layout="vertical">
          <Form.Item
            name="name"
            label={t("apps.board.nameLabel", "Board name")}
            rules={[
              {
                required: true,
                whitespace: true,
                message: t("apps.board.nameRequired", "Enter a board name"),
              },
            ]}
          >
            <Input maxLength={100} />
          </Form.Item>
          {dialog?.mode === "create" && (
            <Form.Item
              name="description"
              label={t("apps.board.descriptionLabel", "Description")}
            >
              <Input.TextArea maxLength={500} rows={2} />
            </Form.Item>
          )}
        </Form>
      </Modal>

      <Modal
        title={t("apps.board.shareTitle", "Share board")}
        open={shareOpen}
        onCancel={() => setShareOpen(false)}
        destroyOnHidden
        footer={
          board?.visibility === "workspace"
            ? [
                <Button key="close" onClick={() => setShareOpen(false)}>
                  {t("common.close", "Close")}
                </Button>,
                <Button
                  key="unshare"
                  danger
                  loading={shareSaving}
                  onClick={() => void submitUnshareBoard()}
                >
                  {t("apps.board.unshare", "Stop sharing")}
                </Button>,
              ]
            : [
                <Button key="cancel" onClick={() => setShareOpen(false)}>
                  {t("common.cancel", "Cancel")}
                </Button>,
                <Button
                  key="share"
                  type="primary"
                  loading={shareSaving}
                  disabled={!shareWorkspaceId}
                  onClick={() => void submitShareBoard()}
                >
                  {t("apps.board.share", "Share with workspace")}
                </Button>,
              ]
        }
      >
        <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          {board?.visibility === "workspace" ? (
            <span>
              {t("apps.board.sharedTo", "Shared with {{name}}", {
                name: sharedWorkspace?.name || board.workspace_id,
              })}
            </span>
          ) : teamWorkspaces.length === 0 ? (
            <span>
              {t(
                "apps.board.noTeamWorkspace",
                "Create or join a team workspace before sharing a board.",
              )}
            </span>
          ) : (
            <Select
              value={shareWorkspaceId ?? undefined}
              placeholder={t(
                "apps.board.sharePickWorkspace",
                "Choose a team workspace",
              )}
              options={teamWorkspaces.map((workspace) => ({
                value: workspace.workspace_id,
                label: workspace.name || workspace.workspace_id,
              }))}
              onChange={setShareWorkspaceId}
            />
          )}
          <span style={{ opacity: 0.65 }}>
            {t(
              "apps.board.shareHint",
              "Members see the board read-only, and only the MiniApps they can already open.",
            )}
          </span>
        </div>
      </Modal>

      <CreateMiniAppModal
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        onCreated={(appId) => {
          setCreateOpen(false);
          navigate(`/apps/${appId}`);
        }}
      />

      <Modal
        title={t("apps.restoreBackup", "Restore backup")}
        open={restoreOpen}
        onCancel={() => setRestoreOpen(false)}
        onOk={() => void submitRestore()}
        okText={t("apps.restoreBackup", "Restore backup")}
        cancelText={t("common.cancel", "Cancel")}
        confirmLoading={restoreSaving}
        destroyOnHidden
      >
        <Form form={restoreForm} layout="vertical">
          <Form.Item
            name="agent_id"
            label={t("apps.agentLabel", "Owning agent")}
            rules={[{ required: true }]}
          >
            <Select
              options={agents.map((agent) => ({
                value: agent.agent_id,
                label: agent.name,
              }))}
              onChange={() => setRestoreReport(null)}
            />
          </Form.Item>
          <Form.Item label={t("apps.restoreFile", "Backup file")}>
            <Upload
              accept=".zip"
              maxCount={1}
              fileList={restoreFiles}
              beforeUpload={() => false}
              onChange={({ fileList }) => {
                setRestoreFiles(fileList);
                setRestoreReport(null);
              }}
            >
              <Button>{t("apps.chooseFile", "Choose file")}</Button>
            </Upload>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {t("apps.restoreHint", "Restores the MiniApp as a new app.")}
            </Text>
          </Form.Item>
          {restoreReport && (
            <Alert
              type={
                !restoreReport.can_restore
                  ? "error"
                  : restoreReport.warning_count > 0
                  ? "warning"
                  : "success"
              }
              showIcon
              message={
                !restoreReport.can_restore
                  ? t("apps.restoreCheckBlocked", {
                      count: restoreReport.error_count,
                    })
                  : restoreReport.warning_count > 0
                  ? t("apps.restoreCheckWarnings", {
                      count: restoreReport.warning_count,
                    })
                  : t("apps.restoreCheckPassed")
              }
              description={
                restoreReport.issues.length > 0 ? (
                  <ul style={{ margin: 0, paddingInlineStart: 18 }}>
                    {restoreReport.issues.map((issue, index) => (
                      <li key={`${issue.code}-${issue.name}-${index}`}>
                        {issue.component}
                        {issue.name ? ` / ${issue.name}` : ""}: {issue.message}
                        {issue.action ? ` — ${issue.action}` : ""}
                      </li>
                    ))}
                  </ul>
                ) : undefined
              }
            />
          )}
        </Form>
      </Modal>
    </PageShell>
  );
}
