import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Alert, Button, Drawer, Form, Input, Spin } from "antd";
import { message } from "@/utils/antdMessage";

import { agentChatApi } from "../../../api/modules/agentChat";
import {
  publishedExpertsApi,
  type PublishedExpert,
} from "../../../api/modules/publishedExperts";
import {
  mobileV2Api,
  type MobileProfileFields,
  type MobilePublishExpertBody,
  type MobileRoleType,
} from "../../../api/modules/mobileV2";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import MobileProfileFormItems from "./MobileProfileFormItems";
import type { OctopAgent } from "../../../context/AgentContext";
import { apiErrorMessage } from "../../../utils/apiError";
import { pickLocale } from "../../../utils/localizedText";
import styles from "../index.module.less";

export interface PublishExpertDrawerProps {
  open: boolean;
  mode: "publish" | "refresh";
  agent: OctopAgent;
  published: PublishedExpert | null;
  onClose: () => void;
  onSuccess: () => void;
}

interface PublishFormValues {
  name: string;
  description?: string;
  welcome_zh?: string;
  welcome_en?: string;
  role_type?: MobileRoleType;
  scene?: string;
  person?: string;
  title?: string;
  tags?: string[];
}

export default function PublishExpertDrawer({
  open,
  mode,
  agent,
  published,
  onClose,
  onSuccess,
}: PublishExpertDrawerProps) {
  const { t } = useTranslation();
  const currentUser = useCurrentUser();
  const isAdmin = currentUser?.role === "admin";
  const [form] = Form.useForm<PublishFormValues>();
  const [submitting, setSubmitting] = useState(false);
  const [prefillLoading, setPrefillLoading] = useState(false);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;

    const loadDefaults = async () => {
      setPrefillLoading(true);
      const baseName =
        mode === "refresh" && published ? published.name : agent.name;
      const baseDescription =
        mode === "refresh" && published
          ? published.description
          : agent.description || "";

      const [welcomeRes, profileRes] = await Promise.allSettled([
        agentChatApi.welcome(agent.agent_id),
        isAdmin
          ? mode === "refresh" && published
            ? mobileV2Api.getPublished(published.id)
            : mobileV2Api.getAgent<MobileProfileFields>(agent.agent_id)
          : Promise.resolve(null),
      ]);
      if (cancelled) return;
      const welcome =
        welcomeRes.status === "fulfilled" ? welcomeRes.value : null;
      const prof = profileRes.status === "fulfilled" ? profileRes.value : null;
      form.setFieldsValue({
        name: baseName,
        description: baseDescription,
        welcome_zh: welcome ? pickLocale(welcome.welcome_message, "zh") : "",
        welcome_en: welcome ? pickLocale(welcome.welcome_message, "en") : "",
        role_type: prof?.role_type ?? "expert",
        scene: prof?.scene ?? undefined,
        person: prof?.person ?? "",
        title: prof?.title ?? "",
        tags: prof?.tags ?? [],
      });
      setPrefillLoading(false);
    };

    void loadDefaults();
    return () => {
      cancelled = true;
    };
  }, [open, mode, agent, published, form, isAdmin]);

  const buildBody = (values: PublishFormValues): MobilePublishExpertBody => {
    const base: MobilePublishExpertBody = {
      name: values.name.trim(),
      description: values.description?.trim() || "",
      welcome_message: {
        zh: values.welcome_zh?.trim() || "",
        en: values.welcome_en?.trim() || "",
      },
    };
    if (!isAdmin) return base;
    return {
      ...base,
      role_type: values.role_type ?? "expert",
      scene: values.scene?.trim() || "",
      person: values.person?.trim() || "",
      title: values.title?.trim() || "",
      tags: values.tags ?? [],
    };
  };

  const handleSubmit = async () => {
    let values: PublishFormValues;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }

    setSubmitting(true);
    try {
      const body = buildBody(values);
      if (mode === "refresh" && published) {
        if (isAdmin) {
          await mobileV2Api.refreshPublished(published.id, body);
        } else {
          await publishedExpertsApi.refresh(published.id, body);
        }
        message.success(t("experts.published.updateSuccess"));
      } else {
        if (isAdmin) {
          await mobileV2Api.publishExpert(agent.agent_id, body);
        } else {
          await publishedExpertsApi.publish(agent.agent_id, body);
        }
        message.success(t("experts.published.publishSuccessHint"));
      }
      onSuccess();
      onClose();
    } catch (err) {
      message.error(
        apiErrorMessage(
          err,
          mode === "refresh"
            ? t("experts.published.updateFailed")
            : t("experts.published.publishFailed"),
          t,
        ),
      );
    } finally {
      setSubmitting(false);
    }
  };

  const primaryLabel =
    mode === "refresh"
      ? t("experts.published.update")
      : t("experts.published.publish");

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={520}
      destroyOnHidden
      maskClosable={!submitting}
      closable={!submitting}
      title={
        mode === "refresh"
          ? t("experts.published.update")
          : t("experts.published.drawerTitle")
      }
      footer={
        <div className={styles.publishDrawerFooter}>
          <Button onClick={onClose} disabled={submitting}>
            {t("common.cancel")}
          </Button>
          <Button
            type="primary"
            loading={submitting}
            disabled={prefillLoading}
            onClick={() => void handleSubmit()}
          >
            {primaryLabel}
          </Button>
        </div>
      }
    >
      <div className={styles.publishDrawerBody}>
        {prefillLoading ? (
          <div className={styles.publishDrawerLoading}>
            <Spin size="small" />
          </div>
        ) : null}

        <Alert
          type="info"
          showIcon
          className={styles.publishDrawerHint}
          message={t("experts.published.drawerHint")}
        />

        <Form
          form={form}
          layout="vertical"
          requiredMark={false}
          disabled={prefillLoading || submitting}
        >
          <Form.Item
            name="name"
            label={t("experts.published.fieldName")}
            rules={[
              {
                required: true,
                message: t("experts.pleaseEnterName"),
              },
            ]}
          >
            <Input placeholder={t("experts.agentNameLabel")} />
          </Form.Item>
          <Form.Item
            name="description"
            label={t("experts.published.fieldDescription")}
          >
            <Input.TextArea
              rows={3}
              placeholder={t("experts.table.description")}
            />
          </Form.Item>
          {isAdmin ? <MobileProfileFormItems /> : null}
          <Form.Item
            name="welcome_zh"
            label={t("experts.published.fieldWelcomeZh")}
          >
            <Input.TextArea
              rows={2}
              placeholder={t("experts.published.fieldWelcomePlaceholder")}
            />
          </Form.Item>
          <Form.Item
            name="welcome_en"
            label={t("experts.published.fieldWelcomeEn")}
          >
            <Input.TextArea
              rows={2}
              placeholder={t("experts.published.fieldWelcomePlaceholder")}
            />
          </Form.Item>
        </Form>
      </div>
    </Drawer>
  );
}
