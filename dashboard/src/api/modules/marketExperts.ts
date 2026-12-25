import { request, requestUpload } from "../request";
import type {
  InstallPublishedExpertBody,
  InstalledPublishedExpert,
} from "./publishedExperts";

export type MarketExpertSort = "default" | "latest" | "hot";
export type MarketRoleType = "expert" | "assistant";

export interface MarketLocalizedText {
  zh?: string;
  en?: string;
}

export interface MarketQuickPrompt {
  title?: MarketLocalizedText;
  description?: MarketLocalizedText;
  prompt?: MarketLocalizedText;
  color?: string;
  icon_name?: string | null;
}

export interface MarketExpert {
  id: string;
  slug: string;
  name: string;
  description: string;
  created_by: string;
  creator_username: string | null;
  source_agent_id: string | null;
  icon_name: string | null;
  icon_url: string | null;
  color: string | null;
  skill_count: number;
  install_count: number;
  last_installed_at: string | null;
  sort_weight: number;
  created_at: string;
  updated_at: string;
  role_type: MarketRoleType;
  scene: string | null;
  person: string | null;
  title: string | null;
  tags: string[];
  welcome_message?: MarketLocalizedText;
  quick_prompts?: MarketQuickPrompt[];
}

export interface MarketExpertDetail extends MarketExpert {
  files: string[];
  file_contents: Record<string, string>;
}

export interface MarketExpertFileInput {
  path: string;
  content: string;
}

export interface MarketExpertCreateBody {
  name: string;
  slug?: string;
  description?: string;
  icon_name?: string | null;
  color?: string | null;
  role_type?: MarketRoleType | null;
  scene?: string | null;
  person?: string | null;
  title?: string | null;
  tags?: string[] | null;
  welcome_message?: MarketLocalizedText | null;
  quick_prompts?: MarketQuickPrompt[] | null;
  task_examples?: Record<string, string[]> | null;
  files?: MarketExpertFileInput[] | null;
  source_agent_id?: string;
  sort_weight?: number;
}

export interface MarketExpertUpdateBody {
  name?: string;
  slug?: string;
  description?: string;
  icon_name?: string | null;
  color?: string | null;
  role_type?: MarketRoleType | null;
  scene?: string | null;
  person?: string | null;
  title?: string | null;
  tags?: string[] | null;
  welcome_message?: MarketLocalizedText | null;
  quick_prompts?: MarketQuickPrompt[] | null;
  task_examples?: Record<string, string[]> | null;
  files?: MarketExpertFileInput[] | null;
  sort_weight?: number;
}

export type MarketExpertInstallBody = Omit<
  InstallPublishedExpertBody,
  "name"
> & {
  name?: string;
  role_type?: MarketRoleType | null;
  scene?: string | null;
  person?: string | null;
  title?: string | null;
  tags?: string[] | null;
};

export interface InstalledMarketExpert
  extends Omit<InstalledPublishedExpert, "published_expert_id"> {
  market_expert_id: string;
  hub_skill_errors?: string[];
  copy_skill_errors?: string[];
  role_type?: MarketRoleType;
  scene?: string | null;
  person?: string | null;
  title?: string | null;
  tags?: string[];
}

const marketPath = (marketExpertId: string) =>
  `/v2/market/experts/${encodeURIComponent(marketExpertId)}`;

export const marketExpertsApi = {
  list: (params?: {
    scene?: string;
    q?: string;
    sort?: MarketExpertSort;
  }): Promise<MarketExpert[]> => {
    const search = new URLSearchParams();
    const scene = params?.scene?.trim();
    const query = params?.q?.trim();
    if (scene) search.set("scene", scene);
    if (query) search.set("q", query);
    if (params?.sort) search.set("sort", params.sort);
    const qs = search.toString();
    return request<MarketExpert[]>(
      qs ? `/v2/market/experts?${qs}` : "/v2/market/experts",
    );
  },

  get: (marketExpertId: string) =>
    request<MarketExpertDetail>(marketPath(marketExpertId)),

  create: (body: MarketExpertCreateBody) =>
    request<MarketExpert>("/v2/market/experts", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  update: (marketExpertId: string, body: MarketExpertUpdateBody) =>
    request<MarketExpert>(marketPath(marketExpertId), {
      method: "PATCH",
      body: JSON.stringify(body),
    }),

  uploadAvatar: (marketExpertId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return requestUpload<MarketExpert>(
      `${marketPath(marketExpertId)}/avatar`,
      form,
      { method: "POST" },
    );
  },

  remove: (marketExpertId: string) =>
    request<{ deleted: boolean; id: string }>(marketPath(marketExpertId), {
      method: "DELETE",
    }),

  install: (marketExpertId: string, body: MarketExpertInstallBody) =>
    request<InstalledMarketExpert>(`${marketPath(marketExpertId)}/install`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
};
