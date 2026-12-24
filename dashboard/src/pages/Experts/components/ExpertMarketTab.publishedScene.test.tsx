import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { MobilePublishedExpert } from "../../../api/modules/mobileV2";
import ExpertMarketTab from "./ExpertMarketTab";

vi.mock("../../../api/modules/expertMarket", async (importOriginal) => {
  const actual = await importOriginal<
    typeof import("../../../api/modules/expertMarket")
  >();
  return {
    ...actual,
    expertMarketApi: {
      list: vi.fn().mockResolvedValue({ items: [], scenes: [] }),
      get: vi.fn(),
    },
  };
});

vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: "1", role: "admin" }),
}));

vi.mock("../../../components/Markdown/LazyMarkdown", () => ({
  default: () => null,
}));

function makePublished(
  id: string,
  name: string,
  scene: string | null,
): MobilePublishedExpert {
  return {
    id,
    slug: id,
    name,
    description: `${name} description`,
    created_by: "1",
    creator_username: "admin",
    source_agent_id: null,
    icon_name: "zap",
    color: null,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    role_type: "expert",
    scene,
    person: null,
    title: null,
    tags: [],
  };
}

const published = [
  makePublished("p1", "预算分析专家", "finance"),
  makePublished("p2", "财务风控专家", "finance"),
  makePublished("p3", "智能办公助手", "ai"),
  makePublished("p4", "通用分享模板", null),
];

function renderMarket() {
  const props = {
    lang: "zh" as const,
    installedExpertIds: new Set<string>(),
    onRequestCreate: vi.fn(),
    publishedExperts: published,
    publishedLoading: false,
    onInstallPublished: vi.fn(),
    onPublishedChanged: vi.fn(),
  };
  const view = render(<ExpertMarketTab {...props} />);
  return { ...view, props };
}

describe("ExpertMarketTab published scene filter", () => {
  it("filters flat cards by scene pills without group sections", async () => {
    const user = userEvent.setup();
    const { container } = renderMarket();

    const publishedTab = await screen.findByRole("tab", {
      name: "experts.published.scene",
    });
    await user.click(publishedTab);

    // Default "全部" shows every shared template flatly, no group headers.
    expect(
      await screen.findByRole("button", { name: "全部", pressed: true }),
    ).toBeInTheDocument();
    for (const item of published) {
      expect(screen.getByText(item.name)).toBeInTheDocument();
    }
    expect(container.querySelectorAll("section")).toHaveLength(0);

    // Mobile scene pill labels (t mocked to key) filter to only that scene.
    const financePill = screen.getByRole("button", {
      name: "experts.mobileProfile.sceneFinance",
    });
    await user.click(financePill);
    expect(financePill).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("预算分析专家")).toBeInTheDocument();
    expect(screen.getByText("财务风控专家")).toBeInTheDocument();
    expect(screen.queryByText("智能办公助手")).not.toBeInTheDocument();
    expect(screen.queryByText("通用分享模板")).not.toBeInTheDocument();
    expect(container.querySelectorAll("section")).toHaveLength(0);

    // Unassigned bucket pill filters templates without a scene.
    await user.click(screen.getByRole("button", { name: "未分组" }));
    expect(screen.getByText("通用分享模板")).toBeInTheDocument();
    expect(screen.queryByText("预算分析专家")).not.toBeInTheDocument();

    // Back to All + keyword search narrows the flat grid together.
    await user.click(screen.getByRole("button", { name: "全部" }));
    await user.type(
      screen.getByPlaceholderText("experts.marketSearchPlaceholder"),
      "智能办公",
    );
    expect(screen.getByText("智能办公助手")).toBeInTheDocument();
    expect(screen.queryByText("预算分析专家")).not.toBeInTheDocument();
  });
});
