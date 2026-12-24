import { useTranslation } from "react-i18next";

import { publicUrl } from "../../utils/publicUrl";
import OctopSpinner from "../OctopSpinner";
import styles from "./BrandLoading.module.less";

interface BrandLoadingProps {
  /** Status line beside the arc. Defaults to the shared loading label. */
  label?: string;
  /** Cover the viewport. Route fallbacks fill their parent instead. */
  viewport?: boolean;
}

/**
 * Full-page wait: the prototype seal lockup above the shared arc and a status
 * line. Same composition as the shell splash and the first-paint boot
 * screen in index.html.
 */
export default function BrandLoading({ label, viewport }: BrandLoadingProps) {
  const { t } = useTranslation();

  return (
    <div
      className={viewport ? `${styles.host} ${styles.viewport}` : styles.host}
      role="status"
      aria-live="polite"
    >
      <div className={styles.stack}>
        <div className={styles.brandLockup}>
          <img
            className={styles.logo}
            src={publicUrl("logo_seal.png")}
            alt="掌舵 · 私董智库"
            width={56}
            height={56}
          />
          <div className={styles.brandTitle}>掌舵 · 私董智库</div>
        </div>
        <p className={styles.status}>
          <OctopSpinner />
          <span>{label ?? t("common.loading")}</span>
        </p>
      </div>
    </div>
  );
}
