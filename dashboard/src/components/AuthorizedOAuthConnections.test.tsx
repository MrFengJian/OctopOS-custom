import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const authMocks = vi.hoisted(() => ({
  listOAuthConnections: vi.fn(),
  revokeOAuthConnection: vi.fn(),
}));
const messageMocks = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
}));

vi.mock("../api/modules/auth", () => ({ authApi: authMocks }));
vi.mock("../hooks/useServerTimezone", () => ({
  useServerTimezone: () => "UTC",
}));
vi.mock("../utils/antdMessage", () => ({ message: messageMocks }));

import AuthorizedOAuthConnections from "./AuthorizedOAuthConnections";

describe("AuthorizedOAuthConnections", () => {
  beforeEach(() => {
    authMocks.listOAuthConnections.mockReset();
    authMocks.revokeOAuthConnection.mockReset();
    messageMocks.success.mockReset();
    messageMocks.error.mockReset();
  });

  it("lists an authorized client and revokes it after confirmation", async () => {
    authMocks.listOAuthConnections.mockResolvedValue([
      {
        family_id: "fam-1",
        client_id: "oac_abc",
        client_name: "WorkBuddy Connector",
        scope: "miniapp.read miniapp.write",
        created_at: 1700000000,
        expires_at: 1705000000,
      },
    ]);
    authMocks.revokeOAuthConnection.mockResolvedValue({ ok: true, revoked: 1 });
    const user = userEvent.setup();
    render(<AuthorizedOAuthConnections />);

    expect(await screen.findByText("WorkBuddy Connector")).toBeInTheDocument();
    expect(
      screen.getByText("account.oauthScopeRead · account.oauthScopeWrite"),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "account.oauthConnectionsRevoke" }),
    );
    const buttons = await screen.findAllByRole("button", {
      name: /account\.oauthConnectionsRevoke/,
    });
    await user.click(buttons[buttons.length - 1]);

    await waitFor(() =>
      expect(authMocks.revokeOAuthConnection).toHaveBeenCalledWith("fam-1"),
    );
    await waitFor(() =>
      expect(screen.queryByText("WorkBuddy Connector")).not.toBeInTheDocument(),
    );
    expect(messageMocks.success).toHaveBeenCalledWith(
      "account.oauthConnectionsRevoked",
    );
  });

  it("shows the empty state when there are no connections", async () => {
    authMocks.listOAuthConnections.mockResolvedValue([]);
    render(<AuthorizedOAuthConnections />);
    expect(
      await screen.findByText("account.oauthConnectionsEmpty"),
    ).toBeInTheDocument();
  });
});
