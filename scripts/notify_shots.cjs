/* 把 test-data/notify/showcase-{light,dark}.html 截成 README 用的高分通知示例图。
   用法：
     python scripts/notify_shots.py
     node scripts/notify_shots.cjs
*/

const { spawn } = require('child_process')
const fs = require('fs')
const os = require('os')
const path = require('path')

const SRC = path.join(__dirname, '..', 'test-data', 'notify')
const OUT = path.join(__dirname, '..', 'docs', 'screenshots')
const PORT = 9334

const BROWSERS = [
  process.env.CHROME_PATH,
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/usr/bin/google-chrome',
  '/usr/bin/chromium',
].filter(Boolean)

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

function findBrowser() {
  for (const candidate of BROWSERS) {
    if (fs.existsSync(candidate)) return candidate
  }
  throw new Error('没找到 Chrome / Edge，可用 CHROME_PATH 环境变量指定')
}

async function waitForDevtools(timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`http://127.0.0.1:${PORT}/json/list`)
      const targets = await response.json()
      const page = targets.find((item) => item.type === 'page' && item.webSocketDebuggerUrl)
      if (page) return page.webSocketDebuggerUrl
    } catch (_error) {
      /* waiting */
    }
    await sleep(300)
  }
  throw new Error('DevTools 端口未就绪')
}

class Cdp {
  constructor(socket) {
    this.socket = socket
    this.seq = 0
    this.pending = new Map()
    this.listeners = new Map()
    socket.addEventListener('message', (event) => {
      const message = JSON.parse(event.data)
      if (message.id && this.pending.has(message.id)) {
        const { resolve, reject } = this.pending.get(message.id)
        this.pending.delete(message.id)
        message.error ? reject(new Error(message.error.message)) : resolve(message.result)
        return
      }
      for (const handler of this.listeners.get(message.method) || []) handler(message.params)
    })
  }

  send(method, params = {}) {
    const id = ++this.seq
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject })
      this.socket.send(JSON.stringify({ id, method, params }))
    })
  }

  on(method, handler) {
    if (!this.listeners.has(method)) this.listeners.set(method, [])
    this.listeners.get(method).push(handler)
  }

  waitFor(method, timeoutMs = 15000) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`等待 ${method} 超时`)), timeoutMs)
      this.on(method, (params) => {
        clearTimeout(timer)
        resolve(params)
      })
    })
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    })
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.text)
    return result.result.value
  }

  async goto(url) {
    const loaded = this.waitFor('Page.loadEventFired')
    await this.send('Page.navigate', { url })
    await loaded
  }
}

async function main() {
  fs.mkdirSync(OUT, { recursive: true })
  const browser = findBrowser()
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'cdt-notify-cdp-'))
  const child = spawn(
    browser,
    [
      `--remote-debugging-port=${PORT}`,
      `--user-data-dir=${profile}`,
      '--headless=new',
      '--disable-gpu',
      '--no-first-run',
      '--no-default-browser-check',
      'about:blank',
    ],
    { stdio: 'ignore' },
  )

  try {
    const wsUrl = await waitForDevtools()
    const socket = new WebSocket(wsUrl)
    await new Promise((resolve, reject) => {
      socket.addEventListener('open', resolve, { once: true })
      socket.addEventListener('error', reject, { once: true })
    })
    const cdp = new Cdp(socket)
    await cdp.send('Page.enable')
    await cdp.send('Runtime.enable')

    for (const theme of ['light', 'dark']) {
      const htmlPath = path.join(SRC, `showcase-${theme}.html`)
      const fileUrl = 'file:///' + htmlPath.replace(/\\/g, '/')
      await cdp.send('Emulation.setDeviceMetricsOverride', {
        width: 1480,
        height: 1200,
        deviceScaleFactor: 2,
        mobile: false,
      })
      await cdp.goto(fileUrl)
      await sleep(300)
      const height = await cdp.evaluate('Math.ceil(document.body.scrollHeight)')
      await cdp.send('Emulation.setDeviceMetricsOverride', {
        width: 1480,
        height,
        deviceScaleFactor: 2,
        mobile: false,
      })
      await sleep(150)
      const { data } = await cdp.send('Page.captureScreenshot', { format: 'png' })
      const outFile = path.join(OUT, `notify-showcase-${theme}.png`)
      fs.writeFileSync(outFile, Buffer.from(data, 'base64'))
      console.log(`captured ${outFile} (1480x${height}@2x)`)
    }
    socket.close()
  } finally {
    child.kill()
    await sleep(300)
    try {
      fs.rmSync(profile, { recursive: true, force: true })
    } catch (_e) {
      /* Windows 下浏览器进程释放句柄略有延迟，忽略临时目录清理错误 */
    }
  }
}

main().catch((err) => {
  console.error(err)
  process.exit(1)
})
