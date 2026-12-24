import { useTranslation } from "react-i18next";
import { Form, Input, Select } from "antd";

import { MOBILE_SCENE_OPTIONS } from "../../../api/modules/mobileV2";

interface MobileProfileFormItemsProps {
  /** Show scene / persona market fields alongside the roster role_type. */
  includeMarketFields?: boolean;
}

/**
 * Shared v2 profile fields (role_type / scene / person / title / tags) backed by
 * dedicated DB columns — never written into agents.config_json.
 */
export default function MobileProfileFormItems({
  includeMarketFields = true,
}: MobileProfileFormItemsProps) {
  const { t } = useTranslation();
  return (
    <>
      <Form.Item
        name="role_type"
        label={t("experts.mobileProfile.roleType")}
        tooltip={t("experts.mobileProfile.roleTypeHint")}
      >
        <Select
          options={[
            {
              value: "expert",
              label: t("experts.mobileProfile.roleExpert"),
            },
            {
              value: "assistant",
              label: t("experts.mobileProfile.roleAssistant"),
            },
          ]}
        />
      </Form.Item>
      {includeMarketFields ? (
        <>
          <Form.Item
            name="scene"
            label={t("experts.mobileProfile.scene")}
            tooltip={t("experts.mobileProfile.sceneHint")}
          >
            <Select
              allowClear
              placeholder={t("experts.mobileProfile.scenePlaceholder")}
              options={MOBILE_SCENE_OPTIONS.map((opt) => ({
                value: opt.value,
                label: t(opt.labelKey),
              }))}
            />
          </Form.Item>
          <Form.Item
            name="person"
            label={t("experts.mobileProfile.person")}
            tooltip={t("experts.mobileProfile.personHint")}
          >
            <Input placeholder={t("experts.mobileProfile.personPlaceholder")} />
          </Form.Item>
          <Form.Item name="title" label={t("experts.mobileProfile.title")}>
            <Input placeholder={t("experts.mobileProfile.titlePlaceholder")} />
          </Form.Item>
          <Form.Item name="tags" label={t("experts.mobileProfile.tags")}>
            <Select
              mode="tags"
              open={false}
              suffixIcon={null}
              placeholder={t("experts.mobileProfile.tagsPlaceholder")}
              tokenSeparators={[",", "，", "·", "\n"]}
            />
          </Form.Item>
        </>
      ) : null}
    </>
  );
}
