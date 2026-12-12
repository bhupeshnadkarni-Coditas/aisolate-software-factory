// UI harness: open each route at every configured screen size, like a user would, and MEASURE the layout.
// Usage: node shoot.mjs <baseUrl> <outDir> <configJsonFile> <route> [route ...]
// config: { viewports: {name: {width, height, touch, scale}}, checks: {tap_target_px, min_font_px, input_font_px} }
// Prints one JSON object: { results: [{ route, viewport, touch, screenshot, overflowX, axe, consoleErrors, status, layout }] }
import { chromium } from "playwright"
import AxeBuilder from "@axe-core/playwright"
import { mkdirSync, readFileSync } from "node:fs"
import { join } from "node:path"

const [base, outDir, cfgFile, ...routes] = process.argv.slice(2)
const cfg = JSON.parse(readFileSync(cfgFile, "utf-8"))
const checks = { tap_target_px: 44, min_font_px: 12, input_font_px: 16, ...(cfg.checks || {}) }
mkdirSync(outDir, { recursive: true })

// Runs inside the page: exact measurements, no AI.
function measure(c) {
  const INTERACTIVE = 'a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button], [role=link], [role=checkbox], [role=radio], [role=switch], [role=tab], [role=menuitem], [tabindex]:not([tabindex="-1"])'
  const visible = (el) => {
    const s = getComputedStyle(el), r = el.getBoundingClientRect()
    return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none" && Number(s.opacity) > 0
  }
  const label = (el) => {
    const t = (el.getAttribute("aria-label") || el.innerText || el.value || el.getAttribute("placeholder") || el.getAttribute("name") || "").trim().replace(/\s+/g, " ")
    return `${el.tagName.toLowerCase()}${t ? ` "${t.slice(0, 30)}"` : ""}`
  }
  // the outermost interactive element only (a button inside a link is one target)
  const els = [...document.querySelectorAll(INTERACTIVE)].filter(visible)
    .filter((el) => !el.parentElement?.closest(INTERACTIVE))
  const vw = document.documentElement.clientWidth
  const out = { smallTargets: [], offscreen: [], overlaps: [], smallText: [], smallInputs: [] }
  const rects = els.map((el) => [el, el.getBoundingClientRect()])
  for (const [el, r] of rects) {
    const inlineLink = el.tagName === "A" && el.closest("p, li") && getComputedStyle(el).display === "inline"
    if (!inlineLink && (r.width < c.tap_target_px || r.height < c.tap_target_px))
      out.smallTargets.push(`${label(el)} ${Math.round(r.width)}×${Math.round(r.height)}px`)
    if (r.right > vw + 1 || r.left < -1) out.offscreen.push(`${label(el)} (x ${Math.round(r.left)}–${Math.round(r.right)}, screen ${vw}px)`)
    if (el.matches("input, select, textarea") && parseFloat(getComputedStyle(el).fontSize) < c.input_font_px)
      out.smallInputs.push(`${label(el)} ${getComputedStyle(el).fontSize}`)
  }
  for (let i = 0; i < rects.length && i < 200; i++)
    for (let j = i + 1; j < rects.length && j < 200; j++) {
      const [a, ra] = rects[i], [b, rb] = rects[j]
      const w = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left)
      const h = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top)
      if (w > 2 && h > 2 && !a.contains(b) && !b.contains(a)) out.overlaps.push(`${label(a)} overlaps ${label(b)}`)
    }
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  const seen = new Set()
  while (walker.nextNode()) {
    const el = walker.currentNode.parentElement
    if (!el || seen.has(el) || !walker.currentNode.textContent.trim() || !visible(el)) continue
    seen.add(el)
    const fs = parseFloat(getComputedStyle(el).fontSize)
    if (fs < c.min_font_px) out.smallText.push(`"${walker.currentNode.textContent.trim().slice(0, 30)}" ${fs}px`)
  }
  for (const k of Object.keys(out)) out[k] = [...new Set(out[k])].slice(0, 15)
  return out
}

const browser = await chromium.launch()
const results = []
for (const route of routes.length ? routes : ["/"]) {
  for (const [name, v] of Object.entries(cfg.viewports)) {
    const ctx = await browser.newContext({ viewport: { width: v.width, height: v.height },
      deviceScaleFactor: v.scale || 1, isMobile: !!v.touch, hasTouch: !!v.touch })
    const page = await ctx.newPage()
    const consoleErrors = []
    page.on("console", (m) => m.type() === "error" && consoleErrors.push(m.text().slice(0, 300)))
    page.on("pageerror", (e) => consoleErrors.push(String(e).slice(0, 300)))
    let status = 0
    try {
      const resp = await page.goto(new URL(route, base).href, { waitUntil: "networkidle", timeout: 30000 })
      status = resp ? resp.status() : 0
    } catch (e) { consoleErrors.push(`navigation failed: ${e}`.slice(0, 300)) }
    const file = join(outDir, `${route.replace(/[^\w]+/g, "_") || "root"}-${name}.png`)
    await page.screenshot({ path: file, fullPage: true }).catch(() => {})
    const overflowX = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth).catch(() => 0)
    const layout = await page.evaluate(measure, checks).catch((e) => ({ error: String(e).slice(0, 200) }))
    let axe = []
    try {
      const r = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"]).analyze()
      axe = r.violations.map((x) => ({ id: x.id, impact: x.impact, help: x.help, count: x.nodes.length }))
    } catch (e) { axe = [{ id: "axe-failed", impact: "minor", help: String(e).slice(0, 200), count: 0 }] }
    results.push({ route, viewport: name, touch: !!v.touch, vision: v.vision !== false, screenshot: file,
                   overflowX, axe, consoleErrors, status, layout })
    await ctx.close()
  }
}
await browser.close()
console.log(JSON.stringify({ results }))
