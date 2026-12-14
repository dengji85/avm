// 通用工具：格式化、封面占位、Toast 队列、确认框、防抖。
import { reactive } from 'vue'
import { t } from './i18n/index.js'

export function esc(s) {
  return String(s == null ? '' : s)
}

export function fmtSize(bytes) {
  const b = Number(bytes) || 0
  if (b <= 0) return '—'
  const u = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let v = b
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++ }
  return v.toFixed(v >= 100 || i < 2 ? 0 : 1) + ' ' + u[i]
}

export function fmtDuration(sec) {
  sec = Number(sec) || 0
  if (sec <= 0) return '—'
  const h = Math.floor(sec / 3600)
  const m = Math.floor((sec % 3600) / 60)
  const s = Math.floor(sec % 60)
  if (h > 0) return t('fmt.durationH', { h, m })
  if (m > 0) return t('fmt.durationM', { m, s })
  return t('fmt.durationS', { s })
}

/** 播放器用 时:分:秒 */
export function fmtClock(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0))
  const h = Math.floor(sec / 3600)
  const m = Math.floor((sec % 3600) / 60)
  const s = sec % 60
  const p = (n) => String(n).padStart(2, '0')
  return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`
}

/** 分钟 → 简写（用于卡片） */
export function fmtMin(min) {
  const m = Number(min) || 0
  if (m <= 0) return ''
  const h = Math.floor(m / 60)
  return h > 0 ? `${h}h${m % 60 ? (m % 60) + 'm' : ''}` : `${m}m`
}

export function fmtDate(d) {
  if (!d) return ''
  return String(d).slice(0, 10)
}

/**
 * 把后端的各种时间写法统一成毫秒时间戳。
 *
 * 后端（会话 / 审计 / API Key 的 last_used）直接给的是 **秒级 epoch**（如 1792231258.15），
 * 而早期实现只按日期字符串解析 —— `new Date("1792231258.15")` 是 Invalid Date，
 * 于是回退到截断字符串，界面上就出现了裸时间戳。
 * 这里统一兼容：秒级 / 毫秒级数字、ISO 字符串、`YYYY-MM-DD HH:mm:ss`。
 */
export function toMs(d) {
  if (d === null || d === undefined || d === '') return 0
  const s = String(d).trim()
  if (/^\d+(\.\d+)?$/.test(s)) {
    const n = Number(s)
    if (!n) return 0
    // 小于 1e11 视为秒级（毫秒级时间戳在 1973 年以前才会低于这个量级）
    return n < 1e11 ? Math.round(n * 1000) : Math.round(n)
  }
  const ts = new Date(s.replace(' ', 'T')).getTime()
  return Number.isFinite(ts) ? ts : 0
}

/** 绝对时间（本地时区）：用于 title 提示，如 2026-10-17 18:49 */
export function fmtDateTime(d) {
  const ts = toMs(d)
  if (!ts) return d ? String(d) : ''
  const dt = new Date(ts)
  const p = (n) => String(n).padStart(2, '0')
  return `${dt.getFullYear()}-${p(dt.getMonth() + 1)}-${p(dt.getDate())} ${p(dt.getHours())}:${p(dt.getMinutes())}`
}

/**
 * 把容器里看到的宿主机路径美化：`/d/迅雷下载` → `D:\迅雷下载`。
 * Docker Desktop 的挂载源在 mountinfo 里就是这种形式；Linux 原生路径原样返回。
 */
export function prettyHostPath(root) {
  const s = String(root || '')
  const m = s.match(/^\/([a-zA-Z])\/(.*)$/)
  if (!m) return s
  return m[1].toUpperCase() + ':\\' + m[2].replace(/\//g, '\\')
}

/** 相对时间：3天前（兼容秒级时间戳） */
export function fmtAgo(d) {
  const ts = toMs(d)
  if (!ts) return d ? fmtDate(d) : ''
  const diff = (Date.now() - ts) / 1000
  if (diff < 60) return t('fmt.justNow')
  if (diff < 3600) return t('fmt.minutesAgo', { n: Math.floor(diff / 60) })
  if (diff < 86400) return t('fmt.hoursAgo', { n: Math.floor(diff / 3600) })
  if (diff < 2592000) return t('fmt.daysAgo', { n: Math.floor(diff / 86400) })
  if (diff < 31536000) return t('fmt.monthsAgo', { n: Math.floor(diff / 2592000) })
  return t('fmt.yearsAgo', { n: Math.floor(diff / 31536000) })
}

export function fmtRating(r) {
  r = Number(r) || 0
  return r ? '★'.repeat(Math.round(r)) + '☆'.repeat(5 - Math.round(r)) : t('fmt.noRating')
}

export function fmtNum(n) {
  const v = Number(n) || 0
  return v >= 10000 ? (v / 10000).toFixed(1) + 'w' : String(v)
}

// 封面加载失败占位（内联 SVG，避免破图）
export const COVER_PLACEHOLDER =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='300' height='450'%3E%3Crect width='100%25' height='100%25' fill='%23181c26'/%3E%3Ctext x='50%25' y='50%25' fill='%23515b70' font-family='sans-serif' font-size='16' text-anchor='middle' dominant-baseline='middle'%3ENO COVER%3C/text%3E%3C/svg%3E"

export const AVATAR_PLACEHOLDER =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='200' height='200'%3E%3Crect width='100%25' height='100%25' fill='%23181c26'/%3E%3Ccircle cx='100' cy='78' r='34' fill='%232a3040'/%3E%3Cpath d='M40 190c0-33 27-60 60-60s60 27 60 60z' fill='%232a3040'/%3E%3C/svg%3E"

/* 封面 / 头像加载失败的处理：先延迟重试一次，再退到占位图。
 *
 * 失败常常是暂时的：登录 / 隐私解锁瞬间请求还是 401 / 423；慢机器（ARM / NAS）
 * 上服务端可能还在裁缩略图。旧实现一次失败就把 <img> 换成占位图并打上标记，
 * 之后即使数据刷新也不会重取，只能整页刷新 —— 即 issue #13。
 */
const FALLBACK_RETRY_MS = 1200

function retryOrFallback(img, placeholder) {
  if (!img) return
  const failed = img.currentSrc || img.src || ''
  if (!failed || failed.startsWith('data:')) return   // 占位图自己也失败：放弃
  // 同一个图片地址只重试一次（去掉上一次重试加的 r= 参数再比较）
  const base = failed.replace(/([?&])r=\d+$/, '')
  // 卡片用 srcset 做 1x/2x：有 srcset 时单独改 src 不生效，必须先摘掉
  if (img.dataset.fbRetried !== base) {
    img.dataset.fbRetried = base
    setTimeout(() => {
      if (!img.isConnected) return
      img.removeAttribute('srcset')
      img.src = base + (base.includes('?') ? '&' : '?') + 'r=' + Date.now()
    }, FALLBACK_RETRY_MS)
    return
  }
  if (img.dataset.fb === base) return
  img.dataset.fb = base
  img.removeAttribute('srcset')
  img.src = placeholder
}

export function coverFallback(e) {
  retryOrFallback(e && e.target ? e.target : e, COVER_PLACEHOLDER)
}

export function avatarFallback(e) {
  retryOrFallback(e && e.target ? e.target : e, AVATAR_PLACEHOLDER)
}

/* ---------------- Toast 队列 ---------------- */
export const toasts = reactive([])
let toastSeq = 0

const _recentToasts = new Map()
/**
 * 弹一条 toast。action = { label, fn } 时在气泡里加一个操作按钮（如「去安装」），
 * 点击执行 fn 并立即关闭；ms=0 表示不自动消失（点按钮或等下次覆盖），适合
 * 「报错 + 行动入口」这类需要用户看清楚再处理的提示。
 */
export function toast(msg, type = '', ms = 3000, action = null) {
  const key = String(msg) + '|' + type + '|' + (action ? action.label : '')
  const now = Date.now()
  // 短时间内相同文案去重，避免后端离线时大量并行请求疯狂弹 toast
  if (_recentToasts.has(key) && now - _recentToasts.get(key) < 2500) return -1
  _recentToasts.set(key, now)
  const id = ++toastSeq
  toasts.push({ id, msg: String(msg), type, action: action || null })
  const remove = () => {
    const i = toasts.findIndex((t) => t.id === id)
    if (i >= 0) toasts.splice(i, 1)
  }
  if (ms > 0) setTimeout(remove, ms)
  return id
}

/* ---------------- 确认框 ---------------- */
export const confirmState = reactive({
  open: false, title: '', desc: '', okText: t('common.confirm'), danger: false, _resolve: null,
})

export function confirmDialog(title, desc = '', opts = {}) {
  confirmState.title = title
  confirmState.desc = desc
  confirmState.okText = opts.okText || t('common.confirm')
  confirmState.danger = !!opts.danger
  confirmState.open = true
  return new Promise((resolve) => { confirmState._resolve = resolve })
}

export function resolveConfirm(v) {
  confirmState.open = false
  const r = confirmState._resolve
  confirmState._resolve = null
  if (r) r(v)
}

/* ---------------- 其他 ---------------- */

/**
 * 浏览器标题 = 品牌名 + 自定义后缀（混淆用，见 docs/安全与隐私设计.md 的 L4）。
 * 后缀来自 privacy.site_subtitle。每次设置都把它缓存到 localStorage，
 * 供首屏挂载前同步应用（见 applySiteTitleFromCache），避免刷新时闪一下默认值。
 */
const SITE_SUB_KEY = 'avm.site_subtitle'
export function setSiteTitle(subtitle) {
  const brand = t('nav.brand')
  const sub = String(subtitle == null ? '' : subtitle).trim()
  document.title = sub ? `${brand} - ${sub}` : brand
  try { localStorage.setItem(SITE_SUB_KEY, sub) } catch (e) { /* 隐私模式忽略 */ }
}

/** 是否用本机回环地址访问：本地环境不展示浏览器插件相关入口与引导 */
export function isLocalHost() {
  try {
    return ['localhost', '127.0.0.1', '::1', '[::1]'].includes(location.hostname)
  } catch (e) {
    return false
  }
}

/**
 * 用缓存的后缀立即定标题。在 main.js 里、Vue 挂载前同步调用，
 * 这样刷新后标签页标题第一帧就是配置值，不再闪过 index.html 的默认标题。
 */
export function applySiteTitleFromCache() {
  let sub = ''
  try { sub = String(localStorage.getItem(SITE_SUB_KEY) || '').trim() } catch (e) { /* 隐私模式忽略 */ }
  const brand = t('nav.brand')
  document.title = sub ? `${brand} - ${sub}` : brand
}

export function debounce(fn, ms = 260) {
  let t = null
  return (...args) => {
    clearTimeout(t)
    t = setTimeout(() => fn(...args), ms)
  }
}

export function copyText(text) {
  try {
    navigator.clipboard.writeText(String(text))
    toast(t('common.copied'), 'ok')
  } catch (e) {
    toast(t('common.copyFailed'), 'err')
  }
}

/** 分辨率 → 画质标签 */
export function qualityTag(resolution) {
  if (!resolution) return ''
  const m = String(resolution).match(/(\d+)\s*[x×]\s*(\d+)/)
  if (!m) return ''
  const h = Math.max(Number(m[1]), Number(m[2])) >= 3800 ? 2160 : Number(m[2])
  if (h >= 2000) return '4K'
  if (h >= 1000) return '1080P'
  if (h >= 700) return '720P'
  return 'SD'
}

/**
 * 把推荐的 reasons 数组转成一句人话（取权重最高的 1~2 条）。
 * t 为 i18n 翻译函数（作为参数传入，避免 utils 与 i18n 循环依赖）。
 */
export function recommendReason(reasons, t, max = 2) {
  const list = (reasons || []).filter((x) => x && x.kind)
  if (!list.length || typeof t !== 'function') return ''
  const one = (r) => {
    if (r.kind === 'genre') return t('swipe.why_genre', { name: r.name })
    if (r.kind === 'actress') return t('swipe.why_actress', { name: r.name })
    if (r.kind === 'studio') return t('swipe.why_studio', { name: r.name })
    if (r.kind === 'series') return t('swipe.why_series', { name: r.name })
    if (r.kind === 'runtime') return t('swipe.why_runtime')
    if (r.kind === 'year') return t('swipe.why_year')
    return ''
  }
  return list.slice(0, max).map(one).filter(Boolean).join(' · ')
}
