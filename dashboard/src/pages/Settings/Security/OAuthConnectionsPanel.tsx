import { useCallback, useEffect, useState } from "react";
import { Button, Popconfirm, Space, Table, Tag, Typography } from "antd";
import { KeyRound, RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";

import { message } from "@/utils/antdMessage";
import {
  oauthAdminApi,
  type AdminOAuthClient,
  type AdminOAuthConnection,
} from "../../../api/modules/security";
import { useServerTimezone } from "../../../hooks/useServerTimezone";
import { apiErrorMessage } from "../../../utils/apiError";
import { formatServerDateTime } from "../../../utils/formatMessageTime";
import { TabPanelHeader } from "../AdvancedSettings/TabPanelHeader";

const { Text } = Typography;

export default function OAuthConnectionsPanel() {
  const { t } = useTranslation();
  const timeZone = useServerTimezone();
  const [clients, setClients] = useState<AdminOAuthClient[]>([]);
  const [connections, setConnections] = useState<AdminOAuthConnection[]>([]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [nextClients, nextConnections] = await Promise.all([
        oauthAdminApi.listClients(),
        oauthAdminApi.listConnections(true),
      ]);
      setClients(nextClients);
      setConnections(nextConnections);
    } catch (err) {
      message.error(apiErrorMessage(err, t("security.oauthLoadError"), t));
    } finally {
      setLoading(false);
    }
  }, [t]);

  useEffect(() => {
    void load();
  }, [load]);

  const run = useCallback(
    async (key: string, action: () => Promise<unknown>, successKey: string) => {
      setBusy(key);
      try {
        await action();
        message.success(t(successKey));
        await load();
      } catch (err) {
        message.error(apiErrorMessage(err, t("security.oauthActionFailed"), t));
      } finally {
        setBusy(null);
      }
    },
    [load, t],
  );

  const clientName = useCallback(
    (clientId: string) => {
      const found = clients.find((item) => item.client_id === clientId);
      return found?.client_name || clientId;
    },
    [clients],
  );

  return (
    <div>
      <TabPanelHeader
        icon={<KeyRound size={22} />}
        title={t("security.oauthTitle")}
        description={t("security.oauthDesc")}
      />
      <div
        style={{
          display: "flex",
          justifyContent: "flex-end",
          marginBottom: 12,
        }}
      >
        <Button
          size="small"
          icon={<RefreshCw size={14} />}
          loading={loading}
          onClick={() => void load()}
        >
          {t("security.oauthRefresh")}
        </Button>
      </div>
      <h4 style={{ margin: "0 0 8px" }}>
        {t("security.oauthConnectionsTitle")}
      </h4>
      <Table<AdminOAuthConnection>
        size="small"
        rowKey="family_id"
        loading={loading}
        dataSource={connections}
        pagination={{ pageSize: 10, hideOnSinglePage: true }}
        locale={{ emptyText: t("security.oauthEmptyConnections") }}
        scroll={{ x: 760 }}
        columns={[
          {
            title: t("security.oauthClient"),
            key: "client",
            render: (_, record) => (
              <Space direction="vertical" size={0}>
                <Text>{clientName(record.client_id)}</Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {record.client_id}
                </Text>
              </Space>
            ),
          },
          {
            title: t("security.oauthUser"),
            key: "user",
            render: (_, record) =>
              `${record.username || "—"} (#${record.user_id})`,
          },
          {
            title: t("security.oauthScope"),
            dataIndex: "scope",
            render: (value: string) => (
              <Space size={4} wrap>
                {String(value || "")
                  .split(/\s+/)
                  .filter(Boolean)
                  .map((scope) => (
                    <Tag key={scope}>{scope}</Tag>
                  ))}
              </Space>
            ),
          },
          {
            title: t("security.oauthCreated"),
            dataIndex: "created_at",
            render: (value: number) => formatServerDateTime(value, timeZone),
          },
          {
            title: t("security.oauthExpires"),
            dataIndex: "expires_at",
            render: (value: number) => formatServerDateTime(value, timeZone),
          },
          {
            title: t("security.oauthActions"),
            key: "actions",
            render: (_, record) => (
              <Popconfirm
                title={t("security.oauthRevokeConnectionConfirm")}
                okText={t("security.oauthRevoke")}
                cancelText={t("common.cancel")}
                onConfirm={() =>
                  run(
                    `connection:${record.family_id}`,
                    () => oauthAdminApi.revokeConnection(record.family_id),
                    "security.oauthRevokeSuccess",
                  )
                }
              >
                <Button
                  size="small"
                  danger
                  loading={busy === `connection:${record.family_id}`}
                >
                  {t("security.oauthRevoke")}
                </Button>
              </Popconfirm>
            ),
          },
        ]}
      />

      <h4 style={{ margin: "24px 0 8px" }}>
        {t("security.oauthClientsTitle")}
      </h4>
      <Table<AdminOAuthClient>
        size="small"
        rowKey="client_id"
        loading={loading}
        dataSource={clients}
        pagination={{ pageSize: 10, hideOnSinglePage: true }}
        locale={{ emptyText: t("security.oauthEmptyClients") }}
        scroll={{ x: 820 }}
        columns={[
          {
            title: t("security.oauthClient"),
            key: "client",
            render: (_, record) => (
              <Space direction="vertical" size={0}>
                <Text>{record.client_name}</Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {record.client_id}
                </Text>
              </Space>
            ),
          },
          {
            title: t("security.oauthAuthMethod"),
            dataIndex: "token_endpoint_auth_method",
            render: (value: string) => <Tag>{value}</Tag>,
          },
          {
            title: t("security.oauthScope"),
            dataIndex: "scope",
          },
          {
            title: t("security.oauthActiveConnections"),
            dataIndex: "active_connections",
          },
          {
            title: t("security.oauthStatus"),
            dataIndex: "disabled_at",
            render: (disabledAt: number | null) =>
              disabledAt ? (
                <Tag color="red">{t("security.oauthDisabled")}</Tag>
              ) : (
                <Tag color="green">{t("security.oauthEnabled")}</Tag>
              ),
          },
          {
            title: t("security.oauthCreated"),
            dataIndex: "created_at",
            render: (value: number) => formatServerDateTime(value, timeZone),
          },
          {
            title: t("security.oauthActions"),
            key: "actions",
            render: (_, record) => (
              <Space size={4} wrap>
                <Popconfirm
                  title={t("security.oauthRevokeClientConfirm")}
                  okText={t("security.oauthRevoke")}
                  cancelText={t("common.cancel")}
                  onConfirm={() =>
                    run(
                      `revoke:${record.client_id}`,
                      () => oauthAdminApi.revokeClient(record.client_id),
                      "security.oauthClientTokensRevoked",
                    )
                  }
                >
                  <Button
                    size="small"
                    loading={busy === `revoke:${record.client_id}`}
                  >
                    {t("security.oauthRevokeClient")}
                  </Button>
                </Popconfirm>
                {record.disabled_at ? (
                  <Button
                    size="small"
                    loading={busy === `enable:${record.client_id}`}
                    onClick={() =>
                      void run(
                        `enable:${record.client_id}`,
                        () => oauthAdminApi.enableClient(record.client_id),
                        "security.oauthEnabledMsg",
                      )
                    }
                  >
                    {t("security.oauthEnable")}
                  </Button>
                ) : (
                  <Popconfirm
                    title={t("security.oauthDisableConfirm")}
                    okText={t("security.oauthDisable")}
                    cancelText={t("common.cancel")}
                    onConfirm={() =>
                      run(
                        `disable:${record.client_id}`,
                        () => oauthAdminApi.disableClient(record.client_id),
                        "security.oauthDisabledMsg",
                      )
                    }
                  >
                    <Button
                      size="small"
                      danger
                      loading={busy === `disable:${record.client_id}`}
                    >
                      {t("security.oauthDisable")}
                    </Button>
                  </Popconfirm>
                )}
              </Space>
            ),
          },
        ]}
      />
    </div>
  );
}
