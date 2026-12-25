import { request } from "../request";
import type {
  InstallPublishedExpertBody,
  InstalledPublishedExpert,
  PublishedExpert,
} from "./publishedExperts";

/** Mobile roster tab: expert vs assistant instance. */
export type MobileRoleType = "expert" | "assistant";

export type MobileProfileFields = {
  role_type?: MobileRoleType | null;
  scene?: string | null;
  person?: string | null;
  title?: string | null;
  tags?: string[] | null;
};

/** Shape resolved by v2 read endpoints for the five profile columns. */
export interface MobileResolvedProfile {
  role_type: MobileRoleType;
  scene: string | null;
  person: string | null;
  title: string | null;
  tags: string[];
  market_expert_id: string | null;
}

export type MobileFromExpertBody = MobileProfileFields & {
  name: string;
  [key: string]: unknown;
};

export interface MobilePublishExpertBody extends MobileProfileFields {
  name: string;
  description?: string;
  slug?: string;
  welcome_message?: { zh?: string; en?: string };
  quick_prompts?: InstallPublishedExpertBody["quick_prompts"];
}

export type MobileRefreshPublishedExpertBody =
  Partial<MobilePublishExpertBody> & {
    name?: string;
  };

export type MobileInstallPublishedExpertBody = Omit<
  InstallPublishedExpertBody,
  "name"
> &
  MobileProfileFields & {
    name?: string;
  };

export type MobileAgentPatchBody = MobileProfileFields & {
  [key: string]: unknown;
};

export interface MobileCreatedAgent {
  agent_id: string;
  name: string;
  hub_skill_errors?: string[];
  copy_skill_errors?: string[];
}

/** A shared template as the mobile market sees it (profile fields included). */
export type MobilePublishedExpert = PublishedExpert &
  MobileResolvedProfile & {
    welcome_message?: { zh?: string; en?: string };
    quick_prompts?: InstallPublishedExpertBody["quick_prompts"];
  };

/** Shared-template detail: the list row plus the snapshot file inventory. */
export interface MobilePublishedExpertDetail extends MobilePublishedExpert {
  files?: string[];
  file_contents?: Record<string, string> | { name: string; content: string }[];
}

export const MOBILE_SCENE_OPTIONS: { value: string; labelKey: string }[] = [
  { value: "finance", labelKey: "experts.mobileProfile.sceneFinance" },
  { value: "pr", labelKey: "experts.mobileProfile.scenePr" },
  { value: "sales", labelKey: "experts.mobileProfile.sceneSales" },
  { value: "legal", labelKey: "experts.mobileProfile.sceneLegal" },
  { value: "ai", labelKey: "experts.mobileProfile.sceneAi" },
];

const agentPath = (agentId: string) =>
  `/v2/agents/${encodeURIComponent(agentId)}`;

const publishedPath = (expertId: string) =>
  `/v2/experts/published/${encodeURIComponent(expertId)}`;

/** Client for the additive /api/v2 roster, shared market and bundled-expert endpoints. */
export const mobileV2Api = {
  listAgents: <T = Array<Record<string, unknown>>>(roleType?: MobileRoleType) =>
    request<T>(
      roleType
        ? `/v2/agents?role_type=${encodeURIComponent(roleType)}`
        : "/v2/agents",
    ),

  getAgent: <T = Record<string, unknown>>(agentId: string) =>
    request<T>(agentPath(agentId)),

  patchAgent: <T = Record<string, unknown>>(
    agentId: string,
    body: MobileAgentPatchBody,
  ) =>
    request<T>(agentPath(agentId), {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  createFromExpert: <T = MobileCreatedAgent>(
    expertId: string,
    body: MobileFromExpertBody,
  ) =>
    request<T>(`/v2/agents/from-expert/${encodeURIComponent(expertId)}`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /* ── Shared market path (templates published on this instance) ── */

  listPublished: (scene?: string) =>
    request<MobilePublishedExpert[]>(
      scene
        ? `/v2/experts/published?scene=${encodeURIComponent(scene)}`
        : "/v2/experts/published",
    ),

  getPublished: <T = MobilePublishedExpertDetail>(expertId: string) =>
    request<T>(publishedPath(expertId)),

  publishExpert: (agentId: string, body: MobilePublishExpertBody) =>
    request<MobilePublishedExpert>(`${agentPath(agentId)}/publish-expert`, {
      method: "POST",
      body: JSON.stringify(body),
    }),

  refreshPublished: (
    expertId: string,
    body?: MobileRefreshPublishedExpertBody,
  ) =>
    request<MobilePublishedExpert>(`${publishedPath(expertId)}/refresh`, {
      method: "POST",
      body: body ? JSON.stringify(body) : undefined,
    }),

  installPublished: (
    expertId: string,
    body: MobileInstallPublishedExpertBody,
  ) =>
    request<InstalledPublishedExpert & MobileResolvedProfile>(
      `${publishedPath(expertId)}/install`,
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    ),
};
