import { request } from "../request";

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

export type MobileAgentPatchBody = MobileProfileFields & {
  [key: string]: unknown;
};

export interface MobileCreatedAgent {
  agent_id: string;
  name: string;
  hub_skill_errors?: string[];
  copy_skill_errors?: string[];
}

export const MOBILE_SCENE_OPTIONS: { value: string; labelKey: string }[] = [
  { value: "finance", labelKey: "experts.mobileProfile.sceneFinance" },
  { value: "pr", labelKey: "experts.mobileProfile.scenePr" },
  { value: "sales", labelKey: "experts.mobileProfile.sceneSales" },
  { value: "ai", labelKey: "experts.mobileProfile.sceneAi" },
];

const agentPath = (agentId: string) =>
  `/v2/agents/${encodeURIComponent(agentId)}`;

/** Client for the additive /api/v2 roster and bundled-expert endpoints. */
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
};
