import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { MobilePublishedExpert } from "../../../api/modules/mobileV2";
import { mobileV2Api } from "../../../api/modules/mobileV2";
import { publishedExpertsApi } from "../../../api/modules/publishedExperts";
import SharedExpertTab from "./SharedExpertTab";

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

vi.mock("../../../api/modules/publishedExperts", async (importOriginal) => {
  const actual = await importOriginal<
    typeof import("../../../api/modules/publishedExperts")
  >();
  return {
    ...actual,
    publishedExpertsApi: {
      ...actual.publishedExpertsApi,
      unpublish: vi.fn().mockResolvedValue(undefined),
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
    icon_url: null,
    color: null,
    skill_count: 2,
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

function renderTab(onRequestInstall = vi.fn()) {
  const view = render(
    <SharedExpertTab onRequestInstall={onRequestInstall} />,
  );
  return { ...view, onRequestInstall };
}

describe("SharedExpertTab", () => {
  beforeEach(() => {
    hoisted.currentUser = { id: "1", role: "admin" };
    vi.mocked(mobileV2Api.listPublished).mockResolvedValue(published);
    vi.mocked(mobileV2Api.refreshPublished).mockClear();
    vi.mocked(publishedExpertsApi.unpublish).mockClear();
  });

  it("lists shared templates from the v2 published API and filters by scene", async () => {
    const user = userEvent.setup();
    const { container } = renderTab();

    expect(
      await screen.findByRole("button", { name: "全部", pressed: true }),
    ).toBeInTheDocument();
    for (const item of published) {
      expect(screen.getByText(item.name)).toBeInTheDocument();
    }
    expect(container.querySelectorAll("section")).toHaveLength(0);
    expect(mobileV2Api.listPublished).toHaveBeenCalled();

    const financePill = screen.getByRole("button", {
      name: "experts.mobileProfile.sceneFinance",
    });
    await user.click(financePill);
    expect(financePill).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("预算分析专家")).toBeInTheDocument();
    expect(screen.getByText("财务风控专家")).toBeInTheDocument();
    expect(screen.queryByText("智能办公助手")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "未分组" }));
    expect(screen.getByText("通用分享模板")).toBeInTheDocument();
    expect(screen.queryByText("预算分析专家")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "全部" }));
    await user.type(
      screen.getByPlaceholderText("experts.marketSearchPlaceholder"),
      "智能办公",
    );
    expect(screen.getByText("智能办公助手")).toBeInTheDocument();
    expect(screen.queryByText("预算分析专家")).not.toBeInTheDocument();
  });

  it("requests an install for the clicked template", async () => {
    const user = userEvent.setup();
    const { onRequestInstall } = renderTab();

    const installButtons = await screen.findAllByRole("button", {
      name: "experts.published.install",
    });
    await user.click(installButtons[0]);

    expect(onRequestInstall).toHaveBeenCalledTimes(1);
    expect(onRequestInstall.mock.calls[0][0]).toMatchObject({
      id: "p1",
      name: "预算分析专家",
    });
  });

  it("lets admins refresh a template snapshot but hides it from members", async () => {
    const user = userEvent.setup();
    const { unmount } = renderTab();

    const refreshButtons = await screen.findAllByRole("button", {
      name: "experts.published.update",
    });
    expect(refreshButtons).toHaveLength(published.length);
    await user.click(refreshButtons[0]);
    expect(mobileV2Api.refreshPublished).toHaveBeenCalledWith("p1");
    unmount();

    hoisted.currentUser = { id: "2", role: "member" };
    renderTab();
    expect(
      await screen.findByRole("button", { name: "全部", pressed: true }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "experts.published.update" }),
    ).not.toBeInTheDocument();
  });
});
