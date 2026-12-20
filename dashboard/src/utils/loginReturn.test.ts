import { beforeEach, describe, expect, it } from "vitest";

import { consumeOAuthReturn, isSafeOAuthReturn } from "./loginReturn";

describe("loginReturn", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it("allows only the OAuth authorize path", () => {
    expect(isSafeOAuthReturn("/oauth/authorize")).toBe(true);
    expect(
      isSafeOAuthReturn(
        "/oauth/authorize?client_id=oac_1&redirect_uri=https%3A%2F%2Fexample.test%2Fcb",
      ),
    ).toBe(true);
    expect(isSafeOAuthReturn("/oauth/authorize/evil")).toBe(false);
    expect(isSafeOAuthReturn("//evil.example/oauth/authorize")).toBe(false);
    expect(isSafeOAuthReturn("https://evil.example/oauth/authorize")).toBe(
      false,
    );
    expect(isSafeOAuthReturn("/oauth/authorize\nX-Inject: 1")).toBe(false);
    expect(isSafeOAuthReturn("/oauth/authorize?x=\\evil")).toBe(false);
  });

  it("consumes a stored return URL once", () => {
    sessionStorage.setItem(
      "octop_oauth_return",
      "/oauth/authorize?client_id=oac_1",
    );
    expect(consumeOAuthReturn()).toBe("/oauth/authorize?client_id=oac_1");
    expect(consumeOAuthReturn()).toBeNull();

    sessionStorage.setItem("octop_oauth_return", "https://evil.example");
    expect(consumeOAuthReturn()).toBeNull();
  });
});
