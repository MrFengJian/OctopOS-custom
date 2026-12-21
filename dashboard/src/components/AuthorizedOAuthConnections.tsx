import { useCallback, useEffect, useState } from "react";
import { Button, Popconfirm, Spin } from "antd";
import { KeyRound } from "lucide-react";
import { useTranslation } from "react-i18next";

import { message } from "@/utils/antdMessage";
import { authApi, type AuthorizedOAuthConnection } from "../api/modules/auth";
import { useServerTimezone } from "../hooks/useServerTimezone";
import { apiErrorMessage } from "../utils/apiError";
import { formatServerDateTime } from "../utils/formatMessageTime";
import styles from "./AvatarDropdown.module.less";

export default function AuthorizedOAuthConnections() {
  const { t } = useTranslation();
  const serverTimezone = useServerTimezone();
  const [connections, setConnections] = useState<AuthorizedOAuthConnection[]>(
    [],
  );
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [revoking, setRevoking] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadFailed(false);
    try {
      setConnections(await authApi.listOAuthConnections());
    } catch {
      setLoadFailed(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleRevoke = async (familyId: string) => {
    setRevoking(familyId);
    try {
      await authApi.revokeOAuthConnection(familyId);
      setConnections((prev) =>
        prev.filter((item) => item.family_id !== familyId),
      );
      message.success(t("account.oauthConnectionsRevoked"));
    } catch (err) {
      message.error(
        apiErrorMessage(err, t("account.oauthConnectionsRevokeFailed"), t),
      );
    } finally {
      setRevoking(null);
    }
  };

  const scopeLabel = (scope: string) =>
    scope
      .split(/\s+/)
      .filter(Boolean)
      .map((item) => {
        if (item === "miniapp.read") return t("account.oauthScopeRead");
        if (item === "miniapp.write") return t("account.oauthScopeWrite");
        return item;
      })
      .join(" · ");

  return (
    <section className={styles.settingsSection}>
      <div className={styles.settingsSectionHead}>
        <h3 className={styles.settingsSectionTitle}>
          {t("account.oauthConnectionsTitle")}
        </h3>
        <p className={styles.settingsSectionDesc}>
          {t("account.oauthConnectionsHint")}
        </p>
      </div>
      {loading ? (
        <div
          style={{
            display: "flex",
            justifyContent: "center",
            padding: "12px 0",
          }}
        >
          <Spin size="small" />
        </div>
      ) : loadFailed ? (
        <div
          className={styles.bindCodeRow}
          style={{ alignItems: "center", justifyContent: "space-between" }}
        >
          <span className={styles.bindCodeHint}>
            {t("account.oauthConnectionsLoadFailed")}
          </span>
          <Button size="small" onClick={() => void load()}>
            {t("common.retry")}
          </Button>
        </div>
      ) : connections.length === 0 ? (
        <p className={styles.bindCodeHint}>
          {t("account.oauthConnectionsEmpty")}
        </p>
      ) : (
        <ul className={`${styles.ssoList} ${styles.bindingList}`}>
          {connections.map((item) => (
            <li key={item.family_id} className={styles.ssoRow}>
              <span className={styles.ssoIcon} aria-hidden>
                <KeyRound size={16} />
              </span>
              <div className={styles.ssoMeta}>
                <span className={styles.ssoName}>
                  {item.client_name || item.client_id}
                </span>
                <span className={styles.ssoStatus}>
                  {scopeLabel(item.scope)}
                </span>
                <span className={styles.ssoStatus}>
                  {t("account.oauthConnectionsCreated", {
                    time: formatServerDateTime(item.created_at, serverTimezone),
                  })}
                </span>
                <span className={styles.ssoStatus}>
                  {t("account.oauthConnectionsExpires", {
                    time: formatServerDateTime(item.expires_at, serverTimezone),
                  })}
                </span>
              </div>
              <Popconfirm
                title={t("account.oauthConnectionsRevokeConfirm")}
                okText={t("account.oauthConnectionsRevoke")}
                cancelText={t("common.cancel")}
                onConfirm={() => void handleRevoke(item.family_id)}
              >
                <Button
                  size="small"
                  danger
                  loading={revoking === item.family_id}
                >
                  {t("account.oauthConnectionsRevoke")}
                </Button>
              </Popconfirm>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
