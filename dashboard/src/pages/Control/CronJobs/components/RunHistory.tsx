import { useEffect, useState } from "react";
import { Button, Table, Tag, Tooltip, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { MessageSquare } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { octopCronApi } from "../../../../api/modules/cronjob";
import type { OctopCronRunRow } from "../../../../api/types";
import { formatServerDateTimeSeconds } from "../../../../utils/formatMessageTime";

const { Text } = Typography;

interface RunHistoryProps {
  agentId: string;
  cronId: string;
  timeZone?: string;
}

function RunStatusTag({ status }: { status: string }) {
  const { t } = useTranslation();
  if (status === "running") {
    return <Tag color="processing">{t("cronJobs.runs.running")}</Tag>;
  }
  if (status === "ok") {
    return <Tag color="success">{t("cronJobs.lastStatusOk")}</Tag>;
  }
  if (status === "error") {
    return <Tag color="error">{t("cronJobs.lastStatusError")}</Tag>;
  }
  return <Tag>{status}</Tag>;
}

/** Per-run execution records for one job; each cron-opened thread is one row. */
export function RunHistory({ agentId, cronId, timeZone }: RunHistoryProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [runs, setRuns] = useState<OctopCronRunRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setLoadFailed(false);
    octopCronApi
      .runs(agentId, cronId)
      .then((rows) => {
        if (!cancelled) setRuns(rows);
      })
      .catch((error) => {
        console.error("Failed to load cron run history", error);
        if (!cancelled) {
          setRuns([]);
          setLoadFailed(true);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [agentId, cronId]);

  const columns: ColumnsType<OctopCronRunRow> = [
    {
      title: t("cronJobs.runs.startedAt"),
      dataIndex: "started_at",
      width: 156,
      render: (ts: number) => (
        <Text style={{ fontSize: 12, fontFamily: "monospace" }}>
          {formatServerDateTimeSeconds(new Date(ts * 1000), timeZone)}
        </Text>
      ),
    },
    {
      title: t("cronJobs.runs.status"),
      dataIndex: "status",
      width: 84,
      render: (status: string) => <RunStatusTag status={status} />,
    },
    {
      title: t("cronJobs.runs.duration"),
      dataIndex: "finished_at",
      width: 76,
      render: (finished: number | null, row) => {
        if (!finished) return "—";
        const seconds = Math.max(0, finished - row.started_at);
        return (
          <span style={{ fontSize: 12 }}>
            {t("cronJobs.runs.durationSeconds", { seconds })}
          </span>
        );
      },
    },
    {
      title: t("cronJobs.runs.error"),
      dataIndex: "error",
      render: (error: string | null) =>
        error ? (
          <Tooltip
            title={
              <div style={{ whiteSpace: "pre-wrap", maxWidth: 360 }}>
                {error}
              </div>
            }
          >
            <div
              style={{
                maxWidth: 120,
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                fontSize: 12,
              }}
            >
              {error}
            </div>
          </Tooltip>
        ) : (
          "—"
        ),
    },
    {
      title: t("cronJobs.action"),
      key: "action",
      width: 104,
      render: (_: unknown, row) =>
        row.thread_id ? (
          <Button
            type="link"
            size="small"
            style={{ padding: 0 }}
            icon={<MessageSquare size={13} />}
            onClick={() => navigate(`/chat/${agentId}/${row.thread_id}`)}
          >
            {t("cronJobs.runs.viewThread")}
          </Button>
        ) : null,
    },
  ];

  if (loadFailed) {
    return <Text type="secondary">{t("cronJobs.runs.loadFailed")}</Text>;
  }

  return (
    <Table<OctopCronRunRow>
      rowKey="run_id"
      size="small"
      loading={loading}
      columns={columns}
      dataSource={runs}
      pagination={false}
      locale={{ emptyText: t("cronJobs.runs.empty") }}
      scroll={runs.length > 5 ? { y: 240 } : undefined}
    />
  );
}
