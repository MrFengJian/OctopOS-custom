import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import cx from "classnames";

import type { MarketExpert } from "../../../api/modules/marketExperts";
import type { MobilePublishedExpert } from "../../../api/modules/mobileV2";
import type { OctopAgent } from "../../../context/AgentContext";
import ExpertMarketTab from "./ExpertMarketTab";
import SharedExpertTab from "./SharedExpertTab";
import styles from "../index.module.less";

type MarketSource = "market" | "published";

interface ExpertMarketSourceProps {
  lang: "zh" | "en";
  installedExpertIds: Set<string>;
  agents: OctopAgent[];
  /** Recruit an agent from the admin-curated market. */
  onRequestCreate: (expert: MarketExpert) => void;
  /** Recruit an agent from a user-shared template. */
  onRequestInstall: (expert: MobilePublishedExpert) => void;
}

/**
 * The "Expert Market" page tab.
 *
 * Keeps the original page's inner switcher: an "expert market" sub-tab
 * (the admin-curated catalog served by `/api/v2/market/experts`) and a
 * "shared by users" sub-tab (the templates published on this instance and
 * served by `/api/v2/experts/published`). The two sources stay isolated —
 * different tables, different counters, different install endpoints.
 */
export default function ExpertMarketSource({
  lang,
  installedExpertIds,
  agents,
  onRequestCreate,
  onRequestInstall,
}: ExpertMarketSourceProps) {
  const { t } = useTranslation();
  const [source, setSource] = useState<MarketSource>("market");
  const marketTabRef = useRef<HTMLButtonElement>(null);
  const sharedTabRef = useRef<HTMLButtonElement>(null);
  const mountedRef = useRef(false);

  // Swapping panes remounts the sub-tab buttons, so keyboard focus has to be
  // restored onto the newly rendered one.
  useEffect(() => {
    if (!mountedRef.current) {
      mountedRef.current = true;
      return;
    }
    (source === "market"
      ? marketTabRef.current
      : sharedTabRef.current
    )?.focus();
  }, [source]);

  const sourceTabs = (
    <div className={styles.marketSourceTabs} role="tablist">
      <button
        type="button"
        role="tab"
        ref={marketTabRef}
        aria-selected={source === "market"}
        className={cx(
          styles.marketSourceTab,
          source === "market" && styles.marketSourceTabActive,
        )}
        onClick={() => setSource("market")}
      >
        {t("experts.expertMarket")}
      </button>
      <button
        type="button"
        role="tab"
        ref={sharedTabRef}
        aria-selected={source === "published"}
        className={cx(
          styles.marketSourceTab,
          source === "published" && styles.marketSourceTabActive,
        )}
        onClick={() => setSource("published")}
      >
        {t("experts.userSharedMarket")}
      </button>
    </div>
  );

  return source === "market" ? (
    <ExpertMarketTab
      lang={lang}
      installedExpertIds={installedExpertIds}
      agents={agents}
      onRequestCreate={onRequestCreate}
      sourceTabs={sourceTabs}
    />
  ) : (
    <SharedExpertTab
      onRequestInstall={onRequestInstall}
      sourceTabs={sourceTabs}
    />
  );
}
