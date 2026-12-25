import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { MarketExpert } from "../../../api/modules/marketExperts";
import { marketExpertsApi } from "../../../api/modules/marketExperts";
import ExpertMarketTab from "./ExpertMarketTab";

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

const hoisted = vi.hoisted(() => ({
  currentUser: { id: "1", role: "admin" } as {
    id: string;
    role: string;
  },
}));

vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => hoisted.currentUser,
}));

vi.mock("../../../components/Markdown/LazyMarkdown", () => ({
  default: () => null,
}));

function makeExpert(
  id: string,
  name: string,
  scene: string | null,
  installCount = 0,
): MarketExpert {
  return {
    id,
    slug: id,
    name,
    description: `${name} description`,
    created_by: "1",
    creator_username: "admin",
    source_agent_id: null,
    icon_name: "zap",
    icon_url: null,
    color: null,
    skill_count: 2,
    install_count: installCount,
    last_installed_at: null,
    sort_weight: 0,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    role_type: "expert",
    scene,
    person: null,
    title: null,
    tags: [],
    quick_prompts: [],
  };
}

const marketItems = [
  makeExpert("m1", "预算分析专家", "finance", 12),
  makeExpert("m2", "财务风控专家", "finance", 3),
  makeExpert("m3", "智能办公助手", "ai", 0),
  makeExpert("m4", "通用市场专家", null, 1),
];

function renderMarket() {
  return render(
    <ExpertMarketTab
      lang="zh"
      installedExpertIds={new Set<string>(["m1"])}
      agents={[]}
      onRequestCreate={vi.fn()}
    />,
  );
}

describe("ExpertMarketTab market catalog", () => {
  beforeEach(() => {
    hoisted.currentUser = { id: "1", role: "admin" };
    vi.mocked(marketExpertsApi.list).mockResolvedValue(marketItems);
  });

  it("renders flat cards from the market API and filters by scene pills", async () => {
    const user = userEvent.setup();
    const { container } = renderMarket();

    expect(
      await screen.findByRole("button", { name: "全部", pressed: true }),
    ).toBeInTheDocument();
    for (const item of marketItems) {
      expect(screen.getByText(item.name)).toBeInTheDocument();
    }
    expect(container.querySelectorAll("section")).toHaveLength(0);
    expect(marketExpertsApi.list).toHaveBeenCalledWith({ sort: "default" });

    const financePill = screen.getByRole("button", {
      name: "experts.mobileProfile.sceneFinance",
    });
    await user.click(financePill);
    expect(financePill).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("预算分析专家")).toBeInTheDocument();
    expect(screen.getByText("财务风控专家")).toBeInTheDocument();
    expect(screen.queryByText("智能办公助手")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "未分组" }));
    expect(screen.getByText("通用市场专家")).toBeInTheDocument();
    expect(screen.queryByText("预算分析专家")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "全部" }));
    await user.type(
      screen.getByPlaceholderText("experts.marketSearchPlaceholder"),
      "智能办公",
    );
    expect(screen.getByText("智能办公助手")).toBeInTheDocument();
    expect(screen.queryByText("预算分析专家")).not.toBeInTheDocument();
  });

  it("shows admin create and per-card management actions only to admins", async () => {
    const { unmount } = renderMarket();
    expect(
      await screen.findByRole("button", {
        name: /experts\.marketAdmin\.create/,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "experts.marketAdmin.edit" }),
    ).toHaveLength(marketItems.length);
    unmount();

    hoisted.currentUser = { id: "2", role: "member" };
    renderMarket();
    expect(
      await screen.findByRole("button", { name: "全部", pressed: true }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /experts\.marketAdmin\.create/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "experts.marketAdmin.edit" }),
    ).not.toBeInTheDocument();
  });
});
