import { expect, test } from "@playwright/test";

const routes = [
  ["/", "Control Center"],
  ["/agent", "Agent Decisions"],
  ["/markets", "Markets"],
  ["/portfolio", "Portfolio"],
  ["/orders", "Orders & Positions"],
  ["/risk", "Risk & Policy"],
  ["/accounting", "Accounting"],
  ["/audit", "Audit & Settings"],
] as const;

for (const [route, heading] of routes) {
  test(`${heading} renders an honest state`, async ({ page }) => {
    await page.goto(route);
    await expect(page.getByRole("heading", { level: 1, name: heading })).toBeVisible();
    await expect(page.getByText("Data unavailable").or(page.locator(".panel").first())).toBeVisible();
  });
}

test("browser never receives a control token", async ({ page }) => {
  await page.goto("/");
  const html = await page.content();
  expect(html).not.toContain("X-Agent-Poly-Control-Token");
  expect(html).not.toContain("AGENT_POLY_CONTROL_TOKEN_FILE");
});

