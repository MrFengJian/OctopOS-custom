import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Modal, Spin, Typography } from "antd";
import { useTranslation } from "react-i18next";

import { appsApi } from "../../api/modules/apps";
import {
  MINIAPP_GAME_FINISHED_EVENT,
  type MiniAppGameFinishedDetail,
} from "./GameFrame";
import { buildSrcDoc, hasEmbeddedFrame } from "./sdk";
import { buildWrapperDoc } from "./wrapper";
import { attachBridge, type AppViolation, type BridgeParams } from "./bridge";
import { buildAppCsp, buildWrapperCsp } from "./appCsp";
import { effectiveCapabilities } from "./capabilities";
import {
  MINIAPP_DATA_VERSION_BACKGROUND_POLL_MS,
  MINIAPP_DATA_VERSION_POLL_MS,
  useMiniAppDataVersion,
} from "./useMiniAppDataVersion";
import { fullscreenContainer } from "../../utils/overlayContainer";

const { Text } = Typography;

interface Props {
  appId: string;
  height?: number | string;
  title?: string;
  /** Fill the parent container instead of using a fixed height. */
  fill?: boolean;
  /** Launch an external game and return its session id (chat dock only). */
  onLaunchGame?: (gameId: string) => Promise<string>;
  /** Page capabilities; omit for legacy payloads (all page actions allowed). */
  capabilities?: readonly string[];
  /** False while the hosting desktop window is hidden or minimized. */
  active?: boolean;
  /** True when the hosting window is the focused one (fast data polling). */
  foreground?: boolean;
  /**
   * Bump to re-fetch the app HTML, e.g. after the agent rewrites it. Changing
   * this remounts the inner document even when the HTML is unchanged.
   */
  reloadToken?: number;
  /** Fill the chat composer (never sends automatically). */
  onComposeMessage?: (text: string) => void | Promise<void>;
  /**
   * Host-side handler for `octopApp.openExternal`. Desktop mode uses this to
   * open the URL in an in-desktop web window instead of a browser tab.
   */
  onOpenExternal?: (url: string) => void;
}

/**
 * Render a MiniApp inside a sandboxed iframe and answer its `octopApp` SDK
 * calls over postMessage. Used by the chat app card; the app detail page keeps
 * its own richer bridge because it also refreshes its data panel.
 *
 * The app HTML runs one level deeper than the dashboard: a fixed wrapper
 * document owns the frame, so the app cannot navigate itself away and take the
 * bridge with it. See `wrapper.ts` for why that matters.
 */
export default function MiniAppFrame({
  appId,
  height = 420,
  title,
  fill = false,
  onLaunchGame,
  capabilities,
  active = true,
  foreground = true,
  reloadToken = 0,
  onComposeMessage,
  onOpenExternal,
}: Props) {
  const { t } = useTranslation();
  const frameRef = useRef<HTMLIFrameElement>(null);
  const [html, setHtml] = useState("");
  const [mediaPaths, setMediaPaths] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [escaped, setEscaped] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  useMiniAppDataVersion(
    appId,
    frameRef,
    Boolean(html) && !error && !escaped && active,
    foreground
      ? MINIAPP_DATA_VERSION_POLL_MS
      : MINIAPP_DATA_VERSION_BACKGROUND_POLL_MS,
  );

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError("");
    setEscaped(false);
    // Drop the current document so a refresh always starts from a clean frame,
    // even when the HTML bytes did not change.
    setHtml("");
    Promise.all([appsApi.getHtml(appId), appsApi.get(appId).catch(() => null)])
      .then(([text, detail]) => {
        if (!alive) return;
        if (!text.trim()) {
          setError(t("apps.create.cardNoHtml"));
          return;
        }
        if (hasEmbeddedFrame(text)) {
          setError(t("apps.sandboxEmbeddedFrame"));
          return;
        }
        setMediaPaths(detail?.media_paths ?? []);
        setHtml(text);
      })
      .catch((err) => {
        if (alive) {
          setError(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [appId, reloadToken, t]);

  // A game ran in the side dock: remount the app so it re-reads its rows.
  useEffect(() => {
    const onGameFinished = (event: Event) => {
      const detail = (event as CustomEvent<MiniAppGameFinishedDetail>).detail;
      if (!detail || detail.appId !== appId) return;
      setReloadKey((value) => value + 1);
    };
    window.addEventListener(MINIAPP_GAME_FINISHED_EVENT, onGameFinished);
    return () =>
      window.removeEventListener(MINIAPP_GAME_FINISHED_EVENT, onGameFinished);
  }, [appId]);

  const reportViolation = useCallback(
    (violation: AppViolation) => {
      // Telemetry only: a failed report must not disturb the page.
      void appsApi.reportViolation(appId, violation).catch(() => {});
    },
    [appId],
  );

  // The wrapper reports that the app frame navigated away. Stop there: the
  // escaping page would otherwise inherit the bridge and could read every row
  // through the host.
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const frame = frameRef.current;
      if (!frame || event.source !== frame.contentWindow) return;
      const data = event.data as { source?: string; type?: string } | null;
      if (!data || data.source !== "octop-app-host") return;
      if (data.type === "escaped") setEscaped(true);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, []);

  useEffect(() => {
    const detach = attachBridge(
      {
        capabilities,
        onViolation: reportViolation,
        handle: async (method: string, params: BridgeParams) => {
          if (method === "me") {
            const current = await appsApi.get(appId);
            return {
              permission: current.permission,
              capabilities: effectiveCapabilities(
                current.capabilities ?? capabilities,
              ),
            };
          }
          if (method === "schema") {
            const current = await appsApi.get(appId);
            const tableKey = params.table || "main";
            if (tableKey === "main") {
              return { table: tableKey, columns: current.columns };
            }
            const table = current.tables.find(
              (item) => item.table_key === tableKey,
            );
            if (!table) throw new Error(`unknown table: ${tableKey}`);
            return { table: tableKey, columns: table.columns };
          }
          if (method === "tables") {
            const current = await appsApi.get(appId);
            return {
              tables: current.tables.map((item) => ({
                table_key: item.table_key,
                label: item.label,
                row_count: item.row_count,
                is_main: item.is_main,
              })),
            };
          }
          if (method === "rows") {
            const useDsl =
              params.filter != null ||
              Array.isArray(params.fields) ||
              Array.isArray(params.sort);
            if (useDsl) {
              const sortList = Array.isArray(params.sort)
                ? params.sort.map((item) => ({
                    column: String(item.column ?? ""),
                    direction: String(item.direction ?? "asc"),
                  }))
                : [];
              return await appsApi.rowsQuery(appId, {
                table: params.table || "main",
                filter: (params.filter ?? null) as Record<
                  string,
                  unknown
                > | null,
                sort: sortList,
                fields: Array.isArray(params.fields) ? params.fields : null,
                limit: params.limit,
                offset: params.offset,
                expandRefs: params.expandRefs === true,
              });
            }
            return await appsApi.rows(
              appId,
              params.limit,
              params.offset,
              params.table || "main",
              params.filters,
              typeof params.sort === "string" ? params.sort : undefined,
              params.expandRefs === true,
            );
          }
          if (method === "aggregate") {
            if (params.filter != null) {
              return await appsApi.aggregateQuery(appId, {
                table: params.table || "main",
                filter: params.filter as Record<string, unknown>,
                groupBy: params.groupBy ?? null,
                metric: params.metric ?? null,
                agg: params.agg as
                  | "sum"
                  | "avg"
                  | "count"
                  | "min"
                  | "max"
                  | undefined,
                limit: params.limit,
              });
            }
            return await appsApi.aggregate(appId, {
              table: params.table || "main",
              groupBy: params.groupBy,
              metric: params.metric,
              agg: params.agg as
                | "sum"
                | "avg"
                | "count"
                | "min"
                | "max"
                | undefined,
              filters: params.filters,
              limit: params.limit,
            });
          }
          if (method === "append") {
            return await appsApi.appendRow(
              appId,
              params.row ?? {},
              params.table || "main",
            );
          }
          if (method === "update") {
            return await appsApi.updateRow(
              appId,
              String(params.rowId ?? ""),
              params.row ?? {},
              params.expectedVersion,
            );
          }
          if (method === "updateMany") {
            // One request per row: each write keeps its own CAS check and its
            // own row scope, so a batch never turns into one big transaction.
            const items = Array.isArray(params.rows) ? params.rows : [];
            const failures: { row_id: string; error: string }[] = [];
            let updated = 0;
            for (const item of items) {
              const rowId = String(item?.row_id ?? "");
              try {
                await appsApi.updateRow(
                  appId,
                  rowId,
                  item?.row ?? {},
                  item?.expected_version,
                );
                updated += 1;
              } catch (err) {
                failures.push({
                  row_id: rowId,
                  error: err instanceof Error ? err.message : String(err),
                });
              }
            }
            return { updated, failed: failures.length, failures };
          }
          if (method === "batch") {
            const operations = Array.isArray(params.operations)
              ? params.operations
              : [];
            const idempotencyKey = String(params.idempotencyKey || "");
            return await appsApi.batchRows(appId, operations, idempotencyKey);
          }
          if (method === "remove") {
            return await appsApi.deleteRow(
              appId,
              String(params.rowId ?? ""),
              params.expectedVersion,
            );
          }
          if (method === "entityLabels") {
            return await appsApi.entityLabels(
              appId,
              Array.isArray(params.entityIds) ? params.entityIds : [],
            );
          }
          if (method === "entityCreate") {
            return await appsApi.entityCreate(appId, {
              type_key: String(params.entityTypeKey ?? ""),
              properties: params.entityProperties ?? {},
            });
          }
          if (method === "entityUpdate") {
            return await appsApi.entityUpdate(
              appId,
              String(params.rowId ?? ""),
              params.entityProperties ?? {},
              Number(params.expectedVersion ?? 0),
            );
          }
          if (method === "workspaceList") {
            return await appsApi.workspaceFiles(
              appId,
              String(params.path || "."),
            );
          }
          if (method === "workspaceRead") {
            return await appsApi.workspaceFile(
              appId,
              String(params.path ?? ""),
            );
          }
          if (method === "generate") {
            return await appsApi.generate(appId, {
              prompt: String(params.prompt ?? ""),
              system: String(params.system ?? ""),
            });
          }
          if (method === "upload") {
            const bytes = params.bytes;
            if (!(bytes instanceof ArrayBuffer)) {
              throw new Error("upload requires file bytes");
            }
            const file = new File(
              [bytes],
              String(params.fileName || "upload.png"),
              { type: String(params.fileType || "") },
            );
            return await appsApi.uploadAsset(appId, file);
          }
          if (method === "runTask") {
            return await appsApi.createTask(appId, {
              task_type: String(params.taskType ?? ""),
              table: params.table || "main",
              row_id: String(params.rowId ?? ""),
              input: params.input ?? {},
              idempotency_key: String(params.idempotencyKey ?? ""),
            });
          }
          if (method === "getTask") {
            return await appsApi.getTask(appId, String(params.taskId ?? ""));
          }
          if (method === "cancelTask") {
            return await appsApi.cancelTask(appId, String(params.taskId ?? ""));
          }
          if (method === "composeMessage") {
            const text = String(params.text ?? "").trim();
            if (!text) {
              throw new Error(t("apps.composeEmpty", "Message is empty"));
            }
            if (text.length > 4000) {
              throw new Error(t("apps.composeTooLong", "Message is too long"));
            }
            if (!onComposeMessage) {
              throw new Error(
                t(
                  "apps.composeUnavailable",
                  "Message input is not available here",
                ),
              );
            }
            await onComposeMessage(text);
            return { filled: true };
          }
          if (method === "launchGame") {
            const gameId = String(params.gameId ?? "").trim();
            if (!gameId) throw new Error("gameId is required");
            if (!onLaunchGame) {
              throw new Error(
                t("apps.gameUnavailable", "Games are not available here"),
              );
            }
            const sessionId = await onLaunchGame(gameId);
            return { sessionId, status: "opened" };
          }
          if (method === "openExternal") {
            const url = String(params.url ?? "").trim();
            if (!/^https?:\/\//i.test(url)) {
              throw new Error("openExternal requires an http(s) URL");
            }
            // The app page runs sandboxed without popups, so the parent has
            // to open the link — after the user confirms the target domain.
            Modal.confirm({
              getContainer: fullscreenContainer,
              title: t("apps.openExternalTitle"),
              content: url,
              okText: t("apps.openExternalConfirm"),
              cancelText: t("common.cancel"),
              onOk: () => {
                if (onOpenExternal) onOpenExternal(url);
                else window.open(url, "_blank", "noopener,noreferrer");
              },
            });
            return { opened: true };
          }
          if (method === "events") {
            const since = Number(params.since) || 0;
            const limit = Number(params.limit) || 100;
            return appsApi.events(appId, since, limit);
          }
          if (method === "ackEvents") {
            return appsApi.ackEvents(appId, params.event_ids || []);
          }
          if (method === "emitEvent") {
            return await appsApi.emitEvent(
              appId,
              String(params.event_type ?? ""),
              params.payload ?? {},
              {
                summary: String(params.summary ?? ""),
                clientEventId: String(params.client_event_id ?? ""),
              },
            );
          }
          if (method === "service" || method === "serviceDetailed") {
            const name = String(params.name ?? "").trim();
            const tool = String(params.tool ?? "").trim();
            const args =
              params.args &&
              typeof params.args === "object" &&
              !Array.isArray(params.args)
                ? params.args
                : {};
            const result = await appsApi.callService(appId, name, tool, args);
            return method === "serviceDetailed" ? result : result.value;
          }
          if (method === "serviceImage") {
            const name = String(params.name ?? "").trim();
            const url = String(params.url ?? "").trim();
            const result = await appsApi.serviceImage(appId, name, url);
            return result.asset;
          }
          if (method === "serviceInvoke") {
            return await appsApi.invokeService(
              appId,
              String(params.name ?? "").trim(),
              {
                tool: String(params.tool ?? "").trim(),
                args:
                  params.args &&
                  typeof params.args === "object" &&
                  !Array.isArray(params.args)
                    ? params.args
                    : {},
                idempotency_key: String(params.idempotencyKey ?? ""),
                confirmation_token: String(params.confirmationToken ?? ""),
              },
            );
          }
          if (method === "serviceOperation") {
            return await appsApi.getServiceOperation(
              appId,
              String(params.name ?? "").trim(),
              String(params.opId ?? "").trim(),
            );
          }
          if (method === "serviceResolveOperation") {
            return await appsApi.resolveServiceOperation(
              appId,
              String(params.name ?? "").trim(),
              String(params.opId ?? "").trim(),
              {
                status: String(params.status ?? "failed") as
                  | "succeeded"
                  | "failed"
                  | "cancelled",
                result: params.result,
                error_message: String(params.errorMessage ?? ""),
              },
            );
          }
          if (method === "serviceUploadStart") {
            return await appsApi.startServiceUpload(
              appId,
              String(params.name ?? "").trim(),
              {
                filename: String(params.fileName || "upload"),
                content_type: String(
                  params.fileType || "application/octet-stream",
                ),
                size: Number(params.size ?? 0),
                purpose: String(params.purpose ?? ""),
              },
            );
          }
          if (method === "serviceUploadChunk") {
            const bytes = params.bytes;
            if (!(bytes instanceof ArrayBuffer)) {
              throw new Error("serviceUploadChunk requires file bytes");
            }
            return await appsApi.uploadServiceChunk(
              appId,
              String(params.name ?? "").trim(),
              String(params.uploadId ?? "").trim(),
              Number(params.index ?? 0),
              new Uint8Array(bytes),
            );
          }
          if (method === "serviceUploadFinish") {
            const result = await appsApi.finishServiceUpload(
              appId,
              String(params.name ?? "").trim(),
              String(params.uploadId ?? "").trim(),
            );
            return result.value;
          }
          if (method === "serviceMediaToken") {
            return await appsApi.issueServiceMediaToken(
              appId,
              String(params.name ?? "").trim(),
              String(params.assetId ?? "").trim(),
            );
          }
          if (method === "asset") {
            const name = String(params.name ?? "").trim();
            const blob = await appsApi.asset(appId, name);
            const mime = blob.type || "image/png";
            const reader = new FileReader();
            const dataUrl = await new Promise<string>((resolve, reject) => {
              reader.onload = () => resolve(String(reader.result));
              reader.onerror = () => reject(reader.error);
              reader.readAsDataURL(blob);
            });
            return { name, mime, data_url: dataUrl };
          }
          throw new Error("unsupported method");
        },
      },
      () => frameRef.current?.contentWindow ?? null,
    );
    return detach;
  }, [
    appId,
    capabilities,
    onComposeMessage,
    onLaunchGame,
    onOpenExternal,
    reportViolation,
    t,
  ]);

  const srcDoc = useMemo(() => {
    if (!html) return "";
    return buildWrapperDoc(
      buildSrcDoc(html, { csp: buildAppCsp(mediaPaths) }),
      buildWrapperCsp(mediaPaths),
    );
  }, [html, mediaPaths]);

  if (loading) {
    return (
      <div style={{ padding: 32, textAlign: "center" }}>
        <Spin />
      </div>
    );
  }
  if (error) {
    return (
      <div style={{ padding: 20 }}>
        <Text type="secondary">{error}</Text>
      </div>
    );
  }
  if (escaped) {
    return (
      <div style={{ padding: 20 }}>
        <Text type="warning">
          {t(
            "apps.sandboxEscaped",
            "This MiniApp tried to leave its sandbox, so it was stopped.",
          )}
        </Text>
      </div>
    );
  }
  return (
    <iframe
      key={reloadKey}
      ref={frameRef}
      title={title || "MiniApp"}
      srcDoc={srcDoc}
      sandbox="allow-scripts"
      referrerPolicy="no-referrer"
      style={{
        width: "100%",
        height: fill ? "100%" : height,
        minHeight: fill ? 420 : undefined,
        border: fill ? "none" : "1px solid var(--fn-color-brand-border)",
        // Host desktop windows clip the app layer with a rounded content
        // wrapper; inherit that radius so the iframe itself is clipped too.
        borderRadius: fill ? "inherit" : 8,
        background: fill ? "transparent" : "#fff",
        display: "block",
        ...(fill
          ? { position: "absolute" as const, inset: 0, minHeight: 0 }
          : {}),
      }}
    />
  );
}
