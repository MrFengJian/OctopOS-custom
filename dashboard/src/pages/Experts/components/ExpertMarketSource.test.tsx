import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { marketExpertsApi } from "../../../api/modules/marketExperts";
import { mobileV2Api } from "../../../api/modules/mobileV2";
import ExpertMarketSource from "./ExpertMarketSource";

vi.mock("../../../api/modules/marketExperts", async (importOriginal) => {
  const actual = await importOriginal<
    typeof import("../../../api/modules/marketExperts")
  >();
  return {
    ...actual,
    marketExpertsApi: {
      ...actual.marketExpertsApi,
      list: vi.fn().mockResolvedValue([]),
      get: vi.fn(),
      remove: vi.fn(),
    },
  };
});

vi.mock("../../../api/modules/mobileV2", async (importOriginal) => {
  const actual = await importOriginal<
    typeof import("../../../api/modules/mobileV2")
  >();
  return {
    ...actual,
    mobileV2Api: {
      ...actual.mobileV2Api,
      listPublished: vi.fn().mockResolvedValue([]),
      refreshPublished: vi.fn().mockResolvedValue({}),
    },
  };
});

vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: "1", role: "admin" }),
}));

vi.mock("../../../components/Markdown/LazyMarkdown", () => ({
  default: () => null,
}));

const marketRow = {
  id: "m1",
  slug: "m1",
  name: "市场预算专家",
  description: "market desc",
  created_by: "1",
  creator_username: "admin",
  source_agent_id: null,
  icon_name: "zap",
  icon_url: null,
  color: null,
  skill_count: 1,
  install_count: 0,
  last_installed_at: null,
  sort_weight: 0,
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-01T00:00:00Z",
  role_type: "expert" as const,
  scene: "finance",
  person: null,
  title: null,
  tags: [],
  quick_prompts: [],
};

const publishedRow = {
  id: "p1",
  slug: "p1",
  name: "分享预算专家",
  description: "shared desc",
  created_by: "1",
  creator_username: "admin",
  source_agent_id: null,
  icon_name: "zap",
  icon_url: null,
  color: null,
  skill_count: 1,
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-01T00:00:00Z",
  role_type: "expert" as const,
  scene: "finance",
  person: null,
  title: null,
  tags: [],
};

function renderSource() {
  return render(
    <ExpertMarketSource
      lang="zh"
      installedExpertIds={new Set<string>()}
      agents={[]}
      onRequestCreate={vi.fn()}
      onRequestInstall={vi.fn()}
    />,
  );
}

describe("ExpertMarketSource sub-tabs", () => {
  beforeEach(() => {
    vi.mocked(marketExpertsApi.list).mockResolvedValue([marketRow]);
    vi.mocked(mobileV2Api.listPublished).mockResolvedValue([publishedRow]);
  });

  it("switches between the curated market and the user-shared templates", async () => {
    const user = userEvent.setup();
    renderSource();

    const marketTab = await screen.findByRole("tab", {
      name: "experts.expertMarket",
    });
    expect(marketTab).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("tab", { name: "experts.userSharedMarket" }),
    ).toHaveAttribute("aria-selected", "false");
    expect(await screen.findByText("市场预算专家")).toBeInTheDocument();
    expect(screen.queryByText("分享预算专家")).not.toBeInTheDocument();

    // Switching to the shared pane loads the v2 published surface.
    await user.click(
      screen.getByRole("tab", { name: "experts.userSharedMarket" }),
    );
    expect(
      screen.getByRole("tab", { name: "experts.userSharedMarket" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("tab", { name: "experts.expertMarket" }),
    ).toHaveAttribute("aria-selected", "false");
    expect(await screen.findByText("分享预算专家")).toBeInTheDocument();
    expect(screen.queryByText("市场预算专家")).not.toBeInTheDocument();
    expect(mobileV2Api.listPublished).toHaveBeenCalled();
  });
});
