// Click-through journeys: the app used like a person would, in a real browser (Playwright).
//   node journey.mjs inventory <baseUrl> <route> [route ...]        → { pages: [{ route, aria }] }
//   node journey.mjs run <baseUrl> <journeys.json> <outDir>          → { results: [...] }
// A journey: { id, criterion, title, steps: [step, ...] }. Steps (one key each):
//   goto: "/path"
//   click: { role, name } | { text }
//   fill: { label, value } | { placeholder, value }
//   select: { label, option }
//   check: { label }
//   press: "Enter"
//   expect_text: "text"                 (visible somewhere on the page)
//   expect_visible: { role, name }
//   expect_hidden: { text } | { role, name }
//   expect_url: "part of the url"
//   wait: 500                            (ms, at most 3000)
// Result per journey: passed | failed (an expectation was not met) | could_not_run (an action could not find
// its element: the journey guessed the page wrong, or the feature is missing — not proof either way).
import { chromium } from "playwright"
import { mkdirSync, readFileSync } from "node:fs"
import { join } from "node:path"

const [mode, base, ...rest] = process.argv.slice(2)
const STEP_MS = 6000
const url = (p) => new URL(p || "/", base).toString()

function target(page, spec) {
  if (spec.role) return page.getByRole(spec.role, spec.name ? { name: spec.name, exact: false } : {}).first()
  if (spec.label) {   // a field's name may come from <label>, aria-label or (often) just its placeholder
    const n = spec.label
    return page.getByLabel(n, { exact: false })
      .or(page.getByRole("textbox", { name: n })).or(page.getByRole("searchbox", { name: n }))
      .or(page.getByRole("combobox", { name: n })).or(page.getByRole("spinbutton", { name: n }))
      .or(page.getByPlaceholder(n, { exact: false })).first()
  }
  if (spec.placeholder) return page.getByPlaceholder(spec.placeholder, { exact: false }).first()
  if (spec.text) return page.getByText(spec.text, { exact: false }).first()
  throw new Error("step needs role/name, label, placeholder or text")
}

async function step(page, s) {
  const [kind] = Object.keys(s)
  const v = s[kind]
  const action = !kind.startsWith("expect")
  try {
    if (kind === "goto") await page.goto(url(v), { waitUntil: "networkidle", timeout: 15000 })
    else if (kind === "click") await target(page, v).click({ timeout: STEP_MS })
    else if (kind === "fill") await target(page, v).fill(String(v.value ?? ""), { timeout: STEP_MS })
    else if (kind === "select") await target(page, v).selectOption({ label: String(v.option) }, { timeout: STEP_MS })
    else if (kind === "check") await target(page, v).check({ timeout: STEP_MS })
    else if (kind === "press") await page.keyboard.press(String(v))
    else if (kind === "wait") await page.waitForTimeout(Math.min(Number(v) || 0, 3000))
    else if (kind === "expect_text") await page.getByText(String(v), { exact: false }).first().waitFor({ state: "visible", timeout: STEP_MS })
    else if (kind === "expect_visible") await target(page, v).waitFor({ state: "visible", timeout: STEP_MS })
    else if (kind === "expect_hidden") await target(page, v).waitFor({ state: "hidden", timeout: STEP_MS })
    else if (kind === "expect_url") await page.waitForURL((u) => u.toString().includes(String(v)), { timeout: STEP_MS })
    else return { ok: false, action: true, error: `unknown step "${kind}"` }
    if (action) await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {})
    return { ok: true }
  } catch (e) {
    return { ok: false, action, error: String(e.message || e).split("\n")[0].slice(0, 200) }
  }
}

const browser = await chromium.launch()
try {
  if (mode === "inventory") {
    const pages = []
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
    for (const r of rest) {
      try {
        await page.goto(url(r), { waitUntil: "networkidle", timeout: 15000 })
        pages.push({ route: r, aria: (await page.locator("body").ariaSnapshot()).slice(0, 4000) })
      } catch (e) {
        pages.push({ route: r, aria: "", error: String(e.message || e).slice(0, 200) })
      }
    }
    console.log(JSON.stringify({ pages }))
  } else if (mode === "run") {
    const [file, outDir] = rest
    mkdirSync(outDir, { recursive: true })
    const journeys = JSON.parse(readFileSync(file, "utf-8"))
    const results = []
    for (const j of journeys) {
      const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } })
      const page = await ctx.newPage()
      const errors = []
      page.on("pageerror", (e) => errors.push(String(e.message).slice(0, 160)))
      let status = "passed", failedAt = null, error = ""
      const steps = Array.isArray(j.steps) ? j.steps.slice(0, 25) : []
      if (!steps.length || !("goto" in steps[0])) steps.unshift({ goto: "/" })
      for (let i = 0; i < steps.length; i++) {
        const r = await step(page, steps[i])
        if (!r.ok) {
          status = r.action ? "could_not_run" : "failed"
          failedAt = i
          error = r.error
          break
        }
      }
      let shot = ""
      if (status !== "passed") {
        shot = join(outDir, `${String(j.id || "J").replace(/[^\w-]/g, "_")}.png`)
        await page.screenshot({ path: shot, fullPage: true }).catch(() => { shot = "" })
      }
      results.push({ id: j.id, criterion: j.criterion, title: j.title, status, failed_step: failedAt,
                     step: failedAt === null ? null : steps[failedAt], error, screenshot: shot, page_errors: errors.slice(0, 3) })
      await ctx.close()
    }
    console.log(JSON.stringify({ results }))
  }
} finally {
  await browser.close()
}
