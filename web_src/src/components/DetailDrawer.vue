<script setup>
import { ref, reactive, computed, watch, onMounted, onBeforeUnmount, nextTick, defineAsyncComponent } from 'vue'
import { state, openExtInstall } from '../state.js'
import {
  getMovie, updateMovie, deleteMovie, toggleFlag, playMovie,
  exportNfo, getPreviews, getSimilar, coverUrl, coverThumbUrl, fanartUrl, uploadCover, clearCover,
  extractCover, scrapePreview, scrapeApply, movieVersions,
  listTags, aiPromoteTags, setMovieTagState,
  dlnaDevices, dlnaAddDevice, dlnaCast, dlnaStop,
  getActress, avatarUrl, getConfig, scanMovieSubtitles, extStatus,
  adCheckResult, adCheckRunOne, adSheetUrl,
  movieSources, setPrimarySource, deleteSource, addMovieSource,
  toggleSource, checkSource, refreshSource, probeSource,
  movieMarkers, updateMovieMarker, deleteMovieMarker, metaTranslate,
  coldRestorePlan, coldStart, coldState,
  integrityStart, integrityState,
  subTargets, subTargetFromLibrary,
} from '../api.js'
import SubtitleSummary from './SubtitleSummary.vue'
import AddToCollectionBtn from './AddToCollectionBtn.vue'
import TagManager from './TagManager.vue'
import {
  toast, confirmDialog, copyText, coverFallback, avatarFallback, fmtSize, fmtDuration,
  fmtDate, fmtAgo, qualityTag, isLocalHost,
} from '../utils.js'
import { t, contentLang } from '../i18n/index.js'
import { useTasks } from '../composables/useTasks.js'
import { aiWorkspace as ws } from '../composables/aiWorkspace.js'

const { runScrape } = useTasks()
// video.js 体积较大，播放器要点「播放」才用到：拆成异步 chunk，首屏不加载
const VideoPlayer = defineAsyncComponent(() => import('./VideoPlayer.vue'))
import ActressModal from './ActressModal.vue'

// 详情页布局：hero 沉浸 / split 左图右信息 / compact 紧凑横图
const LAYOUTS = ['hero', 'split', 'compact']
const LAYOUT_ICONS = { hero: '▭', split: '◫', compact: '▬' }

const mv = ref(null)
const loading = ref(false)
const tab = ref('preview')
const playing = ref(false)
const previews = ref([])
const pvLoading = ref(false)
/* 精彩时刻：只列出与删除，不做表格编辑（新增在播放器里点一下就行） */
const markers = ref([])

function fmtClock(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0))
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0')
}

async function loadMarkers() {
  if (!id.value) { markers.value = []; return }
  try {
    const r = await movieMarkers(id.value)
    markers.value = (r && r.items) || []
  } catch (e) {
    markers.value = []
  }
}

async function delMarker(m) {
  try {
    await deleteMovieMarker(id.value, m.id)
    markers.value = markers.value.filter((x) => x.id !== m.id)
    await loadMarkers()   // 删掉主标记时后端会把下一条扶正，重新拉一次对齐 ★
    toast(t('detail.markerDeleted'), 'ok')
  } catch (e) {
    toast(e.message, 'err')
  }
}

async function setMarkerPrimary(m) {
  const on = !m.primary
  try {
    await updateMovieMarker(id.value, m.id, { is_primary: on })
    markers.value = markers.value.map((x) => (x.id === m.id
      ? Object.assign({}, x, { primary: on })
      : (on ? Object.assign({}, x, { primary: false }) : x)))
  } catch (e) {
    toast(e.message, 'err')
  }
}
/* ---------- 订阅本片相关：女优 / 系列多选，从库里建订阅目标 ---------- */
const subOpen = ref(false)
const subBusy = ref(false)
const subList = ref([])

async function openSubscribe() {
  if (!mv.value || subBusy.value) return
  subOpen.value = true
  subBusy.value = true
  try {
    const r = await subTargets()
    const set = new Set(((r && r.items) || []).map((x) => x.kind + ':' + x.name))
    const opts = (mv.value.actresses || []).map((a) => {
      const subscribed = set.has('actress:' + a)
      return { kind: 'actress', name: a, subscribed, checked: !subscribed }
    })
    const s = (mv.value.series || '').trim()
    if (s) {
      const subscribed = set.has('series:' + s)
      opts.push({ kind: 'series', name: s, subscribed, checked: !subscribed })
    }
    subList.value = opts
  } catch (e) {
    toast(e.message, 'err')
    subOpen.value = false
  } finally {
    subBusy.value = false
  }
}

async function doSubscribe() {
  const picks = subList.value.filter((x) => x.checked && !x.subscribed)
  if (!picks.length) { subOpen.value = false; return }
  subBusy.value = true
  let ok = 0, fail = 0
  for (const p of picks) {
    try {
      await subTargetFromLibrary({ kind: p.kind, name: p.name })
      p.subscribed = true
      ok += 1
    } catch (e) {
      fail += 1
    }
  }
  subBusy.value = false
  if (fail) toast(t('detail.subscribePart', { ok, fail }), 'err')
  else if (ok) toast(t('detail.subscribeOk', { n: ok }), 'ok')
  if (!fail) subOpen.value = false
}

const similar = ref([])
const pendingAutoplay = ref(false)
const localFiles = computed(() => (mv.value?.files || []).filter((f) => f.kind !== 'online'))
const versions = ref(null)
const VERSION_LABEL_KEYS = {
  original: 'maint.versionOriginal', ltx: 'maint.versionLtx',
  subtitle: 'maint.versionSubtitle', uncensored: 'maint.versionUncensored',
  leak: 'maint.versionLeak', '4k': 'maint.version4k', vr: 'maint.versionVr',
}
function versionLabel(k) { return t(VERSION_LABEL_KEYS[k] || k) }
function versionOf(f) {
  return ((versions.value && versions.value.files) || []).find((x) => x.id === f.id) || f
}
const hasPlayable = computed(() => {
  if (!mv.value) return false
  const local = localFiles.value.some(f => !f.missing)
  // 在线来源即使还没生成虚拟文件记录，只要有可用播放地址就允许播放
  return local || !!mv.value.online_playable
})
// 主源被判定为「需要浏览器会话」时，默认入口切回源站，避免反复点注定失败的播放
const primarySource = computed(() => (mv.value?.sources || []).find(s => s.is_primary) || null)
// 主源不能直接播（会话限制 / 没有播放地址 / 已失效）但有页面地址时，主入口回源站
const primaryNeedsSite = computed(() => {
  const s = primarySource.value
  if (!s) return false
  return !!s.needs_site || (!s.playable && !!s.has_page)
})
const primaryOpenUrl = computed(() => primarySource.value?.open_url || '')
// 源站入口：页面地址是稳定身份，置顶展示，拼接成「站点 + 路径」
const pageEntries = computed(() => sources.value
  .filter((s) => s.has_page && s.open_url)
  .slice(0, 4))
// 容器 / NAS 无桌面环境时，这两个入口无效，按运行能力隐藏
const canExternal = computed(() => state.capabilities?.external_player !== false)
const canReveal = computed(() => state.capabilities?.reveal_folder !== false)
const editing = ref(false)
const draft = ref({})
/* 放大查看：支持整组预览图左右翻页（← → / 按钮 / 底部缩略图） */
const lightboxList = ref([])
const lightboxIndex = ref(0)
const lightboxSrc = computed(() => lightboxList.value[lightboxIndex.value] || '')
const lightboxNav = computed(() => lightboxList.value.length > 1)
/* 灯箱缩放：默认铺满可视区（小图也放大），滚轮缩放 1–4 倍，拖动平移，双击还原 */
const lbScale = ref(1)
const lbX = ref(0)
const lbY = ref(0)
let lbDrag = null

function lbReset() {
  lbScale.value = 1
  lbX.value = 0
  lbY.value = 0
  lbDrag = null
}

function lbWheel(e) {
  const step = e.deltaY > 0 ? -0.25 : 0.25
  const next = Math.min(4, Math.max(1, Math.round((lbScale.value + step) * 100) / 100))
  lbScale.value = next
  if (next === 1) {
    lbX.value = 0
    lbY.value = 0
  }
}

function lbDown(e) {
  if (lbScale.value <= 1) return
  lbDrag = { x: e.clientX, y: e.clientY, ox: lbX.value, oy: lbY.value }
  try { e.currentTarget.setPointerCapture(e.pointerId) } catch (_) { /* 忽略 */ }
}

function lbMove(e) {
  if (!lbDrag) return
  lbX.value = lbDrag.ox + (e.clientX - lbDrag.x)
  lbY.value = lbDrag.oy + (e.clientY - lbDrag.y)
}

function lbUp() {
  lbDrag = null
}

function openLightbox(urls, index = 0) {
  const list = (urls || []).filter(Boolean)
  if (!list.length) return
  lbReset()
  lightboxList.value = list
  lightboxIndex.value = Math.min(Math.max(index, 0), list.length - 1)
}
function closeLightbox() {
  lbReset()
  lightboxList.value = []
  lightboxIndex.value = 0
}
function stepLightbox(delta) {
  lbReset()
  const n = lightboxList.value.length
  if (n < 2) return
  lightboxIndex.value = (lightboxIndex.value + delta + n) % n
}
/* ---------- AI 助手：状态在全局浮窗（composables/aiWorkspace）里，这里只留入口 ---------- */
const ai = ws.ai
const manualSubs = computed(() => (mv.value?.subtitles || []).filter((s) => s.source !== 'ai-translate'))
const aiSubs = computed(() => (mv.value?.subtitles || []).filter((s) => s.source === 'ai-translate'))

/** 打开全局 AI 浮窗：把详情页已加载的影片对象一并交过去，省一次请求 */
function openAi() {
  ws.openWorkspace(mv.value)
}
/** 简介旁的「AI 重写」：打开对话面板并直接跑简介，少点一次 */
function openAiWithPlot() {
  ws.openWorkspace(mv.value, { skill: 'plot' })
}
/** 标签旁的「AI 建议」 */
function openAiWithTags() {
  ws.openWorkspace(mv.value, { skill: 'tags' })
}
/**
 * 详情页的轻量 AI：写简介 / 问剧情都直接在页面上完成。
 * 写简介没有字幕也能按元数据兜底；问剧情要读字幕时间点，必须先把字幕补上。
 */
const canQuickAi = computed(() => ai.ready && ai.hasSubtitles)
/** 元数据有多厚：决定「按元数据生成」能给出多少东西 */
const metaRich = computed(() => !!(
  (mv.value?.actresses && mv.value.actresses.length)
  || (mv.value?.series || '')
  || (mv.value?.studio || '')
  || (mv.value?.genres && mv.value.genres.length)
  || (mv.value?.tags && mv.value.tags.length)))
/** 语音提取的时长上限：0 = 全片；只取前 N 分钟能快 4~8 倍，梗概/问答通常够用 */
const asrLimit = ref('0')
/** 需要深功能（提示词、调用日志、对白提取）时去 AI 中心 */
function openAiCenter() {
  close()
  state.view = 'ai'
}

/** 直达 设置 → 扩展组件（装语音组件 / 下模型） */
function openExt() {
  close()
  state.view = 'settings'
  state.settingsTab = 'ext'
}

/** 字幕区「去字幕源设置」：收起抽屉再跳，避免抽屉挡住设置页 */
function openSubtitleSettings() {
  close()
  state.view = 'settings'
  state.settingsTab = 'subtitles'
}

/** 点标记标签：去标记墙按该标签筛选（跨影片看同类片段） */
function openMarkersByTag(name) {
  const tg = String(name || '').trim()
  if (!tg) return
  close()
  state.markersFilter = tg
  state.view = 'markers'
}

/**
 * 提取 / 重新提取对白：入口任何状态下都可点。
 * 未就绪 → 带去扩展组件页；已提取过 → 确认覆盖后再提取。
 */
async function onExtractDialog() {
  if (ai.dialog.status === 'running') return
  if (!ai.asr.lib_available || !ai.asr.model_available) {
    toast(t('ai.dialogGoExt'), 'err')
    openExt()
    return
  }
  if (ai.dialog.has_text) {
    const ok = await confirmDialog(t('ai.reExtractConfirm'), t('ai.reExtractHint'), { danger: false })
    if (!ok) return
  }
  ai.startDialog(asrLimit)
}

/* 扫描同目录外挂字幕：放好 srt/ass 后点一下即可登记 */
const scanningSubs = ref(false)
async function scanSidecars() {
  if (scanningSubs.value || !id.value) return
  scanningSubs.value = true
  try {
    const r = await scanMovieSubtitles(id.value)
    await refreshMovie()
    if (r.added) toast(t('detail.subsFound', { n: r.added }), 'ok')
    else toast(t('detail.subsNone'), '')
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    scanningSubs.value = false
  }
}
/** AI 操作后的轻量刷新：只重取影片数据，不重置当前 tab 与播放状态 */
async function refreshMovie() {
  if (!state.currentId) return
  try {
    const m = await getMovie(state.currentId)
    if (!m) return
    let tg = m.tags
    if (typeof tg === 'string') tg = tg ? tg.split(',').map((s) => s.trim()).filter(Boolean) : []
    else if (!Array.isArray(tg)) tg = []
    m.tags = tg
    mv.value = m
    ws.syncMovie(m)
  } catch (e) { /* 静默：AI 卡片内已有错误提示 */ }
}

/**
 * AI 问答里点时间戳：打开内嵌播放器并跳到那一秒。
 * 浮窗是全局的，所以由它写 state.aiSeek，这里负责真正去播。
 */
watch(() => state.aiSeek, (req) => {
  if (!req || req.id !== id.value) return
  if (!playing.value) {
    playing.value = true
    // 播放器是 v-if 挂载的，等它初始化完再发跳转请求
    setTimeout(() => window.dispatchEvent(new CustomEvent('avm-seek', { detail: { seconds: req.seconds } })), 700)
    return
  }
  window.dispatchEvent(new CustomEvent('avm-seek', { detail: { seconds: req.seconds } }))
})

/* 常用在线站点：前 3 个平铺，其余收进「更多」——站点行永远只占一行 */
const sites = ref([])
const topSites = computed(() => sites.value.slice(0, 3))
const moreSites = computed(() => sites.value.slice(3))
const sitesMoreOpen = ref(false)

/* ffmpeg 是否已配置：配置了就不再显示「需要 ffmpeg」的提示 */
const extSt = reactive({ ffmpeg: false })
async function loadExt() {
  try {
    const r = await extStatus()
    const ff = (r.components || []).find((c) => c.id === 'ffmpeg')
    extSt.ffmpeg = !!ff && ff.state === 'ready'
  } catch { extSt.ffmpeg = false }
}
async function loadSites() {
  try {
    const cfg = await getConfig()
    const list = (cfg && cfg.online_sites) || []
    sites.value = list.filter((s) => s.enabled && s.url && s.url.includes('{code}'))
  } catch { sites.value = [] }
}
function renderSiteUrl(site, code) {
  // 同时支持 {code}（番号）与 {title}（标题）占位
  const raw = (mv.value && mv.value.title) || code || ''
  const codeVal = site.lower ? String(code || '').toLowerCase() : (code || '')
  const titleVal = site.lower ? String(raw).toLowerCase() : raw
  return String(site.url)
    .replace(/\{code\}/g, encodeURIComponent(codeVal))
    .replace(/\{title\}/g, encodeURIComponent(titleVal))
}
function openSite(site) {
  const code = (mv.value && mv.value.code) || ''
  const final = renderSiteUrl(site, code)
  if (final) {
    window.open(final, '_blank', 'noopener')
    sitesMoreOpen.value = false
  }
}

/* ---------- DLNA 投屏 ---------- */
const castOpen = ref(false)
const castBusy = ref(false)
const castDevices = ref([])
const castIp = ref('')
const castTo = ref('')
/* 记住本次投屏设备的 usn：设备列表刷新/关闭后仍能准确停止 */
const castUsn = ref('')

async function scanCast() {
  if (castBusy.value) return
  castBusy.value = true
  try {
    const r = await dlnaDevices()
    castDevices.value = r.items || []
  } catch (e) { toast(e.message, 'err') }
  finally { castBusy.value = false }
}
function openCast() {
  castOpen.value = true
  castDevices.value = []
  scanCast()
}
/** 设备副标题：优先显示 IP（从 description 地址里取），再带上厂商型号 */
function castSub(d) {
  const loc = (d && d.location) ? String(d.location) : ''
  const m = loc.match(/^https?:\/\/([^/]+)/)
  const host = m ? m[1] : ''
  const bits = [d && d.manufacturer, d && d.model].filter(Boolean).join(' ')
  if (host && bits) return host + ' · ' + bits
  return host || bits || (d && d.usn) || ''
}
async function addCastDevice() {
  const ip = castIp.value.trim()
  if (!ip) return
  castBusy.value = true
  try {
    const d = await dlnaAddDevice(ip)
    if (!castDevices.value.some((x) => x.usn === d.usn)) castDevices.value.push(d)
    toast(t('detail.castFound', { name: d.name }), 'ok')
  } catch (e) { toast(e.message, 'err') }
  finally { castBusy.value = false }
}
async function doCast(d) {
  castBusy.value = true
  try {
    const r = await dlnaCast(id.value, d.usn)
    castTo.value = r.name || d.name
    castUsn.value = d.usn || ''
    toast(t('detail.castOk', { name: castTo.value }), 'ok')
    castOpen.value = false
  } catch (e) { toast(e.message || t('detail.castFail'), 'err') }
  finally { castBusy.value = false }
}
async function stopCast() {
  const usn = castUsn.value
    || (castDevices.value.find((x) => x.name === castTo.value) || {}).usn
  try {
    if (usn) await dlnaStop(usn)
    toast(t('detail.castStopped'), 'ok')
  } catch (e) { toast(e.message, 'err') }
  castTo.value = ''
  castUsn.value = ''
}

const open = computed(() => !!state.currentId)
const id = computed(() => state.currentId)

/* 元数据翻译：标题 / 简介的 AI 译文由后端按「影片 + 语言 + 字段」缓存并校验源文本；
   这里只负责取当前界面语言对应的译文、发起翻译请求；原文（mv.title / mv.plot）不改 */
const metaTr = reactive({ busy: false, showOriginal: false })
const metaTarget = computed(() => contentLang())
const metaTargetLabel = computed(() => ({
  'zh-Hans': t('detail.aiTargetHans'),
  'zh-Hant': t('detail.aiTargetHant'),
  en: t('detail.aiTargetEn'),
}[metaTarget.value] || metaTarget.value))
const metaTrPack = computed(() => {
  const all = (mv.value && mv.value.translations) || {}
  return all[metaTarget.value] || {}
})
const titleTr = computed(() => {
  const src = (mv.value && mv.value.title) || ''
  const tr = metaTrPack.value.title || ''
  return tr && tr !== src ? tr : ''
})
const plotTr = computed(() => {
  const tr = metaTrPack.value.plot || ''
  return tr && tr !== ((mv.value && mv.value.plot) || '') ? tr : ''
})
const hasMetaTr = computed(() => !!(titleTr.value || plotTr.value))
watch(metaTarget, () => { metaTr.showOriginal = false })

async function runMetaTranslate(force = false) {
  if (!id.value || metaTr.busy) return
  if (!ai.ready) {
    toast(t('detail.metaNeedAi'), 'err')
    return
  }
  metaTr.busy = true
  try {
    const target = metaTarget.value
    const r = await metaTranslate(id.value, { target, force: !!force })
    if (mv.value) {
      const cur = ((mv.value.translations || {})[target]) || {}
      const next = { ...cur }
      Object.entries(r.fields || {}).forEach(([k, v]) => {
        if (v && v.text) next[k] = v.text
      })
      mv.value = { ...mv.value, translations: { ...(mv.value.translations || {}), [target]: next } }
    }
    metaTr.showOriginal = false
    toast(t('detail.metaTranslated'), 'ok')
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    metaTr.busy = false
  }
}

/* 冷归档单部回迁：生成回迁计划 → 启动 → 轮询进度 → 刷新影片信息 */
const coldBusy = ref(false)
async function restoreCold() {
  if (!id.value || coldBusy.value) return
  coldBusy.value = true
  try {
    const plan = await coldRestorePlan({ movie_ids: [id.value], mode: 'move' })
    await coldStart(plan.token)
    for (let i = 0; i < 600; i++) {
      await new Promise((r) => setTimeout(r, 800))
      const st = await coldState()
      if (!st.running) {
        if (st.error) toast(st.error, 'err')
        else toast(st.message || t('detail.coldRestored'), 'ok')
        break
      }
    }
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    coldBusy.value = false
    await reloadMeta()
  }
}

/* 按片巡检：只校验本片本地文件（同一任务状态，轮询到结束） */
const fileCheckBusy = ref(false)
async function runFileCheck() {
  if (!id.value || fileCheckBusy.value) return
  fileCheckBusy.value = true
  try {
    await integrityStart({ action: 'verify', movie_ids: [id.value] })
    for (let i = 0; i < 600; i++) {
      await new Promise((r) => setTimeout(r, 800))
      const st = await integrityState()
      if (!st.running) {
        if (st.phase === 'error') toast(st.error || st.message || t('detail.checkFilesFail'), 'err')
        else toast(st.message || t('detail.checkFilesDone'), 'ok')
        break
      }
    }
    await reloadMeta()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    fileCheckBusy.value = false
  }
}

// 封面 / 海报地址上的时间戳版本号：换图（上传、抽帧、刮削替换）时递增，
// 强制浏览器重新取图。文件名由后端 safe_key 决定、同一部片永远同名，没有版本号
// 的话浏览器一直用缓存，会看到「刮成功了封面还是旧的」。
const bust = ref(Date.now())
// 片单连播是全屏层（--z-player），层级高于普通抽屉。连播途中打开详情时若不提升
// 层级，抽屉会被播放层完全盖住，看起来像"点了没反应"。
const overPlayer = computed(() => !!state.playQueue?.open)

// 连播途中打开详情时暂停播放：抽屉几乎占满右侧，画面被完全盖住，
// 声音却还在响会让人以为播放器失控。改用广播事件而不是组件间传 ref，
// 详情抽屉不必知道当前是谁在播放（连播播放器 / 迷你条都可能）。
// 注意：关闭详情后不自动续播——用户在详情里可能已切走或打算离开，
// 交给播放器控件手动继续更可控。
function pausePlayer() {
  window.dispatchEvent(new CustomEvent('avm-pause-player'))
}
watch(
  () => [overPlayer.value, open.value],
  ([inPlayer, isOpen]) => { if (inPlayer && isOpen) pausePlayer() },
)
// 打开详情时加载常用站点配置（只取启用的）
watch(open, (v) => { if (v) { loadSites(); loadExt() } })

const progressPos = computed(() => Number(mv.value?.progress?.position) || 0)
const progressPct = computed(() => {
  const d = Number(mv.value?.progress?.duration) || 0
  return d > 0 ? Math.min(100, Math.round((progressPos.value / d) * 100)) : 0
})

const mainFile = computed(() => localFiles.value[0] || (mv.value?.files || [])[0] || null)

/* ---- 详情页「精彩时刻」：整行点击从标记起点开播 ----
   未展开播放器时把起点写进 playFrom，由 VideoPlayer 的 start-at 在元数据就绪后 seek；
   已经在播时不重建播放器，直接复用 AI 时间戳那套 avm-seek 事件跳转。
   播放器收起即清空，下次正常点「播放」仍回到上次进度。 */
const playFrom = ref(null)
const playerEl = ref(null)
const playStartAt = computed(() => (playFrom.value == null ? progressPos.value : playFrom.value))
watch(playing, (v) => { if (!v) playFrom.value = null })

function playMarker(m) {
  const s = Math.max(0, Number(m && m.start) || 0)
  if (!playing.value) {
    playFrom.value = s
    playing.value = true
    // 播放器刚挂载：等两帧拿到真实高度再滚，避免滚到空容器
    nextTick(() => requestAnimationFrame(() => requestAnimationFrame(revealPlayer)))
    return
  }
  window.dispatchEvent(new CustomEvent('avm-seek', { detail: { seconds: s } }))
  revealPlayer()
}

/* 点击标记后把播放器滚进视野。
   抽屉的滚动容器是 .dd-content（overflow-y:auto），不是 window；头部在滚动区之外，
   不需要额外减头部高度。已在视野内（上下各留 12px）就不滚，连续点不同标记不会来回晃。 */
function revealPlayer(tries = 3) {
  const el = playerEl.value && playerEl.value.$el
  if (!el) return
  let box = el.parentElement
  while (box) {
    const oy = getComputedStyle(box).overflowY
    if (oy === 'auto' || oy === 'scroll' || oy === 'overlay') break
    box = box.parentElement
  }
  const r = el.getBoundingClientRect()
  // 播放器还在初始化（高度为 0）时重试几次，避免滚到空容器
  if (r.height < 40) { if (tries > 0) setTimeout(() => revealPlayer(tries - 1), 150); return }
  const view = box ? box.getBoundingClientRect() : { top: 0, bottom: window.innerHeight }
  if (r.top >= view.top + 12 && r.bottom <= view.bottom - 12) return
  const pad = Math.max(0, ((box ? box.clientHeight : window.innerHeight) - r.height) / 2)
  const top = (box ? box.scrollTop + (r.top - view.top) : window.scrollY + r.top) - pad
  if (box) box.scrollTo({ top: Math.max(0, top), behavior: 'smooth' })
  else window.scrollTo({ top: Math.max(0, top), behavior: 'smooth' })
}

/* 缩略图悬停预览：同屏只挂一个 <video>，移出即卸载释放解码器；
   触屏或没有 preview 时保持静态图。 */
const hoverMarker = ref(0)
const canHoverPlay = typeof window !== 'undefined' && !!window.matchMedia
  && !window.matchMedia('(hover: none)').matches
function previewUrl(m) {
  return m && m.preview ? '/api/covers/' + m.preview : ''
}
function hoverMarkerPreview(m) {
  if (canHoverPlay && m && m.preview) hoverMarker.value = m.id
}
function leaveMarkerPreview() {
  hoverMarker.value = 0
}

/** 网络串流只展示域名，避免把带签名的完整地址摊在界面上 */
function hostOf(url) {
  try { return new URL(url).host } catch (e) { return url }
}
const totalSize = computed(() => localFiles.value.reduce((s, f) => s + (Number(f.size) || 0), 0))
const quality = computed(() => qualityTag(mv.value?.resolution))

/* ---------- 在线来源（浏览器接入二期） ---------- */
const sources = ref([])
/* 来源数角标：来源列表拉过一次后就以它为准（插件新加的来源在切标签时即反映），
   还没拉过时退回影片自带的聚合来源 */
const srcLoaded = ref(false)
const srcCount = computed(() => (srcLoaded.value ? sources.value.length
  : ((mv.value && mv.value.sources) || []).length))
const srcLoading = ref(false)
const srcBusy = ref(false)
/* 本机回环访问：不展示浏览器插件相关引导（本地环境没有安装 / 配对场景） */
const localMode = isLocalHost()
const srcAddOpen = ref(false)
const srcAdd = reactive({ page_url: '', play_url: '', title: '', kind: 'hls' })
const srcRefreshFor = reactive({ id: 0, play_url: '' })
let srcTimer = null
let srcPollStart = 0

function stopSourcePoll() {
  if (srcTimer) { clearTimeout(srcTimer); srcTimer = null }
  srcPollStart = 0
}

async function loadSources() {
  if (!id.value) return
  try {
    srcLoading.value = true
    const r = await movieSources(id.value)
    sources.value = r.items || []
    srcLoaded.value = true
  } catch (e) { toast(e.message, 'err') }
  finally {
    srcLoading.value = false
    if (srcTimer) { clearTimeout(srcTimer); srcTimer = null }
    // 验证 / 续期是后台短任务：状态回到终态前每 1 秒刷新，整体最多 60 秒
    const pending = sources.value.some(s => s.checking)
    if (!pending || !open.value || tab.value !== 'sources') { srcPollStart = 0; return }
    if (!srcPollStart) srcPollStart = Date.now()
    if (Date.now() - srcPollStart > 60000) { srcPollStart = 0; return }
    srcTimer = setTimeout(loadSources, 1000)
  }
}

function srcStatus(s) {
  if (s.checking) return t('detail.srcChecking')
  if (s.status === 'disabled') return t('detail.srcDisabled')
  if (s.status === 'unsupported') return t('detail.srcUnsupported')
  if (s.status === 'invalid') return t('detail.srcInvalid')
  if (s.expired || s.status === 'stale') return t('detail.srcStale')
  return t('detail.srcValid')
}
function srcBadge(s) {
  if (s.checking || s.status === 'disabled') return ''
  if (s.status === 'unsupported' || s.status === 'invalid') return 'err'
  if (s.expired || s.status === 'stale') return 'warn'
  return 'ok'
}
/* 来源画质：只显示探测到的真实高度；未探测 / 失败显示「未知」，不拿文件名猜 */
function srcQuality(s) {
  const h = Number(s.media_height || 0)
  if (!h) return ''
  return h >= 2160 ? '4K' : h + 'p'
}
/* 中文字幕判定：结论 + 依据，鼠标悬停看依据（站点标注 / 字幕轨 / 未发现 / 未判定） */
function srcSubText(s) {
  if (s.sub_zh === 'zh') return t('detail.srcSubZh')
  if (s.sub_zh === 'none') return t('detail.srcSubNone')
  return t('detail.srcSubUnknown')
}
function srcSubTone(s) {
  if (s.sub_zh === 'zh') return 'ok'
  if (s.sub_zh === 'none') return ''
  return 'muted'
}
function srcSubTitle(s) {
  const why = s.sub_evidence === 'hls_track' ? t('detail.srcSubWhyTrack')
    : s.sub_evidence === 'site_label' ? t('detail.srcSubWhySite')
      : s.sub_evidence === 'none' ? t('detail.srcSubWhyNone') : t('detail.srcSubWhyUnknown')
  return why + (s.media_probe_note ? '\n' + s.media_probe_note : '')
}

async function srcRun(fn, okKey) {
  if (srcBusy.value) return
  srcBusy.value = true
  try {
    await fn()
    if (okKey) toast(t(okKey), 'ok')
    await loadSources()
  } catch (e) { toast(e.message, 'err') }
  finally { srcBusy.value = false }
}
function checkOne(s) { return srcRun(() => checkSource(s.id), 'detail.srcCheckStarted') }
function probeOne(s) { return srcRun(() => probeSource(s.id), 'detail.srcProbeDone') }
function primaryOne(s) { return srcRun(() => setPrimarySource(s.id), 'detail.srcPrimaryDone') }
function toggleOne(s) { return srcRun(() => toggleSource(s.id, !s.available), 'detail.srcToggleDone') }
async function playSource(s) {
  if (srcBusy.value) return
  srcBusy.value = true
  try {
    if (!s.is_primary) await setPrimarySource(s.id)
    // 已挂载的播放器不会因主源变化自动重载，先卸载再挂一次
    if (playing.value) { playing.value = false; await nextTick() }
    playing.value = true
  } catch (e) { toast(e.message, 'err') }
  finally { srcBusy.value = false }
}
function openRefresh(s) { srcRefreshFor.id = s.id; srcRefreshFor.play_url = '' }
function doRefresh() {
  const sid = srcRefreshFor.id
  if (!sid) return
  return srcRun(async () => {
    await refreshSource(sid, { play_url: (srcRefreshFor.play_url || '').trim() })
    srcRefreshFor.id = 0
    srcRefreshFor.play_url = ''
  }, 'detail.srcRefreshStarted')
}
function doAddSource() {
  const body = {
    page_url: (srcAdd.page_url || '').trim(),
    play_url: (srcAdd.play_url || '').trim(),
    title: (srcAdd.title || '').trim(),
    kind: srcAdd.kind,
  }
  if (!body.page_url && !body.play_url) { toast(t('detail.srcNeedUrl'), 'err'); return }
  return srcRun(async () => {
    await addMovieSource(id.value, body)
    srcAddOpen.value = false
    Object.assign(srcAdd, { page_url: '', play_url: '', title: '', kind: 'hls' })
  }, 'detail.srcAddDone')
}
async function removeOne(s) {
  const ok = await confirmDialog(t('detail.srcDeleteConfirm'), '',
    { danger: true, okText: t('detail.srcDelete') })
  if (!ok) return
  return srcRun(() => deleteSource(s.id), 'detail.srcDeleted')
}

/* ---------- 广告检测（内容级；结果也可能来自 维护 → 广告筛查 的批量） ---------- */
const adInfo = ref(null)
const adBusy = ref(false)
const adSheetOpen = ref(false)

function adLevelLabel(lv) {
  return lv === 'likely' ? t('detail.adLikely')
    : lv === 'suspect' ? t('detail.adSuspect') : t('detail.adClean')
}

async function loadAd() {
  adInfo.value = null
  try { adInfo.value = await adCheckResult(id.value) } catch (e) { adInfo.value = null }
}

async function runAd() {
  if (adBusy.value) return
  adBusy.value = true
  try {
    const r = await adCheckRunOne(id.value)
    adInfo.value = r
    toast(`${adLevelLabel(r.level)} · ${r.score}`, 'ok', 4000)
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    adBusy.value = false
  }
}

async function load() {
  if (!id.value) return
  loading.value = true
  sitesMoreOpen.value = false
  stopSourcePoll()
  sources.value = []
  srcAddOpen.value = false
  srcRefreshFor.id = 0
  tab.value = 'preview'
  playing.value = false
  previews.value = []
  similar.value = []
  markers.value = []
  editing.value = false
  adSheetOpen.value = false
  tagMenuId.value = 0
  versions.value = null
  metaTr.showOriginal = false
  loadAd()
  try {
    const m = await getMovie(id.value)
    // 后端 tags 可能为数组或逗号分隔字符串，统一规整为数组，避免 .filter 报错
    if (m) {
      let t = m.tags
      if (typeof t === 'string') t = t ? t.split(',').map((s) => s.trim()).filter(Boolean) : []
      else if (!Array.isArray(t)) t = []
      m.tags = t
    }
    mv.value = m
    loadMarkers()
    // 多文件时才查版本对比：单文件不需要多一次请求
    if ((m?.files || []).filter((f) => f.kind !== 'online').length > 1) {
      movieVersions(id.value).then((r) => { versions.value = r }).catch(() => { versions.value = null })
    }
    // 封面 / 海报 URL 上的 ?t= 是版本号，换了图必须一起换，否则浏览器对同一个
    // URL 直接用缓存，刮削拿到的新封面看起来「没变」。
    bust.value = Date.now()
  // 首屏即加载预览图：不必等用户切换标签
  if (tab.value === 'preview' && !previews.value.length) loadPreviews(false)
    // 交给全局 AI 浮窗共用同一个影片对象，并顺手探测一次 AI 是否可用（按钮据此高亮）
    ws.syncMovie(m)
    ws.ensureStatus()
  } catch (e) {
    toast(e.message, 'err')
    close()
  } finally {
    loading.value = false
    loadSimilar()
  }
}

function close() {
  state.currentId = null
  playing.value = false
  tagMenuId.value = 0
  stopSourcePoll()
  closeLightbox()
}

/* ---------- 操作 ---------- */
/* 标记按钮点完给一句反馈：触屏没有 hover，只看样式变化不知道自己点成了什么 */
const FLAG_TOAST = {
  favorite: { on: 'flag.favOn', off: 'flag.favOff' },
  watchlist: { on: 'flag.watchOn', off: 'flag.watchOff' },
  watched: { on: 'flag.watchedOn', off: 'flag.watchedOff' },
}

async function flip(field) {
  try {
    const r = await toggleFlag(id.value, field)
    const v = r && r.value != null ? r.value : !mv.value[field]
    mv.value[field] = v
    const msg = FLAG_TOAST[field]
    if (msg) toast(t(v ? msg.on : msg.off), 'ok')
    window.dispatchEvent(new CustomEvent('avm-reload-view'))
  } catch (e) { toast(e.message, 'err') }
}

async function setRating(v) {
  const next = mv.value.rating === v ? 0 : v
  try {
    await updateMovie(id.value, { rating: next })
    mv.value.rating = next
    toast(next ? t('detail.ratedStars', { n: next }) : t('detail.clearedRating'), 'ok')
    window.dispatchEvent(new CustomEvent('avm-reload-view'))
  } catch (e) { toast(e.message, 'err') }
}

async function play() {
  try { await playMovie(id.value); toast(t('player.launchedExternal'), 'ok') }
  catch (e) { toast(e.message, 'err') }
}
// 在文件管理器中定位影片所在文件夹（仅在运行软件的电脑上生效，本地优先专属）
async function openFolder() {
  try { await playMovie(id.value, { reveal: true }); toast(t('detail.revealFolder'), 'ok') }
  catch (e) { toast(e.message || t('detail.revealFolderErr'), 'err') }
}
function playSimilar(s) {
  state.currentId = s.id
  pendingAutoplay.value = true
}

// 详情页刮削复用批量管线（进度在右上角任务中心）。
// force=false：只补空字段，封面走质量门（更清晰的才替换）；
// force=true ：覆盖标题/简介/女优等字段，并**强制替换封面**（连低清图也换掉）。
async function doScrape(force = false) {
  if (force) {
    const ok = await confirmDialog(t('detail.forceScrapeConfirm'), '', {
      danger: true, okText: t('detail.forceScrape'),
    })
    if (!ok) return
  }
  try {
    await runScrape({ ids: [id.value], overwrite: force, force_cover: force })
    toast(t('common.scrapeQueued'), 'ok')
  } catch (e) { toast(e.message, 'err') }
}

/* ---------- 刮削预览 + 字段锁 ----------
   刮削不再只能「点了等结果」：先抓一遍但不写库，把每个字段当前值 / 新值 / 来源
   列出来，用户逐项决定应用还是保留。确认过没问题的字段可以锁定，之后的单部、
   批量、强制刮削都不会再覆盖它。 */
const previewOpen = ref(false)
const previewLoading = ref(false)
const previewApplying = ref(false)
const previewData = ref(null)
const previewDecisions = reactive({})
const previewLocks = reactive({})
const PREVIEW_LABEL_KEYS = {
  title: 'detail.pfTitle', original_title: 'detail.pfOriginalTitle',
  plot: 'detail.pfPlot', release_date: 'detail.pfRelease', director: 'detail.pfDirector',
  runtime: 'detail.pfRuntime', rating: 'detail.pfRating', studio: 'detail.pfStudio',
  publisher: 'detail.pfPublisher', series: 'detail.pfSeries', actresses: 'detail.pfActresses',
  genres: 'detail.pfGenres', tags: 'detail.pfTags', cover: 'detail.pfCover',
  fanart: 'detail.pfFanart',
}
function previewFieldLabel(f) {
  return t(PREVIEW_LABEL_KEYS[f.field] || 'detail.pfUnknown')
}
function previewValueText(v, kind) {
  if (kind === 'list') return (Array.isArray(v) ? v : []).join('、')
  return v === '' || v == null ? '—' : String(v)
}
function resetPreview() {
  Object.keys(previewDecisions).forEach((k) => delete previewDecisions[k])
  Object.keys(previewLocks).forEach((k) => delete previewLocks[k])
  previewData.value = null
}

async function openScrapePreview() {
  previewOpen.value = true
  previewLoading.value = true
  resetPreview()
  try {
    const r = await scrapePreview(id.value)
    previewData.value = r
    if (!r.ok) return
    for (const f of r.fields || []) {
      // 只有「确实会变」的字段默认勾选；已有封面默认保留，避免因为源图更糊被误换
      previewDecisions[f.field] = f.changed && !f.locked
        && !(f.kind === 'image' && f.current)
      previewLocks[f.field] = !!f.locked
    }
  } catch (e) {
    toast(e.message, 'err')
    previewOpen.value = false
  } finally {
    previewLoading.value = false
  }
}

async function applyScrapePreview() {
  if (!previewData.value || previewApplying.value) return
  previewApplying.value = true
  try {
    const fields = {}
    const locks = {}
    for (const f of previewData.value.fields || []) {
      fields[f.field] = previewDecisions[f.field] ? 'apply' : 'keep'
      if (!!f.locked !== !!previewLocks[f.field]) locks[f.field] = !!previewLocks[f.field]
    }
    const r = await scrapeApply(id.value, {
      token: previewData.value.token, fields, locks,
    })
    previewOpen.value = false
    await reloadMeta()
    toast(t('detail.previewApplied', { n: (r.changed || []).length }), 'ok')
    window.dispatchEvent(new CustomEvent('avm-reload-view'))
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    previewApplying.value = false
  }
}

/** 轻量刷新：只重新拉本片数据并合并，不重置标签页 / 不中断播放 / 不清预览图。
 *
 *  刮削结束后由任务状态驱动。这里不能用 load()：它会把 tab 打回预览页、把 playing
 *  置 false，用户正看着片或停在字幕 / 剧照标签上时，观感就是「页面被重置了」。
 */
async function reloadMeta(bustImage = true) {
  if (!id.value) return
  try {
    const m = await getMovie(id.value)
    if (!m) return
    let tags = m.tags
    if (typeof tags === 'string') tags = tags ? tags.split(',').map((s) => s.trim()).filter(Boolean) : []
    else if (!Array.isArray(tags)) tags = []
    m.tags = tags
    mv.value = m
    ws.syncMovie(m)
    if (bustImage) {
      bust.value = Date.now()    // 换封面后强制重新取图
      loadAd()                   // 广告检测结果可能也变了
    }
  } catch (e) { /* 静默：元数据刷新失败不该打断当前页面 */ }
}

// 刮削任务结束后自动刷新详情（任务中心轮询在结束时把 running 置 false）
watch(
  () => state.task.scrape.running,
  (running, was) => {
    if (was && !running && id.value) reloadMeta()
  },
)

async function doNfo() {
  try {
    const r = await exportNfo(id.value)
    // 导出可能只写了一半（例如目录里已有 NFO 被跳过、只复制了封面），
    // 所以用 skipped/message 把「为什么没写全」直接告诉用户。
    if (r.ok) toast(t('detail.nfoExported', { path: r.nfo || r.path || 'NFO' }), 'ok')
    else toast(r.message || t('detail.nfoExportSkipped'), 'err')
  } catch (e) { toast(e.message, 'err') }
}

// mode: 'db' 仅移出库（保留文件） / 'trash' 删除到系统回收站（可恢复） / 'permanent' 永久删除
async function doDelete(mode) {
  const isTrash = mode === 'trash'
  const isPermanent = mode === 'permanent'
  const path = mainFile.value?.path || ''
  const ok = await confirmDialog(
    isPermanent ? t('detail.delWithFile') : isTrash ? t('detail.delToTrash') : t('detail.delFromDb'),
    isPermanent
      ? t('detail.delWithFileDesc', { path })
      : isTrash
        ? t('detail.delToTrashDesc', { path })
        : t('detail.delFromDbDesc'),
    { danger: true, okText: isPermanent ? t('detail.permanent') : isTrash ? t('detail.delToTrash') : t('detail.remove') },
  )
  if (!ok) return
  try {
    const r = await deleteMovie(id.value, isPermanent, isTrash)
    const failed = (r && r.failed_files) || []
    // 删库行的同时会清掉这部片独占的封面 / 预览 / 字幕 / 证据图，顺手报一下回收量
    const freed = (r && r.assets && r.assets.bytes) || 0
    const msg = freed ? t('detail.deletedWithAssets', { s: fmtSize(freed) }) : t('detail.deleted')
    toast(msg, failed.length ? 'warn' : 'ok')
    close()
    window.dispatchEvent(new CustomEvent('avm-refresh'))
  } catch (e) { toast(e.message, 'err') }
}

/* ---------- 预览图 ---------- */
async function loadPreviews(generate = false) {
  pvLoading.value = true
  try {
    const r = await getPreviews(id.value, generate)
    previews.value = (r && r.urls) ? r.urls.map((u) => '/api' + u) : []
    if (generate && !previews.value.length) {
      const msg = r.error || t('detail.genFailed')
      // ffmpeg 缺失是可行动的错：toast 带「去安装」，一步跳到扩展组件页
      const install = extSt.ffmpeg ? null : { label: t('detail.goInstall'), run: () => openExtInstall('ffmpeg') }
      toast(msg, 'err', install ? 0 : 3000, install)
    }
  } catch (e) { toast(e.message, 'err') } finally { pvLoading.value = false }
}

/* ---------- 相似推荐 ---------- */
async function loadSimilar() {
  try {
    const r = await getSimilar(id.value, 12)
    similar.value = (r && (r.items || r.movies)) || (Array.isArray(r) ? r : [])
  } catch (e) { similar.value = [] }
}

/* ---------- 编辑 ---------- */
function startEdit() {
  // 标签只带人工添加的那些：刮削 / 文件名推导 / AI 标签由各自流程维护，
  // 跟着本表单提交会被当成「人工」而永久保留，等于悄悄改了来源。
  const tagItems = mv.value.tag_items || []
  const manualTags = tagItems
    .filter((tag) => {
      const base = String(tag.origin || '').split(':')[0]
      return base === 'manual' || tag.kind === 'custom'
    })
    .map((tag) => tag.name)
  draft.value = {
    title: mv.value.title || '',
    code: mv.value.code || '',
    release_date: fmtDate(mv.value.release_date),
    runtime: mv.value.runtime || '',
    director: mv.value.director || '',
    studio: mv.value.studio || '',
    publisher: mv.value.publisher || '',
    series: mv.value.series || '',
    actresses: (mv.value.actresses || []).join(', '),
    genres: (mv.value.genres || []).join(', '),
    // 没有 tag_items 的旧服务只能退回全量标签；有明细时不再把刮削标签带进来
    tags: (tagItems.length ? manualTags : curTags()).join(', '),
    plot: mv.value.plot || '',
    note: mv.value.note || '',
  }
  editing.value = true
}

function splitList(value) {
  return String(value || '')
    .split(/[,，、;；\n]/)
    .map((s) => s.trim())
    .filter(Boolean)
}

async function saveEdit() {
  try {
    const patch = { ...draft.value }
    if (patch.runtime !== '') patch.runtime = Number(patch.runtime) || 0
    patch.actresses = splitList(patch.actresses)
    patch.genres = splitList(patch.genres)
    patch.tags = splitList(patch.tags)
    await updateMovie(id.value, patch)
    toast(t('detail.saved'), 'ok')
    editing.value = false
    await load()
    window.dispatchEvent(new CustomEvent('avm-refresh'))
  } catch (e) { toast(e.message, 'err') }
}

/* ---------- 自定义标签（轻量增删，支持选择已有标签 / 创建新标签） ---------- */
const newTag = ref('')
const tagBusy = ref(false)
const allTags = ref([])            // 全库已有标签，用于输入建议
const showTagSuggest = ref(false)
function curTags() {
  const t = mv.value && mv.value.tags
  if (Array.isArray(t)) return t
  if (typeof t === 'string' && t) return t.split(',').map((s) => s.trim()).filter(Boolean)
  return []
}
/** 后端返回的影片详情里 tags 可能是字符串；统一成数组，避免模板里 .length 报错 */
function normalizeMovieTags(m) {
  if (!m) return null
  let tags = m.tags
  if (typeof tags === 'string') tags = tags ? tags.split(',').map((s) => s.trim()).filter(Boolean) : []
  else if (!Array.isArray(tags)) tags = []
  m.tags = tags
  return m
}
/* ---------- 标签来源与外观 ----------
   每个标签都带来源（刮削 / 我的 / 文件名推测 / AI）。文件名推导必须显式标「推测」，
   不能和刮削元数据混为一谈；分类 kind 由后端给出，缺失时按来源兜底。 */
const TAG_ORIGIN_KIND = { manual: 'custom', scraper: 'meta', filename: 'derived', ai: 'ai' }
const TAG_ORIGIN_LABEL_KEY = {
  manual: 'detail.tagSourceManual', scraper: 'detail.tagSourceScraper',
  filename: 'detail.tagSourceFilename', ai: 'detail.tagSourceAi',
}
function tagKindOf(tag) {
  if (!tag) return ''
  const base = String(tag.origin || '').split(':')[0]
  return tag.kind || TAG_ORIGIN_KIND[base] || ''
}
/** 标签库里的条目没有 origin，只有 source；手动选标签时按它排除刮削元数据 */
function tagDictKind(tag) {
  if (!tag) return ''
  if (tag.kind) return tag.kind
  if (tag.source === 'scraper') return 'meta'
  if (tag.source === 'ai') return 'ai'
  return ''
}
const tagItems = computed(() => {
  const items = mv.value && mv.value.tag_items
  if (Array.isArray(items) && items.length) return items
  // 兼容没有 tag_items 的旧数据 / 旧服务：退化成纯名称列表
  return curTags().map((name) => ({
    id: 0, name, kind: '', origin: '', origins: [], confidence: 0,
    evidence: '', locked: 0, suppressed: 0,
  }))
})
const hasDerivedTag = computed(() => tagItems.value.some((tag) => tagKindOf(tag) === 'derived'))
const hasTopicTag = computed(() => tagItems.value.some((tag) => tagKindOf(tag) === 'topic'))
function tagOriginLabel(origin) {
  const base = String(origin || '').split(':')[0]
  return t(TAG_ORIGIN_LABEL_KEY[base] || 'detail.tagSourceUnknown')
}
function tagTip(tag) {
  const kind = tagKindOf(tag)
  const src = kind === 'topic' ? t('detail.tagSourceTopic') : tagOriginLabel(tag.origin)
  const parts = [t('detail.tagTipSource', { src })]
  if (kind === 'derived' && tag.confidence) {
    parts.push(t('detail.tagTipConfidence', { n: tag.confidence }))
  }
  if (tag.evidence) parts.push(t('detail.tagTipEvidence', { e: tag.evidence }))
  if (tag.description) parts.push(tag.description)
  if (tag.locked) parts.push(t('detail.tagTipLocked'))
  return parts.join(' · ')
}
function tagStyle(tag) {
  const style = {}
  if (tag.color) {
    style.background = tag.color
    style.borderColor = tag.color
    style.color = tag.text_color || '#fff'
  }
  return style
}
const tagMenuId = ref(0)
function toggleTagMenu(tag) {
  tagMenuId.value = tagMenuId.value === tag.id ? 0 : tag.id
}
async function toggleTagLock(tag) {
  try {
    const r = await setMovieTagState(id.value, tag.id, { locked: !tag.locked })
    tag.locked = r.locked
    tagMenuId.value = 0
    toast(r.locked ? t('detail.tagLockedToast') : t('detail.tagUnlockedToast'), 'ok')
  } catch (e) { toast(e.message, 'err') }
}
async function ignoreTag(tag) {
  if (!(await confirmDialog(t('detail.tagIgnoreTitle'), t('detail.tagIgnoreDesc', { name: tag.name }), { danger: false }))) return
  try {
    await setMovieTagState(id.value, tag.id, { suppressed: true })
    tagMenuId.value = 0
    mv.value = {
      ...mv.value,
      tags: curTags().filter((n) => n !== tag.name),
      tag_items: tagItems.value.filter((x) => x.id !== tag.id),
    }
    toast(t('detail.tagIgnored', { name: tag.name }), 'ok')
    window.dispatchEvent(new CustomEvent('avm-refresh'))
  } catch (e) { toast(e.message, 'err') }
}
function onDocClick(e) {
  if (tagMenuId.value && !(e.target.closest && e.target.closest('.tag-menu, .tag-more'))) {
    tagMenuId.value = 0
  }
}
async function ensureTags() {
  if (!allTags.value.length) {
    try { allTags.value = await listTags() } catch (e) { /* 忽略 */ }
  }
}
const tagSuggest = computed(() => {
  const q = newTag.value.trim().toLowerCase()
  const picked = new Set(curTags())
  return allTags.value
    .filter((t) => !picked.has(t.name))
    // 手动选标签只给「我的 + AI + 未分类」：刮削、标题话题、文件名推测由各自流程维护。
    // 未分类必须保留：老版本升级上来的自定义标签还没有 kind，不能从候选里消失。
    .filter((t) => !t.hidden)
    .filter((t) => ['custom', 'ai', ''].includes(tagDictKind(t)))
    .filter((t) => !q || t.name.toLowerCase().includes(q))
    .slice(0, 8)
})
async function addTag() {
  const name = newTag.value.trim()
  if (!name || tagBusy.value) return
  if (curTags().includes(name)) { newTag.value = ''; showTagSuggest.value = false; return }
  tagBusy.value = true
  try {
    const next = [...curTags(), name]
    const r = await updateMovie(id.value, { tags: next })
    mv.value = normalizeMovieTags(r) || { ...mv.value, tags: next }
    if (!allTags.value.some((t) => t.name === name)) allTags.value.push({ name, count: 1 })
    newTag.value = ''
    showTagSuggest.value = false
    window.dispatchEvent(new CustomEvent('avm-refresh'))
  } catch (e) { toast(e.message, 'err') }
  finally { tagBusy.value = false }
}
function pickTag(name) {
  if (curTags().includes(name)) return
  newTag.value = name
  addTag()
}
async function removeTag(name) {
  if (tagBusy.value) return
  tagBusy.value = true
  try {
    const next = curTags().filter((t) => t !== name)
    const r = await updateMovie(id.value, { tags: next })
    mv.value = normalizeMovieTags(r) || { ...mv.value, tags: next }
    window.dispatchEvent(new CustomEvent('avm-refresh'))
  } catch (e) { toast(e.message, 'err') }
  finally { tagBusy.value = false }
}

/* ---------- AI 建议标签：待定区（tags_ai 列），不进标签库 ----------
   转正走专用端点：新标签以 source='ai' 入库（后期可在标签管理器批量清理），
   已有标签只加关联不动来源；待定区由端点同步清理 */
const aiTags = computed(() => (Array.isArray(mv.value?.tags_ai) ? mv.value.tags_ai : []))
async function saveAiTags(list) {
  const r = await updateMovie(id.value, { tags_ai: list })
  mv.value = { ...mv.value, tags_ai: (r && r.tags_ai) || list }
}
async function promoteAiTags(names) {
  if (tagBusy.value || !names.length) return
  tagBusy.value = true
  try {
    const r = await aiPromoteTags(id.value, names)
    if (r.movie) mv.value = { ...mv.value, ...r.movie }
    window.dispatchEvent(new CustomEvent('avm-refresh'))
  } catch (e) { toast(e.message, 'err') }
  finally { tagBusy.value = false }
}
function promoteAiTag(name) { return promoteAiTags([name]) }
function promoteAllAiTags() { return promoteAiTags([...aiTags.value]) }
async function dropAiTag(name) {
  try { await saveAiTags(aiTags.value.filter((x) => x !== name)) } catch (e) { toast(e.message, 'err') }
}
async function clearAiTags() {
  try { await saveAiTags([]) } catch (e) { toast(e.message, 'err') }
}

/* ---------- 全局标签管理：逻辑在 TagManager.vue，这里只管开关与刷新 ---------- */
const showTagMgr = ref(false)
function openTagMgr() { showTagMgr.value = true }
async function onTagsChanged() {
  allTags.value = []                 // 分类/颜色可能变了，下次输入时重新拉取
  await reloadMeta(false)
  window.dispatchEvent(new CustomEvent('avm-refresh'))
}
const suggestIdx = ref(-1)
function onTagBlur() { setTimeout(() => { showTagSuggest.value = false; suggestIdx.value = -1 }, 150) }
function moveSuggest(dir) {
  const n = tagSuggest.value.length
  if (!n) return
  // -1 表示停留在输入框文本；0..n-1 表示选中某建议
  let i = suggestIdx.value + dir
  if (i < -1) i = n - 1
  if (i > n - 1) i = -1
  suggestIdx.value = i
  if (i >= 0) newTag.value = tagSuggest.value[i].name
}
const fileInput = ref(null)
async function onUpload(e) {
  const f = e.target.files && e.target.files[0]
  if (!f) return
  try {
    await uploadCover(id.value, f)
    toast(t('detail.coverUpdated'), 'ok')
    bust.value = Date.now()
  } catch (err) { toast(err.message, 'err') }
  e.target.value = ''
}
const coverSrc = computed(() => `${coverUrl(id.value)}&t=${bust.value}`)
// 卡片位是 2:3：用竖版海报填满（横版原图会被居中裁切），灯箱仍给完整原图
// 详情页顶部大图：有背景大图用 fanart（更宽、更干净），否则用完整横版封面
const heroSrc = computed(() => (mv.value && mv.value.fanart
  ? `${fanartUrl(id.value)}&t=${bust.value}`
  : coverSrc.value))

async function removeCover() {
  if (!(await confirmDialog(t('detail.clearCoverTitle'), t('detail.clearCoverDesc'), { danger: true }))) return
  try { await clearCover(id.value); bust.value = Date.now(); toast(t('detail.cleared'), 'ok') }
  catch (e) { toast(e.message, 'err') }
}

// 从视频抽一帧作为封面（临时占位，刮削到正式海报时会被覆盖）
const extracting = ref(false)
const isVideoCover = computed(() => mv.value && mv.value.cover_source === 'video')
async function extractFromVideo() {
  extracting.value = true
  try {
    await extractCover(id.value)
    bust.value = Date.now()
    toast(t('detail.coverExtracted'), 'ok')
  } catch (e) {
    // 同预览：ffmpeg 缺失时给「去安装」入口
    const install = (!extSt.ffmpeg && /ffmpeg/i.test(e.message || ''))
      ? { label: t('detail.goInstall'), run: () => openExtInstall('ffmpeg') } : null
    toast(e.message, 'err', install ? 0 : 3000, install)
  }
  finally { extracting.value = false }
}

/* ---------- 跳转筛选 ---------- */
function filterBy(key, value) {
  state.returnFromFilter = { id: id.value, title: (mv.value && (mv.value.title || mv.value.code)) || '' }
  if (key === 'actress' || key === 'genre') {
    state[key] = [value]
    state.actress = key === 'actress' ? [value] : []
    state.genre = key === 'genre' ? [value] : []
  } else {
    state.actress = []; state.genre = []
    state[key] = value
  }
  state.q = ''
  state.page = 1
  state.view = 'gallery'
  close()
}

/** 在影片详情页内以弹框形式打开女优介绍，不切换视图、不关闭当前详情。 */
const actressModal = ref('')
function openActress(name) {
  actressModal.value = name
}

/* ---------- 女优悬停预览（鼠标移到名字上显示基本信息浮层） ---------- */
const hoverActress = ref('')      // 当前 hover 的女优名
const hoverInfo = ref(null)       // 该女优的基本信息
const hoverLoading = ref(false)
const hoverShow = ref(false)
const hoverPos = ref({ x: 0, y: 0 })
const hoverDir = ref('down')      // down=chip 下方展开；up=上方展开
let hoverTimer = null
let hoverReq = 0                  // 防止快速切换时旧请求覆盖新结果

async function actressHoverStart(name, ev) {
  const rect = ev && ev.currentTarget && ev.currentTarget.getBoundingClientRect()
  if (rect) {
    // 下方空间足够则向下展开，否则向上翻转，避免溢出视口
    const vh = window.innerHeight || document.documentElement.clientHeight
    const down = rect.bottom + 8 + 320 <= vh
    hoverDir.value = down ? 'down' : 'up'
    hoverPos.value = down
      ? { x: rect.left, y: rect.bottom + 8 }
      : { x: rect.left, y: rect.top - 8 }
  }
  hoverActress.value = name
  hoverShow.value = false
  hoverInfo.value = null
  // 小延迟，避免快速扫过就弹
  clearTimeout(hoverTimer)
  hoverTimer = setTimeout(async () => {
    if (hoverActress.value !== name) return
    hoverShow.value = true
    hoverLoading.value = true
    const reqId = ++hoverReq
    try {
      const r = await getActress(name, 1, 1)
      if (reqId === hoverReq && hoverActress.value === name) {
        hoverInfo.value = (r && r.info) || null
      }
    } catch (e) {
      if (reqId === hoverReq) hoverInfo.value = null
    } finally {
      if (reqId === hoverReq) hoverLoading.value = false
    }
  }, 200)
}
let hoverCloseTimer = null
// 鼠标移出 chip / 浮层时：延迟一小段再关闭，给鼠标留出从 chip 滑到浮层的时间
function scheduleHoverEnd() {
  clearTimeout(hoverTimer)
  clearTimeout(hoverCloseTimer)
  hoverCloseTimer = setTimeout(() => {
    hoverActress.value = ''
    hoverShow.value = false
    hoverInfo.value = null
  }, 200)
}
// 鼠标进入浮层：取消关闭，允许在浮层内滚动/阅读
function cancelHoverEnd() {
  clearTimeout(hoverCloseTimer)
}
// 立即关闭（供切换 chip 等场景）
function actressHoverEnd() {
  clearTimeout(hoverTimer)
  clearTimeout(hoverCloseTimer)
  hoverActress.value = ''
  hoverShow.value = false
  hoverInfo.value = null
}
const hoverAvatar = computed(() => {
  const i = hoverInfo.value
  if (!i) return ''
  if (i.avatar) return avatarUrl(i.avatar)
  return i.sample_id ? coverThumbUrl(i.sample_id, 240) : ''
})
const hoverMeasure = computed(() => {
  const i = hoverInfo.value
  if (!i) return ''
  return [i.bust, i.waist, i.hip].filter(Boolean).join(' / ')
})
const hoverAge = computed(() => {
  const b = hoverInfo.value && hoverInfo.value.birthday
  if (!b) return null
  const y = Number(String(b).slice(0, 4))
  return y ? Math.max(0, new Date().getFullYear() - y) : null
})

/* ---------- 跳转筛选（按自定义标签） ---------- */
function filterByTag(tag) {
  state.returnFromFilter = { id: id.value, title: (mv.value && (mv.value.title || mv.value.code)) || '' }
  state.actress = []
  state.genre = []
  state.studio = ''
  state.series = ''
  state.tag = [tag]
  state.q = ''
  state.page = 1
  state.view = 'gallery'
  close()
}

/* ---------- 生命周期 ---------- */
// immediate：深链 #/movie/<id> 在组件挂载时 id 已有值，靠 watch 触发不到
watch(id, async (v) => {
  if (v) {
    bust.value = Date.now()
    await load()
    if (pendingAutoplay.value) {
      pendingAutoplay.value = false
      playing.value = true
    }
  }
}, { immediate: true })
watch(tab, (t) => {
  if (t === 'preview' && !previews.value.length) loadPreviews(false)
  if (t === 'sources') { stopSourcePoll(); loadSources() }
  else stopSourcePoll()
})
/* 首次打开详情页时 tab 本来就是 preview，watch 不会触发 → 这里显式补一次加载 */

function onKey(e) {
  if (!open.value) return
  const tag = ((e.target && e.target.tagName) || '').toLowerCase()
  const typing = tag === 'input' || tag === 'textarea' || tag === 'select'
    || !!(e.target && e.target.isContentEditable)
  // 通用关闭键：Esc / Backspace / Alt+←（输入框内不拦截，避免误删内容）
  const backKey = !typing && !e.ctrlKey && !e.metaKey
    && (e.key === 'Backspace' || (e.altKey && e.key === 'ArrowLeft'))
  if (e.key === 'Escape' || backKey) {
    if (actressModal.value) { actressModal.value = ''; return }
    if (sitesMoreOpen.value) { sitesMoreOpen.value = false; return }
    if (lightboxSrc.value) { closeLightbox(); return }
    if (backKey) e.preventDefault()
    close()
    return
  }
  // 放大查看时用方向键翻页（只在图层打开时生效，避免干扰播放器快捷键）
  if (lightboxSrc.value && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
    e.preventDefault()
    stepLightbox(e.key === 'ArrowLeft' ? -1 : 1)
  }
}
onMounted(() => {
  window.addEventListener('keydown', onKey)
  window.addEventListener('click', onDocClick)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKey)
  window.removeEventListener('click', onDocClick)
  clearTimeout(rebuildTimer)
  stopSourcePoll()
})
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="drawer-mask" :class="{ 'over-player': overPlayer }" @click="close"></div>
    <aside class="drawer" :class="{ open, 'over-player': overPlayer }">
      <template v-if="mv">
        <!-- 头部 -->
        <header class="drawer-head">
          <span v-if="mv.display_code || mv.code" class="badge code primary">{{ mv.display_code || mv.code }}</span>
          <b class="dh-title ellipsis">{{ mv.title || $t('detail.untitled') }}</b>
          <div class="spacer"></div>
          <!-- 布局即时切换：不用去设置页，点了立刻看效果 -->
          <div class="dd-layout-switch" :data-tip="$t('settings.detailLayoutHint')">
            <button v-for="l in LAYOUTS" :key="l" class="ll"
                    :class="{ on: (state.detailLayout || 'compact') === l }"
                    :title="$t('settings.detailLayout' + l[0].toUpperCase() + l.slice(1))"
                    @click.stop="state.detailLayout = l">
              <span class="ico">{{ LAYOUT_ICONS[l] }}</span>
            </button>
          </div>
          <button class="btn ghost icon" :class="{ 'ai-entry-on': ai.ready }"
                  :data-tip="$t('ai.title')" @click="openAi">✨</button>
          <button v-if="localFiles.length" class="btn ghost icon" @click="copyText(mainFile?.path || '')" :data-tip="$t('detail.copyPath')">⧉</button>
          <button class="btn ghost icon" @click="close" :data-tip="$t('detail.closeEsc')">✕</button>
        </header>

        <div class="drawer-body">
          <!-- 「站点·更多」展开时，透明遮罩负责点空白处关闭（不压暗整页） -->
          <div v-if="sitesMoreOpen" class="sites-shade" @click="sitesMoreOpen = false"></div>
          <!-- 左侧主内容 -->
          <div class="dd-content">
            <!-- 播放器 -->
            <VideoPlayer
              v-if="playing"
              ref="playerEl"
              :movie-id="mv.id"
              :start-at="playStartAt"
              @progress="(p) => { if (mv.progress) mv.progress.position = p.position }"
            />

            <!-- 主区 -->
            <div class="dd-top" :class="'layout-' + (state.detailLayout || 'compact')">
              <div class="dd-media">
                <div class="dd-hero">
                  <img :src="heroSrc" alt="" @error="coverFallback" @click="openLightbox([coverSrc], 0)" />
                  <div v-if="progressPct > 0" class="cw-bar"><i :style="{ width: progressPct + '%' }"></i></div>
                  <span v-if="isVideoCover" class="cover-src-badge" :title="$t('detail.videoCoverTip')">{{ $t('detail.videoCover') }}</span>
                  <!-- 沉浸布局：标题/番号/时长/评分压在图上，首屏就能看到关键信息 -->
                  <div v-if="state.detailLayout === 'hero'" class="dd-hero-info">
                    <div class="dhi-title">{{ mv.title || mv.code }}</div>
                    <div v-if="titleTr" class="dhi-tr" :title="titleTr">
                      <span class="dhi-tr-tag">{{ $t('detail.metaTranslatedTag') }}</span>{{ titleTr }}
                    </div>
                    <div class="dhi-meta">
                      <span v-if="mv.code" class="dhi-chip">{{ mv.code }}</span>
                      <span v-if="mv.runtime">{{ mv.runtime }} {{ $t('detail.minute') }}</span>
                      <span v-if="mv.rating">★ {{ mv.rating }}</span>
                      <span v-if="mv.release_date">{{ fmtDate(mv.release_date) }}</span>
                    </div>
                  </div>
                </div>
                <div class="cov-acts">
                  <button class="btn tiny" @click="fileInput.click()">{{ $t('detail.changeCover') }}</button>
                  <button class="btn tiny" :disabled="extracting" @click="extractFromVideo">{{ $t('detail.extractCover') }}</button>
                  <button class="btn tiny ghost" @click="removeCover">{{ $t('detail.clearCover') }}</button>
                  <input ref="fileInput" type="file" accept="image/*" hidden @change="onUpload" />
                </div>
              </div>

              <div class="dd-main">
                <!-- 右栏标题：与非沉浸布局配合，避免右栏只剩按钮、下方留出大片空位 -->
                <div v-if="state.detailLayout !== 'hero'" class="dd-head">
                  <h2 class="dd-name" :title="mv.title">{{ mv.title || mv.code || $t('detail.untitled') }}</h2>
                  <div v-if="titleTr" class="dd-tr-title" :title="titleTr">
                    <span class="badge">{{ $t('detail.metaTranslatedTag') }}</span>
                    <span class="dd-tr-text">{{ titleTr }}</span>
                  </div>
                  <div class="dd-sub">
                    <span v-if="mv.code" class="dd-code">{{ mv.display_code || mv.code }}</span>
                    <span v-if="mv.runtime">{{ mv.runtime }} {{ $t('detail.minute') }}</span>
                    <span v-if="mv.rating">★ {{ mv.rating }}</span>
                    <span v-if="mv.actresses && mv.actresses.length" class="dd-acts-names">
                      {{ mv.actresses.slice(0, 3).join(' / ') }}
                    </span>
                  </div>
                </div>
                <!-- 元数据翻译：放在标题旁一级可见，不用滚到下方「简介」标签 -->
                <div v-if="mv.title || mv.plot" class="hstack wrap meta-tr-top">
                  <button class="btn tiny ghost" :disabled="metaTr.busy"
                          :title="$t('detail.metaTranslateTip')" @click="runMetaTranslate(hasMetaTr)">
                    🌐 {{ metaTr.busy ? $t('ai.working') : (hasMetaTr ? $t('detail.metaRetranslate') : $t('detail.metaTranslate')) }}
                  </button>
                  <span v-if="!ai.ready" class="hint">{{ $t('detail.metaNeedAi') }}</span>
                </div>
                <!-- 主操作：按「播放 / 标记 / 站点 / 维护」四组平铺，全部一级可见，不藏菜单 -->
                <div class="dd-actions">
                  <div class="dd-g">
                    <span class="dd-g-lbl">{{ $t('detail.grpPlay') }}</span>
                    <div class="dd-btns flow">
                    <a v-if="primaryNeedsSite && primaryOpenUrl" class="btn primary"
                       :href="primaryOpenUrl" target="_blank" rel="noopener noreferrer">↗ {{ $t('detail.backToSource') }}</a>
                    <button
                      class="btn"
                      :class="{ primary: !primaryNeedsSite }"
                      :disabled="!hasPlayable"
                      :title="hasPlayable ? '' : $t('detail.noSource')"
                      @click="playing = !playing"
                    >
                      {{ playing ? $t('detail.collapsePlayer') : (progressPct > 0 ? $t('detail.continue', { p: progressPct }) : $t('detail.onlinePlay')) }}
                    </button>
                    <button v-if="canExternal" class="btn" :disabled="!hasPlayable" @click="play">↗ {{ $t('player.external') }}</button>
                    <button class="btn icon" :class="{ active: !!castTo }" :disabled="!hasPlayable"
                            :title="castTo ? castTo : $t('detail.cast')" :aria-label="$t('detail.cast')" @click="openCast"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7h18v13H3zM8 3l4 4 4-4"/></svg></button>
                    <button v-if="castTo" class="btn ghost" @click="stopCast">{{ $t('detail.castStop') }}</button>
                    </div>
                  </div>

                  <div class="dd-g">
                    <span class="dd-g-lbl">{{ $t('detail.grpMark') }}</span>
                    <div class="dd-btns icons">
                    <!-- 抽屉内容区是滚动容器，data-tip 的浮层会被裁掉；这里用原生 title 保证一定看得到 -->
                    <button class="btn icon" :class="{ active: mv.favorite }" @click="flip('favorite')"
                            :title="$t('flag.favorite')" :aria-label="$t('flag.favorite')" :aria-pressed="!!mv.favorite"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z" :fill="mv.favorite ? 'currentColor' : 'none'"/></svg></button>
                    <button class="btn icon" :class="{ active: mv.watchlist }" @click="flip('watchlist')"
                            :title="$t('flag.watchlist')" :aria-label="$t('flag.watchlist')" :aria-pressed="!!mv.watchlist"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg></button>
                    <!-- 用 SVG 圆点而不是 ●/○：字符字形在字体里偏心，选中态看起来不居中 -->
                    <button class="btn icon" :class="{ active: mv.watched }" @click="flip('watched')"
                            :title="$t('flag.watched')" :aria-label="$t('flag.watched')" :aria-pressed="!!mv.watched"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="7.5" :fill="mv.watched ? 'currentColor' : 'none'"/></svg></button>
                    <AddToCollectionBtn :movie-id="id" variant="detail" />
                    <button v-if="canReveal" class="btn icon" @click="openFolder" :title="$t('detail.revealFolder')" :aria-label="$t('detail.revealFolder')"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg></button>
                    </div>
                  </div>

                  <div v-if="sites.length" class="dd-g">
                    <span class="dd-g-lbl">{{ $t('detail.grpSites') }}</span>
                    <div class="dd-btns chips">
                    <!-- 前 3 个平铺，其余进「更多」：站点行只占一行 -->
                    <button v-for="s in topSites" :key="s.id" class="btn site-flat"
                            :title="renderSiteUrl(s, (mv && mv.code) || '')" @click="openSite(s)">
                      <span class="i"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.1 0l2-2A5 5 0 0 0 12 4l-1.5 1.5M14 11a5 5 0 0 0-7.1 0l-2 2A5 5 0 0 0 12 20l1.5-1.5"/></svg></span> {{ s.name || s.url }}
                    </button>
                    <div v-if="moreSites.length" class="dd-sites-more" :class="{ open: sitesMoreOpen }">
                      <button class="btn site-flat" :aria-expanded="sitesMoreOpen"
                              @click.stop="sitesMoreOpen = !sitesMoreOpen">
                        {{ $t('detail.openSitesMore', { n: moreSites.length }) }} <span class="caret">▾</span>
                      </button>
                      <div class="sites-pop">
                        <div class="sites-pop-tip">{{ $t('detail.openSitesTip') }}</div>
                        <button v-for="s in moreSites" :key="s.id" class="sites-pop-item"
                                :title="renderSiteUrl(s, (mv && mv.code) || '')" @click="openSite(s)">
                          <span class="i">↗</span> {{ s.name || s.url }}
                          <span class="site-kind" :class="{ watch: s.kind === 'watch' }">
                            {{ s.kind === 'watch' ? $t('settings.sitesKindWatch') : $t('settings.sitesKindMeta') }}
                          </span>
                        </button>
                      </div>
                    </div>
                    </div>
                  </div>

                  <div class="dd-g">
                    <span class="dd-g-lbl">{{ $t('detail.grpMaint') }}</span>
                    <div class="dd-btns flow maint">
                    <!-- 刮削：只补空字段；强制刮削：覆盖字段并强制换封面（含低清图）。
                         封面相关操作（换图 / 抽帧 / 清除）统一放在封面下方 cov-acts，这里不再重复放入口 -->
                    <button class="btn ghost" @click="doScrape(false)" :disabled="loading"
                            :title="$t('detail.scrapeTip')">⟳ {{ $t('detail.scrape') }}</button>
                    <button class="btn ghost" @click="doScrape(true)" :disabled="loading"
                            :title="$t('detail.forceScrapeTip')">⇊ {{ $t('detail.forceScrape') }}</button>
                    <button class="btn ghost" @click="openScrapePreview" :disabled="loading"
                            :title="$t('detail.scrapePreviewTip')">◍ {{ $t('detail.scrapePreview') }}</button>
                    <button class="btn ghost" @click="doNfo"
                            :title="$t('detail.exportNfoTip')">⤓ {{ $t('detail.exportNfo') }}</button>
                    </div>
                  </div>

                  <!-- 投屏：选同网段的 DLNA 设备；扫不到就手动填电视 IP -->
                  <div v-if="castOpen" class="cast-mask" @click.self="castOpen = false">
                    <div class="cast-box">
                      <div class="cast-head">
                        <b>{{ $t('detail.castTitle') }}</b>
                        <button class="btn tiny ghost" @click="castOpen = false">✕</button>
                      </div>
                      <p class="hint">{{ $t('detail.castHint') }}</p>
                      <div class="cast-list">
                        <p v-if="castBusy" class="hint">{{ $t('detail.castScanning') }}</p>
                        <template v-else-if="castDevices.length">
                          <button v-for="d in castDevices" :key="d.usn" class="cast-item" @click="doCast(d)">
                            <b>{{ d.name }}</b>
                            <span class="muted sm">{{ castSub(d) }}</span>
                          </button>
                        </template>
                        <p v-else class="hint">{{ $t('detail.castNone') }}</p>
                      </div>
                      <div class="cast-add">
                        <input v-model="castIp" class="inp" :placeholder="$t('detail.castIpPh')"
                               @keydown.enter.prevent="addCastDevice" />
                        <button class="btn tiny" :disabled="castBusy || !castIp.trim()" @click="addCastDevice">
                          {{ $t('detail.castAdd') }}
                        </button>
                      </div>
                    </div>
                  </div>

                  <!-- 刮削预览：抓取但不写库，逐字段选择应用 / 保留，并保存字段锁 -->
                  <div v-if="previewOpen" class="cast-mask" @click.self="previewOpen = false">
                    <div class="cast-box preview-box">
                      <div class="cast-head">
                        <b>{{ $t('detail.scrapePreview') }}</b>
                        <button class="btn tiny ghost" @click="previewOpen = false">✕</button>
                      </div>
                      <p class="hint">{{ $t('detail.scrapePreviewDesc') }}</p>

                      <div v-if="previewLoading" class="empty compact">
                        <span class="spinner"></span>
                        <div class="desc">{{ $t('detail.scrapePreviewLoading') }}</div>
                      </div>

                      <template v-else-if="previewData">
                        <div v-if="previewData.providers && previewData.providers.length" class="pv-srcs">
                          <span v-for="p in previewData.providers" :key="p.provider"
                                class="pv-src" :class="'k-' + p.status" :title="p.reason">
                            {{ p.provider }} · {{ p.status }}
                          </span>
                        </div>

                        <p v-if="!previewData.ok" class="hint err">
                          {{ previewData.reason || $t('detail.scrapePreviewMiss') }}
                        </p>

                        <template v-else>
                          <div class="pv-fields">
                            <div v-for="f in previewData.fields" :key="f.field" class="pv-field"
                                 :class="{ changed: f.changed, locked: previewLocks[f.field] }">
                              <div class="pv-field-head">
                                <b>{{ previewFieldLabel(f) }}</b>
                                <span class="pv-source">{{ f.source }}</span>
                                <span class="spacer"></span>
                                <button class="btn tiny ghost pv-lock" :class="{ on: previewLocks[f.field] }"
                                        :title="$t('detail.pfLockTip')"
                                        @click="previewLocks[f.field] = !previewLocks[f.field]">
                                  {{ previewLocks[f.field] ? $t('detail.pfLocked') : $t('detail.pfLock') }}
                                </button>
                              </div>
                              <div class="pv-vals">
                                <span class="pv-cur">
                                  {{ f.kind === 'image'
                                    ? (f.current ? $t('detail.pfHasImage') : $t('detail.pfNoImage'))
                                    : previewValueText(f.current, f.kind) }}
                                </span>
                                <span class="pv-arrow">→</span>
                                <span class="pv-new">
                                  {{ f.kind === 'image'
                                    ? (f.proposed ? $t('detail.pfNewImage') : '—')
                                    : previewValueText(f.proposed, f.kind) }}
                                </span>
                              </div>
                              <img v-if="f.kind === 'image' && f.proposed" class="pv-img"
                                   :src="f.proposed" alt="" loading="lazy" />
                              <label class="pv-apply">
                                <input type="checkbox" v-model="previewDecisions[f.field]"
                                       :disabled="previewLocks[f.field]" />
                                {{ $t('detail.pfApply') }}
                              </label>
                            </div>
                          </div>
                          <p class="hint">{{ $t('detail.pfLockHint') }}</p>
                          <div class="hstack">
                            <button class="btn primary" :disabled="previewApplying" @click="applyScrapePreview">
                              {{ previewApplying ? '…' : $t('detail.pfApplyBtn') }}
                            </button>
                            <button class="btn ghost" @click="previewOpen = false">{{ $t('common.cancel') }}</button>
                          </div>
                        </template>
                      </template>
                    </div>
                  </div>
                </div>
              </div>
              </div>

            <div class="dd-extra">

              <!-- 关键信息 -->
              <div class="dd-sec-t sec-head">
                <span>{{ $t('detail.secInfo') }}</span>
                <button class="btn tiny ghost" :disabled="subBusy" @click="openSubscribe">
                  {{ $t('detail.subscribeEntry') }}
                </button>
              </div>
              <dl class="dd-facts">
                <div v-if="mv.actresses && mv.actresses.length" class="dd-fact wide">
                  <dt>{{ $t('detail.fActress') }}</dt>
                  <dd class="chip-list actress-list">
                    <button v-for="a in mv.actresses" :key="a" class="chip actress-chip"
                            @click="openActress(a)"
                            @mouseenter="actressHoverStart(a, $event)"
                            @mouseleave="scheduleHoverEnd">{{ a }}</button>
                  </dd>
                </div>
                <div v-if="mv.genres && mv.genres.length" class="dd-fact wide">
                  <dt>{{ $t('detail.fGenre') }}</dt>
                  <dd class="chip-list">
                    <button v-for="g in mv.genres" :key="g" class="chip" @click="filterBy('genre', g)">{{ g }}</button>
                  </dd>
                </div>
                <div v-if="mv.studio" class="dd-fact">
                  <dt>{{ $t('detail.fStudio') }}</dt>
                  <dd><a @click="filterBy('studio', mv.studio)">{{ mv.studio }}</a></dd>
                </div>
                <div v-if="mv.series" class="dd-fact">
                  <dt>{{ $t('detail.fSeries') }}</dt>
                  <dd><a @click="filterBy('series', mv.series)">{{ mv.series }}</a></dd>
                </div>
                <div v-if="mv.director" class="dd-fact">
                  <dt>{{ $t('detail.fDirector') }}</dt>
                  <dd>{{ mv.director }}</dd>
                </div>
                <div v-if="mv.release_date" class="dd-fact">
                  <dt>{{ $t('detail.fRelease') }}</dt>
                  <dd>{{ fmtDate(mv.release_date) }}</dd>
                </div>
                <div v-if="mv.runtime" class="dd-fact">
                  <dt>{{ $t('detail.fRuntime') }}</dt>
                  <dd>{{ mv.runtime }} {{ $t('detail.minute') }}</dd>
                </div>
                <div v-if="mv.resolution" class="dd-fact">
                  <dt>{{ $t('detail.fResolution') }}</dt>
                  <dd>{{ mv.resolution }}</dd>
                </div>
                <div class="dd-fact">
                  <dt>{{ $t('detail.fSize') }}</dt>
                  <dd>{{ fmtSize(totalSize) }}<span v-if="localFiles.length > 1" class="dim"> · {{ $t('detail.filesCount', { n: localFiles.length }) }}</span></dd>
                </div>
                <div v-if="mainFile && mainFile.strm_url" class="dd-fact">
                  <dt>{{ $t('detail.fSource') }}</dt>
                  <dd class="mono dim"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3c2.5 2.5 3.5 5.5 3.5 9s-1 6.5-3.5 9c-2.5-2.5-3.5-5.5-3.5-9s1-6.5 3.5-9z"/></svg> {{ hostOf(mainFile.strm_url) }}</dd>
                </div>
                <div v-if="mv.added_at" class="dd-fact">
                  <dt>{{ $t('detail.fAdded') }}</dt>
                  <dd>{{ fmtAgo(mv.added_at) }}</dd>
                </div>
                <div class="dd-fact">
                  <dt>{{ $t('detail.fRating') }}</dt>
                  <dd class="dd-rating">
                    <span class="stars">
                      <span v-for="i in 5" :key="i" class="s" :class="{ on: i <= (mv.rating || 0) }"
                            @click="setRating(i)">★</span>
                    </span>
                    <span class="muted">{{ mv.rating ? mv.rating + ' ' + $t('detail.star') : $t('fmt.noRating') }}</span>
                    <span v-if="mv.play_count" class="dim">· {{ $t('detail.playCount', { n: mv.play_count }) }}</span>
                  </dd>
                </div>
                <div class="dd-fact wide">
                  <dt>{{ $t('detail.fFlags') }}</dt>
                  <dd class="chip-list dd-flags">
                    <span v-if="mv.subtitle" class="badge ok" :title="$t('flag.subtitleHint')">{{ $t('detail.subtitle') }}</span>
                    <span v-if="mv.embed_sub_zh" class="badge ok" :title="$t('flag.embedZhHint')">{{ $t('flag.embedZh') }}</span>
                    <span v-if="mv.uncensored" class="badge warn" :title="$t('flag.uncensoredHint')">{{ $t('detail.uncensored') }}</span>
                    <span v-if="quality" class="badge accent" :title="$t('flag.qualityHint')">{{ quality }}</span>
                    <span v-if="mv.vr" class="badge" :title="$t('flag.vrHint')">VR</span>
                    <span v-if="mv.leak" class="badge err" :title="$t('flag.leakHint')">{{ $t('detail.leak') }}</span>
                    <span v-for="sub in manualSubs" :key="sub.id" class="badge sub" :title="sub.path">
                      {{ $t('detail.subFile', { lang: sub.lang || '字幕' }) }}
                    </span>
                    <span class="spacer"></span>
                    <button class="btn tiny ghost" :disabled="scanningSubs"
                            :title="$t('detail.scanSubsHint')" @click="scanSidecars">
                      {{ scanningSubs ? $t('detail.scanningSubs') : $t('detail.scanSubs') }}
                    </button>
                  </dd>
                </div>
                <!-- 广告检测（内容级）：片头/片尾是否拼了宣传片、整片是否带跑马灯 -->
                <div class="dd-fact wide">
                  <dt>{{ $t('detail.fAd') }}</dt>
                  <dd class="chip-list">
                    <template v-if="adInfo">
                      <span class="badge"
                            :class="adInfo.level === 'likely' ? 'err' : (adInfo.level === 'suspect' ? 'warn' : 'ok')">
                        {{ adLevelLabel(adInfo.level) }}
                      </span>
                      <span class="dim">{{ $t('detail.adScore', { n: adInfo.score }) }}</span>
                      <span v-if="adInfo.signals && adInfo.signals.intro_end" class="dim">
                        · {{ $t('detail.adIntroEnd', { n: Math.round(adInfo.signals.intro_end) }) }}
                      </span>
                      <span class="spacer"></span>
                      <button v-if="adInfo.sheet" class="btn tiny ghost" @click="adSheetOpen = true">
                        {{ $t('detail.adEvidence') }}
                      </button>
                      <button class="btn tiny ghost" :disabled="adBusy" @click="runAd">
                        {{ adBusy ? '…' : $t('detail.adRetest') }}
                      </button>
                    </template>
                    <template v-else>
                      <span class="dim">{{ $t('detail.adUnknown') }}</span>
                      <span class="spacer"></span>
                      <button class="btn tiny ghost" :disabled="adBusy" @click="runAd">
                        {{ adBusy ? $t('detail.adRunning') : $t('detail.adRun') }}
                      </button>
                    </template>
                  </dd>
                </div>
              </dl>

              <!-- 精彩时刻：播放器里 ⚑ 面板新增，这里做查看、设主标记与删除 -->
              <div v-if="markers.length">
                <div class="dd-sec-t">{{ $t('detail.secMarkers') }}</div>
                <div class="dd-markers">
                  <div v-for="m in markers" :key="m.id" class="dd-marker" :class="{ primary: m.primary }"
                       role="button" tabindex="0" @click="playMarker(m)" @keydown.enter.self="playMarker(m)">
                    <div class="dd-marker-thumb"
                         @mouseenter="hoverMarkerPreview(m)" @mouseleave="leaveMarkerPreview">
                      <video v-if="m.preview && hoverMarker === m.id" class="dd-marker-video"
                             :src="previewUrl(m)" muted loop playsinline autoplay preload="none"
                             @error="hoverMarker = 0"></video>
                      <img v-else-if="m.thumb" :src="'/api/covers/' + m.thumb" alt="" loading="lazy">
                      <span v-else class="ph">▶</span>
                    </div>
                    <div class="dd-marker-main">
                      <span class="mono dd-marker-time">{{ fmtClock(m.start) }}<template v-if="m.end > m.start + 0.5"> – {{ fmtClock(m.end) }}</template></span>
                      <span class="dim dd-marker-label">{{ m.label || $t('detail.markerNoLabel') }}</span>
                      <button v-for="tg in (m.tags || [])" :key="tg" class="dd-marker-tag"
                              :title="$t('detail.markerJumpTag')" @click.stop="openMarkersByTag(tg)">{{ tg }}</button>
                    </div>
                    <button class="dd-marker-star" :class="{ on: m.primary }"
                            :title="$t('detail.markerPrimary')" @click.stop="setMarkerPrimary(m)">★</button>
                    <button class="btn tiny ghost" @click.stop="delMarker(m)">{{ $t('common.delete') }}</button>
                  </div>
                </div>
              </div>

              <!-- 已生成的 AI 字幕译文：下载 / 删除（生成入口统一在 AI 工作台） -->
              <div class="dd-sec-t">{{ $t('detail.secSubs') }}</div>
              <div v-if="aiSubs.length" class="ai-subs">
                <div v-for="s in aiSubs" :key="s.id" class="ai-sub-row">
                  <span class="mono">{{ s.lang }}{{ (s.filename || '').includes('-双语') ? ' · ' + $t('detail.aiBilingual') : '' }}</span>
                  <span class="spacer"></span>
                  <button class="btn tiny ghost" @click="ai.downloadSub(s)">{{ $t('common.download') }}</button>
                  <button class="btn tiny ghost" @click="ai.removeAiSub(s)">{{ $t('common.delete') }}</button>
                </div>
              </div>

              <!-- 字幕：一行状态 + 按需展开的搜索面板；校准在播放现场做 -->
              <SubtitleSummary :movie-id="id" :subtitles="mv.subtitles || []"
                               @refresh="refreshMovie" @goto-asr="tab = 'info'"
                               @goto-settings="openSubtitleSettings" />

              <!-- 自定义标签：常驻主区可见，随时增删 -->
              <div class="dd-sec-t">{{ $t('detail.secTags') }}</div>
              <div class="dd-tags">
                <div class="dd-tags-head">
                  <span class="lbl">{{ $t('detail.tagClickHint') }}</span>
                  <button class="link-btn" @click="openTagMgr">{{ $t('detail.manageTags') }}</button>
                  <button v-if="ai.ready" class="link-btn" :title="$t('ai.tagsHint')" @click="openAiWithTags">✨ {{ $t('ai.tagsSuggest') }}</button>
                </div>
                <div v-if="tagItems.length" class="chip-list wrap">
                  <span v-for="tag in tagItems" :key="tag.id || tag.name" class="dd-tag-wrap">
                    <span class="badge tag-removable clickable"
                          :class="['tag-kind-' + (tagKindOf(tag) || 'unknown'), { 'tag-pinned': tag.locked }]"
                          :style="tagStyle(tag)"
                          :title="tagTip(tag)"
                          @click="filterByTag(tag.name)">
                      <span v-if="tagKindOf(tag) === 'derived'" class="tag-derived-mark">{{ $t('detail.tagDerivedShort') }}</span>
                      <span v-else-if="tagKindOf(tag) === 'topic'" class="tag-derived-mark">{{ $t('detail.tagTopicShort') }}</span>
                      <span v-else-if="tagKindOf(tag) === 'ai'" class="tag-derived-mark">✨</span>
                      {{ tag.name }}
                      <button class="tag-x" :title="$t('detail.removeTagTitle') + tag.name" @click.stop="removeTag(tag.name)">×</button>
                      <button v-if="tag.id" class="tag-more" :title="$t('detail.tagMore')" @click.stop="toggleTagMenu(tag)">⋯</button>
                    </span>
                    <div v-if="tag.id && tagMenuId === tag.id" class="tag-menu" @click.stop>
                      <button class="tag-menu-item" @click="toggleTagLock(tag)">
                        {{ tag.locked ? $t('detail.tagUnlock') : $t('detail.tagLock') }}
                      </button>
                      <button class="tag-menu-item danger" @click="ignoreTag(tag)">{{ $t('detail.tagIgnore') }}</button>
                      <p class="tag-menu-hint">{{ tag.locked ? $t('detail.tagLockHint') : $t('detail.tagIgnoreHint') }}</p>
                    </div>
                  </span>
                </div>
                <div v-else class="dim small">{{ $t('detail.noTags') }}</div>
                <p v-if="hasTopicTag" class="tag-hint">{{ $t('detail.tagTopicHint') }}</p>
                <p v-if="hasDerivedTag" class="tag-hint">{{ $t('detail.tagDerivedHint') }}</p>

                <!-- AI 建议标签：待定区，不进标签库；转正（＋）后才参与筛选/统计 -->
                <div v-if="aiTags.length" class="ai-tags-row">
                  <div class="dd-tags-head">
                    <span class="lbl">✨ {{ $t('detail.aiTagsPending') }}</span>
                    <button class="link-btn" @click="promoteAllAiTags">{{ $t('detail.aiTagPromoteAll') }}</button>
                    <button class="link-btn" @click="clearAiTags">{{ $t('detail.aiTagClear') }}</button>
                  </div>
                  <div class="chip-list wrap">
                    <span v-for="t in aiTags" :key="'ai-' + t" class="badge ai-tag clickable" :title="$t('detail.aiTagTip')">
                      {{ t }}
                      <button class="tag-x promote" :title="$t('detail.aiTagPromote')" @click.stop="promoteAiTag(t)">＋</button>
                      <button class="tag-x" :title="$t('common.delete')" @click.stop="dropAiTag(t)">×</button>
                    </span>
                  </div>
                </div>
                <div class="tag-edit">
                  <div class="tag-input-wrap">
                    <input
                      v-model="newTag"
                      class="tag-input"
                      :placeholder="$t('detail.tagPlaceholder')"
                      @focus="ensureTags(); showTagSuggest = true"
                      @blur="onTagBlur"
                      @keydown.enter.prevent="addTag"
                      @keydown.down.prevent="moveSuggest(1)"
                      @keydown.up.prevent="moveSuggest(-1)"
                      @keydown.esc="showTagSuggest = false"
                    />
                    <div v-if="showTagSuggest && (tagSuggest.length || newTag.trim())" class="tag-suggest">
                      <button
                        v-for="(s, i) in tagSuggest"
                        :key="s.name"
                        class="tag-suggest-item"
                        :class="{ on: i === suggestIdx }"
                        @mousedown.prevent="pickTag(s.name)"
                        @mouseenter="suggestIdx = i"
                      >
                        <span>{{ s.name }}</span>
                        <span class="dim small">{{ $t('detail.usedCount', { n: s.count }) }}</span>
                      </button>
                      <div class="tag-suggest-hint">
                        {{ tagSuggest.length ? $t('detail.tagSuggestCustomOnly') : $t('detail.tagSuggestNone') }}
                      </div>
                    </div>
                  </div>
                  <button class="btn tiny" :disabled="tagBusy || !newTag.trim()" @click="addTag">{{ $t('common.add') }}</button>
                </div>

                <TagManager :open="showTagMgr" :movie-id="id"
                            @close="showTagMgr = false" @changed="onTagsChanged" />
              </div>
            </div>


            <!-- 标签页 -->
            <div class="tabs dd-tabs">
              <button class="tab" :class="{ on: tab === 'preview' }" @click="tab = 'preview'">{{ $t('detail.tabPreview') }}</button>
              <button class="tab" :class="{ on: tab === 'info' }" @click="tab = 'info'">{{ $t('detail.tabInfo') }}</button>
              <button class="tab" :class="{ on: tab === 'files' }" @click="tab = 'files'">{{ $t('detail.tabFiles') }}</button>
              <button class="tab" :class="{ on: tab === 'sources' }" @click="tab = 'sources'">
                {{ $t('detail.tabSources') }}<span v-if="srcCount" class="src-tab-count">{{ srcCount }}</span>
              </button>
              <!-- 重刮削 / 导出 NFO 收进主区「⋯更多」，这里只留标签页 -->
            </div>

            <div class="dd-pane">
              <!-- 简介 -->
              <template v-if="tab === 'info'">
                <div v-if="!editing">
                  <div v-if="mv.cold_at" class="cold-box" :class="{ off: mv.cold_offline }">
                    <span class="cold-box-label">{{ $t('detail.coldArchivedAt', { t: mv.cold_at }) }}</span>
                    <span class="hint ellipsis cold-box-root" :title="mv.cold_root">{{ mv.cold_root }}</span>
                    <span v-if="mv.cold_offline" class="badge err">{{ $t('detail.coldOffline') }}</span>
                    <span class="spacer"></span>
                    <button class="btn tiny ghost" :disabled="coldBusy" @click="restoreCold">
                      {{ coldBusy ? $t('ai.working') : $t('detail.coldRestore') }}
                    </button>
                  </div>
                  <div v-if="plotTr" class="plot-tr">
                    <div class="plot-tr-head">
                      <span class="badge ok">{{ $t('detail.metaTranslatedTag') }}</span>
                      <span class="plot-tr-lang">{{ metaTargetLabel }}</span>
                      <span class="spacer"></span>
                      <button class="btn tiny ghost" @click="metaTr.showOriginal = !metaTr.showOriginal">
                        {{ metaTr.showOriginal ? $t('detail.metaShowTr') : $t('detail.metaShowOrig') }}
                      </button>
                    </div>
                    <p class="plot">{{ metaTr.showOriginal ? (mv.plot || '') : plotTr }}</p>
                  </div>
                  <template v-else>
                    <p v-if="mv.plot" class="plot">{{ mv.plot }}</p>
                    <p v-else class="muted">{{ $t('detail.noSynopsis') }}</p>
                  </template>
                  <p v-if="mv.plot_source" class="plot-src">
                    {{ mv.plot_source === 'ai-subtitle' ? $t('detail.aiFromSubs') : $t('detail.aiFromMeta') }}
                    <template v-if="mv.ai_plot_at"> · {{ fmtAgo(mv.ai_plot_at) }}</template>
                    · {{ $t('detail.aiEditable') }}
                  </p>
                  <div v-if="mv.note" class="note-box"><b>{{ $t('detail.note') }}</b><p>{{ mv.note }}</p></div>

                  <!-- 元数据翻译：不依赖 AI 开关也显示入口（未启用 AI 时提示去配置） -->
                  <div v-if="mv.title || mv.plot" class="hstack wrap meta-tr-bar">
                    <button class="btn tiny ghost" :disabled="metaTr.busy"
                            :title="$t('detail.metaTranslateTip')" @click="runMetaTranslate(hasMetaTr)">
                      🌐 {{ metaTr.busy ? $t('ai.working') : (hasMetaTr ? $t('detail.metaRetranslate') : $t('detail.metaTranslate')) }}
                    </button>
                    <span v-if="!ai.ready" class="hint">{{ $t('detail.metaNeedAi') }}</span>
                    <button v-if="(mv.files || []).length && !mv.cold_at" class="btn tiny ghost"
                            :disabled="fileCheckBusy" :title="$t('detail.checkFilesTip')" @click="runFileCheck">
                      {{ fileCheckBusy ? $t('ai.working') : $t('detail.checkFiles') }}
                    </button>
                  </div>

                  <!-- AI 快捷：写简介（就地生成、对照确认才写库）；问剧情要字幕 -->
                  <div v-if="ai.ready" class="aiq">
                    <!-- 写简介不强制要字幕：没字幕时后端按标题/演员/系列等元数据兜底，
                         依据在标题和角标上都写清楚，避免用户以为读了片子内容 -->
                    <div class="hstack wrap">
                      <button v-if="!ai.plot.draft" class="btn tiny ghost" :disabled="ai.plot.loading"
                              :title="canQuickAi ? $t('ai.plotHint') : $t('ai.plotHintMeta')"
                              @click="ai.generatePlot">
                        ✨ {{ ai.plot.loading ? $t('ai.working') : (mv.plot ? $t('ai.plotRewrite') : $t('ai.plotCreate')) }}
                      </button>
                      <button v-else class="btn tiny ghost" @click="openAiWithPlot">{{ $t('ai.openPanel') }}</button>
                    </div>
                    <p v-if="ai.plot.error" class="aiq-err">{{ ai.plot.error }}</p>
                    <!-- 没字幕时说明依据，别让用户以为 AI 读过片子内容 -->
                    <p v-else-if="!canQuickAi && !ai.plot.draft && !ai.probing" class="aiq-need">
                      {{ metaRich ? $t('ai.plotHintMeta') : $t('ai.plotHintThin') }}
                    </p>

                    <!-- 新旧对照：点「采用」才写入 -->
                    <div v-if="ai.plot.draft" class="aiq-compare">
                      <div class="aiq-col">
                        <div class="aiq-col-head">{{ $t('ai.oldVersion') }}</div>
                        <p class="aiq-text">{{ ai.plot.old || $t('ai.none') }}</p>
                      </div>
                      <div class="aiq-col new">
                        <div class="aiq-col-head">
                          {{ $t('ai.newVersion') }}
                          <span class="badge ok">{{ ai.plot.source === 'subtitle' ? $t('ai.srcSubtitle') : $t('ai.srcMeta') }}</span>
                        </div>
                        <p class="aiq-text">{{ ai.plot.draft }}</p>
                      </div>
                      <div class="hstack wrap">
                        <button class="btn tiny primary" @click="ai.applyPlot">{{ $t('ai.useNew') }}</button>
                        <button class="btn tiny ghost" @click="ai.discardPlot">{{ $t('ai.keepOld') }}</button>
                      </div>
                    </div>

                    <template v-if="canQuickAi">
                      <!-- 问剧情：答案带时间点，点了直接跳到片中那一刻 -->
                      <div class="aiq-ask">
                        <div class="aiq-ask-row">
                          <input v-model="ai.ask.question" class="inp" :placeholder="$t('ai.askPh')"
                                 @keydown.enter.prevent="ai.sendAsk()" />
                          <button class="btn tiny primary"
                                  :disabled="ai.ask.loading || !ai.ask.question.trim()"
                                  @click="ai.sendAsk">
                            {{ ai.ask.loading ? $t('ai.working') : $t('ai.askRun') }}
                          </button>
                        </div>
                        <p v-if="ai.ask.error" class="aiq-err">{{ ai.ask.error }}</p>
                        <div v-if="ai.ask.answer" class="aiq-answer">
                          <p class="aiq-text">{{ ai.ask.answer }}</p>
                          <div v-if="ai.ask.refs.length" class="aiq-refs">
                            <button v-for="(r, i) in ai.ask.refs" :key="i" class="aiq-ref"
                                    :title="r.text" @click="ws.seekToRef(r.time)">[{{ r.time }}]</button>
                            <span class="muted sm">{{ ai.ask.mode === 'digest' ? $t('ai.refHintDigest') : $t('ai.refHint') }}</span>
                          </div>
                        </div>
                      </div>
                    </template>

                    <!-- 没字幕：说清楚要怎么补（对白提取已独立成块，见下方 ai-dialog-sec） -->
                    <div v-else-if="!ai.probing" class="aiq-need-box">
                      <p class="aiq-need">{{ $t('ai.needSubs') }}</p>
                      <div class="hstack wrap">
                        <button class="btn tiny ghost" @click="scanSidecars">{{ $t('detail.scanSubs') }}</button>
                      </div>
                    </div>

                    <!-- 字幕翻译：就地生成，不必进 AI 助手；结果与 AI 助手共享（data/subs） -->
                    <div class="ai-dialog-sec">
                      <div class="ai-dialog-head">
                        <b>{{ $t('detail.aiTranslate') }}</b>
                        <span v-if="ai.aiSubs.length" class="hint">{{ $t('ai.subsTracks', { n: ai.aiSubs.length }) }}</span>
                      </div>
                      <div class="hstack wrap">
                        <select v-model="ai.subs.target" class="inp tiny asr-limit">
                          <option value="zh-Hans">{{ $t('detail.aiTargetHans') }}</option>
                          <option value="zh-Hant">{{ $t('detail.aiTargetHant') }}</option>
                          <option value="en">{{ $t('detail.aiTargetEn') }}</option>
                        </select>
                        <label class="hint" style="display:inline-flex;align-items:center;gap:4px;cursor:pointer;">
                          <input v-model="ai.subs.bilingual" type="checkbox" />{{ $t('detail.aiBilingual') }}
                        </label>
                        <button class="btn tiny primary" :disabled="ai.subs.loading || !ai.hasSubtitles" @click="ai.translateSubs">
                          {{ ai.subs.loading ? $t('ai.subsProgress', { p: ai.subs.percent }) : $t('detail.aiTranslate') }}
                        </button>
                        <button v-if="ai.subs.loading" class="btn tiny ghost" @click="ai.cancelTranslateSubs">
                          {{ $t('common.cancel') }}
                        </button>
                        <span v-if="!ai.hasSubtitles && !ai.probing" class="hint">{{ $t('ai.subsNoSource') }}</span>
                      </div>
                      <div v-if="ai.aiSubs.length" class="hstack wrap">
                        <span v-for="s in ai.aiSubs" :key="s.id" class="badge tag-removable">
                          {{ s.lang || 'AI' }} · {{ s.filename }}
                          <button class="tag-x" :title="$t('common.download')" @click.stop="ai.downloadSub(s)"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12M7 10l5 5 5-5M4 20h16"/></svg></button>
                          <button class="tag-x" :title="$t('common.delete')" @click.stop="ai.removeAiSub(s)">×</button>
                        </span>
                      </div>
                      <p v-if="ai.subs.error" class="aiq-err">{{ ai.subs.error }}</p>
                    </div>
                  </div>

                  <!-- 提取对白：独立成块、任何状态常显——本地 Whisper，不依赖 AI 开关与字幕；
                       有字幕的片也能提取（字幕缺内容时对白更准），提取过是「重新提取」 -->
                  <div class="ai-dialog-sec">
                    <div class="ai-dialog-head">
                      <b>{{ $t('ai.extractDialog') }}</b>
                      <span class="hint">{{ $t('ai.extractDialogHint') }}</span>
                    </div>
                    <div class="hstack wrap">
                      <select v-if="ai.dialog.status !== 'running'"
                              v-model="asrLimit" class="inp tiny asr-limit"
                              :title="$t('ai.asrLimitTip')">
                        <option value="0">{{ $t('ai.asrFull') }}</option>
                        <option value="600">{{ $t('ai.asrFirst10') }}</option>
                        <option value="1200">{{ $t('ai.asrFirst20') }}</option>
                        <option value="1800">{{ $t('ai.asrFirst30') }}</option>
                      </select>
                      <button
                        v-if="ai.dialog.status !== 'running'"
                        class="btn tiny"
                        :title="ai.dialog.has_text ? $t('ai.reExtractHint') : $t('ai.extractDialogHint')"
                        @click="onExtractDialog"
                      >{{ ai.dialog.has_text ? $t('ai.reExtract') : $t('ai.extractDialog') }}</button>
                      <span v-if="ai.dialog.status === 'running'" class="badge">{{ ai.dialog.percent }}%</span>
                      <span v-else-if="ai.dialog.status === 'cancelled'" class="badge">{{ $t('ai.dialogCancelled') }}</span>
                      <span v-else-if="ai.dialog.has_text" class="badge ok">{{ $t('ai.dialogDone', { n: ai.dialog.segments }) }}</span>
                      <span v-else-if="ai.dialog.status === 'error'" class="badge err">{{ $t('ai.dialogFailed') }}</span>
                      <button v-if="ai.dialog.status === 'running'" class="btn tiny ghost" @click="ai.cancelDialog">
                        {{ $t('ai.cancelDialog') }}
                      </button>
                      <button v-if="ai.dialog.has_text" class="btn tiny ghost" @click="ai.toggleDialogText">
                        {{ ai.dialog.show ? $t('ai.hideDialog') : $t('ai.viewDialog') }}
                      </button>
                      <button v-if="ai.dialog.has_text" class="btn tiny" :title="$t('ai.dialogDraftHint')" @click="ai.exportSrt">
                        {{ $t('ai.dialogExportSrt') }}
                      </button>
                      <button v-if="ai.dialog.has_text" class="btn tiny ghost" @click="ai.deleteDialog">{{ $t('common.delete') }}</button>
                    </div>

                    <p v-if="ai.dialog.status === 'running'" class="hint">{{ ai.dialog.message || $t('ai.dialogRunning') }}</p>
                    <div v-if="ai.dialog.status === 'running'" class="aiq-bar">
                      <span :style="{ width: (ai.dialog.percent || 0) + '%' }"></span>
                    </div>
                    <p v-if="!ai.asr.lib_available" class="hint">{{ $t('ai.dialogNoLib') }}</p>
                    <p v-else-if="!ai.asr.model_available" class="hint">{{ $t('ai.dialogNoModel', { dir: ai.asr.model_dir }) }}</p>
                    <p v-if="ai.dialog.error" class="aiq-err">{{ ai.dialog.error }}</p>
                    <p v-if="ai.dialog.has_text" class="hint">{{ $t('ai.dialogThenExport') }}</p>
                    <pre v-if="ai.dialog.show && ai.dialog.text" class="aiq-dlg">{{ ai.dialog.text }}</pre>
                  </div>

                  <button class="btn tiny mt" @click="startEdit">{{ $t('detail.editMeta') }}</button>
                </div>

                <div v-else class="edit-form">
                  <div class="field"><label>{{ $t('detail.fTitle') }}</label><input v-model="draft.title" /></div>
                  <div class="two">
                    <div class="field"><label>{{ $t('detail.fCode') }}</label><input v-model="draft.code" /></div>
                    <div class="field"><label>{{ $t('detail.fRelease') }}</label><input v-model="draft.release_date" :placeholder="$t('detail.datePh')" /></div>
                  </div>
                  <div class="two">
                    <div class="field"><label>{{ $t('detail.fRuntime') }}</label><input v-model="draft.runtime" type="number" min="0" /></div>
                    <div class="field"><label>{{ $t('detail.fDirector') }}</label><input v-model="draft.director" /></div>
                  </div>
                  <div class="two">
                    <div class="field"><label>{{ $t('detail.fStudio') }}</label><input v-model="draft.studio" /></div>
                    <div class="field"><label>{{ $t('detail.fPublisher') }}</label><input v-model="draft.publisher" /></div>
                  </div>
                  <div class="field"><label>{{ $t('detail.fSeries') }}</label><input v-model="draft.series" /></div>
                  <div class="field">
                    <label>{{ $t('detail.fActress') }}</label>
                    <textarea v-model="draft.actresses" rows="2" :placeholder="$t('detail.multiValuePh')"></textarea>
                  </div>
                  <div class="field">
                    <label>{{ $t('detail.fGenre') }}</label>
                    <textarea v-model="draft.genres" rows="2" :placeholder="$t('detail.multiValuePh')"></textarea>
                  </div>
                  <div class="field">
                    <label>{{ $t('detail.fTags') }}</label>
                    <textarea v-model="draft.tags" rows="2" :placeholder="$t('detail.multiValuePh')"></textarea>
                  </div>
                  <p class="hint">{{ $t('detail.manualMetaHint') }}</p>
                  <div class="field"><label>{{ $t('detail.synopsis') }}</label><textarea v-model="draft.plot" rows="4"></textarea></div>
                  <div class="field"><label>{{ $t('detail.note') }}</label><textarea v-model="draft.note" rows="2"></textarea></div>
                  <div class="hstack">
                    <button class="btn primary" @click="saveEdit">{{ $t('common.save') }}</button>
                    <button class="btn ghost" @click="editing = false">{{ $t('common.cancel') }}</button>
                  </div>
                </div>
              </template>

              <!-- 预览图 -->
              <template v-else-if="tab === 'preview'">
                <div class="hstack mb">
                  <button class="btn tiny" :disabled="pvLoading" @click="loadPreviews(true)">
                    {{ pvLoading ? $t('detail.generating') : $t('detail.genPreview') }}
                  </button>
                  <button v-if="!extSt.ffmpeg" class="link-btn" @click="openExtInstall('ffmpeg')">{{ $t('detail.needFfmpeg') }}</button>
                </div>
                <div v-if="previews.length" class="pv-grid">
                  <img v-for="(u, i) in previews" :key="i" :src="u" alt="" @click="openLightbox(previews, i)" />
                </div>
                <div v-else-if="!pvLoading" class="empty"><div class="icon">▤</div><div class="desc">{{ $t('detail.noPreview') }}</div></div>
              </template>

              <!-- 在线来源 -->
              <template v-else-if="tab === 'sources'">
                <div class="hstack wrap mb">
                  <span class="muted sm">{{ $t('detail.srcSummary', { n: sources.length }) }}</span>
                  <button class="btn tiny ghost" :disabled="srcLoading" @click="loadSources">{{ $t('detail.srcRefreshList') }}</button>
                  <button class="btn tiny" @click="srcAddOpen = !srcAddOpen">{{ $t('detail.srcAdd') }}</button>
                </div>

                <!-- 源站入口置顶：自动播放受站点会话限制时，回源站是唯一稳定动作 -->
                <div v-if="pageEntries.length" class="src-entries">
                  <span class="src-tag">{{ $t('detail.srcPageEntry') }}</span>
                  <a v-for="p in pageEntries" :key="p.id" class="src-entry" :href="p.open_url"
                     target="_blank" rel="noopener noreferrer" :title="p.page_url">
                    <span class="ellipsis">{{ p.page_label || (p.site + p.page_path) }}</span>
                    <span class="src-open">↗</span>
                  </a>
                </div>

                <div v-if="srcAddOpen" class="src-form">
                  <b>{{ $t('detail.srcAddTitle') }}</b>
                  <div class="field col">
                    <label>{{ $t('detail.srcPageUrl') }}</label>
                    <input class="inp" v-model="srcAdd.page_url" placeholder="https://…" />
                  </div>
                  <div class="field col">
                    <label>{{ $t('detail.srcPlayUrl') }}</label>
                    <input class="inp" v-model="srcAdd.play_url" placeholder="https://…/index.m3u8" />
                  </div>
                  <div class="field col">
                    <label>{{ $t('detail.srcTitle') }}</label>
                    <input class="inp" v-model="srcAdd.title" />
                  </div>
                  <div class="field col">
                    <label>{{ $t('detail.srcKind') }}</label>
                    <select class="inp" v-model="srcAdd.kind">
                      <option value="hls">HLS</option>
                      <option value="progressive">MP4</option>
                      <option value="cloud">{{ $t('detail.srcKindCloud') }}</option>
                      <option value="page">{{ $t('detail.srcKindPage') }}</option>
                    </select>
                  </div>
                  <div class="hstack">
                    <button class="btn tiny primary" :disabled="srcBusy" @click="doAddSource">{{ $t('detail.srcAddSubmit') }}</button>
                    <button class="btn tiny ghost" @click="srcAddOpen = false">{{ $t('common.cancel') }}</button>
                  </div>
                </div>

                <div v-if="srcLoading && !sources.length" class="empty"><span class="spinner"></span></div>
                <div v-else-if="!sources.length" class="empty">
                  <div class="desc">{{ localMode ? $t('detail.srcEmptyLocal') : $t('detail.srcEmpty') }}</div>
                </div>
                <div v-else class="src-list">
                  <div v-for="s in sources" :key="s.id" class="src-row" :class="{ off: !s.available }">
                    <div class="src-top">
                      <b class="src-site ellipsis">{{ s.site || s.title || $t('detail.srcUnknown') }}</b>
                      <span v-if="s.page_path" class="src-path ellipsis" :title="s.page_url">{{ s.page_path }}</span>
                      <span class="badge" :class="srcBadge(s)">{{ srcStatus(s) }}</span>
                      <span v-if="s.is_primary" class="badge primary">{{ $t('detail.srcPrimary') }}</span>
                      <span v-if="s.pinned" class="badge">{{ $t('detail.srcPinned') }}</span>
                      <span class="badge q" :class="{ muted: !srcQuality(s) }">{{ srcQuality(s) || $t('detail.srcQualityUnknown') }}</span>
                      <span class="badge" :class="srcSubTone(s)" :title="srcSubTitle(s)">{{ srcSubText(s) }}</span>
                      <span class="muted sm">{{ s.kind }}</span>
                    </div>
                    <div class="src-url ellipsis" :title="s.play_url || s.page_url">
                      <span class="src-tag">{{ $t('detail.srcStream') }}</span>
                      {{ s.play_url || s.page_url || '—' }}
                    </div>
                    <div class="src-meta">
                      <span v-if="s.last_checked">{{ $t('detail.srcChecked') }} {{ s.last_checked }}</span>
                      <span v-if="s.expires_at">{{ $t('detail.srcExpires') }} {{ s.expires_at }}</span>
                      <span v-if="s.expired" class="src-warn">{{ $t('detail.srcExpired') }}</span>
                    </div>
                    <div v-if="s.check_note" class="src-note">{{ s.check_note }}</div>
                    <div class="hstack wrap src-actions">
                      <button v-if="s.available && s.play_url && s.status !== 'invalid' && s.status !== 'unsupported'"
                              class="btn tiny primary" :disabled="srcBusy" @click="playSource(s)">{{ $t('detail.srcPlay') }}</button>
                      <button class="btn tiny ghost" :disabled="srcBusy || s.checking" @click="checkOne(s)">{{ $t('detail.srcCheck') }}</button>
                      <button class="btn tiny ghost" :disabled="srcBusy || s.checking" :title="$t('detail.srcProbeHint')" @click="probeOne(s)">{{ $t('detail.srcProbe') }}</button>
                      <button class="btn tiny ghost" :disabled="srcBusy || s.checking" @click="openRefresh(s)">{{ $t('detail.srcRefresh') }}</button>
                      <button class="btn tiny ghost" :disabled="srcBusy || !!s.is_primary" @click="primaryOne(s)">{{ $t('detail.srcSetPrimary') }}</button>
                      <button class="btn tiny ghost" :disabled="srcBusy" @click="toggleOne(s)">{{ s.available ? $t('detail.srcDisable') : $t('detail.srcEnable') }}</button>
                      <a v-if="s.open_url || s.page_url" class="btn tiny ghost" :href="s.open_url || s.page_url" target="_blank" rel="noopener noreferrer">{{ $t('detail.srcOpen') }}</a>
                      <button class="btn tiny danger" :disabled="srcBusy" @click="removeOne(s)">{{ $t('detail.srcDelete') }}</button>
                    </div>
                  </div>
                </div>

                <div v-if="srcRefreshFor.id" class="src-form">
                  <b>{{ $t('detail.srcRefresh') }}</b>
                  <span class="hint">{{ $t('detail.srcRefreshHint') }}</span>
                  <div class="field col">
                    <label>{{ $t('detail.srcPlayUrl') }}</label>
                    <input class="inp" v-model="srcRefreshFor.play_url" placeholder="https://…/index.m3u8" />
                  </div>
                  <div class="hstack">
                    <button class="btn tiny primary" :disabled="srcBusy" @click="doRefresh">{{ $t('detail.srcRefreshSubmit') }}</button>
                    <button class="btn tiny ghost" @click="srcRefreshFor.id = 0; srcRefreshFor.play_url = ''">{{ $t('common.cancel') }}</button>
                  </div>
                </div>
              </template>

              <!-- 文件 -->
              <template v-else-if="tab === 'files'">
                <p v-if="versions && versions.has_original && localFiles.length > 1"
                   class="hint version-warn">{{ $t('detail.versionOriginalWarning', { n: localFiles.length }) }}</p>
                <table class="ftable">
                  <thead><tr><th>{{ $t('detail.fileName') }}</th><th>{{ $t('detail.fileSize') }}</th><th>{{ $t('detail.version') }}</th><th>{{ $t('detail.fileStatus') }}</th></tr></thead>
                  <tbody>
                    <tr v-for="f in localFiles" :key="f.id">
                      <td class="fname" :title="f.path">{{ f.filename }}</td>
                      <td class="tabular">{{ fmtSize(f.size) }}</td>
                      <td class="version-cell">
                        <span v-for="lb in versionOf(f).labels || []" :key="lb" class="badge"
                              :class="{ ok: lb === 'original', warn: ['ltx', 'uncensored', 'leak'].includes(lb) }">
                          {{ versionLabel(lb) }}
                        </span>
                        <span v-if="versions && versions.recommended_file_id === f.id"
                              class="badge ok">{{ $t('maint.recommendedKeep') }}</span>
                        <span v-if="!(versionOf(f).labels || []).length" class="muted sm">—</span>
                      </td>
                      <td><span class="badge" :class="f.missing ? 'err' : 'ok'">{{ f.missing ? $t('detail.fileMissing') : $t('detail.fileOk') }}</span></td>
                    </tr>
                  </tbody>
                </table>
                <div class="danger-zone">
                  <b>{{ $t('detail.dangerZone') }}</b>
                  <div class="hstack">
                    <button class="btn tiny" @click="doDelete('db')">{{ $t('detail.delFromDbBtn') }}</button>
                    <button class="btn tiny" @click="doDelete('trash')">{{ $t('detail.delToTrashBtn') }}</button>
                    <button class="btn tiny danger" @click="doDelete('permanent')">{{ $t('detail.delWithFileBtn') }}</button>
                  </div>
                </div>
              </template>
            </div>
          </div>

          <!-- 右侧：相似推荐常驻，打开即展示，无需手动点击 -->
          <aside class="dd-similar-rail">
            <div class="rail-head">
              <span class="rail-title">{{ $t('detail.similar') }}</span>
              <span class="rail-sub">{{ $t('detail.similarSub') }}</span>
            </div>
            <div class="rail-list">
              <div v-for="s in similar" :key="s.id" class="sim" @click="state.currentId = s.id">
                <!-- 侧栏卡片实际宽 276px，220 会被后端降到 160 档再放大，糊成一片；按 1x/2x 取 360/720 -->
                <img :src="coverThumbUrl(s.id, 360)"
                     :srcset="`${coverThumbUrl(s.id, 360)} 1x, ${coverThumbUrl(s.id, 720)} 2x`"
                     alt="" @error="coverFallback" />
                <button class="sim-play" :title="$t('detail.playNow')" @click.stop="playSimilar(s)">▶</button>
                <div class="sim-t ellipsis">{{ s.title || s.code }}</div>
              </div>
              <div v-if="!similar.length" class="empty small"><div class="icon">≈</div><div class="desc">{{ $t('detail.noSimilar') }}</div></div>
            </div>
          </aside>
        </div>
      </template>

      <div v-else-if="loading" class="dd-loading"><span class="spinner large"></span></div>
    </aside>

    <!-- 订阅本片相关：女优 / 系列多选 -->
    <Teleport to="body">
      <div v-if="subOpen" class="subm-mask" @click.self="subOpen = false">
        <div class="subm-box">
          <div class="subm-head">
            <b>{{ $t('detail.subscribeTitle') }}</b>
            <button class="subm-x" @click="subOpen = false">×</button>
          </div>
          <p class="subm-hint">{{ $t('detail.subscribeHint') }}</p>
          <div v-if="!subList.length" class="subm-empty">{{ $t('detail.subscribeNone') }}</div>
          <div v-else class="subm-list">
            <label v-for="(x, i) in subList" :key="x.kind + ':' + x.name" class="subm-row"
                   :class="{ on: x.subscribed }">
              <input type="checkbox" v-model="subList[i].checked" :disabled="x.subscribed" />
              <span class="subm-kind">{{ x.kind === 'actress' ? $t('subscriptions.kinds.actress') : $t('subscriptions.kinds.series') }}</span>
              <span class="subm-name ellipsis">{{ x.name }}</span>
              <span v-if="x.subscribed" class="subm-tag">{{ $t('detail.subscribeAlready') }}</span>
            </label>
          </div>
          <div class="subm-foot">
            <button class="btn ghost" @click="subOpen = false">{{ $t('common.cancel') }}</button>
            <button class="btn primary" :disabled="subBusy || !subList.some(x => x.checked && !x.subscribed)"
                    @click="doSubscribe">
              {{ $t('detail.subscribeDo') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 灯箱 -->
    <div v-if="lightboxSrc" class="lightbox" @click="closeLightbox">
      <!-- 沉浸式铺底：当前图片自身放大模糊，横向/纵向填满整屏，不再是大片纯黑 -->
      <div class="lb-bg" :style="{ backgroundImage: `url(${lightboxSrc})` }"></div>
      <!-- 关闭按钮常驻右上角：之前只能靠 Esc 或点背景，关闭区域不明显 -->
      <button class="lb-close" :title="$t('common.close')" :aria-label="$t('common.close')"
              @click.stop="closeLightbox">✕</button>
      <div class="lb-box">
        <div class="lb-main">
          <button v-if="lightboxNav" class="lb-nav" :title="$t('detail.prevImage')"
                  :aria-label="$t('detail.prevImage')" @click.stop="stepLightbox(-1)">‹</button>
          <img :src="lightboxSrc" alt="" @click.stop
               :class="{ zoomed: lbScale > 1 }"
               :style="{ transform: `translate(${lbX}px, ${lbY}px) scale(${lbScale})` }"
               @wheel.prevent="lbWheel" @pointerdown.prevent="lbDown"
               @pointermove="lbMove" @pointerup="lbUp" @pointercancel="lbUp"
               @dblclick.prevent="lbReset" />
          <button v-if="lightboxNav" class="lb-nav" :title="$t('detail.nextImage')"
                  :aria-label="$t('detail.nextImage')" @click.stop="stepLightbox(1)">›</button>
        </div>
        <div class="lb-count">
          <template v-if="lightboxNav">{{ lightboxIndex + 1 }} / {{ lightboxList.length }} · </template>
          {{ $t('detail.lbZoomHint') }}
        </div>
        <div v-if="lightboxNav" class="lb-thumbs" @click.stop>
          <img v-for="(u, i) in lightboxList" :key="i" :src="u" :class="{ on: i === lightboxIndex }"
               :alt="String(i + 1)" @click="lightboxIndex = i" />
        </div>
      </div>
    </div>

    <!-- 广告证据图：抽帧缩略图墙，红框=被判为带整行文字的帧（片头连续红框即广告段） -->
    <div v-if="adSheetOpen && mv" class="ad-mask" @click.self="adSheetOpen = false">
      <div class="ad-box">
        <div class="ad-head">
          <span>{{ $t('detail.adEvidence') }}</span>
          <button class="btn tiny ghost" @click="adSheetOpen = false">{{ $t('common.close') }}</button>
        </div>
        <img :src="adSheetUrl(mv.id)" alt="ad-evidence" />
      </div>
    </div>

    <!-- 女优弹框：在详情页内查看女优介绍，不关闭当前详情 -->
    <ActressModal v-if="actressModal" :ident="actressModal" @close="actressModal = ''" />
  </Teleport>
</template>

<style scoped>
/* 连播（全屏播放层）之上打开详情时，层级需高于 --z-player，否则会被完全盖住。
   .drawer-mask / .drawer 的基础样式在 styles/layout.css，这里只覆盖层级。 */
.drawer-mask.over-player { z-index: var(--z-drawer-over); }
.drawer.over-player { z-index: calc(var(--z-drawer-over) + 1); }

.dh-title { font-size: var(--fs-lg); font-weight: 600; flex: 1; min-width: 0; }

/* 主体：左主区 + 右相似推荐侧栏，常驻并排 */
.drawer-body { display: flex; flex-direction: row; overflow: hidden; flex: 1; min-height: 0; position: relative; }
.dd-content { flex: 1; min-width: 0; min-height: 0; display: flex; flex-direction: column; overflow-y: auto; }
.dd-similar-rail {
  flex: none; width: 300px;
  border-left: 1px solid var(--c-line);
  background: var(--c-surface);
  display: flex; flex-direction: column;
  min-height: 0;
}
.rail-head {
  flex: none; padding: var(--sp-4) var(--sp-4) var(--sp-3);
  border-bottom: 1px solid var(--c-line);
  display: flex; flex-direction: column; gap: 2px;
}
.rail-title { font-size: var(--fs-md); font-weight: 700; color: var(--c-text-1); }
.rail-sub { font-size: var(--fs-xs); color: var(--c-text-3); }
.rail-list {
  flex: 1; min-height: 0; overflow-y: auto;
  padding: var(--sp-3); display: flex; flex-direction: column; gap: var(--sp-3);
}
.rail-list .sim img { box-shadow: var(--sh-1); }
.empty.small { padding: var(--sp-6) var(--sp-2); }

/* 自定义标签管理 */
.tag-removable { display: inline-flex; align-items: center; gap: 4px; }
.tag-removable.clickable { cursor: pointer; }
.tag-removable.clickable:hover { filter: brightness(1.12); border-color: var(--c-primary); }
.tag-x {
  border: 0; background: transparent; color: var(--c-text-dim, #aaa); cursor: pointer;
  font-size: 14px; line-height: 1; width: 18px; height: 18px; border-radius: 50%;
  display: inline-flex; align-items: center; justify-content: center; opacity: .8; padding: 0;
}
.tag-x:hover { opacity: 1; background: #e5484d; color: #fff; }
.tag-x.promote:hover { background: var(--c-primary); }
/* AI 建议标签待定区：虚线边框与正式标签区分，＋ 转正 / × 丢弃 */
.ai-tags-row { margin-top: 8px; }
.badge.ai-tag { border-style: dashed; }
.badge.ai-tag .tag-x.promote { color: var(--c-primary); opacity: 1; }
/* 标签管理器里的来源徽章 */
.badge.ai-src, .badge.scraper-src { font-size: 10px; padding: 0 4px; margin-left: 4px; }
.badge.ai-src { color: var(--c-primary); }
.badge.scraper-src { color: var(--c-text-dim, #999); }
/* 标签来源：文件名推测 / AI 用虚线，避免被误认为刮削元数据 */
.dd-tag-wrap { position: relative; display: inline-flex; }
.badge.tag-kind-derived {
  border-style: dashed; border-color: var(--c-warn);
  background: var(--c-warn-soft); color: var(--c-warn);
}
.badge.tag-kind-ai {
  border-style: dashed; border-color: rgba(155, 89, 182, .5);
  background: var(--c-violet-soft);
}
.badge.tag-kind-meta {
  border-color: rgba(47, 125, 224, .45);
  background: var(--c-info-soft);
}
.badge.tag-kind-topic {
  border-style: dotted; border-color: rgba(224, 53, 90, .5);
  background: var(--c-accent-soft); color: var(--c-accent);
}
.badge.tag-kind-custom {
  border-color: var(--c-primary-line);
  background: var(--c-primary-soft);
}
.badge.tag-pinned { box-shadow: inset 0 0 0 1px var(--c-primary); }
.tag-derived-mark { font-size: 10px; opacity: .85; margin-right: 2px; letter-spacing: .02em; }
.tag-more {
  border: 0; background: transparent; color: inherit; opacity: .55; cursor: pointer;
  font-size: 12px; line-height: 1; padding: 0 2px;
}
.tag-more:hover { opacity: 1; }
.tag-menu {
  position: absolute; top: calc(100% + 4px); left: 0; z-index: 80; min-width: 190px;
  background: var(--c-surface-3); border: 1px solid var(--c-line-strong);
  border-radius: 8px; box-shadow: var(--sh-3); padding: 4px;
}
.tag-menu-item {
  display: block; width: 100%; text-align: left; border: 0; background: transparent;
  color: var(--c-text); font: inherit; font-size: var(--fs-sm);
  padding: 6px 8px; border-radius: 6px; cursor: pointer;
}
.tag-menu-item:hover { background: var(--c-primary-soft); color: var(--c-primary-text); }
.tag-menu-item.danger { color: var(--c-danger, #e5484d); }
.tag-menu-hint {
  margin: 2px 0 0; padding: 2px 8px 6px; font-size: 11px;
  color: var(--c-text-3); line-height: 1.4;
}
.tag-hint { margin: 6px 0 0; font-size: 11px; color: var(--c-text-3); }
.tag-edit { display: flex; gap: var(--sp-2); align-items: center; }
.tag-input-wrap { position: relative; flex: 1; min-width: 0; }
.tag-input {
  width: 100%; box-sizing: border-box;
  background: var(--c-surface-2); border: 1px solid var(--c-line); color: var(--c-text);
  border-radius: 8px; padding: 6px 10px; font: inherit; font-size: var(--fs-sm);
}
.tag-input:focus { outline: none; border-color: var(--c-primary); }
.tag-suggest {
  position: absolute; top: calc(100% + 4px); left: 0; right: 0; z-index: 60;
  background: var(--c-surface-3); border: 1px solid var(--c-line-strong);
  border-radius: 8px; box-shadow: var(--sh-3); max-height: 220px; overflow-y: auto; padding: 4px;
}
.tag-suggest-item {
  width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  border: 0; background: transparent; color: var(--c-text); cursor: pointer;
  font: inherit; font-size: var(--fs-sm); text-align: left;
  padding: 6px 8px; border-radius: 6px;
}
.tag-suggest-item:hover, .tag-suggest-item.on { background: var(--c-primary-soft); color: var(--c-primary-text); }
.tag-suggest-hint {
  padding: 5px 8px 3px; font-size: 11px; line-height: 1.4;
  color: var(--c-text-3); border-top: 1px solid var(--c-line);
  margin-top: 3px;
}

/* 顶部横版大图：3:2（贴近 DVD 封面 1.48 的比例，基本不裁标题带）。
   三种布局由 .layout-* 控制：hero 整宽沉浸 / split 左图右信息 / compact 紧凑横图 */
.dd-top { display: flex; gap: var(--sp-4); padding: var(--sp-4) var(--sp-5); }
.dd-media { display: flex; flex-direction: column; gap: var(--sp-2); min-width: 0; }
.dd-hero {
  position: relative; width: 100%;
  border-radius: var(--r-md); overflow: hidden;
  background: var(--c-surface-2); box-shadow: var(--sh-2);
}
.dd-hero img {
  display: block; width: 100%;
  aspect-ratio: 3 / 2;
  object-fit: cover; object-position: center;
  cursor: zoom-in;
}
/* A. 沉浸：整宽大图 + 图上信息 + 主操作在下方 */
.layout-hero { flex-direction: column; }
.layout-hero .dd-hero img { max-height: 380px; }
/* 沉浸式整宽下，操作面板不再限宽（按钮组按固定网格平铺） */
.dd-hero-info {
  position: absolute; left: 0; right: 0; bottom: 0;
  padding: 48px 14px 12px; pointer-events: none;
  background: linear-gradient(to top, rgba(0,0,0,.82) 0%, rgba(0,0,0,.45) 45%, transparent 100%);
  color: #fff;
}
.dhi-title { font-size: 17px; font-weight: 600; letter-spacing: .01em;
  text-shadow: 0 1px 4px rgba(0,0,0,.65);
  overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.dhi-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  margin-top: 4px; font-size: var(--fs-xs); opacity: .92; }
.dhi-chip { padding: 1px 6px; border-radius: 4px; background: rgba(255,255,255,.18);
  font-family: ui-monospace, Consolas, monospace; }
/* 右栏标题块：两行截断，下面一行关键信息，避免右栏只有按钮显得空 */
.dd-head { display: flex; flex-direction: column; gap: 4px; }
.dd-name {
  margin: 0; font-size: var(--fs-md); font-weight: 600; line-height: 1.3;
  color: var(--c-text-1);
  overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
}
.dd-sub { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  font-size: var(--fs-xs); color: var(--c-text-3); }
/* 元信息之间用细点分隔，比纯空格更像成品 */
.dd-sub > span + span:not(.dd-code)::before {
  content: "·"; margin-right: 8px; opacity: .5;
}
.dd-code { padding: 1px 6px; border-radius: 4px; background: var(--c-surface-2);
  font-family: ui-monospace, Consolas, monospace; color: var(--c-text-2); }
.dd-acts-names { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }

/* B. 左图右信息（340 宽）/ C. 紧凑横图（420 宽） */
.layout-split, .layout-compact { flex-direction: row; align-items: flex-start; }
.dd-main { justify-content: flex-start; }
.layout-split .dd-media { width: 320px; flex: none; }
.layout-compact .dd-media { width: 380px; flex: none; }
/* 图列纵向铺满：图片在上、封面操作沉底，与右侧工具面板上下对齐，不留半截空档 */
.layout-split .dd-media, .layout-compact .dd-media {
  align-self: stretch; justify-content: space-between;
}
.layout-split .dd-main, .layout-compact .dd-main { flex: 1; min-width: 0; }
/* 头部布局切换：三个小方块，点了立刻生效 */
.dd-layout-switch {
  display: flex; gap: 2px; padding: 3px; border-radius: 9px;
  background: var(--c-surface-2); margin-right: 6px;
  border: 1px solid var(--c-line);
}
.dd-layout-switch .ll {
  width: 28px; height: 26px; display: grid; place-items: center;
  border: none; border-radius: 6px; background: transparent; color: var(--c-text-3);
  font-size: 13px; line-height: 1; cursor: pointer; transition: background var(--t-base), color var(--t-base);
}
.dd-layout-switch .ll:hover { color: var(--c-text-1); }
.dd-layout-switch .ll.on { background: var(--c-primary-soft-strong); color: var(--c-primary-h); }

/* z-index 高于沉浸式图上的信息层，否则恢复渐变遮罩后进度条会被盖住 */
.cw-bar { position: absolute; left: 0; right: 0; bottom: 0; z-index: 2; height: 3px; background: rgba(0,0,0,.5); }
.cw-bar > i { display: block; height: 100%; background: var(--c-primary); }
.cover-src-badge {
  position: absolute; top: 6px; left: 6px; z-index: 2;
  font-size: 10px; line-height: 1; padding: 3px 6px;
  border-radius: 4px; color: #fff;
  background: color-mix(in srgb, var(--c-primary) 80%, #000);
  box-shadow: 0 1px 4px rgba(0,0,0,.35);
  pointer-events: none;
}
/* 封面上的操作：一直可见（都是实在功能），紧凑排列即可 */
.cov-acts { display: flex; gap: var(--sp-2); flex-wrap: wrap; }

.dd-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: var(--sp-2); }
/* 评分 / 字幕 / 信息表 / 标签：跨整宽，不再把右栏撑高造成左侧空位 */
.dd-extra { padding: 0 var(--sp-5) var(--sp-4); display: flex; flex-direction: column; gap: 0; }
/* 分区标题：小字号大写、上分隔线，把评分 / 字幕 / 信息 / 标签切成清晰的块 */
.dd-sec-t {
  margin: 12px 0 6px; padding-top: 10px; border-top: 1px solid var(--c-line);
  font-size: 11px; font-weight: 600; letter-spacing: .08em;
  color: var(--c-text-3); text-transform: uppercase;
}
.dd-extra > .dd-sec-t:first-child { margin-top: 4px; padding-top: 0; border-top: none; }
/* 分区标题带操作入口（如「订阅相关」）：左标题右按钮 */
.dd-sec-t.sec-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
/* 订阅弹层：列本片女优与系列，已订阅置灰。
   z-index 必须高于抽屉的「播放层之上」态（--z-drawer-over 261）：
   最近页可能保持着片单连播，此时详情抽屉是 261，弹层用抽屉基础层级会被盖住。 */
.subm-mask {
  position: fixed; inset: 0; z-index: var(--z-modal); background: rgba(0, 0, 0, .62);
  display: flex; align-items: center; justify-content: center; padding: 20px;
}
.subm-box {
  width: min(440px, 94vw); max-height: 80vh; overflow: auto;
  background: var(--c-surface); border: 1px solid var(--c-line);
  border-radius: var(--r-md); box-shadow: 0 18px 48px rgba(0, 0, 0, .45);
  padding: 14px 16px;
}
.subm-head { display: flex; align-items: center; justify-content: space-between; }
.subm-x {
  border: none; background: transparent; color: var(--c-text-3);
  font-size: 20px; line-height: 1; cursor: pointer; padding: 0 4px;
}
.subm-x:hover { color: var(--c-text); }
.subm-hint { margin: 4px 0 10px; font-size: 12px; color: var(--c-text-3); }
.subm-empty { padding: 18px 0; text-align: center; font-size: 12.5px; color: var(--c-text-3); }
.subm-list { display: flex; flex-direction: column; gap: 4px; }
.subm-row {
  display: flex; align-items: center; gap: 8px; padding: 8px 10px;
  border: 1px solid var(--c-line); border-radius: var(--r-sm);
  background: var(--c-surface-1); cursor: pointer;
}
.subm-row.on { opacity: .6; cursor: default; }
.subm-kind {
  flex: 0 0 auto; font-size: 11px; padding: 1px 6px; border-radius: 999px;
  background: var(--c-surface-2); color: var(--c-text-3);
}
.subm-name { flex: 1 1 auto; min-width: 0; font-size: 13px; }
.subm-tag { flex: 0 0 auto; font-size: 11px; color: var(--c-primary); }
.subm-foot { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
/* 主操作按组平铺：每行一个组，左侧小标签对齐——所有功能一级可见，不搞层级 */
/* 操作区：一块面板内的四组工具，按钮等高、标签右对齐，避免零散按钮的锯齿感 */
.dd-actions {
  display: flex; flex-direction: column; gap: 8px;
  padding: 10px 12px; border-radius: var(--r-md);
  background: var(--c-surface-1); border: 1px solid var(--c-line);
}
.dd-actions .btn { height: 30px; padding: 0 11px; font-size: 12.5px; border-radius: 7px; }
/* 行内按钮等宽铺满：不再出现『三个宽两个窄』的锯齿；长文案省略号 + tooltip */
.dd-g > .btn { flex: 1 1 86px; min-width: 0; justify-content: center;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.dd-g > .btn.icon { flex: 0 0 30px; width: 30px; padding: 0; }
.dd-actions .btn.icon { width: 30px; padding: 0; }
.dd-g { display: flex; align-items: flex-start; gap: 10px; }
.dd-g-lbl { padding-top: 8px; }
/* 按钮区：等宽列网格——每行按钮对齐、最后一行不会被拉成整条 */
.dd-btns {
  flex: 1; min-width: 0;
  /* 固定列宽 + 左对齐：按钮宽度不再随容器拉伸（沉浸式宽抽屉下尤其明显），
     容器多宽都只按 104px 一格排列 */
  display: grid; grid-template-columns: repeat(auto-fill, 104px);
  justify-content: start;
  gap: 6px; align-items: center;
}
.dd-btns > .btn { width: 104px; height: 30px; justify-content: center;
  padding: 0 8px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
/* 图标按钮也占满单元格：与文字按钮同宽同高，形成整齐的按钮矩阵 */
.dd-btns > .btn.icon { width: 30px; justify-self: start; padding: 0; font-size: 15px; }
/* 纯图标行（收藏/想看/已看/片单/文件夹）：紧凑方块，不再撑成大方块 */
/* 纯图标行用 flex：每个 32px，不被网格列宽推着换行。
   高度也钉成 32：cinema 皮肤下图标按钮是正圆，32×30 会被压成椭圆 */
.dd-btns.icons { display: flex; flex-wrap: wrap; gap: 6px; }
.dd-btns.icons > .btn { width: 32px; height: 32px; flex: 0 0 32px; }
/* 站点行：宽度随文字，短名字不会被拉成一格空格子 */
.dd-btns.chips { display: flex; flex-wrap: wrap; }
.dd-btns.chips > .btn { flex: 0 0 auto; width: auto; padding: 0 10px; }
/* 混合行（文字 + 图标）：文字定宽、图标 30px，整体一行放下 */
.dd-btns.flow { display: flex; flex-wrap: wrap; }
.dd-btns.flow > .btn:not(.icon) { flex: 0 0 104px; }
.dd-btns.flow > .btn.icon { flex: 0 0 30px; }
/* 维护行只有三个按钮：按文字宽度紧凑排列、始终一行，不再被 104px 格子撑宽或折行。
   极窄屏实在放不下时横向滚动（滚动条隐藏），而不是折成两行。 */
.dd-btns.flow.maint { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; }
.dd-btns.flow.maint::-webkit-scrollbar { display: none; }
.dd-btns.flow.maint > .btn:not(.icon) { flex: 0 0 auto; width: auto; padding: 0 9px; }
.dd-g-lbl { flex: 0 0 36px; font-size: 11px; color: var(--c-text-3); letter-spacing: .04em; }
.site-flat { white-space: nowrap; font-size: 12px; height: 26px; padding: 0 10px;
  display: inline-flex; align-items: center; }
/* 站点「更多」：点击展开其余站点的面板；遮罩只负责点空白关闭，不压暗整页 */
.dd-sites-more { position: relative; z-index: 41; }
.dd-sites-more .caret { font-size: 10px; opacity: .7; margin-left: 2px; }
.dd-sites-more .sites-pop { display: none; }
.dd-sites-more.open .sites-pop { display: flex; }
.sites-shade { position: absolute; inset: 0; z-index: 40; background: transparent; }
.sites-pop { position: absolute; top: 100%; left: 0; z-index: 60; min-width: 220px;
  background: var(--c-surface-2); border: 1px solid var(--c-line-strong); border-radius: var(--r-md);
  box-shadow: var(--sh-3); padding: 6px var(--sp-2) var(--sp-2); flex-direction: column; gap: 2px; }
.sites-pop-tip { font-size: 11px; color: var(--c-text-3); padding: 2px 6px 6px; }
.sites-pop-item { display: flex; align-items: center; gap: 6px; text-align: left; width: 100%;
  border: 0; background: transparent; color: var(--c-text); padding: 7px 8px; border-radius: var(--r-sm);
  cursor: pointer; font-size: 13px; }
.sites-pop-item:hover { background: var(--c-surface-3); color: var(--c-primary); }
/* 站点类别标签：观看站高亮，资料站弱化 */
.sites-pop-item .site-kind {
  margin-left: auto; font-size: 11px; color: var(--c-text-3);
  border: 1px solid var(--c-line); border-radius: 999px; padding: 0 6px;
}
.sites-pop-item .site-kind.watch { color: var(--c-primary); border-color: var(--c-primary); }

/* 徽章行的尾部 spacer：把「登记字幕」按钮推到行尾 */
.chip-list .spacer { flex: 1 1 12px; }
/* 评分与标记同排：星星 + 分数 + 播放次数 + 徽章 + 扫描按钮，一行放下 */
.dd-rate-line {
  display: flex; align-items: center; gap: 12px; flex-wrap: wrap; min-height: 26px;
}
.dd-rate { display: flex; align-items: center; gap: 6px; flex: none; }
.dd-rate .spacer { display: none; }
.dd-rate-line .chip-list { flex: 1 1 auto; min-width: 0; gap: 4px; min-height: 24px; }
.dd-rate-line .badge { font-size: 10.5px; padding: 1px 6px; }

.coll-wrap { position: relative; }
.coll-pop {
  position: absolute; top: calc(100% + 6px); left: 0; z-index: 5;
  min-width: 170px; max-height: 220px; overflow-y: auto;
  background: var(--c-surface-2);
  border: 1px solid var(--c-line-strong);
  border-radius: var(--r-md);
  box-shadow: var(--sh-3);
  padding: var(--sp-1);
}
.cp-item { display: block; width: 100%; text-align: left; padding: var(--sp-2); border-radius: var(--r-sm); font-size: var(--fs-md); }
.cp-item:hover { background: var(--c-surface-3); }
.cp-empty { padding: var(--sp-3); font-size: var(--fs-sm); }

.dd-facts {
  display: flex; flex-wrap: wrap;
  gap: 8px 28px; margin: 0;
  font-size: var(--fs-sm);
}
/* 每个字段一个格子：短字段自动并排 2–3 列，长字段加 .wide 独占整行 */
.dd-fact {
  display: flex; align-items: baseline; gap: 8px;
  flex: 1 1 240px; min-width: 0;
}
.dd-fact.wide { flex: 1 1 100%; }
.dd-fact dt { flex: 0 0 64px; color: var(--c-text-3); font-size: var(--fs-xs); }
.dd-fact dd { margin: 0; min-width: 0; flex: 1 1 auto; }
.dd-facts dt { color: var(--c-text-3); font-size: var(--fs-xs); }
.dd-facts dd { margin: 0; min-width: 0; color: var(--c-text-1); }
.dd-facts a { cursor: pointer; }
/* 评分与标记并进信息表：与其它行同节奏，不再单独占一块 */
.dd-rating { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.dd-flags { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; min-height: 22px; }
.dd-flags .badge { font-size: 10.5px; padding: 1px 6px; }

/* 女优悬停预览浮层 */
.actress-chip { position: relative; z-index: 1; }
.actress-pop {
  position: fixed; z-index: 1200;
  width: 300px; max-height: 320px; overflow-y: auto;
  padding: var(--sp-3); border-radius: var(--r-md);
  background: var(--c-surface); border: 1px solid var(--c-line-strong);
  box-shadow: var(--sh-2);
  /* 默认从 chip 下方展开；若下方空间不足则向上展开，避免溢出屏幕 */
  max-height: 320px;
}
.actress-pop.up { transform: translateY(-100%); }
.actress-pop:empty { display: none; }
.actress-pop-load { padding: var(--sp-3); text-align: center; }
.ap-head { display: flex; align-items: center; gap: var(--sp-3); }
.ap-av { width: 56px; height: 56px; border-radius: 50%; object-fit: cover; background: var(--c-surface-2); border: 2px solid var(--c-line); flex: none; }
.ap-id { min-width: 0; }
.ap-name { font-weight: 650; color: var(--c-text); }
.ap-alias { font-size: var(--fs-xs); color: var(--c-text-3); margin-top: 1px; }
.ap-attr { display: flex; flex-wrap: wrap; gap: 3px 12px; margin-top: var(--sp-2); font-size: var(--fs-sm); color: var(--c-text-2); }
.ap-text { margin-top: var(--sp-2); font-size: var(--fs-sm); color: var(--c-text-2); line-height: 1.6; white-space: pre-line; max-height: 9em; overflow-y: auto; }
.ap-none { padding: var(--sp-2) 0; font-size: var(--fs-sm); color: var(--c-text-3); }
.fade-enter-active, .fade-leave-active { transition: opacity .12s ease; }
.fade-enter-from, .fade-leave-to { opacity: 0; }

.dd-tabs { padding: 0 var(--sp-5); align-items: center; gap: var(--sp-2); border-top: 1px solid var(--c-line); }
.dd-pane { padding: var(--sp-4) var(--sp-5) var(--sp-6); }

.plot { line-height: 1.8; color: var(--c-text-2); white-space: pre-wrap; }
.plot-src {
  margin: 6px 0 0; font-size: var(--fs-sm); color: var(--c-text-3);
}
/* 元数据翻译：标题译文 / 简介译文（原文不动，可切换回原文） */
.dd-tr-title { display: flex; align-items: baseline; gap: 6px; font-size: var(--fs-sm); color: var(--c-text-2); line-height: 1.5; min-width: 0; }
.dd-tr-text { overflow-wrap: anywhere; }
.dhi-tr { margin-top: 2px; font-size: 12px; color: rgba(255, 255, 255, .9); line-height: 1.4; text-shadow: 0 1px 3px rgba(0, 0, 0, .6); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.dhi-tr-tag { display: inline-block; margin-right: 6px; padding: 0 4px; border-radius: 4px; background: rgba(255, 255, 255, .22); font-size: 11px; vertical-align: 1px; }
.plot-tr { display: flex; flex-direction: column; gap: 6px; }
.plot-tr-head { display: flex; align-items: center; gap: 6px; }
.plot-tr-lang { font-size: var(--fs-sm); color: var(--c-text-3); }
.meta-tr-bar { margin-top: 8px; align-items: center; }
.meta-tr-top { margin: 4px 0 2px; align-items: center; }
/* 冷归档提示条：离线时描红，并保留单部回迁入口（离线时点击会由后端给出原因） */
.cold-box { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 8px 10px; margin-bottom: 10px; border: 1px solid var(--c-line); border-radius: 8px; background: var(--c-surface-2); font-size: var(--fs-sm); }
.cold-box.off { border-color: var(--c-err, #f85149); }
.cold-box-root { min-width: 0; flex: 1; }

/* 详情页轻量 AI：一句话动作 + 就地确认，不进工作台 */
.aiq { margin-top: var(--sp-3); display: flex; flex-direction: column; gap: 8px; }
.aiq-need { margin: 0; font-size: var(--fs-sm); color: var(--c-text-3); line-height: 1.7; }
.aiq-need-box { display: flex; flex-direction: column; gap: 6px; }
/* 对白提取独立块：任何状态常显（本地 Whisper，不依赖 AI 开关与字幕） */
.ai-dialog-sec { border-top: 1px dashed var(--c-line); margin-top: var(--sp-3); padding-top: var(--sp-3); display: flex; flex-direction: column; gap: 8px; }
.ai-dialog-head { display: flex; align-items: baseline; gap: 10px; }
.ai-dialog-head .hint { margin: 0; }
/* 提取时长选择：跟着内容宽度，不要撑满一行 */
.asr-limit { width: auto; min-width: 132px; }
.aiq-bar {
  height: 4px; border-radius: 999px; overflow: hidden;
  background: var(--c-surface-2); border: 1px solid var(--c-line);
}
.aiq-bar > span { display: block; height: 100%; background: var(--c-primary); transition: width .3s; }
.aiq-dlg {
  margin: 0; padding: 8px; max-height: 200px; overflow: auto;
  background: var(--c-surface); border: 1px solid var(--c-line); border-radius: var(--r-sm);
  font-size: 11px; line-height: 1.6; color: var(--c-text-2);
  white-space: pre-wrap; word-break: break-word;
}
.aiq-err { margin: 0; font-size: var(--fs-sm); color: var(--c-err); }
.aiq-compare { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; align-items: start; }
.aiq-compare .hstack { grid-column: 1 / -1; }
.aiq-col {
  min-width: 0; padding: 8px 10px; border-radius: var(--r-md);
  border: 1px solid var(--c-line); background: var(--c-surface);
}
.aiq-col.new { border-color: var(--c-primary); }
.aiq-col-head {
  display: flex; align-items: center; gap: 6px; margin-bottom: 4px;
  font-size: var(--fs-xs); color: var(--c-text-3);
}
.aiq-text {
  margin: 0; font-size: var(--fs-sm); line-height: 1.75; color: var(--c-text-2);
  white-space: pre-wrap; max-height: 220px; overflow: auto;
}
.aiq-ask { display: flex; flex-direction: column; gap: 6px; }
.aiq-ask-row { display: flex; align-items: center; gap: 8px; }
.aiq-ask-row .inp { flex: 1; min-width: 0; }
.aiq-answer { display: flex; flex-direction: column; gap: 6px; }
.aiq-refs { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.aiq-ref {
  padding: 2px 7px; border-radius: 999px; cursor: pointer; font-size: 11px;
  font-variant-numeric: tabular-nums; border: 1px solid var(--c-line);
  background: var(--c-surface); color: var(--c-primary);
}
.aiq-ref:hover { border-color: var(--c-primary); }
@media (max-width: 720px) { .aiq-compare { grid-template-columns: 1fr; } }
/* AI 字幕翻译控件与产物列表 */
.ai-sub { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
.ai-sub .inp.tiny { padding: 3px 8px; font-size: var(--fs-sm); }
.ai-sub-bi { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-sm); color: var(--c-text-2); }
.ai-sub-bi input { accent-color: var(--c-primary); }
.ai-subs { margin-top: 6px; }
/* DLNA 投屏弹窗与状态 */
.cast-mask {
  position: fixed; inset: 0; z-index: 1200;
  background: rgba(0,0,0,.62); backdrop-filter: blur(3px);
  display: flex; align-items: center; justify-content: center; padding: 18px;
}
.cast-box {
  width: min(420px, 94vw); max-height: 82vh; overflow: auto;
  padding: 16px; border-radius: 12px;
  background: var(--c-surface); border: 1px solid var(--c-line);
  box-shadow: 0 18px 50px rgba(0,0,0,.5);
}
.cast-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px; }
.cast-list { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
.cast-item {
  display: flex; flex-direction: column; align-items: flex-start; gap: 2px;
  padding: 9px 11px; border-radius: 8px; text-align: left; cursor: pointer;
  background: var(--c-surface-2); border: 1px solid var(--c-line); color: var(--c-text);
}
.cast-item:hover { border-color: var(--c-primary); }
.cast-add { display: flex; align-items: center; gap: 8px; margin-top: 10px; }
.cast-add .inp { flex: 1; min-width: 0; }
.cast-on { color: var(--c-primary); font-weight: 600; }
.version-cell { display: flex; flex-wrap: wrap; gap: 4px; }
.version-warn { color: var(--c-warn); }
/* 刮削预览：逐字段差异 + 字段锁 */
.preview-box { width: min(680px, 96vw); }
.pv-srcs { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0 10px; }
.pv-src {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 1px 7px; border-radius: var(--r-full);
  border: 1px solid var(--c-line); font-size: var(--fs-xs);
  color: var(--c-text-2); background: var(--c-surface-2);
}
.pv-src.k-ok { border-color: var(--c-ok); color: var(--c-ok); }
.pv-src.k-miss, .pv-src.k-skip { opacity: .6; }
.pv-src.k-blocked, .pv-src.k-parse_err { border-color: var(--c-err); color: var(--c-err); }
.pv-src.k-neterr { border-color: var(--c-warn); color: var(--c-warn); }
.pv-fields {
  display: flex; flex-direction: column; gap: 8px;
  max-height: 48vh; overflow: auto; margin: 6px 0; padding-right: 2px;
}
.pv-field {
  padding: 8px 10px; border-radius: var(--r-md);
  border: 1px solid var(--c-line); background: var(--c-surface-2);
}
.pv-field.changed { border-color: var(--c-primary-line); }
.pv-field.locked { background: var(--c-surface-3); }
.pv-field-head { display: flex; align-items: center; gap: 8px; font-size: var(--fs-sm); }
.pv-source { font-size: var(--fs-xs); color: var(--c-text-3); }
.pv-lock.on { color: var(--c-warn); border-color: var(--c-warn); }
.pv-vals {
  display: flex; align-items: flex-start; gap: 8px; flex-wrap: wrap;
  margin-top: 4px; font-size: var(--fs-sm); line-height: 1.5;
}
.pv-cur { color: var(--c-text-3); text-decoration: line-through; }
.pv-arrow { color: var(--c-text-3); }
.pv-new { color: var(--c-text); word-break: break-word; }
.pv-img {
  display: block; width: 88px; height: 120px; margin-top: 6px;
  object-fit: cover; border-radius: var(--r-sm); border: 1px solid var(--c-line);
  background: var(--c-bg-2);
}
.pv-apply {
  display: inline-flex; align-items: center; gap: 5px;
  margin-top: 6px; font-size: var(--fs-sm); color: var(--c-text-2); cursor: pointer;
}
.pv-apply input { accent-color: var(--c-primary); }
/* AI 已就绪时入口按钮高亮，未启用时保持中性外观 */
.ai-entry-on { border-color: var(--c-primary); color: var(--c-primary); }

.ai-sub-row { display: flex; align-items: center; gap: 8px; padding: 4px 0; font-size: var(--fs-sm); }
/* 整行可点：点行 = 打开内嵌播放器并从这个标记起点开始播；悬停只做轻提示 */
.dd-marker {
  display: flex; align-items: center; gap: 8px;
  padding: 5px 6px; margin-bottom: 4px; border-radius: var(--r-sm);
  font-size: var(--fs-sm); background: var(--c-surface);
  border: 1px solid transparent;
  cursor: pointer;
  transition: background-color .12s ease, border-color .12s ease;
}
.dd-marker:hover { background: var(--c-surface-3); border-color: var(--c-primary-line); }
.dd-marker:focus-visible { outline: 2px solid var(--c-primary-line); outline-offset: -2px; }
.dd-marker.primary { border-color: rgba(255, 200, 40, .45); }
/* 缩略图容器：静态图与预览短片同尺寸，悬停时短片顶替静态图 */
.dd-marker-thumb {
  flex: none; width: 64px; height: 38px; border-radius: var(--r-sm);
  overflow: hidden; background: var(--c-bg-2, rgba(0,0,0,.35));
}
.dd-marker-thumb img,
.dd-marker-thumb video { display: block; width: 100%; height: 100%; object-fit: cover; }
.dd-marker-thumb .ph {
  display: flex; align-items: center; justify-content: center;
  width: 100%; height: 100%;
  color: var(--c-text-3); font-size: 12px;
}
.dd-marker-main {
  flex: 1; min-width: 0; display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
}
.dd-marker-time { flex: none; font-variant-numeric: tabular-nums; }
.dd-marker-label { flex: 0 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dd-marker-tag {
  appearance: none; cursor: pointer;
  padding: 0 5px; border-radius: var(--r-sm); font-size: var(--fs-xs);
  border: 1px solid transparent;
  color: var(--c-text-3); background: var(--c-bg-2, rgba(255,255,255,.06));
}
.dd-marker-tag:hover { color: var(--c-text); border-color: var(--c-primary-line); }
.dd-marker-star {
  flex: none; width: 22px; height: 22px; border: 0; border-radius: var(--r-sm);
  background: transparent; color: var(--c-text-3); cursor: pointer; font-size: 13px;
}
.dd-marker-star.on { color: #f5b301; }
.dd-marker-star:hover { background: var(--c-bg-2, rgba(255,255,255,.08)); }
.note-box {
  margin-top: var(--sp-3); padding: var(--sp-3);
  background: var(--c-surface); border-radius: var(--r-md);
  border-left: 3px solid var(--c-warn);
  font-size: var(--fs-md);
}
.note-box p { color: var(--c-text-2); margin-top: 4px; }
.mt { margin-top: var(--sp-3); }
.mb { margin-bottom: var(--sp-3); }

.edit-form { display: flex; flex-direction: column; gap: var(--sp-3); max-width: 620px; }
.edit-form .two { display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-3); }

.pv-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: var(--sp-3); }
.pv-grid img { width: 100%; border-radius: var(--r-sm); cursor: zoom-in; background: var(--c-surface-2); }

.sim-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: var(--sp-3); }
.sim { cursor: pointer; }
.sim img { width: 100%; aspect-ratio: 2/3; object-fit: cover; border-radius: var(--r-sm); background: var(--c-surface-2); transition: transform var(--t-base); }
.sim:hover img { transform: translateY(-2px); box-shadow: var(--sh-2); }
.sim-t { font-size: var(--fs-xs); color: var(--c-text-2); margin-top: 4px; }
.sim-play {
  position: absolute; top: 6px; right: 6px;
  width: 30px; height: 30px; border: 0; border-radius: 50%;
  display: flex; align-items: center; justify-content: center;
  background: rgba(0, 0, 0, 0.55); color: #fff; font-size: 13px; line-height: 1;
  cursor: pointer; opacity: 0; transform: scale(0.9); transition: opacity var(--t-base), transform var(--t-base);
  backdrop-filter: blur(2px);
}
.sim { position: relative; }
.sim:hover .sim-play, .sim:focus-within .sim-play { opacity: 1; transform: scale(1); }
.sim-play:hover { background: var(--c-accent, #e0457b); }
@media (hover: none) { .sim-play { opacity: 1; transform: scale(1); } }

/* 窄屏：相似推荐侧栏移到主区下方，全宽；各自独立滚动，避免覆盖/重叠 */
@media (max-width: 1100px) {
  .drawer-body { flex-direction: column; }
  .dd-content { flex: 1 1 auto; min-height: 0; }
  .dd-similar-rail { flex: none; width: auto; border-left: 0; border-top: 1px solid var(--c-line); max-height: 42vh; }
  .rail-list { flex-direction: row; flex-wrap: wrap; }
  .rail-list .sim { width: 112px; }
}

.ftable { width: 100%; border-collapse: collapse; font-size: var(--fs-md); }
.ftable th, .ftable td { text-align: left; padding: var(--sp-2); border-bottom: 1px solid var(--c-line); }
.ftable th { color: var(--c-text-3); font-size: var(--fs-sm); font-weight: 500; }
.ftable .fname { max-width: 420px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

/* 在线来源：一张卡一个来源，状态与操作都收在卡内 */
.src-tab-count { margin-left: var(--sp-1); font-size: var(--fs-xs); color: var(--c-text-3); }
.src-entries {
  display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2);
  border: 1px solid var(--c-line); border-radius: var(--r-md);
  padding: var(--sp-2) var(--sp-3); margin-bottom: var(--sp-3);
}
.src-tag {
  font-size: var(--fs-xs); color: var(--c-text-3); white-space: nowrap;
  border: 1px solid var(--c-line); border-radius: var(--r-md); padding: 0 6px;
}
.src-entry {
  display: inline-flex; align-items: center; gap: var(--sp-2); max-width: 100%;
  text-decoration: none; color: inherit;
  border: 1px solid var(--c-line); border-radius: var(--r-md); padding: 2px 8px;
}
.src-entry:hover { border-color: var(--c-text-3); }
.src-path { font-size: var(--fs-xs); color: var(--c-text-3); max-width: 320px; }
.src-open { color: var(--c-text-3); }
/* 来源多时不要挤成一坨：列表自身滚动，操作区跟着每条来源走 */
.src-list { display: flex; flex-direction: column; gap: var(--sp-3); max-height: min(52vh, 560px); overflow-y: auto; padding-right: 4px; }
.src-row {
  display: flex; flex-direction: column; gap: var(--sp-2);
  border: 1px solid var(--c-line); border-radius: var(--r-md); padding: var(--sp-3);
}
.src-row.off { opacity: .62; }
.src-top { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
/* 画质徽标用等宽数字，来源多时竖排也不会跳动 */
.src-top .badge.q { font-variant-numeric: tabular-nums; }
.src-site { max-width: 260px; font-size: var(--fs-md); }
.src-url { font-size: var(--fs-sm); color: var(--c-text-2); font-family: monospace; }
.src-meta { display: flex; flex-wrap: wrap; gap: var(--sp-3); font-size: var(--fs-xs); color: var(--c-text-3); }
.src-warn { color: var(--c-warn); }
.src-note { font-size: var(--fs-sm); color: var(--c-warn); }
.src-actions { gap: var(--sp-2); }
.src-form {
  display: flex; flex-direction: column; gap: var(--sp-2);
  border: 1px solid var(--c-line); border-radius: var(--r-md);
  padding: var(--sp-3); margin-bottom: var(--sp-4);
}
.src-form .inp { max-width: 100%; }

.danger-zone {
  margin-top: var(--sp-6); padding: var(--sp-3);
  border: 1px solid var(--c-err-soft); border-radius: var(--r-md);
  display: flex; flex-direction: column; gap: var(--sp-2);
}
.danger-zone b { color: var(--c-err); font-size: var(--fs-sm); }

.dd-loading { flex: 1; display: grid; place-items: center; }

.lightbox {
  position: fixed; inset: 0; z-index: var(--z-toast);
  background: #000;
  display: flex; align-items: center; justify-content: center;
  padding: 0;
  animation: fade-in var(--t-base);
  overflow: hidden;
}
/* 背景层：当前图自身铺满 + 重模糊压暗，形成「沉浸式」环境光，而不是纯黑边 */
.lb-bg {
  position: absolute; inset: -60px;
  background-size: cover; background-position: center;
  filter: blur(46px) brightness(.42) saturate(1.2);
  transform: scale(1.1);
  pointer-events: none; z-index: 0;
}
/* 整组预览图：左右翻页 + 计数 + 底部缩略图，避免一次只能看一张 */
.lb-box { position: relative; z-index: 1; display: flex; flex-direction: column;
  align-items: center; gap: 0; max-width: 100%; max-height: 100%; min-height: 0; }
/* 广告证据图弹层：抽帧缩略图墙按宽度铺满，红框含义见 adcheck.py */
.ad-mask {
  position: fixed; inset: 0; z-index: 80; background: rgba(0, 0, 0, .82);
  display: flex; align-items: center; justify-content: center; padding: 24px;
}
.ad-box {
  max-width: min(1500px, 96vw); max-height: 92vh; overflow: auto;
  background: var(--c-surface); border-radius: var(--r-md, 12px); padding: 12px;
}
.ad-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; gap: 16px; }
.ad-box img { display: block; width: 100%; height: auto; border-radius: 6px; }
.lb-main { display: flex; align-items: center; gap: 10px; min-width: 0; overflow: hidden; }
/* 按图片自身比例撑满可用高度：竖图不再被塞进宽盒子导致左右大片黑边；
   宽度给上限，超宽图（2.4:1 等）也能整幅显示 */
.lb-main img {
  height: calc(100vh - 28px);
  width: auto; max-width: min(98vw, 2600px);
  object-fit: contain; border-radius: 6px; cursor: zoom-in;
  transition: transform .12s ease-out; touch-action: none; user-select: none;
}
.lb-main img.zoomed { cursor: grab; transition: none; }
.lb-main img.zoomed:active { cursor: grabbing; }
.lb-nav {
  position: absolute; top: 50%; transform: translateY(-50%);
  flex: 0 0 auto; width: 44px; height: 44px; border-radius: 50%; z-index: 3;
  border: 1px solid rgba(255,255,255,.28); background: rgba(0,0,0,.45);
  color: #fff; font-size: 22px; line-height: 1; cursor: pointer;
}
.lb-nav:hover { background: rgba(255,255,255,.16); }
.lb-main .lb-nav:first-of-type { left: 10px; }
.lb-main .lb-nav:last-of-type { right: 10px; }
/* 关闭按钮：右上角常驻，任何尺寸屏幕都一眼可见 */
.lb-close {
  position: absolute; top: 14px; right: 16px; width: 44px; height: 44px;
  border-radius: 50%; border: 1px solid rgba(255,255,255,.35);
  background: rgba(0,0,0,.55); color: #fff; font-size: 20px; line-height: 1;
  cursor: pointer; z-index: 2; transition: background var(--t-fast), transform var(--t-fast);
}
.lb-close:hover { background: rgba(255,255,255,.2); transform: scale(1.06); }
.lb-count {
  color: rgba(255,255,255,.72); font-size: 12px; font-variant-numeric: tabular-nums;
  position: fixed; left: 16px; top: 16px; z-index: 2;
  background: rgba(0,0,0,.5); padding: 4px 8px; border-radius: 6px;
  opacity: 0; transition: opacity .2s ease;
}
.lightbox:hover .lb-count { opacity: 1; }
@media (hover: none) { .lb-count { opacity: 1; } }
/* 缩略图条浮在底部，不再挤占图片高度（图片可用高度 = 视口 - 120） */
.lb-thumbs {
  display: flex; gap: 6px; max-width: min(90vw, 1500px); overflow-x: auto; padding: 6px 8px;
  position: fixed; left: 50%; bottom: 14px; transform: translateX(-50%);
  background: rgba(0,0,0,.55); border-radius: 10px; backdrop-filter: blur(6px);
  z-index: 2; opacity: 0; transition: opacity .2s ease;
}
.lightbox:hover .lb-thumbs { opacity: 1; }
@media (hover: none) { .lb-thumbs { opacity: 1; } }
.lb-thumbs img {
  flex: 0 0 auto; width: 88px; height: 50px; object-fit: cover;
  border-radius: 4px; opacity: .55; cursor: pointer;
  border: 2px solid transparent; transition: opacity .15s, border-color .15s;
}
.lb-thumbs img:hover { opacity: .85; }
.lb-thumbs img.on { opacity: 1; border-color: var(--c-primary); }

@media (max-width: 640px) {
  .lb-nav { width: 34px; height: 34px; font-size: 18px; }
  .lb-main { gap: 6px; }
  .lb-main img { height: calc(100vh - 140px); max-width: 94vw; }
  .lb-thumbs img { width: 64px; height: 38px; }
  /* 触屏没有 hover，图标按钮放大到 40×40 更好点；桌面保持紧凑 */
  .dd-actions .dd-btns.icons > .btn { width: 40px; height: 40px; flex: 0 0 40px; }
  .dd-btns.icons > .btn .ic { width: 17px; height: 17px; }
}

@media (max-width: 760px) {
  .layout-split, .layout-compact { flex-direction: column; }
  .layout-split .dd-media, .layout-compact .dd-media { width: 100%; }
  .dd-hero img { max-height: 240px; }
  .edit-form .two { grid-template-columns: 1fr; }
}

/* 极窄屏（竖屏手机）：缩小封面与内边距，播放器铺满，避免横向溢出 */
@media (max-width: 480px) {
  .dd-top { gap: var(--sp-3); }
  .dd-hero img { max-height: 200px; }
  .dd-content { padding: var(--sp-3) var(--sp-3) var(--sp-10); }
  .dd-actions { gap: 5px; }
.dd-g-lbl { min-width: 30px; }
  .dd-actions .act { flex: 1 1 auto; }
}

/* 头部按钮贴近 drawer 顶边，tooltip 改为朝下显示，避免被顶边裁切 */
.drawer-head [data-tip]::after {
  bottom: auto; top: calc(100% + 6px);
}
/* 主区操作按钮（收藏/想看/已看/片单）上方有封面与标题，tooltip 改为朝下，避免被遮挡 */
.dd-actions [data-tip]::after {
  bottom: auto; top: calc(100% + 6px);
}
/* 片单弹窗内的新建行 */
.cp-new { display: flex; gap: var(--sp-2); padding: var(--sp-2) 0 0; margin-top: var(--sp-2); border-top: 1px dashed var(--c-line); }
.cp-new .tag-input { flex: 1; }

/* 标签区头部「管理全部标签」链接 + 通用小按钮 */
.link-btn { border: 0; background: transparent; color: var(--c-primary); cursor: pointer; font: inherit; font-size: var(--fs-sm); padding: 0 2px; }
.link-btn:hover { text-decoration: underline; }
.link-btn.danger { color: var(--c-danger, #e5484d); }
.dd-tags-head { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }

</style>
