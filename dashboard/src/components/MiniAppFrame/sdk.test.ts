import { describe, expect, it } from "vitest";

import { APP_SDK, WEBRTC_FREEZE, buildSrcDoc, hasEmbeddedFrame } from "./sdk";

describe("APP_SDK", () => {
  it("reports CSP violations to the host", () => {
    expect(APP_SDK).toContain("securitypolicyviolation");
    expect(APP_SDK).toContain('type: "violation"');
    expect(APP_SDK).toContain("blockedURI");
  });

  it("refuses bridge calls when the freeze invariants fail", () => {
    expect(APP_SDK).toContain("sandbox-integrity");
    expect(APP_SDK).toContain("RTCPeerConnection");
    expect(APP_SDK).toContain("iframe,frame,object,embed,portal");
  });

  it("exposes server-side aggregation", () => {
    expect(APP_SDK).toContain("aggregate: function");
    expect(APP_SDK).toContain('call("aggregate"');
  });

  it("exposes typed row queries and atomic batches", () => {
    expect(APP_SDK).toContain("opts.filter");
    expect(APP_SDK).toContain("opts.fields");
    expect(APP_SDK).toContain("batch: function");
    expect(APP_SDK).toContain('call("batch"');
  });

  it("opts into reference label expansion", () => {
    expect(APP_SDK).toContain("expandRefs");
    expect(APP_SDK).toContain("expandRefs: opts.expandRefs === true");
  });

  it("exposes data-change subscriptions", () => {
    expect(APP_SDK).toContain("onDataChange");
    expect(APP_SDK).toContain("octop:data-changed");
    expect(APP_SDK).toContain('data.type === "data-changed"');
  });

  it("exposes declared external services", () => {
    expect(APP_SDK).toContain("service: function");
    expect(APP_SDK).toContain('call("service"');
    expect(APP_SDK).toContain('call("serviceDetailed"');
    expect(APP_SDK).toContain('call("serviceImage"');
  });

  it("exposes external write, upload, and media helpers", () => {
    expect(APP_SDK).toContain('call("serviceInvoke"');
    expect(APP_SDK).toContain('call("serviceOperation"');
    expect(APP_SDK).toContain('call("serviceResolveOperation"');
    expect(APP_SDK).toContain('call("serviceUploadStart"');
    expect(APP_SDK).toContain('call("serviceUploadChunk"');
    expect(APP_SDK).toContain('call("serviceUploadFinish"');
    expect(APP_SDK).toContain('call("serviceMediaToken"');
    expect(APP_SDK).toContain("idempotencyKey");
    expect(APP_SDK).toContain("confirmationToken");
    expect(APP_SDK).toContain("mediaUrl: function");
  });

  it("exposes the event inbox", () => {
    expect(APP_SDK).toContain('call("events"');
    expect(APP_SDK).toContain('call("ackEvents"');
  });

  it("exposes outbound event emission", () => {
    expect(APP_SDK).toContain("emitEvent: function");
    expect(APP_SDK).toContain('call("emitEvent"');
    expect(APP_SDK).toContain("client_event_id");
  });
});

describe("WEBRTC_FREEZE", () => {
  it("blocks WebRTC and the frame constructors", () => {
    expect(WEBRTC_FREEZE).toContain("RTCPeerConnection");
    expect(WEBRTC_FREEZE).toContain("webkitRTCPeerConnection");
    expect(WEBRTC_FREEZE).toContain("HTMLIFrameElement");
    expect(WEBRTC_FREEZE).toContain("ShadowRoot");
    expect(WEBRTC_FREEZE).toContain("MutationObserver");
    expect(WEBRTC_FREEZE).toContain("setHTMLUnsafe");
    expect(WEBRTC_FREEZE).toContain("execCommand");
    expect(WEBRTC_FREEZE).toContain("Worker");
    expect(WEBRTC_FREEZE).toContain("WebTransport");
    expect(WEBRTC_FREEZE).toContain("serviceWorker");
  });
});

describe("hasEmbeddedFrame", () => {
  it("detects static frame and plugin tags", () => {
    expect(hasEmbeddedFrame("<iframe></iframe>")).toBe(true);
    expect(hasEmbeddedFrame("<object data='x'></object>")).toBe(true);
    expect(hasEmbeddedFrame("<p>ok</p>")).toBe(false);
  });
});

describe("buildSrcDoc", () => {
  it("refuses an old app with a static frame", () => {
    const doc = buildSrcDoc("<iframe srcdoc='x'></iframe>");
    expect(doc).toContain("embeds a frame");
    expect(doc).not.toContain("<iframe");
  });

  it("puts the freeze before every app script and keeps html attributes", () => {
    const doc = buildSrcDoc(
      `<!doctype html><html lang="zh" class="x"><head><script id="app">1</script></head><body></body></html>`,
    );

    const freezeAt = doc.indexOf("RTCPeerConnection");
    const appAt = doc.indexOf('<script id="app">');
    expect(freezeAt).toBeGreaterThan(-1);
    expect(appAt).toBeGreaterThan(-1);
    expect(freezeAt).toBeLessThan(appAt);
    expect(doc).toContain('<html lang="zh" class="x">');
    expect(doc.match(/<!doctype/gi)).toHaveLength(1);
  });

  it("puts the freeze before a script that precedes <head>", () => {
    const doc = buildSrcDoc(
      `<script id="early">1</script><html><head></head><body></body></html>`,
    );
    expect(doc.indexOf("RTCPeerConnection")).toBeLessThan(
      doc.indexOf('<script id="early">'),
    );
  });

  it("normalizes app scrollbars and overscroll", () => {
    const doc = buildSrcDoc("<html><head></head><body></body></html>");

    expect(doc).toContain("overscroll-behavior: none");
    expect(doc).toContain("::-webkit-scrollbar-track");
    expect(doc).toContain("background: var(--bg");
    expect(doc).toContain("scrollbar-color");
  });
});
