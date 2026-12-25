import { memo } from "react";
import { useTranslation } from "react-i18next";
import { Button, Modal, Tooltip, message } from "antd";
import { Download, RefreshCw, Trash2, Zap } from "lucide-react";
import cx from "classnames";
import { ExpertIcon } from "./iconForName";
import { publishedExpertsApi } from "../../../api/modules/publishedExperts";
import type { MobilePublishedExpert } from "../../../api/modules/mobileV2";
import { apiErrorMessage } from "../../../utils/apiError";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { interactiveDivProps } from "@/utils/a11y";
import styles from "../index.module.less";

interface PublishedExpertCardProps {
  expert: MobilePublishedExpert;
  onInstall: (expert: MobilePublishedExpert) => void;
  onDeleted?: () => void;
  /** Admin-only: re-snapshot the source agent and refresh this template. */
  onRefresh?: (expert: MobilePublishedExpert) => void;
}

/**
 * Card for a user-published template (the "shared by users" market tab).
 * Owners and admins can unpublish it; anyone can install a private copy.
 */
export const PublishedExpertCard = memo(function PublishedExpertCard({
  expert,
  onInstall,
  onDeleted,
  onRefresh,
}: PublishedExpertCardProps) {
  const { t } = useTranslation();
  const user = useCurrentUser();
  const accent = expert.color || "var(--fn-color-brand)";
  const canDelete = Boolean(
    onDeleted &&
      user &&
      (String(user.id) === String(expert.created_by) || user.role === "admin"),
  );

  const handleDelete = (event: React.MouseEvent) => {
    event.stopPropagation();
    Modal.confirm({
      title: t("experts.published.unpublishConfirm"),
      okText: t("experts.published.unpublish"),
      okButtonProps: { danger: true },
      cancelText: t("common.cancel"),
      onOk: async () => {
        try {
          await publishedExpertsApi.unpublish(expert.id);
          message.success(t("experts.published.unpublishSuccess"));
          onDeleted?.();
        } catch (err) {
          message.error(
            apiErrorMessage(err, t("experts.published.unpublishFailed"), t),
          );
        }
      },
    });
  };

  return (
    <div
      className={styles.expertTemplateCard}
      {...interactiveDivProps(() => onInstall(expert))}
      style={{ "--expert-accent": accent } as React.CSSProperties}
    >
      <div
        className={cx(styles.agentCard2Header, styles.agentCard2HeaderCentered)}
      >
        <div className={styles.agentCard2Icon} style={{ color: accent }}>
          <ExpertIcon
            iconUrl={expert.icon_url}
            iconName={expert.icon_name}
            size={expert.icon_url ? 44 : 26}
            className={expert.icon_url ? styles.agentCard2IconFill : undefined}
          />
        </div>
        <div className={styles.agentCard2TitleBlock}>
          <div className={styles.marketCardTitleRow}>
            <div className={styles.agentCard2Name}>{expert.name}</div>
            {expert.creator_username ? (
              <span className={styles.marketMeta}>
                {t("experts.published.by", { name: expert.creator_username })}
              </span>
            ) : null}
          </div>
        </div>
      </div>
      <div className={styles.agentCard2Desc}>{expert.description || " "}</div>
      <div className={styles.agentCard2Footer}>
        <div className={styles.agentCard2Chips}>
          <span className={styles.marketMeta}>
            <Zap size={13} />
            {t("experts.marketSkillCount", { count: expert.skill_count ?? 0 })}
          </span>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
          {onRefresh ? (
            <Tooltip title={t("experts.published.update")}>
              <Button
                size="small"
                type="text"
                icon={<RefreshCw size={14} />}
                aria-label={t("experts.published.update")}
                onClick={(event) => {
                  event.stopPropagation();
                  onRefresh(expert);
                }}
              />
            </Tooltip>
          ) : null}
          {canDelete ? (
            <Tooltip title={t("experts.published.unpublish")}>
              <Button
                size="small"
                type="text"
                danger
                icon={<Trash2 size={14} />}
                aria-label={t("experts.published.unpublish")}
                onClick={handleDelete}
              />
            </Tooltip>
          ) : null}
          <Button
            size="small"
            type="primary"
            icon={<Download size={14} />}
            className={styles.marketCreateBtn}
            onClick={(event) => {
              event.stopPropagation();
              onInstall(expert);
            }}
          >
            {t("experts.published.install")}
          </Button>
        </div>
      </div>
    </div>
  );
});
