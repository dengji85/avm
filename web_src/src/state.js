import { reactive, watch } from 'vue'
import { t } from './i18n'

const PREF_KEY = 'avm.prefs.v2'

function loadPrefs() {
  try { return JSON.parse(localStorage.getItem(PREF_KEY) || '{}') } catch (e) { return {} }
}
const saved = loadPrefs()

/** 全局响应式状态 */
export const state = reactive({
  // ---- 路由 / 视图 ----
  // 发现页已是事实首页（全屏海报 + 内容架），默认落这里；经典首页保留在「更多」菜单
  view: 'discover',

  // 运行环境能力（来自 /server/info）：容器 / NAS 无桌面环境时，
  // 「用系统播放器」「在文件夹中显示」等入口据此隐藏。
  capabilities: { external_player: true, reveal_folder: true },

  // ---- 维护中心子标签 ----
  maintTab: 'overview',

  // ---- 影片查询条件 ----
  q: '',
  actress: [],
  genre: [],
  tag: [],
  studio: '',
  series: '',
  prefix: '',
  year: null,
  minRating: 0,
  flags: [],
  // 来源维度（派生状态，筛选条件名与后端参数一致）
  sourceState: [],
  site: [],
  sort: saved.sort || 'added_desc',
  page: 1,
  page_size: saved.page_size || 60,
  multiOp: saved.multiOp || 'OR',

  // ---- 分面 ----
  facets: {},
  facetFilter: {},

  // ---- 选择模式 ----
  selMode: false,
  selected: new Set(),

  // ---- 详情 ----
  currentId: null,
  // 从详情页点击筛选条件跳转时，记录来源影片，便于在影片库一键返回
  returnFromFilter: null,   // { id, title }
  // AI 问答里点时间戳：请求详情页播放器跳到该秒（{ id, seconds, n }；n 用于重复点击同一点也能触发）
  aiSeek: null,
  // 从详情页标签跳到标记墙时带过去的筛选词（MarkersView 消费后清空）
  markersFilter: null,

  // ---- 女优 ----
  actFollowOnly: false,
  actressCurrent: null,
  actressCurrentId: null,
  actressPage: 1,
  actressReturnView: 'actress',

  // ---- 滑动评分 ----
  swipeList: [],
  swipeIdx: 0,

  // ---- 配置 ----
  config: null,
  browsePath: '',

  // ---- 首次启动引导 ----
  onboarded: false,   // true 表示引导已结束（遮罩关闭）
  guideOpen: false,   // 「? 上手指南」侧边面板是否展开

  // ---- 界面偏好（持久化） ----
  // 默认深色：媒体库主视觉偏暗，且深色主题对浏览器原生控件（如 file picker）
  // 也更友好。仅接受合法的 'light'，其余（空值/脏数据/旧版本遗留）一律回退深色，
  // 避免存档里残留异常值导致主题“静默失效”。
  theme: saved.theme === 'light' ? 'light' : 'dark',
  // 防窥模式：只作用于浏览器显示（模糊封面 / 预览 / 标题 / 番号），不改任何数据
  discreet: saved.discreet === true,
  // 跨页面请求设置页的某个标签（如解锁码提示 → 设置 → 隐私）；消费后置空
  settingsTab: '',
  // 跨页面请求订阅页的分区与目标（女优页「规则」→ 订阅页规则 Tab 并预选该女优）；消费后置空
  subTab: '',
  subTarget: null,
  // 女优墙「有新片」角标 → 订阅页按该女优 + 未读筛好；消费后置空
  subActress: '',
  // 跨页面请求高亮扩展组件页的某个组件卡（如抽帧报错 → 去安装 ffmpeg）；ExtPanel 消费后置空
  extHighlight: '',
  // 跨页面请求 AI 中心的某个分区（如面板里的「改提示词」→ AI 中心 → 提示词）；消费后置空
  aiSection: '',
  density: saved.density || 'cozy',
  cardSize: saved.cardSize || 'normal',   // dense | normal | large
  // 详情页布局：hero = 整宽大图+信息叠加 / split = 左图右信息 / compact = 紧凑横图
  detailLayout: ['hero', 'split', 'compact'].includes(saved.detailLayout)
    ? saved.detailLayout : 'compact',
  sidebarCollapsed: !!saved.sidebarCollapsed,
  mobileNavOpen: false,
  // 播放器偏好：auto=智能优先网络（失败回退系统） / web=始终网络 / external=始终系统
  playerMode: saved.playerMode || 'auto',
  // 历史 tab 行为偏好
  recentOpenPlaylist: saved.recentOpenPlaylist !== false,  // 进入历史是否自动打开播放列表（迅雷式），默认开
  recentAutoPlay: saved.recentAutoPlay !== false,          // 打开播放列表后是否自动播放，默认开
  // AI 助手悬浮球（右下角）：可在 设置 → 外观 关闭
  aiFab: saved.aiFab !== false,

  // ---- 上次加入的片单（快速加片单/队列用）----
  lastCollection: saved.lastCollection || 0,

  // ---- 全局播放队列（跨视图保留，单一数据源）----
  // open: 是否显示播放器；queue: 队列项数组；idx: 顺序队列中的当前下标
  // order: sequential|shuffle；loop: 是否循环播放；source: 队列来源描述
  // cid: 所属片单 id（片单连播时用于续播记忆，否则为 0）
  playQueue: {
    open: false,
    queue: [],
    idx: 0,
    order: saved.playOrder || 'sequential',
    loop: saved.playLoop !== false,
    source: '',
    cid: 0,
    autoplay: true,   // 打开播放列表后是否自动播放（历史 tab 可关闭）
  },

  // ---- 后台任务 ----
  // task.* 保留「当前/最近一次」任务的实时快照（完成后不清空，供即时查看）
  task: {
    scan: { running: false, done: 0, total: 0, message: '', phase: '', elapsed: 0, cancelled: false, ok: 0, fail: 0, logs: [], counters: {} },
    scrape: { running: false, done: 0, total: 0, message: '', phase: '', elapsed: 0, cancelled: false, ok: 0, fail: 0, logs: [], counters: {} },
    actress_fetch: { running: false, done: 0, total: 0, message: '', phase: '', elapsed: 0, cancelled: false, ok: 0, fail: 0, logs: [], counters: {} },
    // 订阅扫描 / 在线资源探测：只做「全局可见 + 可取消」，不进历史、不参与总进度
    sub_update: { running: false, show: false, done: 0, total: 0, percent: 0, message: '', phase: '', kind: '', ok: 0, fail: 0 },
  },
  // 任务历史（已完成的任务存档，任务结束后失败数据仍可回看）
  taskHistory: [],
  taskPanelOpen: false,
})

/* 偏好持久化 */
watch(
  () => ({
    theme: state.theme, density: state.density, cardSize: state.cardSize,
    discreet: state.discreet,
    detailLayout: state.detailLayout,
    sidebarCollapsed: state.sidebarCollapsed, sort: state.sort,
    page_size: state.page_size, multiOp: state.multiOp, lastCollection: state.lastCollection,
    playOrder: state.playQueue.order, playLoop: state.playQueue.loop,
    playerMode: state.playerMode,
    recentOpenPlaylist: state.recentOpenPlaylist, recentAutoPlay: state.recentAutoPlay,
    aiFab: state.aiFab,
  }),
  (v) => { try { localStorage.setItem(PREF_KEY, JSON.stringify(v)) } catch (e) {} },
  { deep: true },
)

/* ---------------- 全局播放队列操作 ---------------- */
/** 打开一个队列进行播放：movies 为影片项数组，source 为来源描述，cid 为片单 id（可选） */
export function openPlayQueue(movies, source = '', startIdx = -1, cid = 0, autoplay = true) {
  const list = (movies || []).map((m) => ({
    id: m.id, code: m.code || m.title, title: m.title, cover: m.cover,
    playable: !!m.playable, progress_seconds: m.progress_seconds || 0,
    duration_seconds: m.duration_seconds || 0,
  }))
  if (!list.length) return
  // 默认从第一部可播且未看完的影片开始
  let s = startIdx >= 0 ? Math.min(startIdx, list.length - 1) : -1
  if (s < 0) {
    const f = list.findIndex((m) => m.playable && !(m.progress_finished))
    s = f >= 0 ? f : 0
  }
  state.playQueue.queue = list
  state.playQueue.idx = s
  state.playQueue.source = source || ''
  state.playQueue.cid = cid || 0
  state.playQueue.autoplay = autoplay !== false
  state.playQueue.open = true
}

/** 关闭全局播放器（保留队列与进度，方便再次打开续播） */
export function closePlayQueue() {
  state.playQueue.open = false
}

/**
 * 跳到 设置 → 扩展组件 并高亮某个组件卡。
 * 报错文案「xxx 未安装」出现时，「去安装」按钮走这里，让用户一步到位。
 */
export function openExtInstall(cid = 'ffmpeg') {
  state.extHighlight = cid
  state.settingsTab = 'ext'
  state.view = 'settings'
}

/**
 * 按播放偏好打开一部影片（网络播放时附带最近观看历史组成队列）：
 * - playerMode='external' → 始终用系统播放器
 * - 否则 → 打开全局网络播放器，队列 = [当前片] + [最近观看历史（去重、排除当前片）]，
 *   从当前片开始；auto 模式下播放失败由 VideoPlayer 内的「用系统播放器打开」按钮回退
 * 返回 'web' 或 'external'（实际采用的方式）
 */
export async function openMoviePlayer(movie) {
  if (!movie) return null
  if (state.playerMode === 'external') {
    const { playMovie } = await import('./api.js')
    await playMovie(movie.id)
    return 'external'
  }
  // 拉最近观看历史作为队列补充（优先排在当前片之后，方便连播/切换）
  let queue = [movie]
  try {
    const { getRecentWatched } = await import('./api.js')
    const r = await getRecentWatched({ page: 1, page_size: 20 })
    const hist = ((r && r.items) || []).filter((h) => h.id !== movie.id)
    queue = [movie, ...hist]
  } catch (e) { /* 历史拉取失败不影响当前片播放 */ }
  openPlayQueue(queue, '', 0)
  return 'web'
}

/** 完全清除播放队列 */
export function clearPlayQueue() {
  state.playQueue.open = false
  state.playQueue.queue = []
  state.playQueue.idx = 0
  state.playQueue.source = ''
}

/* ---------------- URL hash 路由（刷新/分享/前进后退 保持当前视图） ----------------
 * 规则：#/<view>                普通视图
 *       #/maintenance/<tab>     维护中心并定位到指定子 tab
 * 仅在合法视图 id 内生效，非法 hash 不改动当前视图（默认发现页）。
 */
const VALID_VIEWS = ['gallery', 'stats', 'maintenance', 'actress', 'ai',
  'collections', 'rankings', 'markers', 'swipe', 'settings', 'recent',
  'discover', 'yearReview', 'subscriptions']
// 与 MaintenanceView 的 TABS 一一对应：白名单不全的话，切到未列出的子标签时
// hash 不会更新，刷新/分享就回不到那一页。
// 维护中心子页签白名单（含分组入口；与 MaintenanceView 的 TABS / GROUPS 对应）
const VALID_MAINT = ['overview', 'storage', 'missing', 'integrity', 'ad', 'merge', 'files',
  'sources', 'failures', 'logs', 'organize', 'subtitle', 'export', 'archive', 'trash',
  'import', 'data', 'blacklist', 'health', 'duplicates', 'diagnose', 'tools']

function parseHash() {
  const raw = (location.hash || '').replace(/^#\/?/, '')
  if (!raw) return null
  const [view, sub] = raw.split('/')
  // 旧版「沉浸空间」已下线：遗留书签与分享链接统一回落到影片库
  if (view === 'immersive') return { view: 'gallery', sub: null }
  if (!VALID_VIEWS.includes(view)) return null
  return { view, sub }
}

function applyHashToState() {
  const r = parseHash()
  if (!r) {
    // hash 非空但非法（如已下线的旧首页 #/home）：视图保持默认发现页，
    // 同时把 URL 规范回默认视图，避免地址栏与实际页面不一致、分享出死链
    if ((location.hash || '').replace(/^#\/?/, '')) location.hash = stateToHash()
    return
  }
  state.view = r.view
  if (r.view === 'maintenance' && r.sub && VALID_MAINT.includes(r.sub)) {
    state.maintTab = r.sub
  }
}

function stateToHash() {
  if (state.view === 'maintenance' && state.maintTab && VALID_MAINT.includes(state.maintTab)) {
    return `#/maintenance/${state.maintTab}`
  }
  return `#/${state.view}`
}

// 1) 启动即根据当前 URL 还原视图（在 state 初始化后调用一次）
applyHashToState()

// 2) 视图/子标签变化 → 写回 hash（不触发 hashchange 回环，因值一致时浏览器不派发）
watch(
  () => [state.view, state.maintTab],
  () => { if (VALID_VIEWS.includes(state.view) && location.hash !== stateToHash()) location.hash = stateToHash() },
)

// 3) 浏览器前进/后退 → 同步回 state
window.addEventListener('hashchange', applyHashToState)

/* 主题 / 密度应用到 <html> */
export function applyTheme() {
  const el = document.documentElement
  el.setAttribute('data-theme', state.theme)
  el.setAttribute('data-density', state.density)
  // 关键：让原生表单控件（input/select/textarea/滚动条）按主题配色渲染，
  // 否则暗色下浏览器会用浅色控件配色，覆盖自定义 background/color，导致表单文字看不清
  el.style.colorScheme = state.theme === 'light' ? 'light' : 'dark'
}
watch(() => [state.theme, state.density], applyTheme)

/** 切换深/浅主题：顶栏与发现页共用同一入口，避免两处各写一份 */
export function toggleTheme() {
  state.theme = state.theme === 'dark' ? 'light' : 'dark'
}

/* 防窥模式：body.discreet 由全局样式把封面 / 预览 / 标题 / 番号模糊掉。
   只影响显示，不改任何数据；状态存 localStorage，刷新后保持。 */
export function applyDiscreet() {
  try {
    document.body.classList.toggle('discreet', !!state.discreet)
    document.documentElement.setAttribute('data-discreet', state.discreet ? '1' : '0')
  } catch (e) { /* 忽略 */ }
}
watch(() => state.discreet, applyDiscreet)
applyDiscreet()

/** 切换防窥模式，返回切换后的状态（true = 已开启） */
export function toggleDiscreet() {
  state.discreet = !state.discreet
  return state.discreet
}

/** 搜索跳转：写入关键词、回到第一页、切到影片库。顶栏与发现页共用。 */
export function goSearch(q) {
  const text = (q || '').trim()
  if (text) state.q = text
  state.page = 1
  if (state.view !== 'gallery') state.view = 'gallery'
}

/** 重置全部筛选条件 */
export function resetFilters() {
  state.q = ''
  state.actress = []
  state.genre = []
  state.studio = ''
  state.series = ''
  state.prefix = ''
  state.year = null
  state.flags = []
  state.sourceState = []
  state.site = []
  state.tag = []
  state.page = 1
  state.returnFromFilter = null
}

/** 当前是否有任何激活筛选 */
export function hasActiveFilter() {
  return !!(state.q || state.actress.length || state.genre.length || state.tag.length ||
            state.studio || state.series || state.prefix || state.year || state.flags.length ||
            state.sourceState.length || state.site.length)
}

/**
 * 从影片卡片 / 详情点击标签快速筛选：
 * - kind: 'genre' | 'tag'
 * - 该标签已在筛选条件中则移除（切换），否则加入
 * - 跳到影片库视图展示筛选结果
 */
export function applyFacet(kind, name) {
  // kind: 'genre' | 'tag' | 'actress'
  let arr
  if (kind === 'tag') arr = state.tag
  else if (kind === 'actress') arr = state.actress
  else arr = state.genre
  const i = arr.indexOf(name)
  if (i >= 0) arr.splice(i, 1)
  else arr.push(name)
  // 以新引用触发响应式（useLibrary 的 watch 依赖 .slice()）
  if (kind === 'tag') state.tag = [...state.tag]
  else if (kind === 'actress') state.actress = [...state.actress]
  else state.genre = [...state.genre]
  state.view = 'gallery'
  state.page = 1
}

/* ---------------- 常量 ---------------- */

export const FLAGS = [
  ['favorite', 'flag.favorite', '♥'], ['watchlist', 'flag.watchlist', '⌚'],
  ['subtitle', 'flag.subtitle', 'flag.subtitleShort'], ['embedzh', 'flag.embedZh', '内字'],
  ['uncensored', 'flag.uncensored', 'flag.uncensoredShort'],
  ['hd4k', 'flag.hd4k', '4K'], ['vr', 'flag.vr', 'VR'],
  ['unwatched', 'flag.unwatched', '○'], ['watched', 'flag.watched', '●'],
  ['nocover', 'flag.nocover', '▢'], ['noscrape', 'flag.noscrape', '⚑'], ['nocode', 'flag.nocode', '?'],
  // 归档：默认不出现在任何列表里，靠这个标记才能把它们捞出来看/恢复
  ['archived', 'flag.archived', '▣'],
]

export const FACET_KINDS = [
  ['actresses', 'actress', true, 'facet.actresses'],
  ['genres', 'genre', true, 'facet.genres'],
  ['tags', 'tag', true, 'facet.tags'],
  ['studios', 'studio', false, 'facet.studios'],
  ['series', 'series', false, 'facet.series'],
  ['prefixes', 'prefix', false, 'facet.prefixes'],
  ['sites', 'site', true, 'facet.sites'],
  ['years', 'year', false, 'facet.years'],
]

export const SORTS = [
  ['added_desc', 'sort.added_desc'], ['added_asc', 'sort.added_asc'],
  ['release_desc', 'sort.release_desc'], ['release_asc', 'sort.release_asc'],
  ['rating_desc', 'sort.rating_desc'], ['title_asc', 'sort.title_asc'],
  ['code_asc', 'sort.code_asc'], ['size_desc', 'sort.size_desc'],
  ['duration_desc', 'sort.duration_desc'], ['played_desc', 'sort.played_desc'],
  ['available_first', 'sort.available_first'], ['checked_desc', 'sort.checked_desc'],
  ['sites_desc', 'sort.sites_desc'],
  ['random', 'sort.random'],
]

/* 内联 SVG 图标（24x24 viewBox，fill=currentColor）实心面性图标，小尺寸更醒目 */
export const NAV_ICONS = {
  home: 'M12 3l9 8h-2.2v10H15v-6H9v6H5.2V11H3l9-8zm0 2.3L6.2 9.5V19h1.6v-6h8.4v6h1.6V9.5L12 5.3z',
  gallery: 'M5 6a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h5a1 1 0 0 0 1-1V7a1 1 0 0 0-1-1H5zm9 0a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h5a1 1 0 0 0 1-1V7a1 1 0 0 0-1-1h-5zM5 13a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h5a1 1 0 0 0 1-1v-4a1 1 0 0 0-1-1H5zm9 0a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h5a1 1 0 0 0 1-1v-4a1 1 0 0 0-1-1h-5z',
  actress: 'M12 2C9.24 2 7 4.24 7 7s2.24 5 5 5 5-2.24 5-5-2.24-5-5-5zm0 8c-1.66 0-3-1.34-3-3s1.34-3 3-3 3 1.34 3 3-1.34 3-3 3zM5 18c0-2.76 4.5-4 7-4s7 1.24 7 4v2H5v-2z',
  collections: 'M4 7a1 1 0 0 1 1-1h14a1 1 0 1 1 0 2H5a1 1 0 0 1-1-1zm0 5a1 1 0 0 1 1-1h14a1 1 0 1 1 0 2H5a1 1 0 0 1-1-1zm0 5a1 1 0 0 1 1-1h14a1 1 0 1 1 0 2H5a1 1 0 0 1-1-1z',
  rankings: 'M19 5h-2c-.55 0-1 .45-1 1v8c0 .55.45 1 1 1h2c.55 0 1-.45 1-1V6c0-.55-.45-1-1-1zM5 10H3c-.55 0-1 .45-1 1v3c0 .55.45 1 1 1h2c.55 0 1-.45 1-1v-3c0-.55-.45-1-1-1zm8-5h-2c-.55 0-1 .45-1 1v8c0 .55.45 1 1 1h2c.55 0 1-.45 1-1V6c0-.55-.45-1-1-1z',
  swipe: 'M6.59 6.17a1 1 0 0 0-1.42 1.42L7.17 9.59 3.29 13.46a3 3 0 0 0 0 4.25l.17.17a3 3 0 0 0 4.25 0l2.29-2.29V19a1 1 0 1 0 2 0v-3.59a3 3 0 0 0-.88-2.12L9.83 11l1.42-1.41-4.66-3.42zm10.82 0l4.66 3.42-1.42 1.41 2.29 2.29a3 3 0 0 1 .88 2.12V19a1 1 0 1 1-2 0v-3.41l-2.29 2.29a3 3 0 0 1-4.25 0l-.17-.17a3 3 0 0 1 0-4.25l3.88-3.87-1.42-1.42a1 1 0 0 1 1.42-1.42z',
  stats: 'M11 2.05V13h10.95C21.45 6.4 16.6 1.55 11 2.05zm-2 0C3.55 3.32 0 8.5 0 14c0 5.52 4.48 10 10 10 5.5 0 10.68-3.55 11.95-9H9V2.05z',
  storage: 'M12 2L2 7l10 5 10-5-10-5zm0 13.09L4.55 11 3 11.82l9 4.5 9-4.5-1.55-.82L12 15.09zM3 15.18V20l9 4 9-4v-4.82l-9 4.5-9-4.5z',
  scrapelogs: 'M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-6-6zm2 16H8v-2h8v2zm0-4H8v-2h8v2zm-3-5V3.5L18.5 9H13z',
  maintenance: 'M22.7 19l-9.1-9.1c.9-2.3.4-5-1.5-6.9-2-2-5-2.4-7.4-1.3L9 6 6 9 1.6 4.7C.4 7.1.9 10.1 2.9 12.1c1.9 1.9 4.6 2.4 6.9 1.5l9.1 9.1c.4.4 1 .4 1.4 0l2.9-2.9c.4-.4.4-1 0-1.4z',
  settings: 'M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.488.488 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84a.484.484 0 0 0-.48.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.488.488 0 0 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.27.41.48.41h3.84c.24 0 .44-.17.48-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-3.6-3.6s1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z',
  yearReview: 'M19 4h-1V2h-2v2H8V2H6v2H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V6c0-1.1-.9-2-2-2zm0 16H5V10h14v10zM5 8V6h14v2H5z',
  recent: 'M11.99 2C6.47 2 2 6.48 2 12s4.47 10 9.99 10C17.52 22 22 17.52 22 12S17.52 2 11.99 2zM12 20c-4.42 0-8-3.58-8-8s3.58-8 8-8 8 3.58 8 8-3.58 8-8 8zM12.5 7H11v6l5.25 3.15.75-1.23-4.5-2.67z',
  shuffle: 'M10.59 9.17L5.41 4 4 5.41l5.17 5.17 1.42-1.41zM14.5 4l2.04 2.04L4 18.59 5.41 20 17.96 7.46 20 9.5V4h-5.5zm.33 9.41l-1.41 1.41 3.13 3.13L14.5 20H20v-5.5l-2.04 2.04-3.13-3.13z',
  // 扩展组件：拼图块
  ext: 'M10 3a2 2 0 0 1 2 2v1h3.5a1.5 1.5 0 0 1 1.5 1.5V11h1a2 2 0 1 1 0 4h-1v3.5a1.5 1.5 0 0 1-1.5 1.5H12v-1a2 2 0 1 0-4 0v1H4.5A1.5 1.5 0 0 1 3 18.5V15H2a2 2 0 1 1 0-4h1V7.5A1.5 1.5 0 0 1 4.5 6H8V5a2 2 0 0 1 2-2z',
  // 标记墙：书签
  markers: 'M6 2h12a1 1 0 0 1 1 1v18l-7-4-7 4V3a1 1 0 0 1 1-1z',
  // 订阅新片：铃铛
  bell: 'M12 22a2.2 2.2 0 0 0 2.2-2.2H9.8A2.2 2.2 0 0 0 12 22zm7-6V11a7 7 0 0 0-5.5-6.84V3.5a1.5 1.5 0 1 0-3 0v.66A7 7 0 0 0 5 11v5l-1.6 1.6a1 1 0 0 0 .7 1.7h15.8a1 1 0 0 0 .7-1.7L19 16z',
  // 推荐首页：取景框
  discover: 'M4 7h3v2H6v3H4V7zm13-3h3v5h-2V6h-1V4zM4 17h2v3h3v2H4v-5zm14 0h2v5h-5v-2h3v-3zM8 9h8v6H8V9z',
}

/* 顶部主导航（Tab）：发现页已是事实首页，排第一；最近观看用图标，其余收进「更多」 */
export const NAV_TABS = [
  { id: 'discover', label: 'nav.discover', icon: 'discover', text: true },
  { id: 'gallery', label: 'nav.gallery', icon: 'gallery', text: true },
  { id: 'collections', label: 'nav.collections', icon: 'collections', text: true },
  // 最近观看：图标（省空间）
  { id: 'recent', label: 'nav.recent', icon: 'recent' },
]

/* 「更多」下拉（hover 显示）：系统 + 探索（含统计/维护） */
export const NAV_MORE = [
  { key: 'system', title: 'navGroup.system', items: [
    { id: 'stats', label: 'nav.stats', icon: 'stats' },
    { id: 'maintenance', label: 'nav.maintenance', icon: 'maintenance' },
    { id: 'settings', label: 'nav.settings', icon: 'settings' },
  ] },
  { key: 'explore', title: 'navGroup.browse', items: [
    { id: 'subscriptions', label: 'nav.subscriptions', icon: 'bell' },
    { id: 'actress', label: 'nav.actress', icon: 'actress' },
    { id: 'rankings', label: 'nav.rankings', icon: 'rankings' },
    { id: 'markers', label: 'nav.markers', icon: 'markers' },
    { id: 'yearReview', label: 'nav.yearReview', icon: 'yearReview' },
    { id: 'swipe', label: 'nav.swipe', icon: 'swipe' },
  ] },
]

/* 次级入口（兼容旧引用，功能已由 NAV_TABS/NAV_MORE 覆盖） */
export const NAV_SECONDARY = [
  { id: 'actress', label: 'nav.actress' },
  { id: 'collections', label: 'nav.collections' },
  { id: 'rankings', label: 'nav.rankings' },
  { id: 'yearReview', label: 'nav.yearReview' },
  { id: 'swipe', label: 'nav.swipe' },
  { id: 'stats', label: 'nav.stats' },
  { id: 'maintenance', label: 'nav.maintenance' },
  { id: 'settings', label: 'nav.settings' },
]

/* 侧边栏分组导航（Sidebar.vue 使用，注意字段为 id/label/icon） */
export const NAV_GROUPS = [
  { title: 'navGroup.browse', items: [
    { id: 'discover', label: 'nav.discover', icon: 'discover' },
    { id: 'gallery', label: 'nav.gallery', icon: 'gallery' },
    { id: 'actress', label: 'nav.actress', icon: 'actress' },
    { id: 'recent', label: 'nav.recent', icon: 'recent' },
    { id: 'collections', label: 'nav.collections', icon: 'collections' },
    { id: 'rankings', label: 'nav.rankings', icon: 'rankings' },
    { id: 'subscriptions', label: 'nav.subscriptions', icon: 'bell' },
    { id: 'yearReview', label: 'nav.yearReview', icon: 'yearReview' },
    { id: 'swipe', label: 'nav.swipe', icon: 'swipe' },
  ] },
  { title: 'navGroup.maintenance', items: [
    { id: 'maintenance', label: 'nav.maintenance', icon: 'maintenance' },
    { id: 'settings', label: 'nav.settings', icon: 'settings' },
  ] },
]





