import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  Button,
  Drawer,
  Form,
  Input,
  InputNumber,
  Select,
  Segmented,
  Spin,
  Upload,
} from "antd";
import { message } from "@/utils/antdMessage";
import { Plus, Trash2 } from "lucide-react";

import {
  marketExpertsApi,
  type MarketExpert,
  type MarketExpertCreateBody,
  type MarketExpertDetail,
  type MarketExpertFileInput,
  type MarketExpertUpdateBody,
  type MarketQuickPrompt,
} from "../../../api/modules/marketExperts";
import type { OctopAgent } from "../../../context/AgentContext";
import type { MobileRoleType } from "../../../api/modules/mobileV2";
import ExpertColorPicker from "../../../components/ExpertColorPicker";
import MobileProfileFormItems from "./MobileProfileFormItems";
import { ExpertIcon } from "./iconForName";
import FileEditModal from "./FileEditModal";
import { normalizeQuickPrompts, type QuickPrompt } from "./welcomeManifest";
import { apiErrorMessage } from "../../../utils/apiError";
import {
  expertPaletteColor,
  parseStoredColor,
} from "../../../utils/expertColor";
import {
  DEFAULT_PALETTE,
  isCuratedPalette,
} from "../../../styles/themePalettes";
import styles from "../index.module.less";

export const MARKET_PROMPT_FILES = [
  "SOUL.md",
  "IDENTITY.md",
  "USER.md",
  "AGENTS.md",
  "TOOLS.md",
  "HEARTBEAT.md",
  "PROACTIVE.md",
] as const;

interface MarketExpertDrawerProps {
  open: boolean;
  mode: "create" | "edit";
  expert: MarketExpert | null;
  /** Admin-owned agents eligible to be snapshotted into the market. */
  agents: OctopAgent[];
  onClose: () => void;
  onSaved: (expert: MarketExpert) => void;
}

interface MarketFormValues {
  name: string;
  slug?: string;
  description?: string;
  role_type?: MobileRoleType;
  scene?: string;
  person?: string;
  title?: string;
  tags?: string[];
  sort_weight?: number;
  welcome_zh?: string;
  welcome_en?: string;
}

const SOURCE_BLANK = "blank";
const SOURCE_AGENT = "agent";

function toApiQuickPrompts(prompts: QuickPrompt[]): MarketQuickPrompt[] {
  return prompts.map((prompt) => ({
    title: { zh: prompt.title.zh ?? "", en: prompt.title.en ?? "" },
    description: {
      zh: prompt.description.zh ?? "",
      en: prompt.description.en ?? "",
    },
    prompt: { zh: prompt.prompt.zh ?? "", en: prompt.prompt.en ?? "" },
    color: prompt.color || "#e8f4ff",
    icon_name: prompt.icon_name ?? null,
  }));
}

function filesToArray(files: Record<string, string>): MarketExpertFileInput[] {
  return MARKET_PROMPT_FILES.filter((name) => name in files).map((name) => ({
    path: name,
    content: files[name] ?? "",
  }));
}

function emptyPrompt(): QuickPrompt {
  return {
    title: { zh: "", en: "" },
    description: { zh: "", en: "" },
    prompt: { zh: "", en: "" },
    color: "#e8f4ff",
    icon_name: null,
  };
}

export default function MarketExpertDrawer({
  open,
  mode,
  expert,
  agents,
  onClose,
  onSaved,
}: MarketExpertDrawerProps) {
  const { t } = useTranslation();
  const [form] = Form.useForm<MarketFormValues>();
  const [detailLoading, setDetailLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [sourceMode, setSourceMode] = useState<
    typeof SOURCE_BLANK | typeof SOURCE_AGENT
  >(SOURCE_BLANK);
  const [sourceAgentId, setSourceAgentId] = useState<string | undefined>();
  const [colorPalette, setColorPalette] = useState<string>(DEFAULT_PALETTE);
  const [quickPrompts, setQuickPrompts] = useState<QuickPrompt[]>([]);
  const [files, setFiles] = useState<Record<string, string>>({});
  const [addingFile, setAddingFile] = useState<string | undefined>();
  const [editingFile, setEditingFile] = useState<string | null>(null);
  const [avatarFile, setAvatarFile] = useState<File | null>(null);
  const [avatarPreview, setAvatarPreview] = useState<string | null>(null);
  const avatarPreviewRef = useRef<string | null>(null);

  const setAvatarObjectUrl = useCallback((next: string | null) => {
    if (avatarPreviewRef.current?.startsWith("blob:")) {
      URL.revokeObjectURL(avatarPreviewRef.current);
    }
    avatarPreviewRef.current = next;
    setAvatarPreview(next);
  }, []);

  useEffect(
    () => () => {
      if (avatarPreviewRef.current?.startsWith("blob:")) {
        URL.revokeObjectURL(avatarPreviewRef.current);
      }
    },
    [],
  );

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setSourceMode(SOURCE_BLANK);
    setSourceAgentId(undefined);
    setAvatarFile(null);
    setAvatarObjectUrl(null);
    setAddingFile(undefined);
    setEditingFile(null);
    setDetailLoading(mode === "edit" && !!expert);

    if (mode === "edit" && expert) {
      setQuickPrompts([]);
      setFiles({});
      marketExpertsApi
        .get(expert.id)
        .then((detail: MarketExpertDetail) => {
          if (cancelled) return;
          setColorPalette(parseStoredColor(detail.color) ?? DEFAULT_PALETTE);
          setQuickPrompts(normalizeQuickPrompts(detail.quick_prompts));
          setFiles(
            Object.fromEntries(
              MARKET_PROMPT_FILES.filter(
                (name) => name in (detail.file_contents ?? {}),
              ).map((name) => [name, detail.file_contents[name] ?? ""]),
            ),
          );
          form.setFieldsValue({
            name: detail.name,
            slug: detail.slug,
            description: detail.description || "",
            role_type: detail.role_type,
            scene: detail.scene ?? undefined,
            person: detail.person ?? "",
            title: detail.title ?? "",
            tags: detail.tags ?? [],
            sort_weight: detail.sort_weight ?? 0,
            welcome_zh: detail.welcome_message?.zh ?? "",
            welcome_en: detail.welcome_message?.en ?? "",
          });
          setAvatarObjectUrl(detail.icon_url ?? null);
        })
        .catch((err: unknown) => {
          if (cancelled) return;
          message.error(
            apiErrorMessage(err, t("experts.marketDetailLoadFailed"), t),
          );
        })
        .finally(() => {
          if (!cancelled) setDetailLoading(false);
        });
    } else {
      setColorPalette(DEFAULT_PALETTE);
      setQuickPrompts([]);
      setFiles({});
      form.resetFields();
      form.setFieldsValue({ sort_weight: 0 });
    }

    return () => {
      cancelled = true;
    };
  }, [open, mode, expert, form, setAvatarObjectUrl, t]);

  const availableAgentOptions = useMemo(
    () =>
      agents
        .filter((agent) => agent.kind !== "team")
        .map((agent) => ({
          value: agent.agent_id,
          label: `${agent.name} (${agent.agent_id})`,
        })),
    [agents],
  );

  const missingPromptFiles = useMemo(
    () => MARKET_PROMPT_FILES.filter((name) => !(name in files)),
    [files],
  );

  const handleSourceAgentChange = (agentId: string | undefined) => {
    setSourceAgentId(agentId);
    const agent = agents.find((item) => item.agent_id === agentId);
    if (!agent) return;
    if (!form.getFieldValue("name")) form.setFieldsValue({ name: agent.name });
    if (!form.getFieldValue("description")) {
      form.setFieldsValue({ description: agent.description || "" });
    }
    setColorPalette(parseStoredColor(agent.color) ?? DEFAULT_PALETTE);
  };

  const updatePrompt = (
    index: number,
    field: "title" | "description" | "prompt",
    locale: "zh" | "en",
    value: string,
  ) => {
    setQuickPrompts((prev) =>
      prev.map((prompt, i) =>
        i === index
          ? { ...prompt, [field]: { ...prompt[field], [locale]: value } }
          : prompt,
      ),
    );
  };

  const handlePickAvatar = (file: File) => {
    if (file.size > 5 * 1024 * 1024) {
      message.error(t("experts.avatarTooLarge"));
      return;
    }
    if (
      !["image/png", "image/jpeg", "image/webp", "image/gif"].includes(
        file.type,
      )
    ) {
      message.error(t("experts.avatarBadType"));
      return;
    }
    setAvatarFile(file);
    setAvatarObjectUrl(URL.createObjectURL(file));
  };

  const handleSave = async () => {
    let values: MarketFormValues;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    const color = isCuratedPalette(colorPalette)
      ? expertPaletteColor(colorPalette)
      : colorPalette;
    const name = values.name.trim();
    const slug = values.slug?.trim();
    const description = values.description?.trim() ?? "";
    const welcomeZh = values.welcome_zh?.trim() ?? "";
    const welcomeEn = values.welcome_en?.trim() ?? "";
    const tags = values.tags ?? [];
    const sortWeight = values.sort_weight ?? 0;

    setSubmitting(true);
    try {
      let saved: MarketExpert;
      if (mode === "create") {
        const sourceAgent = sourceMode === SOURCE_AGENT && sourceAgentId;
        const body: MarketExpertCreateBody = {
          name,
          ...(slug ? { slug } : {}),
          description,
          color,
          sort_weight: sortWeight,
          ...(sourceAgent ? { source_agent_id: sourceAgentId } : {}),
          ...(values.role_type ? { role_type: values.role_type } : {}),
          ...(values.scene?.trim() ? { scene: values.scene.trim() } : {}),
          ...(values.person?.trim() ? { person: values.person.trim() } : {}),
          ...(values.title?.trim() ? { title: values.title.trim() } : {}),
          ...(tags.length ? { tags } : {}),
          ...(welcomeZh || welcomeEn
            ? { welcome_message: { zh: welcomeZh, en: welcomeEn } }
            : {}),
          ...(quickPrompts.length
            ? { quick_prompts: toApiQuickPrompts(quickPrompts) }
            : {}),
          ...(!sourceAgent && Object.keys(files).length
            ? { files: filesToArray(files) }
            : {}),
        };
        saved = await marketExpertsApi.create(body);
      } else if (expert) {
        const body: MarketExpertUpdateBody = {
          name,
          ...(slug ? { slug } : {}),
          description,
          color,
          role_type: values.role_type ?? "expert",
          scene: values.scene?.trim() || null,
          person: values.person?.trim() || null,
          title: values.title?.trim() || null,
          tags,
          sort_weight: sortWeight,
          welcome_message: { zh: welcomeZh, en: welcomeEn },
          quick_prompts: quickPrompts.length
            ? toApiQuickPrompts(quickPrompts)
            : null,
          files: filesToArray(files),
        };
        saved = await marketExpertsApi.update(expert.id, body);
      } else {
        return;
      }

      if (avatarFile) {
        try {
          saved = await marketExpertsApi.uploadAvatar(saved.id, avatarFile);
        } catch {
          message.warning(t("experts.marketAdmin.avatarUploadLater"));
        }
      }
      message.success(
        mode === "create"
          ? t("experts.marketAdmin.createSuccess", { name: saved.name })
          : t("experts.marketAdmin.updateSuccess", { name: saved.name }),
      );
      onSaved(saved);
      onClose();
    } catch (err) {
      message.error(
        apiErrorMessage(
          err,
          mode === "create"
            ? t("experts.marketAdmin.createFailed")
            : t("experts.marketAdmin.updateFailed"),
          t,
        ),
      );
    } finally {
      setSubmitting(false);
    }
  };

  const accentColor = isCuratedPalette(colorPalette)
    ? expertPaletteColor(colorPalette)
    : colorPalette;
  const title =
    mode === "create"
      ? t("experts.marketAdmin.createTitle")
      : t("experts.marketAdmin.editTitle", {
          name: expert?.name ?? "",
        });
  const editingSource = mode === "create" && sourceMode === SOURCE_AGENT;
  const avatarIconUrl = avatarPreview ?? expert?.icon_url ?? null;

  return (
    <Drawer
      open={open}
      title={title}
      width={560}
      destroyOnHidden
      onClose={onClose}
      footer={
        <div className={styles.publishDrawerFooter}>
          <Button onClick={onClose} disabled={submitting}>
            {t("common.cancel")}
          </Button>
          <Button
            type="primary"
            loading={submitting}
            disabled={detailLoading}
            onClick={() => void handleSave()}
          >
            {mode === "create"
              ? t("experts.marketAdmin.create")
              : t("common.save")}
          </Button>
        </div>
      }
    >
      <div className={styles.publishDrawerBody}>
        {detailLoading ? (
          <div className={styles.publishDrawerLoading}>
            <Spin size="small" />
          </div>
        ) : null}
        <Form
          form={form}
          layout="vertical"
          requiredMark={false}
          disabled={detailLoading || submitting}
        >
          {mode === "create" ? (
            <>
              <Form.Item label={t("experts.marketAdmin.sourceLabel")}>
                <Segmented
                  block
                  value={sourceMode}
                  onChange={(value) =>
                    setSourceMode(
                      value === SOURCE_AGENT ? SOURCE_AGENT : SOURCE_BLANK,
                    )
                  }
                  options={[
                    {
                      value: SOURCE_BLANK,
                      label: t("experts.marketAdmin.sourceBlank"),
                    },
                    {
                      value: SOURCE_AGENT,
                      label: t("experts.marketAdmin.sourceAgent"),
                    },
                  ]}
                />
              </Form.Item>
              {sourceMode === SOURCE_AGENT ? (
                <Form.Item
                  label={t("experts.marketAdmin.sourceAgentLabel")}
                  extra={t("experts.marketAdmin.sourceAgentHint")}
                >
                  <Select
                    showSearch
                    allowClear
                    optionFilterProp="label"
                    value={sourceAgentId}
                    options={availableAgentOptions}
                    placeholder={t(
                      "experts.marketAdmin.sourceAgentPlaceholder",
                    )}
                    onChange={(value) =>
                      handleSourceAgentChange(
                        typeof value === "string" ? value : undefined,
                      )
                    }
                  />
                </Form.Item>
              ) : null}
            </>
          ) : null}

          <Form.Item
            name="name"
            label={t("experts.agentName")}
            rules={[{ required: true, message: t("experts.pleaseEnterName") }]}
          >
            <Input maxLength={128} />
          </Form.Item>
          <Form.Item
            name="slug"
            label={t("experts.marketAdmin.slug")}
            tooltip={t("experts.marketAdmin.slugHint")}
          >
            <Input
              maxLength={128}
              placeholder={t("experts.marketAdmin.slugPlaceholder")}
            />
          </Form.Item>
          <Form.Item name="description" label={t("experts.agentDescription")}>
            <Input.TextArea rows={3} />
          </Form.Item>
          <Form.Item label={t("experts.color")}>
            <ExpertColorPicker
              value={colorPalette}
              onChange={setColorPalette}
            />
          </Form.Item>
          <MobileProfileFormItems />
          <Form.Item
            name="sort_weight"
            label={t("experts.marketAdmin.sortWeight")}
            tooltip={t("experts.marketAdmin.sortWeightHint")}
          >
            <InputNumber style={{ width: "100%" }} />
          </Form.Item>

          <div className={styles.marketSectionTitle}>
            {t("experts.marketAdmin.welcomeSection")}
          </div>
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

          <div className={styles.marketSectionTitle}>
            {t("experts.quickPromptsTitle")}
          </div>
          {quickPrompts.length === 0 ? (
            <div className={styles.marketWorkflowEmpty}>
              {t("experts.noQuickPrompts")}
            </div>
          ) : (
            <div className={styles.marketAdminPromptList}>
              {quickPrompts.map((prompt, index) => (
                <div key={index} className={styles.marketAdminPromptCard}>
                  <div className={styles.marketAdminPromptHeader}>
                    <span>
                      {t("experts.marketAdmin.quickPromptIndex", {
                        index: index + 1,
                      })}
                    </span>
                    <Button
                      type="text"
                      size="small"
                      danger
                      icon={<Trash2 size={14} />}
                      onClick={() =>
                        setQuickPrompts((prev) =>
                          prev.filter((_, i) => i !== index),
                        )
                      }
                    />
                  </div>
                  <Input
                    addonBefore="中"
                    placeholder={t("experts.quickPromptTitle")}
                    value={prompt.title.zh ?? ""}
                    onChange={(e) =>
                      updatePrompt(index, "title", "zh", e.target.value)
                    }
                  />
                  <Input
                    addonBefore="EN"
                    placeholder={t("experts.quickPromptTitle")}
                    value={prompt.title.en ?? ""}
                    onChange={(e) =>
                      updatePrompt(index, "title", "en", e.target.value)
                    }
                  />
                  <Input
                    addonBefore="中"
                    placeholder={t("experts.quickPromptDescription")}
                    value={prompt.description.zh ?? ""}
                    onChange={(e) =>
                      updatePrompt(index, "description", "zh", e.target.value)
                    }
                  />
                  <Input
                    addonBefore="EN"
                    placeholder={t("experts.quickPromptDescription")}
                    value={prompt.description.en ?? ""}
                    onChange={(e) =>
                      updatePrompt(index, "description", "en", e.target.value)
                    }
                  />
                  <Input.TextArea
                    rows={2}
                    placeholder={t("experts.quickPromptContent")}
                    value={prompt.prompt.zh ?? ""}
                    onChange={(e) =>
                      updatePrompt(index, "prompt", "zh", e.target.value)
                    }
                  />
                  <Input.TextArea
                    rows={2}
                    placeholder={`EN - ${t("experts.quickPromptContent")}`}
                    value={prompt.prompt.en ?? ""}
                    onChange={(e) =>
                      updatePrompt(index, "prompt", "en", e.target.value)
                    }
                  />
                </div>
              ))}
            </div>
          )}
          <Button
            size="small"
            icon={<Plus size={14} />}
            style={{ marginBottom: 16 }}
            onClick={() => setQuickPrompts((prev) => [...prev, emptyPrompt()])}
          >
            {t("experts.marketAdmin.addQuickPrompt")}
          </Button>

          <div className={styles.marketSectionTitle}>
            {t("experts.marketAdmin.promptFilesSection")}
          </div>
          {editingSource ? (
            <div className={styles.marketWorkflowEmpty}>
              {t("experts.marketAdmin.sourceAgentFilesHint")}
            </div>
          ) : (
            <>
              {Object.keys(files).length === 0 ? (
                <div className={styles.marketWorkflowEmpty}>
                  {t("experts.marketAdmin.noPromptFiles")}
                </div>
              ) : (
                <div className={styles.marketAdminFileList}>
                  {MARKET_PROMPT_FILES.filter((name) => name in files).map(
                    (name) => (
                      <div key={name} className={styles.marketAdminFileRow}>
                        <span>{name}</span>
                        <div>
                          <Button
                            type="link"
                            size="small"
                            onClick={() => setEditingFile(name)}
                          >
                            {t("experts.editFile")}
                          </Button>
                          <Button
                            type="link"
                            size="small"
                            danger
                            onClick={() =>
                              setFiles((prev) => {
                                const next = { ...prev };
                                delete next[name];
                                return next;
                              })
                            }
                          >
                            {t("common.delete")}
                          </Button>
                        </div>
                      </div>
                    ),
                  )}
                </div>
              )}
              <div className={styles.marketAdminAddFileRow}>
                <Select
                  style={{ flex: 1 }}
                  value={addingFile}
                  options={missingPromptFiles.map((name) => ({
                    value: name,
                    label: name,
                  }))}
                  placeholder={t("experts.marketAdmin.addPromptFile")}
                  onChange={(value) =>
                    setAddingFile(typeof value === "string" ? value : undefined)
                  }
                />
                <Button
                  disabled={!addingFile}
                  onClick={() => {
                    if (!addingFile) return;
                    setFiles((prev) => ({ ...prev, [addingFile]: "" }));
                    setEditingFile(addingFile);
                    setAddingFile(undefined);
                  }}
                >
                  {t("common.add")}
                </Button>
              </div>
            </>
          )}

          <div className={styles.marketSectionTitle}>
            {t("experts.marketAdmin.avatarSection")}
          </div>
          <div className={styles.marketAdminAvatarRow}>
            <div
              className={styles.agentCard2Icon}
              style={{ color: accentColor }}
            >
              <ExpertIcon
                iconUrl={avatarIconUrl}
                iconName={expert?.icon_name || "zap"}
                size={avatarIconUrl ? 44 : 26}
                className={
                  avatarIconUrl ? styles.agentCard2IconFill : undefined
                }
              />
            </div>
            <Upload
              accept="image/png,image/jpeg,image/webp,image/gif"
              showUploadList={false}
              beforeUpload={(file) => {
                handlePickAvatar(file);
                return false;
              }}
            >
              <Button>{t("experts.avatarChange")}</Button>
            </Upload>
          </div>
        </Form>
        <FileEditModal
          open={!!editingFile}
          filePath={editingFile}
          localValue={editingFile ? files[editingFile] ?? "" : ""}
          onClose={() => setEditingFile(null)}
          onSaved={() => undefined}
          onLocalSave={(content) => {
            if (!editingFile) return;
            setFiles((prev) => ({ ...prev, [editingFile]: content }));
          }}
        />
      </div>
    </Drawer>
  );
}
