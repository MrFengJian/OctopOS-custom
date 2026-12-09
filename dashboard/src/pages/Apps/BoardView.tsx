import { useCallback, useEffect, useRef, useState } from "react";
import { Button, Dropdown, Empty, Modal, Spin, Typography, type MenuProps } from "antd";
import { ArrowLeft, Link2Off, Maximize2, RefreshCw, Share2 } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useNavigate, useParams } from "react-router-dom";

import { appsApi, type AppSummary } from "../../api/modules/apps";
import { boardsApi, type BoardDetail } from "../../api/modules/boards";
import BoardGrid from "./BoardGrid";
import { apiErrorMessage } from "../../utils/apiError";
import { message } from "../../utils/antdMessage";
import { fullscreenContainer } from "../../utils/overlayContainer";
import styles from "./index.module.less";

const { Text } = Typography;

/** Standalone board presentation, opened in its own browser tab. */
export default function BoardViewPage() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { boardId = "" } = useParams();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const [board, setBoard] = useState<BoardDetail | null>(null);
  const [apps, setApps] = useState<AppSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [fullscreen, setFullscreen] = useState(false);
  const [sharing, setSharing] = useState(false);

  const load = useCallback(async () => {
    if (!boardId) return;
    setLoading(true);
    setError("");
    try {
      const [detail, appList] = await Promise.all([
        boardsApi.get(boardId),
        appsApi.list(),
      ]);
      setBoard(detail);
      setApps(appList.apps);
    } catch (err) {
      setError(
        apiErrorMessage(
          err,
          t("apps.board.loadFailed", "Could not load this board"),
          t,
        ),
      );
    } finally {
      setLoading(false);
    }
  }, [boardId, t]);

  useEffect(() => {
    void load();
  }, [load]);

  // Keep the button in sync when fullscreen is left via Esc or the browser UI.
  useEffect(() => {
    const root = rootRef.current;
    const sync = () => setFullscreen(Boolean(document.fullscreenElement));
    document.addEventListener("fullscreenchange", sync);
    return () => {
      document.removeEventListener("fullscreenchange", sync);
      if (root && document.fullscreenElement === root) {
        void document.exitFullscreen().catch(() => {});
      }
    };
  }, []);

  // The toolbar is hidden in fullscreen; Esc / the browser exits it.
  const enterFullscreen = useCallback(() => {
    const el = rootRef.current;
    if (el) void el.requestFullscreen().catch(() => {});
  }, []);

  const copyShareLink = useCallback(
    async (url: string) => {
      try {
        await navigator.clipboard.writeText(url);
        message.success(t("apps.board.shareCopied", "Public link copied"));
      } catch {
        Modal.info({
          title: t("apps.board.shareCopyTitle", "Copy public link"),
          content: <Text copyable>{url}</Text>,
          getContainer: fullscreenContainer,
        });
      }
    },
    [t],
  );

  const createShare = useCallback(async () => {
    if (!boardId) return;
    setSharing(true);
    try {
      const share = await boardsApi.createShare(boardId);
      if (!share.url) throw new Error("missing public board URL");
      setBoard((prev) =>
        prev
          ? {
              ...prev,
              shared: true,
              share_created_at: share.created_at ?? prev.share_created_at,
            }
          : prev,
      );
      await copyShareLink(share.url);
    } catch (err) {
      message.error(
        apiErrorMessage(
          err,
          t("apps.board.shareFailed", "Could not create the public link"),
          t,
        ),
      );
    } finally {
      setSharing(false);
    }
  }, [boardId, copyShareLink, t]);

  const revokeShare = useCallback(async () => {
    if (!boardId) return;
    setSharing(true);
    try {
      await boardsApi.revokeShare(boardId);
      setBoard((prev) =>
        prev ? { ...prev, shared: false, share_created_at: null } : prev,
      );
      message.success(t("apps.board.shareStopped", "Public link revoked"));
    } catch (err) {
      message.error(
        apiErrorMessage(
          err,
          t("apps.board.shareStopFailed", "Could not revoke the public link"),
          t,
        ),
      );
    } finally {
      setSharing(false);
    }
  }, [boardId, t]);

  const onShareMenu = useCallback(
    (key: string) => {
      if (key === "revoke") {
        Modal.confirm({
          getContainer: fullscreenContainer,
          title: t("apps.board.shareStopTitle", "Stop sharing this board?"),
          content: t(
            "apps.board.shareStopConfirm",
            "The public link will stop working immediately. The board and its MiniApps are kept.",
          ),
          okText: t("apps.board.shareStop", "Stop sharing"),
          okButtonProps: { danger: true },
          cancelText: t("common.cancel", "Cancel"),
          onOk: revokeShare,
        });
        return;
      }
      if (board?.shared) {
        Modal.confirm({
          getContainer: fullscreenContainer,
          title: t("apps.board.shareRotateTitle", "Rotate the public link?"),
          content: t(
            "apps.board.shareRotateConfirm",
            "A new link will be created and copied. The previous link stops working.",
          ),
          okText: t("apps.board.shareRotate", "Rotate and copy"),
          cancelText: t("common.cancel", "Cancel"),
          onOk: createShare,
        });
        return;
      }
      void createShare();
    },
    [board?.shared, createShare, revokeShare, t],
  );

  const shareItems: MenuProps["items"] = [
    {
      key: "share",
      icon: <Share2 size={14} />,
      label: board?.shared
        ? t("apps.board.shareRotate", "Rotate and copy")
        : t("apps.board.shareCreate", "Create public link"),
    },
    ...(board?.shared
      ? [
          {
            key: "revoke",
            icon: <Link2Off size={14} />,
            label: t("apps.board.shareStop", "Stop sharing"),
            danger: true,
          },
        ]
      : []),
  ];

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

  return (
    <div ref={rootRef} className={styles.presentRoot}>
      {!fullscreen && (
        <div className={styles.presentBar}>
          <Button
            type="text"
            icon={<ArrowLeft size={16} />}
            onClick={() => navigate("/apps")}
          >
            {t("apps.board.back", "Back to workbench")}
          </Button>
          <Text ellipsis className={styles.presentTitle}>
            {board?.name ?? t("apps.board.present", "Present")}
          </Text>
          <Dropdown
            trigger={["click"]}
            menu={{
              items: shareItems,
              onClick: ({ key }) => onShareMenu(key),
            }}
          >
            <Button
              type="text"
              icon={<Share2 size={16} />}
              loading={sharing}
              aria-label={t("apps.board.share", "Share board")}
            >
              {t("apps.board.share", "Share board")}
            </Button>
          </Dropdown>
          <Button
            type="text"
            icon={<RefreshCw size={16} />}
            aria-label={t("apps.board.refresh", "Refresh")}
            onClick={() => void load()}
          />
          <Button
            type="text"
            icon={<Maximize2 size={16} />}
            aria-label={t("apps.board.fullscreen", "Fullscreen")}
            onClick={enterFullscreen}
          />
        </div>
      )}
      <div className={styles.presentBody}>
        {loading ? (
          <div className={styles.boardState}>
            <Spin />
          </div>
        ) : error || !board ? (
          <div className={styles.boardState}>
            <Empty description={error || t("apps.board.none", "No board yet.")}>
              <Button type="primary" onClick={() => navigate("/apps")}>
                {t("apps.board.back", "Back to workbench")}
              </Button>
            </Empty>
          </div>
        ) : (
          <BoardGrid
            items={board.layout.items}
            apps={apps}
            onOpenApp={openApp}
            onComposeMessage={composeMessage}
          />
        )}
      </div>
    </div>
  );
}
