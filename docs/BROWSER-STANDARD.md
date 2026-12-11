# Browser standard

How this repository uses browsers. It is written to be copied to another repository.

## 1. The two tools

- The Playwright library runs tests and the gate that guards merges.
- `playwright-cli` handles interactive agent work: opening a page, reading it, a screenshot, the console.
- No MCP browser server is used. It starts with every agent session and stays, used or not.

## 2. Tests: system Chrome, headless

- Every config sets `channel: "chrome"` in its top-level `use`, and again in each project that spreads a device
  descriptor, so a later descriptor change cannot drop it. Set it in a `globalSetup` and in any direct
  `chromium.launch()` too.
- No bundled Playwright browser (chromium, chromium_headless_shell, firefox, webkit, ffmpeg) is needed.
- New headless is real Chrome, not the separate headless shell, so start-up time and memory differ. Set timeouts for
  that.
- Lesson: video recording silently depends on a bundled ffmpeg build. Keep `video: "off"` and use
  `trace: "retain-on-failure"` (screenshots and DOM snapshots) as the failure evidence.
- Configs may use `devices["Desktop Chrome"]`, whose user-agent string can name an older Chrome than the installed
  one. Only the string is affected.

## 3. No downloads

- No npm script named `install` or `install-deps` (npm runs `install` on every `npm ci`, which would fetch browsers).
- Set `PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1` on every install step (CI, Dockerfiles). It is defence in depth against
  third-party postinstall downloads, not a replacement for the rule above.
- Install steps check the browser instead: `google-chrome --version || exit 1`.
- The gate's preflight runs `chrome --version` under `timeout 5`, logs the version, and refuses with a one-line
  `Fix:` when Chrome is missing. It calls no `npx` and uses no network.

## 4. Why

Browsers sat in one shared per-user cache, `~/.cache/ms-playwright`, used by every project on the host. On
2026-12-11 one project's `playwright-cli` update garbage-collected `chromium_headless_shell-1208`, which another
project's Playwright 1.58.1 needed, and a test run broke. Channel chrome removes that coupling: the only browser is
the one the operating system packages.

## 5. Chrome auto-updates

- Pin nothing to a Chrome version. Log the version on every gate run, so a failure shows it.
- A Chrome update can change behaviour. When CDP compatibility breaks, bump `@playwright/test`.

## 6. Agents

- Open a named session: `playwright-cli -s=<name> open --browser=chrome <url>`. Close it when done.
- Run it from a scratch directory: the CLI writes `.playwright-cli/` into the current directory.
- Never put a secret through `fill`, `type` or an inline `run-code`: they print the code they ran.
- Agents never type passwords or one-time codes. When a sign-in expires, stop and ask the operator.

## 7. Sites that need the operator's sign-in: CDP attach

1. The operator starts a dedicated Chrome, never the daily profile:
   `google-chrome --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --user-data-dir="$HOME/.config/chrome-agent-profile"`
   and signs in by hand.
2. Verify the binding: `ss -ltn | grep 9222` must show `127.0.0.1:9222` only. Only headless Chrome honours
   `--remote-debugging-address`; headed Chrome may ignore it. On a non-loopback bind, close Chrome and do not attach.
3. The agent attaches: `playwright-cli attach --cdp=http://127.0.0.1:9222 --session=<name>`, works, then
   `playwright-cli -s=<name> detach`. Never `close`: it would end the operator's browser.
4. Use `127.0.0.1`, not `localhost`, which can resolve to `::1`.
5. Close the debug Chrome when done. While the port is open, any local process can drive it. Never use this on a
   shared host.

## 8. Container-internal browsers

A browser service reached over CDP from inside a container (for example browserless) is outside the host rule. A
local fallback launch inside that container has no bundled browser either, so it needs the image's own Chrome and
`channel="chrome"`. Document such paths where they live.

## 9. Maintenance script contract

`scripts/browsers-update` is manual and nothing calls it. It prints the Chrome and `playwright-cli` versions and lists
the shared cache with sizes. It downloads nothing unless `--cli` is passed, never installs Chrome (apt owns that),
and never deletes the cache.

## 10. Adopting this in another repository

- [ ] `channel: "chrome"` in every config, `globalSetup` and direct launch; delete other browsers' projects.
- [ ] `video: "off"`, `trace: "retain-on-failure"`.
- [ ] Delete any `install` or `install-deps` npm script; set `PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1` on installs.
- [ ] Replace `playwright install` in CI and shell runners with a Chrome presence check.
- [ ] Add a version-logging preflight to the test entry point.
- [ ] Point agent docs at `playwright-cli` and this file; keep `.mcp.json` free of browser servers.

## 11. Known exceptions

Scripts that no config or npm script reaches may still launch a bundled browser. List them in the project's issue
tracker as "migrate on next touch" rather than here, so this document stays project-independent. Watch for device
descriptors such as `devices["iPhone 12"]`: they set `defaultBrowserType: "webkit"`, so a file-level `test.use` with
one silently needs a bundled WebKit unless it also sets `defaultBrowserType: "chromium"` and `channel: "chrome"`.
