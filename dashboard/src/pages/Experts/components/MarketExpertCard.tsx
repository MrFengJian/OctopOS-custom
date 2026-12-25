import { memo } from "react";
import { useTranslation } from "react-i18next";
import { Button, Tooltip } from "antd";
import {
  CheckCircle,
  Download,
  Pencil,
  Trash2,
  Users,
  Zap,
} from "lucide-react";
import cx from "classnames";
import type { CSSProperties } from "react";
import type { MarketExpert } from "../../../api/modules/marketExperts";
import { interactiveDivProps } from "@/utils/a11y";
import { ExpertIcon } from "./iconForName";
import styles from "../index.module.less";

interface MarketExpertCardProps {
  expert: MarketExpert;
  installed: boolean;
  isAdmin: boolean;
  onOpen: (expert: MarketExpert) => void;
  onRecruit: (expert: MarketExpert) => void;
  onEdit: (expert: MarketExpert) => void;
  onDelete: (expert: MarketExpert) => void;
}

export const MarketExpertCard = memo(function MarketExpertCard({
  expert,
  installed,
  isAdmin,
  onOpen,
  onRecruit,
  onEdit,
  onDelete,
}: MarketExpertCardProps) {
  const { t } = useTranslation();
  const accent = expert.color || "#6366f1";
  const description = expert.description || t("experts.noMarketDescription");

  return (
    <div
      className={styles.expertTemplateCard}
      {...interactiveDivProps(() => onOpen(expert))}
      style={{ "--expert-accent": accent } as CSSProperties}
    >
      <div
        className={cx(styles.agentCard2Header, styles.agentCard2HeaderCentered)}
      >
        <div className={styles.agentCard2Icon} style={{ color: accent }}>
          <ExpertIcon
            iconUrl={expert.icon_url}
            iconName={expert.icon_name || "zap"}
            size={expert.icon_url ? 44 : 26}
            className={expert.icon_url ? styles.agentCard2IconFill : undefined}
          />
        </div>
        <div className={styles.agentCard2TitleBlock}>
          <div className={styles.agentCard2NameRow}>
            <div className={styles.agentCard2Name}>{expert.name}</div>
          </div>
        </div>
      </div>
      <div className={styles.agentCard2Desc}>{description}</div>
      <div className={styles.agentCard2Footer}>
        <div className={styles.agentCard2Chips}>
          <Tooltip title={t("experts.marketSkillCountLabel")}>
            <span className={styles.marketMeta}>
              <Zap size={13} />
              {t("experts.marketSkillCount", {
                count: expert.skill_count ?? 0,
              })}
            </span>
          </Tooltip>
          <Tooltip title={t("experts.marketInstallCountLabel")}>
            <span className={styles.marketMeta}>
              <Users size={13} />
              {t("experts.marketInstallCount", {
                count: expert.install_count ?? 0,
              })}
            </span>
          </Tooltip>
          {installed ? (
            <div className={styles.expertInstalledLabel}>
              <CheckCircle size={12} />
              {t("experts.installedBadge")}
            </div>
          ) : null}
        </div>
        <div className={styles.marketCardActions}>
          {isAdmin ? (
            <>
              <Tooltip title={t("experts.marketAdmin.edit")}>
                <Button
                  size="small"
                  type="text"
                  icon={<Pencil size={14} />}
                  aria-label={t("experts.marketAdmin.edit")}
                  onClick={(event) => {
                    event.stopPropagation();
                    onEdit(expert);
                  }}
                />
              </Tooltip>
              <Tooltip title={t("experts.marketAdmin.delete")}>
                <Button
                  size="small"
                  type="text"
                  danger
                  icon={<Trash2 size={14} />}
                  aria-label={t("experts.marketAdmin.delete")}
                  onClick={(event) => {
                    event.stopPropagation();
                    onDelete(expert);
                  }}
                />
              </Tooltip>
            </>
          ) : null}
          <Button
            size="small"
            type="primary"
            className={styles.marketCreateBtn}
            icon={<Download size={14} />}
            onClick={(event) => {
              event.stopPropagation();
              onRecruit(expert);
            }}
          >
            {installed
              ? t("experts.createAgainFromMarket")
              : t("experts.createFromMarket")}
          </Button>
        </div>
      </div>
    </div>
  );
});
