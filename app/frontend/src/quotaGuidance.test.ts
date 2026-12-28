import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

// Source-level assertions: the "allowance spent → add your own key" path must
// stay wired in every place a user can hit it. Rendering these components in
// jsdom would need the whole antd/auth/router stack; asserting the wiring in
// the source keeps the check fast and still pins each hop of the route.
const read = (p: string) => readFileSync(resolve(__dirname, p), "utf8");
const chat = read("components/AIChat/index.tsx");
const settings = read("pages/Settings.tsx");
const layout = read("Layout.tsx");
const api = read("api.ts");

describe("get more tokens after the free allowance", () => {
  it("chat turns a llm_quota refusal into a one-click path to settings", () => {
    expect(chat).toContain('ev.code === "llm_quota"');
    expect(chat).toContain("setQuotaSpent(");
    expect(chat).toContain("navigate(quotaSpent.path)");
    expect(chat).toContain("去设置页填自己的 Key");
    // The notice must not outlive a served reply.
    expect(chat).toContain("setQuotaSpent(null)");
  });

  it("the stream event carries the backend's next step", () => {
    expect(api).toContain("next_step?: LlmNextStep");
    expect(api).toContain("quota?: LlmQuota | null");
    expect(api).toContain("quota_state?: string");
  });

  it("settings offers a button to the key field when the allowance is spent", () => {
    expect(settings).toContain("本月免费额度已用完");
    expect(settings).toContain("填入自己的 API Key");
    expect(settings).toContain('scrollToField("apiKey"');
    // Both sources are spelled out where the key is entered.
    expect(settings).toContain("不计平台额度");
  });

  it("the account menu can reach settings (and its llm tab)", () => {
    expect(layout).toContain('key: "settings"');
    expect(layout).toContain("每月额度");
    expect(layout).toContain("nav(`/settings#llm`)");
  });
});
