import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { octopThreadsApi } from "../../../api/modules/octopThreads";
import * as chatStore from "./chatStore";
import { convertHistoryMessages, useChat } from "./useChat";

const thread = "versioned-history-test";

afterEach(() => {
  vi.restoreAllMocks();
  chatStore.removeSession(thread);
});

describe("history HITL cards", () => {
  it("maps a persisted decision to a resolved card", () => {
    const [message] = convertHistoryMessages([
      {
        role: "assistant",
        id: "hitl:p1",
        content: [],
        hitl: {
          pending_id: "p1",
          action_requests: [{ name: "execute", args: { cmd: "ls" } }],
          status: "approved",
          resolution: "allow_tool",
        },
      },
    ]);
    expect(message.hitlData?.status).toBe("approved");
    expect(message.hitlData?.resolution).toBe("allow_tool");
    expect(message.hitlData?.action_requests[0]?.name).toBe("execute");
    expect(message.id).toBe("hitl:p1");
  });
});

describe("history failures", () => {
  it("keeps a loaded conversation and its cursor when refreshing fails", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "old", role: "user", content: "keep me", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "boundary" },
    );
    vi.spyOn(octopThreadsApi, "history").mockRejectedValue(
      new Error("archive unavailable"),
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.refreshHistory();
    });
    expect(result.current.historyError).toBe(true);
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("keep me");
    expect(chatStore.getSnapshot(thread).historyNextCursor).toBe("boundary");
    expect(chatStore.getSnapshot(thread).historyHasMore).toBe(true);
  });

  it("does not mark a failed initial load as an empty hydrated conversation", async () => {
    const history = vi
      .spyOn(octopThreadsApi, "history")
      .mockRejectedValueOnce(new Error("decode failed"));
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(result.current.historyError).toBe(true);
    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(false);
    history.mockResolvedValueOnce({
      thread_id: thread,
      messages: [{ id: "ok", role: "user", content: "restored" }],
      has_more: false,
    });
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(result.current.historyError).toBe(false);
    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(true);
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("restored");
  });

  it("refetches a thread cached as empty so background turns show up", async () => {
    chatStore.setHistoryPage(thread, [], {
      hasMore: false,
      nextOffset: 0,
      nextCursor: null,
    });
    const history = vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
      thread_id: thread,
      messages: [{ id: "cron", role: "assistant", content: "task done" }],
      has_more: false,
    });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(history).toHaveBeenCalled();
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("task done");
  });

  it("passes the pinned cursor when loading older messages", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "new", role: "user", content: "new", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "pinned-boundary" },
    );
    const history = vi
      .spyOn(octopThreadsApi, "history")
      .mockResolvedValue({ thread_id: thread, messages: [], has_more: false });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadMoreHistory();
    });
    expect(history).toHaveBeenCalledWith(
      "agent",
      thread,
      expect.objectContaining({ cursor: "pinned-boundary" }),
    );
  });
  it("retries the failed older page with the same cursor", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "latest", role: "user", content: "latest", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "same-boundary" },
    );
    const history = vi
      .spyOn(octopThreadsApi, "history")
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockResolvedValueOnce({
        thread_id: thread,
        messages: [{ id: "older", role: "user", content: "older" }],
        has_more: false,
      });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadMoreHistory();
    });
    expect(result.current.historyError).toBe(true);
    await act(async () => {
      await result.current.retryHistory();
    });
    expect(history).toHaveBeenLastCalledWith(
      "agent",
      thread,
      expect.objectContaining({ cursor: "same-boundary" }),
    );
    expect(result.current.historyError).toBe(false);
    expect(
      chatStore.getSnapshot(thread).messages.map((m) => m.content),
    ).toEqual(["older", "latest"]);
  });

  it("keeps a message sent while the history request is still in flight", async () => {
    let resolveHistory: (value: unknown) => void = () => {};
    const gate = new Promise((resolve) => {
      resolveHistory = resolve;
    });
    vi.spyOn(octopThreadsApi, "history").mockImplementation(
      () => gate as ReturnType<typeof octopThreadsApi.history>,
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    const pending = result.current.loadHistory(thread);
    // Dynamic import inside the loader yields before the request is awaited.
    await new Promise((resolve) => setTimeout(resolve, 0));
    act(() => {
      chatStore.appendUserMessage(thread, {
        id: "local-user",
        role: "user",
        content: "继续做",
        timestamp: Date.now(),
      });
    });
    resolveHistory({
      thread_id: thread,
      messages: [{ id: "old", role: "assistant", content: "之前的回复" }],
      has_more: false,
    });
    await act(async () => {
      await pending;
    });
    expect(
      chatStore.getSnapshot(thread).messages.map((message) => message.content),
    ).toEqual(["之前的回复", "继续做"]);
  });
});

describe("pending HITL on older pages", () => {
  it("does not inject the thread's pending card into an older page", async () => {
    chatStore.setHistoryPage(
      thread,
      [
        {
          id: "live-ask",
          role: "assistant",
          content: "",
          status: "done",
          timestamp: 2,
          hitlData: {
            action_requests: [
              { name: "ask_user_question", args: { questions: [] } },
            ],
            status: "pending",
            pending_id: "p1",
          },
        },
      ],
      { hasMore: true, nextOffset: 25, nextCursor: "boundary" },
    );
    vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
      thread_id: thread,
      messages: [
        { id: "older", role: "user", content: "older question" },
        {
          id: "orphan-ask",
          role: "assistant",
          content: [
            {
              type: "tool_use",
              id: "tooluse_orphan",
              name: "ask_user_question",
              input: { questions: [{ question: "old question" }] },
            },
          ],
        },
      ],
      has_more: false,
      hitl_pending: {
        pending_id: "p1",
        action_requests: [
          { name: "ask_user_question", args: { questions: [] } },
        ],
      },
    });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadMoreHistory();
    });
    const messages = chatStore.getSnapshot(thread).messages;
    const owners = messages
      .filter((m) => m.hitlData?.pending_id === "p1")
      .map((m) => m.id);
    expect(owners).toEqual(["live-ask"]);
    expect(messages.at(-1)?.id).toBe("live-ask");
    expect(messages.some((m) => m.content === "older question")).toBe(true);
  });
});
