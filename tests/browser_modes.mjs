import { createRequire } from "node:module";

const { expect } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("@playwright/test");

// Exercise both confirmations before the client submits the reviewed plan.
export async function changeMode(page, project, from, to) {
  const radio = (name) => page.getByRole("radio", { name, exact: true });
  const preview = page.getByRole("button", { name: "Preview mode change" });
  await expect(radio(from)).toBeChecked();
  await radio(to).check();
  await expect(preview).toBeDisabled();
  await page.getByLabel("Confirm repository name").fill(project);
  if (from !== "Public") {
    await expect(preview).toBeDisabled();
    await page
      .getByLabel(
        from === "Private"
          ? /I understand that all ordinary branches/
          : /Seal all listed spaces/,
      )
      .check();
  }
  await preview.click();
  const decision = page.getByRole("region", { name: "Review change" });
  await expect(decision).toContainText(project);
  await decision.getByRole("button", { name: "Confirm mode change" }).click();
  await expect(decision).toHaveCount(0);
  await expect(radio(to)).toBeChecked();
  await expect(preview).toHaveCount(0);
}
