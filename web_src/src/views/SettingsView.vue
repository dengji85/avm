<script setup>
import { ref, reactive, computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { state } from '../state.js'
import ExtPanel from '../components/ExtPanel.vue'
import BackupPanel from '../components/BackupPanel.vue'
import {
  API, getConfig, putConfig, listProviders, testScraper as apiTest, aiAsrStatus,
  parsePreview as apiParse, fsList, sniffCovers, extractAllCovers, csvUrl, cacheAvatars,
  fillActressAvatars, rescanLocalCovers, fetchActressProfile, getServerInfo, revealToken, rotateToken, checkUpdate,
  posterTaskStart, posterTaskState, posterTaskCancel,
  fsMounts,
  listPlugins, togglePlugin, regenAllPreviews, streamCacheStats, clearStreamCache,
  strmCacheStats, clearStrmCache,
  extStatus,
  listSessions, revokeSession, getAudit, logout as apiLogout, logoutAll as apiLogoutAll,
  setPin, privacyState, privacyLock, trustedDevices, revokeTrusted,
  totpStatus, totpSetup, totpEnable, totpDisable,
  listApiKeys, createApiKey, revokeApiKey,
  embyStatus, embyTest, embyRefresh, listSubtitleSources, tagRules,
  saveTagRules as apiSaveTagRules, testTagRules,
  getNotifyConfig, saveNotifyConfig, testNotify as apiTestNotify,
  getDesktop, setDesktop as apiSetDesktop, shutdownServer, applyUpdate, applyUpdateStatus,
  getLogSummary, listLogFiles, tailLog, clearLogs, setLogLevel, openLogDir,
  logDownloadUrl, diagnosticsUrl,
} from '../api.js'
import { toast, confirmDialog, fmtAgo, fmtDateTime, fmtSize, prettyHostPath, setSiteTitle, isLocalHost } from '../utils.js'
import { useTasks } from '../composables/useTasks.js'
import { basicOnly, setBasicOnly, resetGuide } from '../composables/useGuide.js'
import { aiWorkspace } from '../composables/aiWorkspace.js'
import { LANGUAGES, i18nState, setLang } from '../i18n'
import { t } from '../i18n/index.js'

const { runScan, runScrape } = useTasks()

// 设置分组：常用 → 高级。代理是通用网络配置，不挂在「网页播放」里；
// 文件名解析属于工具，常用在线站点并入「刮削」。
const TABS = [
  ['general', 'settings.tab.general'],
  ['library', 'settings.tab.library'],
  ['play', 'settings.tab.play'],
  ['scraper', 'settings.tab.scraper'],
  ['tags', 'settings.tab.tags'],
  ['subtitles', 'settings.tab.subtitles'],
  ['ingest', 'settings.tab.ingest'],
  ['notify', 'settings.tab.notify'],
  ['backup', 'settings.tab.backup'],
  ['remote', 'settings.tab.remote'],
  ['privacy', 'settings.tab.privacy'],
  ['ext', 'settings.tab.ext'],
  ['about', 'settings.tab.about'],
]
/* 新手「基础模式」：设置页有 10 组上百项，先只给最需要动的三组。
   从别的页面跳到被折叠的高级标签时自动退出基础模式，避免点了没反应。 */
const BASIC_TABS = ['library', 'scraper', 'ext', 'about']
const visibleTabs = computed(() => basicOnly.value ? TABS.filter((x) => BASIC_TABS.includes(x[0])) : TABS)
/* 左栏图标：让 9 组设置有稳定的视觉锚点，扫读比逐行读字快 */
/* 分类图标：统一的线性 SVG path（stroke=currentColor），跟随选中态配色 */
const TAB_ICONS = {
  general: 'M4 7h16M4 12h16M4 17h16M9 5v4M15 10v4M8 15v4',
  play: 'M8 5.5v13l10.5-6.5z',
  library: 'M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
  scraper: 'M10.5 3a7.5 7.5 0 1 0 4.7 13.4l4.7 4.7 1.4-1.4-4.7-4.7A7.5 7.5 0 0 0 10.5 3zm0 2a5.5 5.5 0 1 1 0 11 5.5 5.5 0 0 1 0-11z',
  tags: 'M3 12l9-9h6a3 3 0 0 1 3 3v6l-9 9zM16 8h.01',
  subtitles: 'M4 5h16a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H9l-5 3V6a1 1 0 0 1 1-1zM7 10h6M7 13h9',
  ingest: 'M10 3a2 2 0 0 1 2 2v1h3.5a1.5 1.5 0 0 1 1.5 1.5V11h1a2 2 0 1 1 0 4h-1v3.5a1.5 1.5 0 0 1-1.5 1.5H12v-1a2 2 0 1 0-4 0v1H4.5A1.5 1.5 0 0 1 3 18.5V15H2a2 2 0 1 1 0-4h1V7.5A1.5 1.5 0 0 1 4.5 6H8V5a2 2 0 0 1 2-2z',
  notify: 'M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 0 1-3.4 0',
  backup: 'M4 5h16a1 1 0 0 1 1 1v3H3V6a1 1 0 0 1 1-1zM3 12h18v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1zM7 16h4',
  remote: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM3 12h18M12 3c2.5 2.5 3.5 5.5 3.5 9s-1 6.5-3.5 9c-2.5-2.5-3.5-5.5-3.5-9s1-6.5 3.5-9z',
  privacy: 'M6 10V7a6 6 0 0 1 12 0v3M5 10h14a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1zM12 15v2',
  ext: 'M3 8h18v12H3zM8 8V6a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 13h18M10 13v2h4v-2',
  about: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 11v6M12 7.5v.5',
}
const tab = ref('library')
/* 本机回环访问：不展示浏览器插件配对 / 安装入口（本地环境没有配对场景） */
const localMode = isLocalHost()
/* 其他页面（如解锁码提示条）可以请求直接打开某个标签 */
watch(() => state.settingsTab, (v) => {
  if (!v) return
  if (basicOnly.value && !BASIC_TABS.includes(v)) setBasicOnly(false)
  tab.value = v
  state.settingsTab = ''
}, { immediate: true })

/* 预置结构，避免异步加载前模板访问 undefined */
const cfg = reactive({
  library: { paths: [], min_size_mb: 0, ignore_keywords: [], video_extensions: [], missing_grace_days: 30, delete_to_recycle_bin: true },
  cover: { auto_local: false, download: false },
  media: { avatar_dir: 'avatars', fanart_dir: 'fanarts', avatar_download: false,
    fanart_download: true, poster_strategy: 'right', poster_dmm: true },
  // 导出到媒体目录的工具整体搬到了 维护页 → 导出（含其配置），这里只留 Emby 联动
  emby: {
    enabled: false, base_url: '', api_key: '', refresh_debounce_sec: 30,
  },
  scraper: {
    order: [], timeout: 20, delay_ms: 0, workers: 4, overwrite: false,
    chrome_debug_port: 9222,
    avwiki: { base_url: '', cookie: '', mirrors: [], direct: false },
    javbus: { base_url: '', cookie: '', mirrors: [], direct: false },
    javdb: { base_url: '', cookie: '', mirrors: [], direct: false },
    fc2db: { base_url: '', cookie: '', mirrors: [], direct: false },
    http_json: {}, http_html: {},
  },
  ffmpeg_path: '',
  previews_quality: 'smart',
  markers: { preview: true, preview_limit_mb: 200 },
  // 广告片检测阈值（判定逻辑与默认值见 app/adcheck.py）
  adcheck: { enabled: true, threshold_likely: 65, threshold_suspect: 35 },
  ai: { enabled: false, base_url: 'https://api.openai.com/v1', api_key: '', model: 'gpt-4o-mini', temperature: 0.4 },
  asr: { libs_dir: '', model_dir: '', tmp_dir: '', model: 'small', language: 'ja' },
  // 全局网络代理：刮削、封面、字幕、播放与验证共用一个出口
  network: { proxy: '' },
  stream: {
    auto_remux: true, strm_proxy: false, hls_direct: false,
    auto_renew: true, auto_renew_interval: 10, renew_cooldown: 30,
    browser_refresh: true, browser_timeout: 30,
    prefer_subtitle: true, prefer_quality: true, probe_media: true,
    cache_segments: true, cache_mb: 64,
    disk_cache: true, disk_cache_mb: 6144,
    prefetch_count: 20, prefetch_workers: 4, smart_egress: true,
    idle_prefetch: true, idle_prefetch_seconds: 300, idle_prefetch_workers: 2,
    idle_prefetch_mb: 512,
    strm_referer: '', strm_referer_mode: 'full', strm_user_agent: '', strm_extra_headers: {},
  },
  wiki: { languages: ['ja', 'zh'] },
  online_sites: [],
  // GET /config 不下发任何字幕源密钥；Key 输入只放在 subKeys 里，留空 = 不修改
  subtitles: {
    enabled: true, providers: [], search_timeout: 12, max_workers: 10,
    max_candidates: 24, cache_ttl: 300, max_variants: 4, custom_sources: [],
  },
  server: {
    session_idle_days: 7, session_abs_days: 30, session_persist: false,
    expose_docs: false, trusted_proxies: [], cors_origins: [],
  },
  // 浏览器接入：端点开关、来源验证与失效降级
  ingest: {
    enabled: true, allow_create: true, auto_scrape: true, verify_on_link: true,
    auto_failover: true, stale_ttl_hours: 6,
  },
  privacy: {
    idle_lock_minutes: 0, lock_unlock: 'token', panic_key: 'Ctrl+Shift+H',
    neutral_title: true, pause_when_hidden: true, lock_on_start: false,
    site_subtitle: '',
  },
  // 文件名标签规则（tag_rules.py）：开关、置信度、单条规则覆盖与国产词表
  tags: {
    derive_enabled: true, min_confidence: 30, rules: {},
    extra_studios: {}, extra_codes: {},
  },
})

/* 常见站点预设：首次进入或点「添加常见站点」时一次性补入。
   lower=true 表示跳转前把 {code} 转为小写（如 JavBus / 123av 的路径为小写番号）。 */
const PRESET_SITES = [
  { id: 'preset_javbus', name: 'JavBus', url: 'https://javbus.com/{code}', lower: true, kind: 'meta', enabled: true },
  { id: 'preset_javwiki', name: 'AV-Wiki', url: 'https://av-wiki.net/{code}/', kind: 'meta', enabled: true },
  { id: 'preset_javdb', name: 'JavDB', url: 'https://javdb.com/search?q={code}', lower: true, kind: 'meta', enabled: true },
  { id: 'preset_javlibrary', name: 'JavLibrary', url: 'https://www.javlibrary.com/cn/vl_searchbyid.php?keyword={code}', kind: 'meta', enabled: true },
  { id: 'preset_missav', name: '123av', url: 'https://123av.com/cn/v/{code}', lower: true, kind: 'watch', enabled: true },
  { id: 'preset_jable', name: 'Jable', url: 'https://jable.tv/videos/{code}/', lower: true, kind: 'watch', enabled: true },
]

const providers = reactive({ available: [], active: [] })
const provOn = reactive({})
/* 镜像地址输入框文本（保存 / 测试时转回数组，见 parseMirrors） */
const mirrorText = reactive({ avwiki: '', javbus: '', javdb: '', fc2db: '' })
/* 数据源参数跟随各自源展开（卡片内嵌），不再单独占一个面板 */
const PARAM_SOURCES = ['avwiki', 'javbus', 'javdb', 'fc2db', 'http_json', 'http_html']
const SRC_BASE_PH = {
  avwiki: 'https://av-wiki.net',
  javbus: 'https://www.javbus.com',
  javdb: 'https://javdb.com',
  fc2db: 'https://fc2db.net',
}
const expandedParams = reactive({})
function hasSourceParams(id) { return PARAM_SOURCES.includes(id) }
function toggleSourceParams(id) { expandedParams[id] = !expandedParams[id] }
function sourceBasePh(id) { return SRC_BASE_PH[id] || 'https://' }
function sourceCookiePh(id) {
  if (id === 'avwiki') return t('settings.cookieLoader')
  if (id === 'javbus') return t('settings.cookieOpt')
  return t('settings.cookieOpt2')
}
const saving = ref(false)
const loading = ref(false)

/* ---------------- 文件名标签规则 ---------------- */
const rulesList = ref([])
const ruleState = reactive({})
const extraStudiosText = ref('')
const extraCodesText = ref('')
const tagTestName = ref('')
const tagTestHits = ref([])
const tagTestMsg = ref('')
const tagTesting = ref(false)

function pairsToText(obj) {
  return Object.entries(obj || {}).map(([k, v]) => k + '=' + v).join('\n')
}
function textToPairs(text) {
  const out = {}
  for (const line of String(text || '').split(/\r?\n/)) {
    const s = line.trim()
    if (!s || s.startsWith('#')) continue
    const i = s.indexOf('=')
    if (i <= 0) continue
    const key = s.slice(0, i).trim()
    const value = s.slice(i + 1).trim()
    if (key && value) out[key] = value
  }
  return out
}
function syncTagRuleState() {
  const overrides = cfg.tags.rules || {}
  for (const rule of rulesList.value) {
    const patch = overrides[rule.id] || {}
    ruleState[rule.id] = {
      enabled: rule.enabled !== false,
      confidence: Number(
        patch.confidence != null ? patch.confidence
          : (rule.confidence != null ? rule.confidence : rule.default_confidence)) || 0,
      pattern: String(patch.pattern || rule.pattern || rule.default_pattern || ''),
    }
  }
}
async function loadTagRules() {
  try {
    const r = await tagRules()
    rulesList.value = (r && r.items) || []
  } catch (e) {
    rulesList.value = []
  }
  syncTagRuleState()
}
function rulePatternError(rule) {
  const pattern = String((ruleState[rule.id] || {}).pattern || '')
  if (!pattern) return ''
  try { new RegExp(pattern, 'i'); return '' } catch (e) { return e.message }
}
function resetRulePattern(rule) {
  if (ruleState[rule.id]) ruleState[rule.id].pattern = rule.default_pattern || ''
}
/** 把当前表单收敛成 PUT /tags/rules 需要的草稿；只提交与默认值不同的项。 */
function draftTags() {
  const rules = {}
  for (const rule of rulesList.value) {
    const st = ruleState[rule.id] || {}
    const patch = {}
    if (st.enabled === false) patch.enabled = false
    const conf = Math.max(0, Math.min(100, Math.round(Number(st.confidence) || 0)))
    if (conf !== Number(rule.default_confidence)) patch.confidence = conf
    const pattern = String(st.pattern || '').trim()
    if (pattern && pattern !== String(rule.default_pattern || '').trim()) {
      patch.pattern = pattern
    }
    if (Object.keys(patch).length) rules[rule.id] = patch
  }
  return {
    derive_enabled: !!cfg.tags.derive_enabled,
    min_confidence: Math.max(0, Math.min(100,
      Math.round(Number(cfg.tags.min_confidence) || 0))),
    rules,
    extra_studios: textToPairs(extraStudiosText.value),
    extra_codes: textToPairs(extraCodesText.value),
  }
}
async function saveTagRules() {
  if (!rulesList.value.length) {
    toast(t('settings.tagRuleEmpty'), 'err')
    return
  }
  const bad = rulesList.value.find((rule) => rulePatternError(rule))
  if (bad) {
    toast(t('settings.tagPatternInvalid', {
      id: bad.id, msg: rulePatternError(bad),
    }), 'err')
    return
  }
  saving.value = true
  try {
    await apiSaveTagRules(draftTags())
    toast(t('settings.tagRulesSaved'), 'ok')
    await load()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    saving.value = false
  }
}
async function runTagRuleTest() {
  const name = tagTestName.value.trim()
  if (!name) {
    toast(t('settings.tagTestRequired'), 'err')
    return
  }
  tagTesting.value = true
  tagTestMsg.value = ''
  tagTestHits.value = []
  try {
    const r = await testTagRules({ name, tags: draftTags() })
    tagTestHits.value = (r && r.items) || []
    if (r && r.derive_enabled === false) tagTestMsg.value = t('settings.tagTestDisabled')
    else if (!tagTestHits.value.length) tagTestMsg.value = t('settings.tagTestNone')
  } catch (e) {
    tagTestMsg.value = e.message
  } finally {
    tagTesting.value = false
  }
}

/* ---------------- 在线字幕源 ---------------- */
const subSources = ref([])
const subOn = reactive({})
// GET /config 不下发密钥：只在用户输入新值时才回写，留空 = 不修改
const subKeys = reactive({ opensubtitles_key: '', assrt_token: '' })
const SUB_KEY_OF = { opensubtitles: 'opensubtitles_key', assrt: 'assrt_token' }

async function loadSubSources() {
  try {
    const r = await listSubtitleSources()
    subSources.value = r.sources || []
    for (const s of subSources.value) subOn[s.id] = !!s.enabled
    subOn.custom = !!r.custom_enabled
    cfg.subtitles.custom_sources = (r.custom_sources || []).map((s) => {
      const f = s.fields || {}
      return {
        name: s.name || '', url: s.url || '', root: s.root || '',
        hosts: typeof s.hosts === 'string' ? s.hosts : (s.hosts || []).join(', '),
        enabled: s.enabled !== false,
        field_map: [f.name || 'name', f.url || 'url', f.lang || 'lang', f.ext || 'ext'].join(','),
      }
    })
  } catch (e) { /* 字幕源状态取不到不影响设置页其它分区 */ }
}

function addCustomSource() {
  cfg.subtitles.custom_sources.push({
    name: '', url: '', root: 'data', hosts: '', enabled: true,
    field_map: 'name,url,lang,ext',
  })
}

function saveSubtitles() {
  saving.value = true
  const num = (v, lo, hi, dft) => Math.max(lo, Math.min(hi, Number(v) || dft))
  const fieldsOf = (s) => {
    const p = String(s.field_map || 'name,url,lang,ext').split(',').map((x) => x.trim())
    return { name: p[0] || 'name', url: p[1] || 'url',
             lang: p[2] || 'lang', ext: p[3] || 'ext' }
  }
  const patch = {
    subtitles: {
      enabled: !!cfg.subtitles.enabled,
      // 源清单还没加载完时别把已有配置清空
      providers: subSources.value.length
        ? Object.keys(subOn).filter((k) => subOn[k])
        : (cfg.subtitles.providers || []),
      search_timeout: num(cfg.subtitles.search_timeout, 2, 60, 12),
      max_workers: num(cfg.subtitles.max_workers, 1, 32, 10),
      max_candidates: num(cfg.subtitles.max_candidates, 1, 100, 24),
      cache_ttl: num(cfg.subtitles.cache_ttl, 0, 86400, 300),
      max_variants: num(cfg.subtitles.max_variants, 1, 8, 4),
      custom_sources: (cfg.subtitles.custom_sources || [])
        .filter((s) => (s.name || '').trim() || (s.url || '').trim())
        .map((s) => ({
          name: (s.name || '').trim(), url: (s.url || '').trim(),
          root: (s.root || '').trim(), hosts: (s.hosts || '').trim(),
          enabled: s.enabled !== false, fields: fieldsOf(s),
        })),
    },
  }
  if (subKeys.opensubtitles_key.trim()) patch.subtitles.opensubtitles_key = subKeys.opensubtitles_key.trim()
  if (subKeys.assrt_token.trim()) patch.subtitles.assrt_token = subKeys.assrt_token.trim()
  return putConfig(patch).then(async () => {
    subKeys.opensubtitles_key = ''
    subKeys.assrt_token = ''
    await load()
    toast(t('settings.subSaved'), 'ok')
  }).catch((e) => toast(e.message, 'err')).finally(() => { saving.value = false })
}

/* 文本镜像（数组 ↔ 逗号串） */
const ignoreText = ref('')
const extText = ref('')
const watchDirsText = ref('')
const jsonText = ref('{}')
const htmlText = ref('{}')
const corsText = ref('')
const extraHeadersText = ref('{}')
/* 浏览器接入：专用令牌只显示一次，不写进 cfg / 不持久化到前端状态 */
const ingestKey = ref('')
const ingestKeyBusy = ref(false)

async function load() {
  loading.value = true
  try {
    const c = await getConfig()
    Object.assign(cfg, c)
    cfg.library = Object.assign({ paths: [], min_size_mb: 0, ignore_keywords: [], video_extensions: [], auto_scan_interval: 0, missing_grace_days: 30, delete_to_recycle_bin: true }, c.library)
    autoScan.value = Number(cfg.library.auto_scan_interval) > 0
    autoScanInterval.value = Number(cfg.library.auto_scan_interval) > 0 ? Number(cfg.library.auto_scan_interval) : 10
    cfg.cover = Object.assign({ auto_local: false, download: false }, c.cover)
    cfg.network = Object.assign({ proxy: '' }, c.network)
    cfg.stream = Object.assign(
      { auto_remux: true, strm_proxy: false, hls_direct: false,
        auto_renew: true, auto_renew_interval: 10, renew_cooldown: 30,
        browser_refresh: true, browser_timeout: 30,
        prefer_subtitle: true, prefer_quality: true, probe_media: true,
        cache_segments: true, cache_mb: 64,
        disk_cache: true, disk_cache_mb: 6144,
        prefetch_count: 20, prefetch_workers: 4, smart_egress: true,
        idle_prefetch: true, idle_prefetch_seconds: 300, idle_prefetch_workers: 2,
        idle_prefetch_mb: 512,
        strm_referer: '', strm_referer_mode: 'full',
        strm_user_agent: '', strm_extra_headers: {} },
      c.stream,
    )
    extraHeadersText.value = JSON.stringify(cfg.stream.strm_extra_headers || {}, null, 2)
    cfg.media = Object.assign(
      { avatar_dir: 'avatars', fanart_dir: 'fanarts', avatar_download: false, fanart_download: true },
      c.media,
    )
    cfg.emby = Object.assign(
      { enabled: false, base_url: '', api_key: '', refresh_debounce_sec: 30 },
      c.emby,
    )
    // 后端不下发 api_key，只能问「有没有设过」
    loadEmby()
    cfg.scraper = Object.assign(
      { order: [], timeout: 20, delay_ms: 0, workers: 4, overwrite: false, chrome_debug_port: 9222, avwiki: {}, javbus: {}, javdb: {}, fc2db: {}, http_json: {}, http_html: {} },
      c.scraper,
    )
    cfg.scraper.avwiki = Object.assign({ base_url: '', cookie: '', mirrors: [], direct: false }, cfg.scraper.avwiki)
    cfg.scraper.javbus = Object.assign({ base_url: '', cookie: '', mirrors: [], direct: false }, cfg.scraper.javbus)
    cfg.scraper.javdb = Object.assign({ base_url: '', cookie: '', mirrors: [], direct: false }, cfg.scraper.javdb)
    cfg.scraper.fc2db = Object.assign({ base_url: '', cookie: '', mirrors: [], direct: false }, cfg.scraper.fc2db)
    ;['avwiki', 'javbus', 'javdb', 'fc2db'].forEach((id) => {
      mirrorText[id] = (cfg.scraper[id].mirrors || []).join(', ')
    })
    cfg.wiki = Object.assign({ languages: ['ja', 'zh'] }, c.wiki)
    cfg.subtitles = Object.assign(
      { enabled: true, providers: [], search_timeout: 12, max_workers: 10,
        max_candidates: 24, cache_ttl: 300, max_variants: 4, custom_sources: [] },
      c.subtitles,
    )
    cfg.online_sites = Array.isArray(c.online_sites) ? c.online_sites : []
    // 首次使用（后端尚无任何站点配置）时，预填一组常见站点，用户可自由增删改
    if (!cfg.online_sites.length && !c.online_sites) {
      cfg.online_sites = PRESET_SITES.map((s) => ({ ...s }))
    }
    cfg.previews_quality = c.previews_quality || 'smart'
    cfg.markers = Object.assign({ preview: true, preview_limit_mb: 200 }, c.markers)
    cfg.adcheck = Object.assign(
      { enabled: true, threshold_likely: 65, threshold_suspect: 35 }, c.adcheck)

    ignoreText.value = (cfg.library.ignore_keywords || []).join(', ')
    extText.value = (cfg.library.video_extensions || []).join(', ')
    watchDirsText.value = (cfg.library.watch_dirs || []).join('\n')
    jsonText.value = JSON.stringify(cfg.scraper.http_json || {}, null, 2)
    htmlText.value = JSON.stringify(cfg.scraper.http_html || {}, null, 2)

    const pv = await listProviders()
    // 按用户已保存的 order 重排数据源。否则每次打开设置页都回到后端注册顺序，
    // 用户调整过的优先级（例如把本地 NFO 拖到最前）看起来就像没保存成功。
    const orderList = cfg.scraper.order || []
    const orderIdx = new Map(orderList.map((id, i) => [id, i]))
    providers.available = (pv.available || []).slice().sort((a, b) => {
      const ia = orderIdx.has(a.id) ? orderIdx.get(a.id) : Number.MAX_SAFE_INTEGER
      const ib = orderIdx.has(b.id) ? orderIdx.get(b.id) : Number.MAX_SAFE_INTEGER
      return ia - ib
    })
    providers.active = pv.active || []
    // 以真实生效列表（active）初始化开关，而不是只看 order：像 fc2db 这类
    // 靠兜底进入抓取链的源，虽然不在 order 里但实际启用中，之前会被误显示为关。
    providers.available.forEach((p) => { provOn[p.id] = providers.active.includes(p.id) })
    // 安全 / 会话配置（server 段）
    cfg.server = Object.assign(
      {
        session_idle_days: 7, session_abs_days: 30, session_persist: false,
        expose_docs: false, trusted_proxies: [], cors_origins: [],
        insecure_skip_verify: false,
      },
      c.server,
    )
    cfg.ingest = Object.assign(
      { enabled: true, allow_create: true, auto_scrape: true, verify_on_link: true,
        auto_failover: true, stale_ttl_hours: 6 },
      c.ingest,
    )
    corsText.value = (cfg.server.cors_origins || []).join(', ')
    trustedProxiesText.value = (cfg.server.trusted_proxies || []).join(', ')
    // 隐私保护（桌面防窥）
    cfg.privacy = Object.assign(
      {
        idle_lock_minutes: 0, lock_unlock: 'token', panic_key: 'Ctrl+Shift+H',
        neutral_title: true, pause_when_hidden: true, lock_on_start: false,
        site_subtitle: '',
      },
      c.privacy,
    )
    cfg.tags = Object.assign(
      { derive_enabled: true, min_confidence: 30, rules: {},
        extra_studios: {}, extra_codes: {} },
      c.tags,
    )
    extraStudiosText.value = pairsToText(cfg.tags.extra_studios)
    extraCodesText.value = pairsToText(cfg.tags.extra_codes)
    await loadTagRules()
    loadStreamCache()
    loadDiskCache()
    loadSecurity()
    loadAsr()
    loadExtStatus()
    loadSubSources()
    // 先拿到「是否已设置简单密码」，否则解锁方式下拉的校验会误判
    await loadPinStatus()
    state.config = cfg
  } catch (e) { toast(e.message, 'err') } finally { loading.value = false }
}

/* ---------------- 媒体库 ---------------- */
const autoScan = ref(false)
const autoScanInterval = ref(10)
async function saveLibrary() {
  saving.value = true
  try {
    const patch = {
      // ffmpeg_path 已迁到「AI 中心 → 扩展组件」编辑；这里不回写，避免用旧值覆盖
      previews_quality: cfg.previews_quality || 'smart',
      markers: {
        preview: !!cfg.markers.preview,
        preview_limit_mb: Math.max(0, Number(cfg.markers.preview_limit_mb) || 0),
      },
      adcheck: {
        enabled: !!cfg.adcheck.enabled,
        threshold_likely: Math.max(10, Math.min(100, Number(cfg.adcheck.threshold_likely) || 65)),
        threshold_suspect: Math.max(5, Math.min(100, Number(cfg.adcheck.threshold_suspect) || 35)),
      },
      library: {
        paths: cfg.library.paths || [],
        min_size_mb: Number(cfg.library.min_size_mb) || 0,
        ignore_keywords: ignoreText.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
        video_extensions: extText.value.split(/[,，]/).map((s) => s.trim().toLowerCase())
          .filter(Boolean).map((s) => (s.startsWith('.') ? s : '.' + s)),
        auto_scan_interval: autoScan.value ? Math.max(1, Number(autoScanInterval.value) || 10) : 0,
        missing_grace_days: Math.max(0, Number(cfg.library.missing_grace_days) || 0),
        delete_to_recycle_bin: !!cfg.library.delete_to_recycle_bin,
        watch_enabled: !!cfg.library.watch_enabled,
        watch_dirs: watchDirsText.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
        watch_interval_sec: Math.max(3, Number(cfg.library.watch_interval_sec) || 15),
        watch_auto_scrape: !!cfg.library.watch_auto_scrape,
      },
      cover: { auto_local: !!cfg.cover.auto_local, download: !!cfg.cover.download },
      media: {
        avatar_dir: (cfg.media.avatar_dir || 'avatars').toString().trim() || 'avatars',
        fanart_dir: (cfg.media.fanart_dir || 'fanarts').toString().trim() || 'fanarts',
        avatar_download: !!cfg.media.avatar_download,
        fanart_download: !!cfg.media.fanart_download,
        poster_strategy: cfg.media.poster_strategy || 'right',
        poster_dmm: cfg.media.poster_dmm !== false,
      },
    }
    await putConfig(patch)
    toast(t('settings.libSaved'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { saving.value = false }
}

/* 网络代理：所有出站请求共用这一个出口（通用 → 网络） */
async function saveNetwork() {
  try {
    await putConfig({ network: { proxy: (cfg.network.proxy || '').trim() } })
    toast(t('settings.libSaved'), 'ok')
  } catch (e) { toast(e.message, 'err'); load() }
}

/* ---------------- Emby 联动（导出工具整体搬到了维护页 → 导出） ---------------- */
const savingEmby = ref(false)

const embyHasKey = ref(false)
const embyMsg = ref('')
const testingEmby = ref(false)
const refreshingEmby = ref(false)

async function loadEmby() {
  try {
    const r = await embyStatus()
    embyHasKey.value = !!r.has_key
  } catch (e) { /* 非致命 */ }
}

async function saveEmby() {
  savingEmby.value = true
  try {
    const patch = {
      emby: {
        enabled: !!cfg.emby.enabled,
        base_url: (cfg.emby.base_url || '').toString().trim(),
        refresh_debounce_sec: Math.max(1, Number(cfg.emby.refresh_debounce_sec) || 30),
      },
    }
    // 留空 = 不修改已保存的 Key（后端也会剔除空串）
    const key = (cfg.emby.api_key || '').toString().trim()
    if (key) patch.emby.api_key = key
    await putConfig(patch)
    toast(t('settings.exportSaved'), 'ok')
    cfg.emby.api_key = ''
    await load()
  } catch (e) { toast(e.message, 'err') } finally { savingEmby.value = false }
}

async function doTestEmby() {
  testingEmby.value = true
  embyMsg.value = ''
  try {
    const r = await embyTest({ base_url: cfg.emby.base_url, api_key: cfg.emby.api_key })
    if (r.ok) {
      embyMsg.value = t('settings.embyOk', { v: [r.server_name, r.version].filter(Boolean).join(' ') })
      toast(embyMsg.value, 'ok')
    } else {
      embyMsg.value = r.error || t('settings.embyFail')
      toast(embyMsg.value, 'err')
    }
  } catch (e) {
    embyMsg.value = e.message
    toast(e.message, 'err')
  } finally {
    testingEmby.value = false
  }
}

async function doEmbyRefresh() {
  refreshingEmby.value = true
  try {
    const r = await embyRefresh()
    toast(r.ok ? t('settings.embyRefreshed') : (r.error || t('settings.embyFail')), r.ok ? 'ok' : 'err')
  } catch (e) { toast(e.message, 'err') } finally { refreshingEmby.value = false }
}

/* ---------------- 网页播放兼容（浏览器不认的容器 → 快速重封装） ---------------- */
const cacheMb = ref(0)
const clearingCache = ref(false)
async function loadStreamCache() {
  try {
    const r = await streamCacheStats()
    cacheMb.value = Math.round((r.bytes || 0) / 1024 / 1024)
  } catch (e) { /* 非致命 */ }
}
async function clearCacheNow() {
  clearingCache.value = true
  try {
    const r = await clearStreamCache()
    toast(t('settings.playCleared', { n: r.removed || 0 }), 'ok')
    await loadStreamCache()
  } catch (e) { toast(e.message, 'err') } finally { clearingCache.value = false }
}

/* 分片磁盘缓存的实际占用：改完上限能立刻看到效果，不用去 data/stream_cache 数文件 */
const diskUsedMb = ref(null)
const clearingDisk = ref(false)
async function loadDiskCache() {
  try {
    const r = await strmCacheStats()
    diskUsedMb.value = r.disk_on ? Math.round((r.disk_bytes || 0) / 104857.6) / 10 : null
  } catch (e) { diskUsedMb.value = null }
}

/* 清空分片缓存：上限调到几 GB 后，用户需要一个「立刻收回空间」的出口，
   否则只能自己去删 data/stream_cache 目录 */
async function clearDiskCache() {
  if (!await confirmDialog(t('settings.diskClear'), t('settings.diskClearConfirm'), { okText: t('settings.diskClear') })) return
  clearingDisk.value = true
  try {
    const r = await clearStrmCache()
    diskUsedMb.value = 0
    toast(t('settings.diskCleared', { n: r.removed || 0 }), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { clearingDisk.value = false }
}

/* ---------------- 登录与会话（安全，见 docs/安全与隐私设计.md） ---------------- */
const trustedProxiesText = ref('127.0.0.1, ::1')
const sessions = ref([])
const audit = ref([])
const savingSec = ref(false)

async function loadSecurity() {
  try {
    const r = await listSessions()
    sessions.value = r.items || []
  } catch (e) { sessions.value = [] }
  try {
    const a = await getAudit(30)
    audit.value = a.items || []
  } catch (e) { audit.value = [] }
  await Promise.all([loadTotp(), loadKeys()])
}

/* ---------------- 两步验证（TOTP） ---------------- */
const totp = reactive({ enabled: false, recovery_left: 0, pending: false })
const totpCodeInput = ref('')
const totpSetupInfo = ref(null)     // { secret, uri }
const totpQrSeq = ref(0)
const recoveryCodes = ref([])
const busyTotp = ref(false)
// 密钥由服务端暂存直接渲染，不经过 URL / 响应正文（避免进历史与反代日志）
// 前缀走 api.js 的 API 常量，避免子路径部署时这里漏改（表现为二维码静默 404）
const totpQrUrl = computed(() => `${API}/auth/totp/qr?_=${totpQrSeq.value}`)
onBeforeUnmount(() => {
  if (clockTimer) clearInterval(clockTimer)
  if (revealTimer) clearInterval(revealTimer)   // 令牌明文 30 秒倒计时，离开页面也要停
})

// 服务器时间：验证码对不上十有八九是手机时钟偏了，绑定面板里直接显示对比
const serverSkewMs = ref(0)
const clockNow = ref(Date.now())
let clockTimer = null
const serverClockText = computed(() => {
  const d = new Date(clockNow.value + serverSkewMs.value)
  const p = (n) => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
})
function startClock() {
  stopClock()
  clockNow.value = Date.now()
  clockTimer = setInterval(() => { clockNow.value = Date.now() }, 1000)
}
function stopClock() {
  if (clockTimer) clearInterval(clockTimer)
  clockTimer = null
}

/** 密钥按 4 位分组，便于手动输入（微软验证器手动添加时最好抄这个） */
function groupSecret(s) {
  return String(s || '').replace(/\s+/g, '').replace(/(.{4})/g, '$1 ').trim()
}

async function loadTotp() {
  try { Object.assign(totp, await totpStatus()) } catch (e) { /* 未登录等场景忽略 */ }
}

async function startTotpBind() {
  busyTotp.value = true
  try {
    const r = await totpSetup()
    totpSetupInfo.value = { secret: r.secret, uri: r.uri }
    totpCodeInput.value = ''
    totpQrSeq.value += 1
    // 与服务器时钟对齐（只是显示用，校验仍在服务端）
    serverSkewMs.value = r.server_time ? (r.server_time * 1000 - Date.now()) : 0
    startClock()
    await loadTotp()
  } catch (e) { toast(e.message, 'err') } finally { busyTotp.value = false }
}

function cancelTotpBind() {
  totpSetupInfo.value = null
  totpCodeInput.value = ''
  stopClock()
}

async function confirmTotpBind() {
  // 允许 123 456 / 123-456 / 全角数字，服务端会统一规整
  const code = (totpCodeInput.value || '').replace(/[^\d０-９]/g, '')
  if (!code) { toast(t('settings.totpCodePh'), 'err'); return }
  busyTotp.value = true
  try {
    const r = await totpEnable(code)
    recoveryCodes.value = r.recovery_codes || []
    totpSetupInfo.value = null
    totpCodeInput.value = ''
    stopClock()
    await loadTotp()
    toast(t('settings.totpOn'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { busyTotp.value = false }
}

async function disableTotp() {
  const code = (totpCodeInput.value || '').trim()
  if (!code) { toast(t('settings.totpCodePh'), 'err'); return }
  const ok = await confirmDialog(t('settings.totpDisable'), t('settings.totpDisableHint'), { danger: true, okText: t('settings.totpDisable') })
  if (!ok) return
  busyTotp.value = true
  try {
    await totpDisable(code)
    recoveryCodes.value = []
    totpCodeInput.value = ''
    await loadTotp()
    toast(t('settings.totpDisabled'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { busyTotp.value = false }
}

/* ---------------- 事务 API Key ---------------- */
const apiKeys = ref([])
const newKeyName = ref('')
const newKeyScope = ref('full')
const createdKey = ref('')
const busyKey = ref(false)

async function loadKeys() {
  try { const r = await listApiKeys(); apiKeys.value = r.items || [] } catch (e) { apiKeys.value = [] }
}

async function doCreateKey() {
  busyKey.value = true
  try {
    const r = await createApiKey((newKeyName.value || '').trim(), newKeyScope.value)
    createdKey.value = r.key || ''
    newKeyName.value = ''
    await loadKeys()
    toast(t('settings.keyCreated'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { busyKey.value = false }
}

async function doRevokeKey(id) {
  const ok = await confirmDialog(t('settings.keyRevoke'), t('settings.keyRevokeHint'), { danger: true, okText: t('settings.keyRevoke') })
  if (!ok) return
  try { await revokeApiKey(id); await loadKeys(); toast(t('settings.keyRevoked'), 'ok') }
  catch (e) { toast(e.message, 'err') }
}

/* ---------------- 浏览器接入 ---------------- */
async function saveIngest() {
  saving.value = true
  try {
    const origins = corsText.value.split(/[,，\n]/).map((s) => s.trim()).filter(Boolean)
    await putConfig({
      ingest: {
        enabled: !!cfg.ingest.enabled,
        allow_create: !!cfg.ingest.allow_create,
        auto_scrape: !!cfg.ingest.auto_scrape,
        verify_on_link: !!cfg.ingest.verify_on_link,
        auto_failover: !!cfg.ingest.auto_failover,
        stale_ttl_hours: Math.max(1, Math.min(168, Number(cfg.ingest.stale_ttl_hours) || 6)),
      },
      // CORS 由启动时注册的中间件读取，改动需重启服务；用户脚本无需配置
      server: { cors_origins: origins },
    })
    toast(t('settings.ingestSaved'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { saving.value = false }
}

/* 网页播放：基础项 + 高级项统一保存（替代原先分散在「媒体库」「浏览器接入」两处的保存） */
async function savePlayback() {
  let extra = {}
  try {
    extra = JSON.parse(extraHeadersText.value || '{}')
    if (!extra || typeof extra !== 'object' || Array.isArray(extra)) throw new Error('bad')
  } catch (e) { toast(t('settings.ingestHeadersBad'), 'err'); return }
  saving.value = true
  try {
    const clamp = (v, lo, hi, dft) => Math.max(lo, Math.min(hi, Number(v) || dft))
    await putConfig({
      stream: {
        auto_remux: !!cfg.stream.auto_remux,
        hls_direct: !!cfg.stream.hls_direct,
        strm_proxy: !!cfg.stream.strm_proxy,
        auto_renew: !!cfg.stream.auto_renew,
        probe_media: !!cfg.stream.probe_media,
        prefer_subtitle: !!cfg.stream.prefer_subtitle,
        prefer_quality: !!cfg.stream.prefer_quality,
        disk_cache: !!cfg.stream.disk_cache,
        disk_cache_mb: Math.max(0, Math.min(102400, Number(cfg.stream.disk_cache_mb) || 0)),
        auto_renew_interval: clamp(cfg.stream.auto_renew_interval, 2, 1440, 10),
        renew_cooldown: clamp(cfg.stream.renew_cooldown, 1, 1440, 30),
        browser_refresh: !!cfg.stream.browser_refresh,
        browser_timeout: clamp(cfg.stream.browser_timeout, 8, 120, 30),
        cache_segments: !!cfg.stream.cache_segments,
        cache_mb: Math.max(0, Math.min(2048, Number(cfg.stream.cache_mb) || 0)),
        prefetch_count: Math.max(0, Math.min(40, Number(cfg.stream.prefetch_count) || 0)),
        prefetch_workers: clamp(cfg.stream.prefetch_workers, 1, 8, 4),
        idle_prefetch: cfg.stream.idle_prefetch !== false,
        idle_prefetch_seconds: Math.max(0, Math.min(1800, Number(cfg.stream.idle_prefetch_seconds) || 0)),
        idle_prefetch_workers: clamp(cfg.stream.idle_prefetch_workers, 1, 4, 2),
        idle_prefetch_mb: Math.max(0, Math.min(4096, Number(cfg.stream.idle_prefetch_mb) || 0)),
        smart_egress: cfg.stream.smart_egress !== false,
        strm_referer: (cfg.stream.strm_referer || '').trim(),
        strm_referer_mode: cfg.stream.strm_referer_mode === 'origin' ? 'origin' : 'full',
        strm_user_agent: (cfg.stream.strm_user_agent || '').trim(),
        strm_extra_headers: extra,
      },
      scraper: {
        chrome_debug_port: clamp(cfg.scraper.chrome_debug_port, 1024, 65535, 9222),
      },
    })
    toast(t('settings.playSaved'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { saving.value = false }
}

async function createIngestKey() {
  ingestKeyBusy.value = true
  try {
    const r = await createApiKey(t('settings.ingestKeyName'), 'full')
    ingestKey.value = r.key || ''
    await loadKeys()
    toast(t('settings.keyCreated'), 'ok')
  } catch (e) { toast(e.message, 'err') }
  finally { ingestKeyBusy.value = false }
}

/* 关闭出站证书校验 = 失去中间人防护，属「降低安全性」的开关：
   勾选时先弹一次确认，取消就把勾选还原，避免误点。 */
async function onToggleInsecureTls(e) {
  const on = !!(e && e.target ? e.target.checked : cfg.server.insecure_skip_verify)
  if (!on) return
  const ok = await confirmDialog(
    t('settings.secInsecureTls'),
    t('settings.secInsecureTlsWarn'),
    { danger: true, okText: t('common.confirm') },
  )
  if (!ok) cfg.server.insecure_skip_verify = false
}

async function saveSecurity() {
  savingSec.value = true
  try {
    const list = trustedProxiesText.value.split(',').map((s) => s.trim()).filter(Boolean)
    await putConfig({
      server: {
        session_idle_days: Math.max(0, Number(cfg.server.session_idle_days) || 0),
        session_abs_days: Math.max(0, Number(cfg.server.session_abs_days) || 0),
        session_persist: !!cfg.server.session_persist,
        expose_docs: !!cfg.server.expose_docs,
        insecure_skip_verify: !!cfg.server.insecure_skip_verify,
        trusted_proxies: list,
      },
    })
    toast(t('settings.secSaved'), 'ok')
    await loadSecurity()
  } catch (e) { toast(e.message, 'err') } finally { savingSec.value = false }
}

/* ---------------- 隐私保护（桌面防窥） ---------------- */
/* 隐私设置改为「改动即自动保存」（debounce 500ms）：开关 / 下拉 / 数字输入
   都不必再滑到底部点按钮。简单密码属敏感输入，保留行内「设置 / 更新」按钮单独提交。 */
const savingPrivacy = ref(false)
let privacyTimer = null

async function savePrivacy(silent = true) {
  savingPrivacy.value = true
  try {
    await putConfig({
      privacy: {
        idle_lock_minutes: Math.max(0, Number(cfg.privacy.idle_lock_minutes) || 0),
        // 不在这里提交 lock_unlock：它由「设置/清除解锁码」接口维护。
        // 之前每次改空闲分钟数都会把它按前端旧值写回 token，导致设过 PIN 却又只给令牌输入框。
        panic_key: (cfg.privacy.panic_key || '').trim() || 'Ctrl+Shift+H',
        neutral_title: !!cfg.privacy.neutral_title,
        pause_when_hidden: !!cfg.privacy.pause_when_hidden,
        lock_on_start: !!cfg.privacy.lock_on_start,
        site_subtitle: String(cfg.privacy.site_subtitle || '').trim(),
      },
    })
    // 标题后缀改动立即生效（无需刷新）
    setSiteTitle(cfg.privacy.site_subtitle)
    // 让遮挡层立即重新读取配置（无需整页刷新）
    window.dispatchEvent(new CustomEvent('avm-privacy-changed'))
    if (!silent) toast(t('settings.secSaved'), 'ok')
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    savingPrivacy.value = false
  }
}

/* 保存只由控件事件（@change / @input）触发，不用 watch：
   watch 无法区分「用户改动」和「load() 重新赋值」，会在加载时误触发保存。 */
function scheduleSavePrivacy() {
  if (privacyTimer) clearTimeout(privacyTimer)
  privacyTimer = setTimeout(() => savePrivacy(true), 500)
}

/* 快速解锁码：明文只在提交瞬间传一次，服务端只保存 PBKDF2 哈希。
   设置成功后后端会同时把 unlock_mode 切到 pin；清除则回落到访问令牌。 */
const pinInput = ref('')
const showPin = ref(false)
const hasPin = ref(false)
const savingPin = ref(false)

async function loadPinStatus() {
  try {
    const st = await privacyState()
    hasPin.value = !!(st && st.has_pin)
  } catch (e) {
    // 读取失败时保持原值，避免误判成「尚未设置」
  }
}

async function savePin() {
  const v = pinInput.value.trim()
  if (v.length < 4) { toast(t('privacy.pinSetPh'), 'err'); return }
  savingPin.value = true
  try {
    const r = await setPin(v)
    hasPin.value = !!(r && r.has_pin)
    cfg.privacy.lock_unlock = hasPin.value ? 'pin' : 'token'
    pinInput.value = ''
    toast(t('privacy.pinSaved'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { savingPin.value = false }
}

async function clearPin() {
  savingPin.value = true
  try {
    await setPin('')
    hasPin.value = false
    cfg.privacy.lock_unlock = 'token'
    pinInput.value = ''
    toast(t('privacy.pinCleared'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { savingPin.value = false }
}

/* 立即锁定一次，验证解锁流程（刷新后由服务端返回锁屏页） */
async function testLock() {
  try {
    await privacyLock('manual')
    window.location.reload()
  } catch (e) { toast(e.message, 'err') }
}

/* 受信设备（「记住此设备 30 天」） */
const trusted = ref([])
async function loadTrusted() {
  try {
    const r = await trustedDevices()
    trusted.value = (r && r.items) || []
  } catch (e) { /* 未登录 / 旧版本后端：忽略 */ }
}
async function forgetTrusted() {
  const ok = await confirmDialog(t('privacy.trustedForget'), t('privacy.trustedForgetHint'),
    { danger: true, okText: t('privacy.trustedForget') })
  if (!ok) return
  try {
    const r = await revokeTrusted()
    trusted.value = []
    toast(t('privacy.trustedDone', { n: (r && r.revoked) || 0 }), 'ok')
  } catch (e) { toast(e.message, 'err') }
}

async function doLogout() {
  try {
    await apiLogout()
    toast(t('nav.loggedOut'), 'ok')
    setTimeout(() => window.location.reload(), 300)
  } catch (e) { toast(e.message, 'err') }
}

async function doLogoutAll() {
  const ok = await confirmDialog(t('settings.secLogoutAll'), t('settings.secSessionsHint'), { danger: true, okText: t('settings.secLogoutAll') })
  if (!ok) return
  try {
    await apiLogoutAll()
    setTimeout(() => window.location.reload(), 300)
  } catch (e) { toast(e.message, 'err') }
}

async function kickSession(id) {
  try {
    await revokeSession(id)
    toast(t('settings.secRevoke'), 'ok')
    await loadSecurity()
  } catch (e) { toast(e.message, 'err') }
}

/* 按当前密度档位重新生成全部预览图（改档后刷新已生成影片） */
const regenPv = ref(false)
async function regeneratePreviews() {
  if (!(await confirmDialog(
    t('settings.regenPreviewTitle'),
    t('settings.regenPreviewDesc'),
    { danger: true, okText: t('settings.regenPreviewOk') },
  ))) return
  regenPv.value = true
  try {
    await regenAllPreviews()
    toast(t('settings.regenPreviewStart'), 'ok')
  } catch (e) { toast(e.message, 'err') }
  finally { regenPv.value = false }
}

const newPath = ref('')

/* 容器里"已挂载的目录"：宿主机路径与容器内路径对不上，手输容易错，
   这里直接列出来点选（桌面环境 mounts 为空，界面不出现） */
const mounts = ref([])
const inContainer = ref(false)
async function loadMounts() {
  try {
    const r = await fsMounts()
    inContainer.value = !!r.in_container
    mounts.value = (r.items || []).filter((x) => x.target && x.target !== '/data')
  } catch (e) { /* 非容器 / 无权限：忽略 */ }
}
async function addMount(target) {
  const v = String(target || '').trim()
  if (!v) return
  if ((cfg.library.paths || []).includes(v)) { toast(t('settings.dirExists'), 'err'); return }
  cfg.library.paths.push(v)
  await saveLibrary()
}

async function addPath() {
  const v = newPath.value.trim()
  if (!v) return
  if ((cfg.library.paths || []).includes(v)) { toast(t('settings.dirExists'), 'err'); return }
  cfg.library.paths.push(v)
  newPath.value = ''
  await saveLibrary()
}
async function delPath(i) {
  const p = cfg.library.paths[i]
  if (!(await confirmDialog(t('settings.removeDirTitle'), t('settings.removeDirDesc') + '\n' + p, { danger: true, okText: t('settings.remove') }))) return
  cfg.library.paths.splice(i, 1)
  await saveLibrary()
}

/* 目录浏览器 */
const browser = reactive({ open: false, path: '', dirs: [] })
async function browse(p) {
  try {
    const d = await fsList(p || '')
    browser.path = d.path || ''
    browser.dirs = d.dirs || []
    browser.open = true
  } catch (e) { toast(e.message, 'err') }
}
function pickDir() {
  if (!browser.path) return
  newPath.value = browser.path
  browser.open = false
}

async function doSniff() {
  try {
    const r = await sniffCovers()
    toast(t('settings.coverCheck', { n: r.checked || 0, m: r.found || 0 }), 'ok')
  } catch (e) { toast(e.message, 'err') }
}

// 批量：为所有没有封面的影片从视频抽一帧作为封面
const extractingAll = ref(false)
async function doExtractAll() {
  if (!(await confirmDialog(
    t('settings.extractAllTitle'),
    t('settings.extractAllDesc'),
  ))) return
  extractingAll.value = true
  try {
    const r = await extractAllCovers()
    toast(t('settings.extractAllDone', { n: r.extracted || 0, f: r.failed || 0 }), 'ok')
  } catch (e) { toast(e.message, 'err') }
  finally { extractingAll.value = false }
}

// 重新运行首次启动引导：重置 setup_done 并弹出遮罩
async function rerunOnboarding() {
  const ok = await confirmDialog(
    t('settings.rerunOnboardingTitle'),
    t('settings.rerunOnboardingDesc'),
  )
  if (!ok) return
  try {
    await putConfig({ server: { setup_done: false } })
    state.config = state.config || {}
    state.config.server = Object.assign({}, state.config.server, { setup_done: false })
    resetGuide()              // 场景化首次提示也重新生效
    state.onboarded = false   // 触发 App.vue 遮罩重新出现
    toast(t('settings.rerunOnboardingDone'), 'ok')
  } catch (e) { toast(e.message, 'err') }
}

// 把仍是远程 URL 的女优头像批量下载落盘到自定义 avatar_dir
const cachingAvatars = ref(false)
async function doCacheAvatars() {
  if (!cfg.media.avatar_download) {
    toast(t('settings.avatarWarn'), 'warn')
    return
  }
  const ok = await confirmDialog(
    t('settings.avatarConfirmTitle'),
    t('settings.avatarConfirmDesc'),
    { danger: true, okText: t('settings.fill') },
  )
  if (!ok) return
  cachingAvatars.value = true
  try {
    const r = await cacheAvatars()
    toast(t('settings.avatarCached', { n: r.downloaded || 0, bad: r.failed || 0 }), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { cachingAvatars.value = false }
}

// 通过重新抓取已刮削影片的元数据，补全女优头像（落盘到本地），需联网+代理
const fillingAvatars = ref(false)
async function doFillActressAvatars() {
  const ok = await confirmDialog(
    t('settings.avatarFillConfirmTitle'),
    t('settings.avatarFillConfirmDesc'),
    { danger: true, okText: t('settings.fill') },
  )
  if (!ok) return
  fillingAvatars.value = true
  try {
    await fillActressAvatars()
    toast('已加入任务中心：女优头像抓取中…', 'ok')
  } catch (e) { toast(e.message, 'err') } finally { fillingAvatars.value = false }
}

// 用已启用的资料插件（如 JavBus 女优资料）补全女优文字档案（身高/三围/生日/出生地等）
const fetchingProfile = ref(false)
async function doFetchProfile() {
  const ok = await confirmDialog(
    t('settings.profileFetchConfirmTitle'),
    t('settings.profileFetchConfirmMsg'),
  )
  if (!ok) return
  fetchingProfile.value = true
  try {
    await fetchActressProfile(0)
    toast('已加入任务中心：女优资料抓取中…', 'ok')
  } catch (e) { toast(e.message, 'err') } finally { fetchingProfile.value = false }
}

// 重新嗅探本地已有的封面图片，命中则落盘写回（无需全量重扫）
const rescanningCovers = ref(false)
const posterMsg = ref('')
// 后台任务进度：大库（上千部）联网升级是分钟级，必须后台跑 + 轮询
const posterTask = reactive({
  running: false, total: 0, done: 0, percent: 0, message: '',
  generated: 0, skipped: 0, failed: 0, upgraded: 0,
})
const posterBusy = computed(() => posterTask.running)
let posterTimer = 0

function stopPosterPoll() {
  if (posterTimer) {
    clearInterval(posterTimer)
    posterTimer = 0
  }
}

async function pollPoster() {
  try {
    const s = await posterTaskState()
    Object.assign(posterTask, s)
    if (!s.running) {
      stopPosterPoll()
      posterMsg.value = s.message || ''
      if (s.total) toast(s.message, s.failed ? 'err' : 'ok')
    }
  } catch (e) {
    stopPosterPoll()
    posterTask.running = false
    posterMsg.value = e.message
  }
}

async function doGenPosters(force = false) {
  if (posterTask.running) return
  posterMsg.value = ''
  try {
    Object.assign(posterTask, await posterTaskStart(force, posterUpgrade.value))
    stopPosterPoll()
    posterTimer = setInterval(pollPoster, 800)
  } catch (e) {
    posterMsg.value = e.message
    toast(e.message, 'err')
  }
}

async function cancelGenPosters() {
  try {
    await posterTaskCancel()
  } catch (e) {
    toast(e.message, 'err')
  }
}

onBeforeUnmount(stopPosterPoll)

async function doRescanLocalCovers() {
  rescanningCovers.value = true
  try {
    const r = await rescanLocalCovers()
    toast(t('settings.coverFillDesc', { n: r.movies_scanned || 0, m: r.filled || 0, k: r.covers_after_empty || 0 }), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { rescanningCovers.value = false }
}

/* ---------------- 刮削 ---------------- */
async function saveScraper() {
  let hj, hh
  try { hj = JSON.parse(jsonText.value || '{}') } catch (e) { toast(t('settings.jsonInvalid') + e.message, 'err'); return }
  try { hh = JSON.parse(htmlText.value || '{}') } catch (e) { toast(t('settings.htmlInvalid') + e.message, 'err'); return }

  const order = providers.available.map((p) => p.id)
  const enabledOrder = providers.available.filter((p) => provOn[p.id]).map((p) => p.id)
  if (!enabledOrder.length) { toast(t('settings.atLeastOneSource'), 'err'); return }

  const parseMirrors = (s) => String(s || '').split(/[\s,;，；]+/).map((x) => x.trim()).filter(Boolean)
  const sourceWithMirrors = (id) => ({
    ...cfg.scraper[id], mirrors: parseMirrors(mirrorText[id]), enabled: !!provOn[id],
  })

  saving.value = true
  try {
    await putConfig({
      scraper: {
        order,
        timeout: Number(cfg.scraper.timeout) || 20,
        delay_ms: Number(cfg.scraper.delay_ms) || 0,
        workers: Math.max(1, Number(cfg.scraper.workers) || 1),
        overwrite: !!cfg.scraper.overwrite,
        local_nfo: { ...(cfg.scraper.local_nfo || {}), enabled: !!provOn.local_nfo },
        http_json: { ...hj, enabled: !!provOn.http_json },
        http_html: { ...hh, enabled: !!provOn.http_html },
        avwiki: sourceWithMirrors('avwiki'),
        javbus: sourceWithMirrors('javbus'),
        javdb: sourceWithMirrors('javdb'),
        fc2db: sourceWithMirrors('fc2db'),
      },
    })
    clearTestState()
    toast(t('settings.sourceSaved'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { saving.value = false }
}

/* ---------------- AI 增强 ---------------- */
// 此前该面板只画了 UI：模板里的 @click="save" 与 aiOk 在脚本中都未定义，
// 点保存没有任何反应（刷新后依旧显示关闭）。这里补齐真正的保存逻辑。
const aiOk = ref(null)

/* 语音对白提取（可选组件）的路径配置与环境探测 */
const asrInfo = ref(null)
async function loadAsr() {
  try {
    asrInfo.value = await aiAsrStatus()
  } catch (e) {
    asrInfo.value = null
  }
}

/** 打开独立的 AI 中心页（模型/提示词/任务/日志） */
function openAiCenter() {
  state.view = 'ai'
}

/** 「让助手改」：打开助手并预填一句话，具体改哪一项、改成什么由用户补充 */
function askAssistant() {
  aiWorkspace.askAssistant(t('settings.askAssistantPh'))
}

async function save() {
  saving.value = true
  aiOk.value = null
  try {
    await putConfig({
      // AI（模型池/提示词/任务/术语表）与语音组件已迁到 /ai，
      // 这里不再提交 ai/asr，避免用旧表单值覆盖 AI 中心的修改。
    })
    await loadAsr()
    aiOk.value = true
    toast(t('settings.aiSaved'), 'ok')
    await load()
  } catch (e) {
    aiOk.value = false
    toast(e.message, 'err')
  } finally {
    saving.value = false
  }
}

function moveProvider(id, dir) {
  const arr = providers.available
  const i = arr.findIndex((p) => p.id === id)
  const j = i + dir
  if (i < 0 || j < 0 || j >= arr.length) return
  arr.splice(j, 0, arr.splice(i, 1)[0])
  persistProvOrder()
}

/* ---------------- 数据源拖动排序（HTML5 DnD，触屏仍有 ↑/↓ 兜底） ---------------- */
const provDrag = reactive({ idx: -1, over: -1 })

function onProvDragStart(i, e) {
  provDrag.idx = i
  if (e.dataTransfer) {
    e.dataTransfer.effectAllowed = 'move'
    try { e.dataTransfer.setData('text/plain', String(i)) } catch { /* Firefox 需要 setData 才启动拖拽 */ }
  }
}

function onProvDragOver(i) {
  provDrag.over = i
}

function onProvDrop(i) {
  const from = provDrag.idx
  provDrag.idx = -1
  provDrag.over = -1
  if (from < 0 || from === i) return
  const arr = providers.available
  arr.splice(i, 0, arr.splice(from, 1)[0])
  persistProvOrder()
}

function onProvDragEnd() {
  provDrag.idx = -1
  provDrag.over = -1
}

async function persistProvOrder() {
  // 全量保存（含未启用的）：否则当时关闭的源会被挤出 order，之后打开开关也不生效
  const order = providers.available.map((p) => p.id)
  if (!order.length) return
  try {
    await putConfig({ scraper: { order } })
    toast(t('settings.sourceSaved'), 'ok')
  } catch (e) {
    toast(e.message, 'err')
  }
}

/* ---------------- 数据源体检（一键测试 / 单源测试） ---------------- */
const TEST_DEFAULT_CODE = 'SSIS-001'
const TEST_STATE_KEY = 'avm.scraperTest.v1'
function readTestState() {
  try {
    const raw = localStorage.getItem(TEST_STATE_KEY)
    const parsed = raw ? JSON.parse(raw) : null
    return parsed && typeof parsed === 'object' ? parsed : null
  } catch (e) { return null }
}
const savedTest = readTestState()
const testCode = ref((savedTest && typeof savedTest.inputCode === 'string' && savedTest.inputCode.trim()) || TEST_DEFAULT_CODE)
const testing = ref(false)
const testingId = ref('')
const testRan = ref(false)
const testResults = reactive({})
const testMeta = reactive({ code: '', codeSource: '', elapsed: 0, coverOk: false, coverUrl: '', summary: null })
/* 最近一次测试的时间戳；结果与测试番号一起存本地，刷新页面仍能看到上一轮结果 */
const testAt = ref(0)

function persistTestState() {
  try {
    localStorage.setItem(TEST_STATE_KEY, JSON.stringify({
      inputCode: testCode.value.trim(),
      at: testAt.value,
      ran: testRan.value,
      meta: { ...testMeta },
      results: { ...testResults },
    }))
  } catch (e) { /* 禁用 localStorage 时忽略，仅本次会话有效 */ }
}

function restoreTestState() {
  const d = readTestState()
  if (!d) return
  if (typeof d.inputCode === 'string' && d.inputCode.trim()) testCode.value = d.inputCode.trim()
  testAt.value = Number(d.at) || 0
  testRan.value = !!d.ran
  if (d.meta && typeof d.meta === 'object') Object.assign(testMeta, d.meta)
  if (d.results && typeof d.results === 'object') {
    Object.keys(d.results).forEach((k) => {
      const v = d.results[k]
      if (v && typeof v === 'object' && v.provider) testResults[k] = v
    })
  }
}

function clearTestState() {
  Object.keys(testResults).forEach((k) => { delete testResults[k] })
  testRan.value = false
  testMeta.code = ''
  testMeta.codeSource = ''
  testMeta.elapsed = 0
  testMeta.coverOk = false
  testMeta.coverUrl = ''
  testMeta.summary = null
  testAt.value = 0
  try { localStorage.removeItem(TEST_STATE_KEY) } catch (e) { /* ignore */ }
}
restoreTestState()

const STATUS_KEYS = {
  ok: 'stOk', blocked: 'stBlocked', neterr: 'stNeterr', miss: 'stMiss',
  skipped: 'stSkipped', disabled: 'stDisabled', parse_err: 'stParse',
}
const HINT_KEYS = {
  ok: 'thOk', disabled: 'thDisabled', kind_skip: 'thKindSkip', local: 'thLocal',
  not_configured: 'thNotConfigured', blocked_cookie: 'thBlockedCookie',
  blocked_rate: 'thBlockedRate', neterr_proxy: 'thNeterrProxy',
  neterr_direct: 'thNeterrDirect', neterr: 'thNeterr', miss: 'thMiss', parse: 'thParse',
}
const CHAN_KEYS = { mirror: 'chanMirror', direct: 'chanDirect', proxy: 'chanProxy', local: 'chanLocal' }
const testAtText = computed(() => {
  if (!testAt.value) return ''
  const d = new Date(testAt.value)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n) => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
})

function testStatusLabel(r) {
  return t('settings.' + (STATUS_KEYS[r && r.status] || 'stMiss'))
}
function testHint(r) {
  return t('settings.' + (HINT_KEYS[r && r.hint_key] || 'thMiss'))
}
function testChannel(r) {
  return r && r.channel ? t('settings.' + (CHAN_KEYS[r.channel] || 'chanDirect')) : ''
}
function testResultLine(r) {
  if (!r) return ''
  if (r.ok) {
    const f = r.fields || {}
    const bits = []
    const title = String(f.title || '')
    if (title) bits.push(title.length > 34 ? title.slice(0, 34) + '…' : title)
    if (Array.isArray(f.actresses) && f.actresses.length) bits.push(f.actresses.slice(0, 2).join(' / '))
    return bits.join(' · ')
  }
  const hint = testHint(r)
  const reason = r.reason && r.reason !== hint ? r.reason : ''
  return [reason, hint].filter(Boolean).join(' · ')
}
function testAttemptsTip(r) {
  const list = (r && r.attempts) || []
  if (list.length < 2) return ''
  return list.map((a) => {
    const chan = a.via === 'mirror' ? t('settings.chanMirror') : (a.route === 'proxy' ? t('settings.chanProxy') : t('settings.chanDirect'))
    const st = a.status ? `HTTP ${a.status}` : (a.error || 'fail')
    return `${a.host || ''} [${chan}] ${st}`
  }).join('\n')
}
const testSummaryItems = computed(() => {
  const s = testMeta.summary
  if (!s) return []
  const keys = ['ok', 'blocked', 'neterr', 'miss', 'skipped', 'disabled', 'parse_err']
  return keys.filter((k) => Number(s[k] || 0) > 0).map((k) => ({
    key: k,
    label: t('settings.' + (STATUS_KEYS[k] || 'stMiss')),
    count: Number(s[k]) || 0,
  }))
})

function buildScraperOverride() {
  const parse = (s) => String(s || '').split(/[\s,;，；]+/).map((x) => x.trim()).filter(Boolean)
  const src = (id) => ({ ...(cfg.scraper[id] || {}), mirrors: parse(mirrorText[id]), enabled: !!provOn[id] })
  const sc = {
    timeout: Number(cfg.scraper.timeout) || 20,
    delay_ms: Math.max(0, Number(cfg.scraper.delay_ms) || 0),
    workers: Math.max(1, Number(cfg.scraper.workers) || 4),
    chrome_debug_port: Number(cfg.scraper.chrome_debug_port) || 9222,
    user_agent: cfg.scraper.user_agent || '',
    local_nfo: { ...(cfg.scraper.local_nfo || {}), enabled: !!provOn.local_nfo },
    avwiki: src('avwiki'),
    javbus: src('javbus'),
    javdb: src('javdb'),
    fc2db: src('fc2db'),
  }
  try { sc.http_json = { ...JSON.parse(jsonText.value || '{}'), enabled: !!provOn.http_json } } catch (e) { /* 非法 JSON 用后端已保存值 */ }
  try { sc.http_html = { ...JSON.parse(htmlText.value || '{}'), enabled: !!provOn.http_html } } catch (e) { /* 同上 */ }
  return { scraper: sc, network: { proxy: cfg.network.proxy || '' } }
}

async function runScraperTest(ids = null) {
  if (testing.value) return
  const only = Array.isArray(ids) && ids.length ? ids : null
  testing.value = true
  testingId.value = only && only.length === 1 ? only[0] : ''
  if (!only) {
    // 一键全测：清掉上一轮残留结果，避免旧状态冒充新结果
    Object.keys(testResults).forEach((k) => { delete testResults[k] })
  }
  try {
    const payload = { code: testCode.value.trim() || undefined, override: buildScraperOverride() }
    if (only) payload.providers = only
    // 单源诊断不测封面下载（封面通常来自其它站点，耗时且不说明本源问题）
    if (only) payload.check_cover = false
    const r = await apiTest(payload)
    if (!only) {
      testRan.value = true
      testMeta.code = r.code || ''
      testMeta.codeSource = r.code_source || ''
      testMeta.elapsed = Number(r.elapsed_ms) || 0
      testMeta.coverOk = !!r.cover_ok
      testMeta.coverUrl = r.cover_url || ''
      testMeta.summary = r.summary || null
      testAt.value = Date.now()
    }
    ;(r.results || []).forEach((res) => { if (res && res.provider) testResults[res.provider] = res })
    persistTestState()
  } catch (e) {
    toast(t('settings.reqFail') + (e.message || e), 'err')
  } finally {
    testing.value = false
    testingId.value = ''
  }
}

/* ---------------- 解析预览 ---------------- */
const parseInput = ref('')
const parseRows = ref([])
async function runParse() {
  const names = parseInput.value.split('\n').map((s) => s.trim()).filter(Boolean)
  if (!names.length) { toast(t('settings.filenameRequired'), 'err'); return }
  try {
    const r = await apiParse(names)
    parseRows.value = r.items || []
  } catch (e) { toast(e.message, 'err') }
}

const parseStats = computed(() => {
  const n = parseRows.value.length
  const ok = parseRows.value.filter((r) => r.matched).length
  return { n, ok, rate: n ? Math.round((ok / n) * 100) : 0 }
})

/* ---------------- 访问与远程 ---------------- */
const serverInfo = reactive({ host: '127.0.0.1', port: 8770, access_token: '', token_masked: true, token_env_locked: false })
/* 插件配对用的服务地址：当前页面地址最准确；后端探测到的局域网地址要换成
   实际监听端口（server.info 里的端口来自配置默认值，自定义端口启动时会不一致）。 */
const ingestUrls = computed(() => {
  const current = location.origin
  let curPort = ''
  try { curPort = new URL(current).port || '' } catch (e) { /* 忽略非法 origin */ }
  const list = Array.isArray(serverInfo.access_urls) ? serverInfo.access_urls.filter(Boolean) : []
  const others = list.map((u) => {
    try {
      const url = new URL(u)
      url.port = curPort
      return url.toString().replace(/\/$/, '')
    } catch (e) { return '' }
  }).filter(Boolean)
  return [current, ...others.filter((u) => u !== current)].filter((u, i, a) => a.indexOf(u) === i)
})
const showTok = ref(false)
const tokInput = ref('')            // 只用于「设置新令牌」，留空表示不修改
const savingTok = ref(false)
const requireToken = ref(true)
// 完整令牌默认不可见：点「显示」需再次输入当前令牌，明文 30 秒后自动隐藏
const revealValue = ref('')
const revealLeft = ref(0)
let revealTimer = null
// 再确认对话框：查看 / 更换令牌共用（action 决定行为）
const confirmAct = ref('')          // '' | 'reveal' | 'rotate'
const confirmInput = ref('')
const confirmBusy = ref(false)

function askConfirm(act) {
  confirmAct.value = act
  confirmInput.value = ''
}

function stopReveal() {
  clearInterval(revealTimer)
  revealValue.value = ''
  revealLeft.value = 0
}

function startReveal(token) {
  stopReveal()
  revealValue.value = token || ''
  revealLeft.value = 30
  revealTimer = setInterval(() => {
    revealLeft.value -= 1
    if (revealLeft.value <= 0) stopReveal()
  }, 1000)
}

async function runConfirm() {
  const v = (confirmInput.value || '').trim()
  if (!v) { toast(t('settings.revealNeedToken'), 'err'); return }
  confirmBusy.value = true
  try {
    if (confirmAct.value === 'rotate') {
      const r = await rotateToken(v)
      startReveal(r.access_token)
      await loadServerInfo()
      toast(t('settings.tokenRotated'), 'ok')
    } else {
      const r = await revealToken(v)
      startReveal(r.token)
      toast(t('settings.tokenRevealed'), 'ok')
    }
    confirmAct.value = ''
    confirmInput.value = ''
  } catch (e) { toast(e.message, 'err') }
  finally { confirmBusy.value = false }
}

async function saveToken() {
  const v = (tokInput.value || '').trim()
  if (!v) return
  if (v.length < 8 || /\s/.test(v)) { toast(t('settings.tokenInvalid'), 'err'); return }
  savingTok.value = true
  try {
    await putConfig({ server: { access_token: v } })
    tokInput.value = ''
    await loadServerInfo()
    toast(t('settings.tokenSaved'), 'ok')
  } catch (e) { toast(e.message, 'err') }
  finally { savingTok.value = false }
}
const qrAddr = ref('')
// 二维码里是一次性短链（5 分钟、用一次失效），本机或已登录会话都能生成；
// 后端在 /server/info 里给判定结果，前端据此显示提示而不是一张 403 的碎图。
const qrAvailable = ref(true)
const qrUrl = computed(() => `/api/server/qr?addr=${encodeURIComponent(qrAddr.value || '')}&_=${Date.now()}`)
const isLocal = (u) => /(^|[/:])(127\.0\.0\.1|localhost|0\.0\.0\.0)(:|\/|$)/i.test(u)
const lanUrls = computed(() => (serverInfo.access_urls || []).filter((u) => !isLocal(u)))
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast(t('settings.copied'), 'ok') }
  catch (e) { toast(t('settings.copyFailed'), 'err') }
}
async function saveRequireToken() {
  try { await putConfig({ server: { token_required: requireToken.value } }); await loadServerInfo(); toast(t('settings.saved'), 'ok') }
  catch (e) { toast(e.message, 'err') }
}

async function loadServerInfo() {
  loadMounts()   // 容器里的「已挂载目录」，随环境信息一起取
  try {
    const r = await getServerInfo()
    Object.assign(serverInfo, r)
    requireToken.value = r.token_required !== false
    qrAvailable.value = r.qr_available !== false
    const urls = (r.access_urls || []).filter((u) => !/(^|[/:])(127\.0\.0\.1|localhost|0\.0\.0\.0)(:|\/|$)/i.test(u))
    if (urls.length) qrAddr.value = urls[0]
    if (r.app_version) appVersion.value = r.app_version
    if (r.build_date) buildDate.value = r.build_date
  } catch (e) { /* 非致命 */ }
}

/* ---------------- 版本与下载 ---------------- */
const RELEASE_URL = 'https://github.com/dengji85/avm/releases'
const REPO_URL = 'https://github.com/dengji85/avm'
const releaseUrl = RELEASE_URL
const repoUrl = REPO_URL
const appVersion = ref('')
const buildDate = ref('')

/* 品牌图标：public 目录资源（Vite 不处理，直接以根路径相对部署） */
const logoUrl = `${import.meta.env.BASE_URL}logo.svg`

/* 检查更新 */
const checkingUpdate = ref(false)
const updateState = ref('idle') // idle | upToDate | newVersion | error
const updateInfo = reactive({ latest: '', downloadUrl: '', assetUrl: '', released: '', notes: '', error: '' })
async function doCheckUpdate() {
  if (checkingUpdate.value) return
  checkingUpdate.value = true
  updateState.value = 'idle'
  try {
    const r = await checkUpdate('stable')
    updateInfo.latest = r.latest || appVersion.value
    updateInfo.downloadUrl = r.download_url || ''
    updateInfo.assetUrl = r.asset_url || ''
    updateInfo.released = r.released || ''
    updateInfo.notes = r.notes || ''
    updateInfo.error = r.error || ''
    if (r.error) updateState.value = 'error'
    else if (r.update_available) updateState.value = 'newVersion'
    else updateState.value = 'upToDate'
  } catch (e) {
    updateState.value = 'error'
    updateInfo.error = e.message || String(e)
  } finally {
    checkingUpdate.value = false
  }
}

/* 女优资料插件管理 */
/* 智能裁切（海报 face 策略）依赖 facedet 组件：不就绪时在设置页把「会发生什么」
   说清楚（退回右侧裁），并给出去扩展组件页安装的路，避免选了没效果又不知道为什么 */
const extComps = ref([])
const faceComp = computed(() => (extComps.value || []).find((c) => c.id === 'facedet'))
const posterFaceStatus = computed(() => {
  const c = faceComp.value
  if (!c) return t('settings.posterFaceUnknown')
  if (c.state === 'ready') return t('settings.posterFaceOk', { v: c.version || '' })
  if (c.opencv && !c.model) return t('settings.posterFaceNoModel')
  return t('settings.posterFaceNoCv')
})
async function loadExtStatus() {
  try { const r = await extStatus(); extComps.value = (r && r.components) || [] }
  catch (e) { extComps.value = [] }
}

const pluginList = ref([])
async function loadPlugins() {
  try {
    const r = await listPlugins()
    pluginList.value = (r && r.plugins) || []
  } catch (e) { /* 忽略 */ }
}
async function togglePluginOn(p) {
  try {
    const r = await togglePlugin(p.id)
    p.enabled = !!r.enabled
    toast(`已${p.enabled ? '启用' : '停用'}「${p.name}」`, 'ok')
  } catch (e) { toast(e.message, 'err') }
}

/* 保存女优资料插件设置（语言偏好） */
const savingWiki = ref(false)
async function saveWiki() {
  savingWiki.value = true
  try {
    await putConfig({ wiki: { ...cfg.wiki } })
    toast(t('settings.wikiSaved'), 'ok')
  } catch (e) { toast(e.message, 'err') }
  finally { savingWiki.value = false }
}

/* ---------------- 常用在线站点 ---------------- */
const savingSites = ref(false)
const editingSite = ref(null) // 正在编辑的站点（null=关闭弹窗）
const draftSite = reactive({ id: '', name: '', url: '', kind: 'meta', enabled: true })

function openAddSite() {
  Object.assign(draftSite, { id: '', name: '', url: '', kind: 'meta', enabled: true })
  editingSite.value = 'new'
}
function openEditSite(s) {
  Object.assign(draftSite, {
    id: s.id, name: s.name, url: s.url, kind: s.kind || 'meta', enabled: !!s.enabled,
  })
  editingSite.value = s.id
}
function closeSiteEditor() { editingSite.value = null }
function saveSiteEditor() {
  const name = draftSite.name.trim()
  const url = draftSite.url.trim()
  if (!url || !url.includes('{code}')) {
    toast(t('settings.sitesInvalid'), 'err')
    return
  }
  const kind = draftSite.kind === 'watch' ? 'watch' : 'meta'
  if (editingSite.value === 'new') {
    cfg.online_sites.push({ id: 's_' + Date.now(), name: name || url, url, kind, enabled: draftSite.enabled })
  } else {
    const i = cfg.online_sites.findIndex((s) => s.id === editingSite.value)
    if (i >= 0) Object.assign(cfg.online_sites[i], { name: name || url, url, kind, enabled: draftSite.enabled })
  }
  closeSiteEditor()
}
async function deleteSite(s) {
  if (!(await confirmDialog(t('settings.sitesDeleteTitle'), t('settings.sitesDeleteDesc', { name: s.name }), { danger: true }))) return
  cfg.online_sites = cfg.online_sites.filter((x) => x.id !== s.id)
}
function moveSite(i, dir) {
  const j = i + dir
  if (j < 0 || j >= cfg.online_sites.length) return
  const arr = cfg.online_sites
  ;[arr[i], arr[j]] = [arr[j], arr[i]]
}
async function saveSites() {
  savingSites.value = true
  try {
    await putConfig({ online_sites: cfg.online_sites.map((s) => ({ ...s })) })
    toast(t('settings.sitesSaved'), 'ok')
  } catch (e) { toast(e.message, 'err') }
  finally { savingSites.value = false }
}
// 把预设里尚未添加的站点一键补入（已存在的按 id 去重）
function addCommonSites() {
  const have = new Set(cfg.online_sites.map((s) => s.id))
  let added = 0
  for (const p of PRESET_SITES) {
    if (!have.has(p.id)) { cfg.online_sites.push({ ...p }); added++ }
  }
  if (added) toast(t('settings.sitesAddCommon') + ` (+${added})`, 'ok')
  else toast(t('settings.sitesAddCommon'), 'ok')
}
// 用番号渲染模板，用于预览（不实际跳转）
function renderUrl(site, code) {
  const codeVal = site.lower ? String(code || 'ABC-123').toLowerCase() : (code || 'ABC-123')
  return site.url.replace(/\{code\}/g, codeVal)
}
const sitesPreviewCode = ref('ABC-123')

/* ---------------- 通知推送（设置 → 通知） ---------------- */
const NOTIFY_TYPES = [
  { key: 'webhook', label: 'settings.notifyTypeWebhook' },
  { key: 'bark', label: 'settings.notifyTypeBark' },
  { key: 'ntfy', label: 'settings.notifyTypeNtfy' },
  { key: 'telegram', label: 'settings.notifyTypeTelegram' },
  { key: 'wecom', label: 'settings.notifyTypeWecom' },
  { key: 'feishu', label: 'settings.notifyTypeFeishu' },
]
const NOTIFY_EVENTS = [
  { key: 'subscription_new', label: 'settings.notifyEvSubscription' },
  { key: 'scan_done', label: 'settings.notifyEvScan' },
  { key: 'disk_alert', label: 'settings.notifyEvDisk' },
  { key: 'task_done', label: 'settings.notifyEvTask' },
]
const notifyCfg = reactive({ enabled: true, events: {}, channels: [] })
const newChannelType = ref('webhook')
const notifySaving = ref(false)
const notifyTesting = ref(false)
function typeLabel(k) { const it = NOTIFY_TYPES.find((x) => x.key === k); return it ? t(it.label) : k }
async function loadNotify() {
  try {
    const r = await getNotifyConfig()
    notifyCfg.enabled = !!r.enabled
    notifyCfg.events = Object.assign(
      { subscription_new: true, scan_done: true, disk_alert: true, task_done: false },
      r.events || {})
    notifyCfg.channels = (r.channels || []).map((c) => ({ ...c }))
  } catch (e) { /* 配置加载失败不阻塞设置页 */ }
}
function addNotifyChannel() {
  const ty = newChannelType.value
  notifyCfg.channels.push({
    id: 'ch' + Date.now().toString(36), type: ty, name: '', enabled: true,
    url: '', server: '', key: '', topic: '', token: '', chat_id: '',
    url_set: false, key_set: false, token_set: false,
  })
}
async function saveNotify() {
  notifySaving.value = true
  try {
    const r = await saveNotifyConfig({
      enabled: notifyCfg.enabled, events: notifyCfg.events, channels: notifyCfg.channels,
    })
    notifyCfg.channels = (r.channels || []).map((c) => ({ ...c }))
    toast(t('settings.notifySaved'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { notifySaving.value = false }
}
async function testNotifyChannel(ch) {
  notifyTesting.value = true
  try {
    const r = await apiTestNotify({ channel: ch })
    if (r && r.ok) toast(t('settings.notifyTestOk'), 'ok')
    else toast(t('settings.notifyTestFail', { err: (r && r.error) || '' }), 'err')
  } catch (e) { toast(e.message, 'err') } finally { notifyTesting.value = false }
}
async function testNotifyAll() {
  notifyTesting.value = true
  try {
    const r = await apiTestNotify({})
    if (r && r.ok) toast(t('settings.notifyTestOk'), 'ok')
    else {
      const bad = ((r && r.results) || []).filter((x) => !x.ok)
        .map((x) => (x.name || '') + '：' + (x.error || '')).join('；')
      toast(t('settings.notifyTestFail', { err: bad || '' }), 'err')
    }
  } catch (e) { toast(e.message, 'err') } finally { notifyTesting.value = false }
}

/* ---------------- 桌面集成（托盘 / 开机自启） ---------------- */
const desktop = reactive({ tray_supported: false, tray_running: false, autostart_supported: false,
  autostart: false, self_update: false, log_dir: '' })
async function loadDesktop() {
  try { Object.assign(desktop, await getDesktop()) } catch (e) { /* 忽略 */ }
}
async function setDesktop(patch) {
  try {
    Object.assign(desktop, await apiSetDesktop(patch))
    toast(t('settings.desktopSaved'), 'ok')
  } catch (e) { toast(e.message, 'err'); loadDesktop() }
}
const quitting = ref(false)
async function quitService() {
  if (quitting.value) return
  const ok = await confirmDialog(t('settings.quitService'), t('settings.quitServiceConfirm'),
    { danger: true, okText: t('settings.quitService') })
  if (!ok) return
  quitting.value = true
  try {
    await shutdownServer()
    toast(t('settings.quitServiceDone'), 'ok')
  } catch (e) {
    toast(e.message, 'err')
    quitting.value = false
  }
}

/* ---------------- 日志与诊断（设置 → 关于） ---------------- */
const LOG_CATS = ['app', 'task', 'error', 'access']
const logInfo = reactive({ dir: '', total_bytes: 0, file_count: 0, enabled: true, level: 'INFO',
  keep_days: 14, error_keep_days: 30, access_keep_days: 3, max_total_mb: 200, max_file_mb: 10 })
const logFiles = ref([])
const logCat = ref('')
const logsBusy = ref(false)
const diagBusy = ref(false)
const diagRedact = ref(false)
const logViewer = reactive({ open: false, file: '', text: '', truncated: false, loading: false })
async function loadLogs() {
  if (logsBusy.value) return
  logsBusy.value = true
  try {
    const [sum, list] = await Promise.all([
      getLogSummary(),
      listLogFiles(logCat.value || ''),
    ])
    Object.assign(logInfo, sum)
    logFiles.value = (list && list.files) || []
  } catch (e) { /* 忽略：旧后端 / 未登录时不影响设置页其它功能 */ } finally { logsBusy.value = false }
}
async function changeLogLevel(level) {
  try {
    const r = await setLogLevel(level)
    logInfo.level = r.level
    toast(t('settings.logLevelChanged', { level: r.level }), 'ok')
  } catch (e) { toast(e.message, 'err'); loadLogs() }
}
async function openLogFile(f) {
  logViewer.open = true
  logViewer.file = f.file
  logViewer.text = ''
  logViewer.truncated = false
  logViewer.loading = true
  try {
    const r = await tailLog(f.file, 400)
    logViewer.text = r.text || ''
    logViewer.truncated = !!r.truncated
  } catch (e) {
    logViewer.text = t('settings.logReadFail', { err: e.message })
  } finally {
    logViewer.loading = false
  }
}
function downloadLog(file) {
  window.open(logDownloadUrl(file), '_blank')
}
function exportDiagnostics() {
  if (diagBusy.value) return
  diagBusy.value = true
  try {
    const a = document.createElement('a')
    a.href = diagnosticsUrl({ redactPaths: diagRedact.value })
    a.rel = 'noopener'
    document.body.appendChild(a)
    a.click()
    a.remove()
    toast(t('settings.logExportStarted'), 'ok')
  } finally {
    setTimeout(() => { diagBusy.value = false; loadLogs() }, 1500)
  }
}
async function clearAllLogs() {
  const ok = await confirmDialog(t('settings.logClear'), t('settings.logClearConfirm'),
    { danger: true, okText: t('settings.logClear') })
  if (!ok) return
  try {
    await clearLogs()
    toast(t('settings.logClearDone'), 'ok')
    loadLogs()
  } catch (e) { toast(e.message, 'err') }
}
async function openLogsDir() {
  try { await openLogDir() } catch (e) { toast(e.message, 'err') }
}

/* ---------------- 应用内更新（打包版 exe） ---------------- */
const updating = ref(false)
const updatePct = ref(0)
const updateMsg = ref('')
let updateTimer = null
async function startUpdate() {
  if (updating.value) return
  const ok = await confirmDialog(t('settings.updateNow'), t('settings.updateNowDesc'),
    { okText: t('settings.updateNow') })
  if (!ok) return
  updating.value = true; updatePct.value = 0; updateMsg.value = ''
  try {
    await applyUpdate()
    if (updateTimer) clearInterval(updateTimer)
    updateTimer = setInterval(async () => {
      try {
        const s = await applyUpdateStatus()
        updatePct.value = s.percent || 0
        updateMsg.value = s.message || ''
        if (!s.running) {
          clearInterval(updateTimer); updateTimer = null
          if (s.error) { updating.value = false; toast(t('settings.updateFailed') + '：' + s.error, 'err') }
        }
      } catch (e) { /* 进程可能正在重启，忽略 */ }
    }, 1000)
  } catch (e) { updating.value = false; toast(e.message, 'err') }
}

onMounted(async () => {
  await load()
  await loadServerInfo()
  loadPlugins()
  loadTrusted()
  loadNotify()
  loadDesktop()
  loadLogs()
})
watch(tab, (v) => { if (v === 'about') loadLogs() })
</script>

<template>
  <section class="view">
    <div class="toolbar">
      <h1 class="tb-title">{{ $t('view.settings') }}</h1>
      <span v-if="loading || saving" class="spinner"></span>
      <div class="spacer"></div>
      <button class="btn tiny ghost" @click="setBasicOnly(!basicOnly)" :data-tip="$t('guide.basicModeHint')">
        {{ basicOnly ? $t('guide.tipAll') : $t('guide.tipBasicOnly') }}
      </button>
      <button class="btn tiny ghost" @click="rerunOnboarding">{{ $t('guide.rerun') }}</button>
      <button class="btn tiny ghost" @click="state.guideOpen = true">{{ $t('guide.help') }}</button>
      <button class="btn tiny ghost" :title="$t('ai.chat.manageHint')" @click="askAssistant">
        {{ $t('settings.askAssistant') }}
      </button>
      <button class="btn tiny ghost" @click="openAiCenter">{{ $t('aiCenter.open') }}</button>
    </div>

    <!-- 左栏竖排全部设置分组：九组同时可见，不用在两行页签里找 -->
    <div class="set-shell">
      <aside class="set-rail" role="tablist">
        <button
          v-for="t in visibleTabs"
          :key="t[0]"
          class="rail-item"
          :class="{ on: tab === t[0] }"
          role="tab"
          @click="tab = t[0]"
        >
          <svg class="t-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path :d="TAB_ICONS[t[0]]" /></svg>
          <span class="rail-label">{{ $t(t[1]) }}</span>
        </button>
      </aside>

      <div class="view-body block-scroll">
      <!-- ============ 媒体库 ============ -->
      <template v-if="tab === 'library'">
        <div class="panel">
          <div class="panel-head">{{ $t('settings.scanDir') }} <span class="sub">{{ $t('settings.scanDirSub') }}</span></div>
          <div class="panel-body">
            <ul v-if="(cfg.library.paths || []).length" class="path-list">
              <li v-for="(p, i) in cfg.library.paths" :key="i">
                <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" /></svg>
                <span class="pp ellipsis" :title="p">{{ p }}</span>
                <button class="btn tiny ghost" @click="delPath(i)">{{ $t('settings.remove') }}</button>
              </li>
            </ul>
            <p v-else class="muted">{{ $t('settings.noDirYet') }}</p>

            <div v-if="inContainer && mounts.length" class="mount-chips">
              <span class="muted sm">{{ $t('settings.detectedMounts') }}</span>
              <button
                v-for="m in mounts"
                :key="m.target"
                :class="['btn', 'tiny', (cfg.library.paths || []).includes(m.target) ? 'primary' : 'ghost']"
                @click="addMount(m.target)"
              >
                <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" /></svg>
                {{ m.target }}
                <span v-if="m.root && m.root !== '/' && prettyHostPath(m.root) !== m.target" class="muted">
                  ← {{ prettyHostPath(m.root) }}
                </span>
              </button>
            </div>

            <div class="hstack">
              <input v-model="newPath" :placeholder="$t('settings.scanDirPh')" @keydown.enter="addPath" />
              <button v-if="!inContainer" class="btn" @click="browse('')">{{ $t('settings.browseDir') }}</button>
              <button class="btn primary" @click="addPath">{{ $t('common.add') }}</button>
            </div>
          </div>
          <div class="panel-foot">
            <button class="btn primary" @click="runScan({})">{{ $t('settings.scanNow') }}</button>
            <button class="btn" @click="runScrape({ missing_only: true })">{{ $t('settings.scrapeMissing') }}</button>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.scanRule') }}</div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.minSize') }}</label>
              <div class="hstack">
                <input type="number" v-model="cfg.library.min_size_mb" min="0" style="width:120px" />
                <span class="muted">{{ $t('settings.minSizeSub') }}</span>
              </div>
            </div>
            <div class="field">
              <label>{{ $t('settings.ignoreKw') }}</label>
              <input v-model="ignoreText" :placeholder="$t('settings.ignoreKwPh')" />
              <span class="hint">{{ $t('settings.ignoreKwHint') }}</span>
            </div>
            <div class="field">
              <label>{{ $t('settings.videoExt') }}</label>
              <input v-model="extText" :placeholder="$t('settings.videoExtPh')" />
              <span class="hint">{{ $t('settings.videoExtHint') }}</span>
            </div>
            <div class="field">
              <label>{{ $t('settings.previewQuality') }}</label>
              <select v-model="cfg.previews_quality" class="sel" @change="saveLibrary">
                <option value="low">{{ $t('settings.pvLow') }}</option>
                <option value="smart">{{ $t('settings.pvSmart') }}</option>
                <option value="high">{{ $t('settings.pvHigh') }}</option>
              </select>
              <span class="hint">{{ $t('settings.previewQualityHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.markers.preview" @change="saveLibrary" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.markerPreview') }}</span>
              <span class="hint">{{ $t('settings.markerPreviewHint') }}</span>
            </div>
            <div v-if="cfg.markers.preview" class="field-row">
              <label>{{ $t('settings.markerPreviewLimit') }}</label>
              <div class="hstack">
                <input type="number" v-model="cfg.markers.preview_limit_mb" min="0" style="width:120px" @change="saveLibrary" />
                <span class="muted">MB</span>
              </div>
              <span class="hint">{{ $t('settings.markerPreviewLimitHint') }}</span>
            </div>
            <div class="field">
              <button class="btn" :disabled="regenPv" @click="regeneratePreviews">{{ $t('settings.regenPreviewBtn') }}</button>
              <span class="hint">{{ $t('settings.regenPreviewHint') }}</span>
            </div>
            <!-- 广告片检测：判定阈值（真正的检测入口在 维护 → 广告筛查） -->
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.adcheck.enabled" @change="saveLibrary" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.adCheck') }}</span>
              <div class="hstack">
                <input type="number" v-model="cfg.adcheck.threshold_likely" min="10" max="100"
                       style="width:90px" @change="saveLibrary" />
                <span class="hint">{{ $t('settings.adLikelyAt') }}</span>
                <input type="number" v-model="cfg.adcheck.threshold_suspect" min="5" max="100"
                       style="width:90px" @change="saveLibrary" />
                <span class="hint">{{ $t('settings.adSuspectAt') }}</span>
              </div>
              <span class="hint">{{ $t('settings.adCheckHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="autoScan" @change="saveLibrary" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.autoScan') }}</span>
              <span class="hint">{{ $t('settings.autoScanHint') }}</span>
            </div>
            <div class="field-row" v-if="autoScan">
              <label>{{ $t('settings.autoScanInterval') }}</label>
              <div class="hstack">
                <input type="number" v-model="autoScanInterval" min="1" style="width:120px" @change="saveLibrary" />
                <span class="muted">{{ $t('settings.minutes') }}</span>
              </div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.missingGrace') }}</label>
              <div class="hstack">
                <input type="number" v-model="cfg.library.missing_grace_days" min="0" style="width:120px" @change="saveLibrary" />
                <span class="muted">{{ $t('settings.missingGraceSub') }}</span>
              </div>
              <span class="hint">{{ $t('settings.missingGraceHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.library.delete_to_recycle_bin" @change="saveLibrary" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.delToTrashDefault') }}</span>
              <span class="hint">{{ $t('settings.delToTrashHint') }}</span>
            </div>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveLibrary">{{ $t('common.save') }}</button>
          </div>
        </div>

        <!-- 目录监控：下载目录一有新文件就自动增量扫描（下载完自动入库） -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.watchTitle') }} <span class="sub">{{ $t('settings.watchSub') }}</span></div>
          <div class="panel-body">
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.library.watch_enabled" @change="saveLibrary" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.watchEnabled') }}</span>
              <span class="hint">{{ $t('settings.watchEnabledHint') }}</span>
            </div>
            <template v-if="cfg.library.watch_enabled">
              <div class="field">
                <label>{{ $t('settings.watchDirs') }}</label>
                <textarea v-model="watchDirsText" rows="3" :placeholder="$t('settings.watchDirsPh')"></textarea>
                <span class="hint">{{ $t('settings.watchDirsHint') }}</span>
              </div>
              <div class="field-row">
                <label>{{ $t('settings.watchInterval') }}</label>
                <div class="hstack">
                  <input type="number" v-model="cfg.library.watch_interval_sec" min="3" style="width:120px" @change="saveLibrary" />
                  <span class="muted">{{ $t('settings.seconds') }}</span>
                </div>
              </div>
              <div class="field">
                <label class="toggle">
                  <input type="checkbox" v-model="cfg.library.watch_auto_scrape" @change="saveLibrary" /><span class="track"></span>
                </label>
                <span>{{ $t('settings.watchAutoScrape') }}</span>
                <span class="hint">{{ $t('settings.watchAutoScrapeHint') }}</span>
              </div>
            </template>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveLibrary">{{ $t('common.save') }}</button>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.cover') }}</div>
          <div class="panel-body">
            <div class="field-row checkbox">
              <label>{{ $t('settings.autoLocalCover') }}</label>
              <label class="toggle">
                <input type="checkbox" v-model="cfg.cover.auto_local" /><span class="track"></span>
              </label>
            </div>
            <div class="field-row checkbox">
              <label>{{ $t('settings.downloadCover') }}</label>
              <label class="toggle">
                <input type="checkbox" v-model="cfg.cover.download" /><span class="track"></span>
              </label>
            </div>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveLibrary">{{ $t('common.save') }}</button>
            <button class="btn" @click="doSniff">{{ $t('settings.sniffNow') }}</button>
            <button class="btn" :disabled="extractingAll" @click="doExtractAll">{{ $t('settings.extractAll') }}</button>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.onboarding') }}</div>
          <div class="panel-body">
            <p class="muted">{{ $t('settings.onboardingHint') }}</p>
          </div>
          <div class="panel-foot">
            <button class="btn" @click="rerunOnboarding">{{ $t('settings.rerunOnboarding') }}</button>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.mediaResPath') }} <span class="sub">{{ $t('settings.mediaResSub') }}</span></div>
          <div class="panel-body">
            <div class="field">
              <label>{{ $t('settings.avatarDir') }}</label>
              <input v-model="cfg.media.avatar_dir" :placeholder="$t('settings.avatarDirPh')" />
              <span class="hint">{{ $t('settings.avatarDirHint') }}</span>
            </div>
            <div class="field-row checkbox">
              <label>{{ $t('settings.dlAvatar') }}</label>
              <label class="toggle">
                <input type="checkbox" v-model="cfg.media.avatar_download" /><span class="track"></span>
              </label>
            </div>
            <div class="field">
              <label>{{ $t('settings.fanartDir') }}</label>
              <input v-model="cfg.media.fanart_dir" :placeholder="$t('settings.fanartDirPh')" />
              <span class="hint">{{ $t('settings.fanartHint') }}</span>
            </div>
            <div class="field-row checkbox">
              <label>{{ $t('settings.dlFanart') }}</label>
              <label class="toggle">
                <input type="checkbox" v-model="cfg.media.fanart_download" /><span class="track"></span>
              </label>
            </div>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveLibrary">{{ $t('common.save') }}</button>
            <button class="btn" :disabled="cachingAvatars" @click="doCacheAvatars">
              {{ cachingAvatars ? $t('settings.caching') : $t('settings.cacheNowBtn') }}
            </button>
            <button class="btn" :disabled="fillingAvatars" @click="doFillActressAvatars">
              {{ fillingAvatars ? $t('settings.filling') : $t('settings.fillAvatarsBtn') }}
            </button>
            <button class="btn" :disabled="fetchingProfile" @click="doFetchProfile">
              {{ fetchingProfile ? $t('settings.fetching') : $t('settings.fetchProfileBtn') }}
            </button>
            <button class="btn" :disabled="rescanningCovers" @click="doRescanLocalCovers">
              {{ rescanningCovers ? $t('settings.sniffing') : $t('settings.rescanCoverBtn') }}
            </button>
          </div>
        </div>

        <!-- 竖版海报：横版封面自动裁出 2:3 竖图，海报墙 / 媒体服务器都用它 -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.posterTitle') }} <span class="sub">{{ $t('settings.posterSub') }}</span></div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.posterStrategy') }}</label>
              <select v-model="cfg.media.poster_strategy" class="aic-sel-sm">
                <option value="face">{{ $t('settings.posterFace') }}</option>
                <option value="right">{{ $t('settings.posterRight') }}</option>
                <option value="center">{{ $t('settings.posterCenter') }}</option>
                <option value="fit">{{ $t('settings.posterFit') }}</option>
              </select>
              <!-- 智能裁切依赖人脸定位组件：不就绪时明确说清会退回右侧裁，
                   并给出去装的路（否则用户选了也不知道为什么没效果） -->
              <span v-if="cfg.media.poster_strategy === 'face' && faceComp" class="hint"
                    :class="{ 'pf-warn': !faceComp.state || faceComp.state !== 'ready' }">
                {{ posterFaceStatus }}
              </span>
              <button v-if="cfg.media.poster_strategy === 'face' && faceComp && faceComp.state !== 'ready'"
                      class="btn tiny" @click="tab = 'ext'">
                {{ $t('settings.posterFaceGoExt') }}
              </button>
            </div>
            <span class="hint">{{ $t('settings.posterHint') }}</span>
            <div class="field-row checkbox">
              <label>{{ $t('settings.posterUpgrade') }}</label>
              <label class="toggle">
                <input type="checkbox" v-model="cfg.media.poster_dmm" /><span class="track"></span>
              </label>
            </div>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveLibrary">{{ $t('common.save') }}</button>
            <button class="btn" :disabled="posterBusy" @click="doGenPosters()">
              {{ posterBusy ? $t('settings.posterWorking') : $t('settings.posterGen') }}
            </button>
            <button class="btn ghost" :disabled="posterBusy" @click="doGenPosters(true)">
              {{ $t('settings.posterForce') }}
            </button>
            <button v-if="posterBusy" class="btn ghost" @click="cancelGenPosters">
              {{ $t('common.cancel') }}
            </button>
            <span v-if="posterMsg && !posterBusy" class="hint">{{ posterMsg }}</span>
          </div>
          <div v-if="posterTask.total || posterBusy" class="poster-progress">
            <div class="poster-bar">
              <div class="poster-bar-in" :style="{ width: posterTask.percent + '%' }"></div>
            </div>
            <span class="hint">
              {{ posterTask.percent }}% · {{ posterTask.done }}/{{ posterTask.total }}
              <template v-if="posterTask.message"> · {{ posterTask.message }}</template>
            </span>
          </div>
        </div>

<div class="panel">
          <div class="panel-head">{{ $t('settings.embyTitle') }} <span class="sub">{{ $t('settings.embySub') }}</span></div>
          <div class="panel-body">
            <div class="field-row checkbox">
              <label>{{ $t('settings.embyEnable') }}</label>
              <label class="toggle">
                <input type="checkbox" v-model="cfg.emby.enabled" /><span class="track"></span>
              </label>
            </div>
            <div class="field">
              <label>{{ $t('settings.embyUrl') }}</label>
              <input v-model="cfg.emby.base_url" :placeholder="$t('settings.embyUrlPh')" />
            </div>
            <div class="field">
              <label>{{ $t('settings.embyKey') }}</label>
              <input
                v-model="cfg.emby.api_key" type="password" autocomplete="new-password"
                :placeholder="embyHasKey ? $t('settings.embyKeySet') : $t('settings.embyKeyPh')"
              />
            </div>
            <div class="field">
              <label>{{ $t('settings.refreshDebounce') }}</label>
              <input type="number" v-model.number="cfg.emby.refresh_debounce_sec" min="1" style="width:120px" />
            </div>
            <p class="muted">{{ $t('settings.embyHint') }}</p>
            <p v-if="embyMsg" class="hint">{{ embyMsg }}</p>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="savingEmby" @click="saveEmby">{{ $t('common.save') }}</button>
            <button class="btn" :disabled="testingEmby" @click="doTestEmby">
              {{ testingEmby ? $t('settings.testing') : $t('settings.testBtn') }}
            </button>
            <button class="btn" :disabled="refreshingEmby" @click="doEmbyRefresh">
              {{ refreshingEmby ? $t('settings.refreshing') : $t('settings.refreshBtn') }}
            </button>
          </div>
        </div>
      </template>

      <!-- ============ 网页播放 ============ -->
      <template v-else-if="tab === 'play'">
        <div class="panel">
          <div class="panel-head">{{ $t('settings.playTitle') }} <span class="sub">{{ $t('settings.playPageSub') }}</span></div>
          <div class="panel-body">
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.stream.auto_remux" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.playAutoRemux') }}</span>
              <span class="hint">{{ $t('settings.playAutoRemuxHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.stream.hls_direct" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.playHlsDirect') }}</span>
              <span class="hint">{{ $t('settings.playHlsDirectHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.stream.strm_proxy" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.playStrmProxy') }}</span>
              <span class="hint">{{ $t('settings.playStrmProxyHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.stream.auto_renew" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.renewAuto') }}</span>
              <span class="hint">{{ $t('settings.renewHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.stream.probe_media" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.probeMedia') }}</span>
              <span class="hint">{{ $t('settings.probeMediaHint') }}</span>
            </div>
            <div class="field col">
              <div class="sub-title">{{ $t('settings.preferTitle') }}</div>
              <p class="muted">{{ $t('settings.preferHint') }}</p>
            </div>
            <div class="field">
              <label class="toggle"><input type="checkbox" v-model="cfg.stream.prefer_subtitle" /><span class="track"></span></label>
              <span>{{ $t('settings.preferSubtitle') }}</span>
              <span class="hint">{{ $t('settings.preferSubtitleHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle"><input type="checkbox" v-model="cfg.stream.prefer_quality" /><span class="track"></span></label>
              <span>{{ $t('settings.preferQuality') }}</span>
              <span class="hint">{{ $t('settings.preferQualityHint') }}</span>
            </div>
            <div class="field col">
              <p class="muted">{{ $t('settings.playProxyNote') }}</p>
            </div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.playCacheTitle') }}</div>
          <div class="panel-body">
            <div class="field">
              <label class="toggle"><input type="checkbox" v-model="cfg.stream.disk_cache" /><span class="track"></span></label>
              <span>{{ $t('settings.diskCache') }}</span>
              <span class="hint">{{ $t('settings.diskCacheHint') }}</span>
            </div>
            <div class="field">
              <label>{{ $t('settings.diskCacheMb') }}</label>
              <div class="hstack" style="gap:10px">
                <input class="inp" type="number" min="0" max="102400" v-model.number="cfg.stream.disk_cache_mb" style="max-width:120px" />
                <span v-if="diskUsedMb !== null" class="muted">{{ $t('settings.diskCacheUsed', { used: diskUsedMb }) }}</span>
                <button class="btn tiny" :disabled="clearingDisk" @click="clearDiskCache">{{ $t('settings.diskClear') }}</button>
              </div>
              <span class="hint">{{ $t('settings.diskCacheMbHint') }}</span>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.playCache') }}</label>
              <div class="hstack">
                <span class="muted">{{ cacheMb }} MB</span>
                <button class="btn tiny" :disabled="clearingCache" @click="clearCacheNow">{{ $t('settings.playClear') }}</button>
              </div>
              <span class="hint">{{ $t('settings.playCacheHint') }}</span>
            </div>
          </div>
        </div>

        <div class="panel">
          <details class="adv">
            <summary>{{ $t('settings.advOptions') }}</summary>
            <div class="panel-body" style="padding-top: 8px">
              <div class="sub-block">
                <div class="sub-title">{{ $t('settings.renewTitle') }}</div>
                <p class="muted">{{ $t('settings.renewHint') }}</p>
              </div>
              <div class="field">
                <label>{{ $t('settings.renewInterval') }}</label>
                <input class="inp" type="number" min="2" max="1440" v-model.number="cfg.stream.auto_renew_interval" style="max-width:120px" />
              </div>
              <div class="field">
                <label>{{ $t('settings.renewCooldown') }}</label>
                <input class="inp" type="number" min="1" max="1440" v-model.number="cfg.stream.renew_cooldown" style="max-width:120px" />
              </div>
              <div class="field">
                <label class="toggle"><input type="checkbox" v-model="cfg.stream.browser_refresh" /><span class="track"></span></label>
                <span>{{ $t('settings.renewBrowser') }}</span>
                <span class="hint">{{ $t('settings.renewBrowserHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.renewTimeout') }}</label>
                <input class="inp" type="number" min="8" max="120" v-model.number="cfg.stream.browser_timeout" style="max-width:120px" />
              </div>
              <div class="field">
                <label>Chrome {{ $t('settings.debugPort') }}</label>
                <input class="inp" type="number" min="1024" max="65535" v-model.number="cfg.scraper.chrome_debug_port" style="max-width:120px" />
                <span class="hint">{{ $t('settings.chromePortHint') }}</span>
              </div>
              <div class="sub-block">
                <div class="sub-title">{{ $t('settings.cacheTitle') }}</div>
                <p class="muted">{{ $t('settings.cacheHint') }}</p>
              </div>
              <div class="field">
                <label class="toggle"><input type="checkbox" v-model="cfg.stream.cache_segments" /><span class="track"></span></label>
                <span>{{ $t('settings.cacheSegments') }}</span>
                <span class="hint">{{ $t('settings.cacheSegmentsHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.cacheMb') }}</label>
                <input class="inp" type="number" min="0" max="2048" v-model.number="cfg.stream.cache_mb" style="max-width:120px" />
                <span class="hint">{{ $t('settings.cacheMbHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.prefetchCount') }}</label>
                <input class="inp" type="number" min="0" max="40" v-model.number="cfg.stream.prefetch_count" style="max-width:120px" />
                <span class="hint">{{ $t('settings.prefetchCountHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.prefetchWorkers') }}</label>
                <input class="inp" type="number" min="1" max="8" v-model.number="cfg.stream.prefetch_workers" style="max-width:120px" />
                <span class="hint">{{ $t('settings.prefetchWorkersHint') }}</span>
              </div>
              <div class="field">
                <label class="toggle"><input type="checkbox" v-model="cfg.stream.idle_prefetch" /><span class="track"></span></label>
                <span>{{ $t('settings.idlePrefetch') }}</span>
                <span class="hint">{{ $t('settings.idlePrefetchHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.idlePrefetchSeconds') }}</label>
                <input class="inp" type="number" min="0" max="1800" step="30" v-model.number="cfg.stream.idle_prefetch_seconds" style="max-width:120px" />
                <span class="hint">{{ $t('settings.idlePrefetchSecondsHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.idlePrefetchWorkers') }}</label>
                <input class="inp" type="number" min="1" max="4" v-model.number="cfg.stream.idle_prefetch_workers" style="max-width:120px" />
                <span class="hint">{{ $t('settings.idlePrefetchWorkersHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.idlePrefetchMb') }}</label>
                <input class="inp" type="number" min="0" max="4096" v-model.number="cfg.stream.idle_prefetch_mb" style="max-width:120px" />
                <span class="hint">{{ $t('settings.idlePrefetchMbHint') }}</span>
              </div>
              <div class="field">
                <label class="toggle"><input type="checkbox" v-model="cfg.stream.smart_egress" /><span class="track"></span></label>
                <span>{{ $t('settings.smartEgress') }}</span>
                <span class="hint">{{ $t('settings.smartEgressHint') }}</span>
              </div>
              <div class="field col">
                <label>{{ $t('settings.ingestReferer') }}</label>
                <input class="inp" v-model="cfg.stream.strm_referer" placeholder="https://example.com/en/v/..." />
                <span class="hint">{{ $t('settings.ingestRefererHint') }}</span>
              </div>
              <div class="field">
                <label>{{ $t('settings.ingestRefererMode') }}</label>
                <select class="inp" v-model="cfg.stream.strm_referer_mode" style="max-width:240px">
                  <option value="full">{{ $t('settings.ingestRefererModeFull') }}</option>
                  <option value="origin">{{ $t('settings.ingestRefererModeOrigin') }}</option>
                </select>
              </div>
              <div class="field col">
                <label>{{ $t('settings.ingestUA') }}</label>
                <input class="inp" v-model="cfg.stream.strm_user_agent" />
                <span class="hint">{{ $t('settings.ingestUAHint') }}</span>
              </div>
              <div class="field col">
                <label>{{ $t('settings.ingestExtraHeaders') }}</label>
                <textarea class="inp mono" rows="3" v-model="extraHeadersText" spellcheck="false"></textarea>
                <span class="hint">{{ $t('settings.ingestExtraHeadersHint') }}</span>
              </div>
            </div>
          </details>
        </div>

        <div class="hstack" style="margin-bottom: var(--sp-4)">
          <button class="btn primary" :disabled="saving" @click="savePlayback">{{ $t('common.save') }}</button>
        </div>
      </template>

      <!-- ============ 刮削 ============ -->
      <template v-else-if="tab === 'scraper'">
        <div class="panel">
          <div class="panel-head">{{ $t('settings.dataSource') }} <span class="sub">{{ $t('settings.dataSourceSub') }}</span></div>
          <div class="panel-body">
            <div class="diag-bar">
              <input v-model="testCode" class="inp diag-code" :placeholder="$t('settings.testPh')" @keyup.enter="runScraperTest()" />
              <button class="btn primary tiny" :disabled="testing" @click="runScraperTest()">
                {{ testing && !testingId ? $t('settings.testing') : $t('settings.testAll') }}
              </button>
            </div>
            <div v-if="testRan && testMeta.summary" class="diag-sum">
              <span class="muted sm">
                {{ $t('settings.testCode') }}{{ testMeta.code || '—' }}
                <template v-if="testMeta.codeSource === 'sample'">（{{ $t('settings.testSample') }}）</template>
                · {{ testMeta.elapsed }} ms
              </span>
              <span v-if="testAtText" class="muted sm">{{ $t('settings.testLastAt') }}{{ testAtText }}</span>
              <span v-for="s in testSummaryItems" :key="s.key" class="sum-chip" :class="'st-' + s.key">
                {{ s.label }} {{ s.count }}
              </span>
              <span v-if="testMeta.coverUrl" class="sum-chip" :class="testMeta.coverOk ? 'st-ok' : 'st-blocked'">
                {{ testMeta.coverOk ? $t('settings.coverOK') : $t('settings.coverFail') }}
              </span>
            </div>
            <p v-if="testRan && testMeta.summary" class="muted sm diag-tip">{{ $t('settings.diagHint') }}</p>
            <div v-for="(p, i) in providers.available" :key="p.id" class="prov"
                 :class="{ dragging: provDrag.idx === i, 'drop-target': provDrag.over === i && provDrag.idx !== -1 && provDrag.idx !== i, 'params-open': !!expandedParams[p.id] }"
                 draggable="true"
                 @dragstart="onProvDragStart(i, $event)"
                 @dragover.prevent="onProvDragOver(i)"
                 @drop.prevent="onProvDrop(i)"
                 @dragend="onProvDragEnd">
              <span class="drag-dot" :title="$t('settings.dragSort')">⠿</span>
              <label class="toggle" @dragstart.stop>
                <input type="checkbox" v-model="provOn[p.id]" /><span class="track"></span>
              </label>
              <div class="prov-main">
                <div class="prov-name">
                  {{ p.label }}
                  <code>{{ p.id }}</code>
                  <span v-if="providers.active.includes(p.id)" class="badge ok">{{ $t('settings.active') }}</span>
                </div>
                <div class="prov-desc">{{ p.desc }}</div>
                <div v-if="testResults[p.id]" class="prov-res" :class="'st-' + testResults[p.id].status"
                     :title="testAttemptsTip(testResults[p.id])">
                  <span class="pr-badge">{{ testStatusLabel(testResults[p.id]) }}</span>
                  <span v-if="testResults[p.id].elapsed_ms" class="pr-meta">{{ testResults[p.id].elapsed_ms }} ms</span>
                  <span v-if="testChannel(testResults[p.id])" class="pr-meta">{{ testChannel(testResults[p.id]) }}</span>
                  <span v-if="testResults[p.id].code" class="pr-meta pr-code">{{ testResults[p.id].code }}</span>
                  <span v-if="testResults[p.id].auto_code" class="pr-meta" :title="$t('settings.testAutoHint')">{{ $t('settings.testAuto') }}</span>
                  <span class="pr-msg">{{ testResultLine(testResults[p.id]) }}</span>
                </div>
              </div>
              <div class="prov-ord">
                <button v-if="hasSourceParams(p.id)" class="btn tiny ghost prov-param-btn"
                        :class="{ on: !!expandedParams[p.id] }" :aria-expanded="!!expandedParams[p.id]"
                        @click.stop="toggleSourceParams(p.id)">
                  {{ $t('settings.params') }}
                </button>
                <button class="btn tiny ghost prov-test-btn" :disabled="testing" @click.stop="runScraperTest([p.id])">
                  {{ testingId === p.id ? $t('settings.testing') : $t('settings.testOne') }}
                </button>
                <button class="btn tiny ghost" :disabled="i === 0" @click="moveProvider(p.id, -1)" :data-tip="$t('settings.moveUp')">↑</button>
                <button class="btn tiny ghost" :disabled="i === providers.available.length - 1" @click="moveProvider(p.id, 1)" :data-tip="$t('settings.moveDown')">↓</button>
              </div>
              <div v-if="hasSourceParams(p.id) && expandedParams[p.id]" class="prov-params"
                   @dragstart.stop.prevent @click.stop>
                <template v-if="p.id === 'http_json' || p.id === 'http_html'">
                  <p class="hint">{{ $t('settings.customSourceHint') }}</p>
                  <textarea v-if="p.id === 'http_json'" v-model="jsonText" rows="8" spellcheck="false"></textarea>
                  <textarea v-else v-model="htmlText" rows="8" spellcheck="false"></textarea>
                </template>
                <template v-else>
                  <p class="hint">{{ $t('settings.mirrorHint') }}</p>
                  <div class="field">
                    <label>Base URL</label>
                    <input v-model="cfg.scraper[p.id].base_url" :placeholder="sourceBasePh(p.id)" />
                  </div>
                  <div class="field">
                    <label>{{ $t('settings.mirrors') }}</label>
                    <input v-model="mirrorText[p.id]" :placeholder="$t('settings.mirrorsPh')" />
                  </div>
                  <div v-if="p.id !== 'fc2db'" class="field">
                    <label>Cookie</label>
                    <input v-model="cfg.scraper[p.id].cookie" :placeholder="sourceCookiePh(p.id)" />
                  </div>
                  <label class="chk-line">
                    <input type="checkbox" v-model="cfg.scraper[p.id].direct" />
                    <span>{{ $t('settings.direct') }}</span>
                  </label>
                </template>
              </div>
            </div>
            <p v-if="!providers.available.length" class="muted">{{ $t('settings.noSource') }}</p>
            <p class="muted">
              {{ $t('settings.mtMovedHint') }}
              <button class="link-btn" @click="state.settingsTab = 'ext'">{{ $t('settings.tab.ext') }} →</button>
            </p>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveScraper">{{ $t('settings.srcSave') }}</button>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.reqSettings') }}</div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.timeout') }}</label>
              <div class="hstack"><input type="number" v-model="cfg.scraper.timeout" style="width:100px" /><span class="muted">{{ $t('settings.timeoutSub') }}</span></div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.delay') }}</label>
              <div class="hstack"><input type="number" v-model="cfg.scraper.delay_ms" style="width:100px" /><span class="muted">{{ $t('settings.delaySub') }}</span></div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.workers') }}</label>
              <div class="hstack"><input type="number" min="1" max="16" v-model="cfg.scraper.workers" style="width:100px" /><span class="muted">{{ $t('settings.workersSub') }}</span></div>
            </div>
            <div class="field-row checkbox">
              <label>{{ $t('settings.overwrite') }}</label>
              <label class="toggle"><input type="checkbox" v-model="cfg.scraper.overwrite" /><span class="track"></span></label>
            </div>
          </div>
        </div>

        <!-- ============ 女优资料插件（数据源） ============ -->
        <div class="panel">
          <div class="panel-head">
            {{ $t('settings.wikiTitle') }}
            <span class="sub">{{ $t('settings.wikiSub') }}</span>
          </div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.wikiLang') }}</label>
              <div class="hstack">
                <input v-model="cfg.wiki.languages" placeholder="ja,zh" style="width:140px" />
                <span class="muted sm">{{ $t('settings.wikiLangHint') }}</span>
              </div>
            </div>
            <div class="prov" v-for="p in pluginList" :key="p.id">
              <label class="toggle">
                <input type="checkbox" :checked="p.enabled" @change="togglePluginOn(p)" />
                <span class="track"></span>
              </label>
              <div class="prov-main">
                <div class="prov-name">
                  {{ p.name }}
                  <code>{{ p.id }}</code>
                  <span v-if="p.enabled" class="badge ok">{{ $t('settings.active') }}</span>
                </div>
                <div class="prov-desc">{{ p.description }}</div>
              </div>
            </div>
            <p v-if="!pluginList.length" class="muted">{{ $t('settings.noPlugin') }}</p>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="savingWiki" @click="saveWiki">{{ $t('settings.wikiSave') }}</button>
          </div>
        </div>
        <div class="panel">
          <div class="panel-head">{{ $t('settings.sites') }}</div>
          <div class="panel-sub">{{ $t('settings.sitesSub') }}</div>
          <div class="panel-body">
            <div class="sites-toolbar">
              <button class="btn btn-primary" @click="openAddSite">
                <span class="i">＋</span> {{ $t('settings.sitesAdd') }}
              </button>
              <button class="btn" @click="addCommonSites">
                <span class="i">⚡</span> {{ $t('settings.sitesAddCommon') }}
              </button>
            </div>
            <div v-if="!cfg.online_sites.length" class="empty-hint">{{ $t('settings.sitesEmpty') }}</div>
            <ul v-else class="sites-list">
              <li v-for="(s, i) in cfg.online_sites" :key="s.id" class="sites-item">
                <label class="switch sm">
                  <input type="checkbox" v-model="s.enabled" />
                  <span class="track"></span>
                </label>
                <div class="sites-info">
                  <div class="sites-name">
                    {{ s.name }}
                    <span class="sites-kind" :class="{ watch: s.kind === 'watch' }">
                      {{ s.kind === 'watch' ? $t('settings.sitesKindWatch') : $t('settings.sitesKindMeta') }}
                    </span>
                  </div>
                  <div class="sites-url">{{ s.url }}</div>
                </div>
                <div class="sites-actions">
                  <button class="btn btn-ghost sm" :title="$t('settings.sitesUp')" @click="moveSite(i, -1)">↑</button>
                  <button class="btn btn-ghost sm" :title="$t('settings.sitesDown')" @click="moveSite(i, 1)">↓</button>
                  <button class="btn btn-ghost sm" @click="openEditSite(s)">{{ $t('settings.sitesEdit') }}</button>
                  <button class="btn btn-ghost sm danger" @click="deleteSite(s)">{{ $t('settings.sitesDelete') }}</button>
                </div>
              </li>
            </ul>
            <div class="form-actions">
              <button class="btn btn-primary" :disabled="savingSites" @click="saveSites">
                {{ savingSites ? '…' : $t('settings.sitesSave') }}
              </button>
            </div>
          </div>
        </div>
        <!-- 新增/编辑弹窗 -->
        <div v-if="editingSite" class="modal-mask" @click.self="closeSiteEditor">
          <div class="modal">
            <div class="modal-head">{{ editingSite === 'new' ? $t('settings.sitesAddTitle') : $t('settings.sitesEditTitle') }}</div>
            <div class="modal-body">
              <div class="form-row">
                <label>{{ $t('settings.sitesName') }}</label>
                <input v-model="draftSite.name" :placeholder="$t('settings.sitesUrlPh')" />
              </div>
              <div class="form-row">
                <label>{{ $t('settings.sitesUrl') }}</label>
                <input v-model="draftSite.url" :placeholder="$t('settings.sitesUrlPh')" />
              </div>
              <div class="form-hint">{{ $t('settings.sitesUrlHint') }}</div>
              <div class="form-row">
                <label>{{ $t('settings.sitesKind') }}</label>
                <select v-model="draftSite.kind">
                  <option value="meta">{{ $t('settings.sitesKindMeta') }}</option>
                  <option value="watch">{{ $t('settings.sitesKindWatch') }}</option>
                </select>
              </div>
              <div class="form-hint">{{ $t('settings.sitesKindHint') }}</div>
              <div class="form-row inline">
                <label class="switch sm">
                  <input type="checkbox" v-model="draftSite.enabled" />
                  <span class="track"></span>
                </label>
                <span>{{ $t('settings.sitesEnabled') }}</span>
              </div>
              <div class="preview-box" v-if="draftSite.url.includes('{code}')">
                <div class="preview-title">{{ $t('settings.sitesPreview') }}</div>
                <div class="form-row inline">
                  <label>{{ $t('settings.sitesPreviewDesc', { code: sitesPreviewCode }) }}</label>
                </div>
                <a class="preview-link" :href="renderUrl(draftSite, sitesPreviewCode)" target="_blank" rel="noopener">{{ renderUrl(draftSite, sitesPreviewCode) }}</a>
              </div>
            </div>
            <div class="modal-foot">
              <button class="btn btn-ghost" @click="closeSiteEditor">{{ $t('common.cancel') }}</button>
              <button class="btn btn-primary" @click="saveSiteEditor">{{ $t('common.save') }}</button>
            </div>
          </div>
        </div>
      </template>

      <!-- ============ 在线字幕源 ============ -->
      <!-- ============ 文件名标签规则 ============ -->
      <template v-else-if="tab === 'tags'">
        <details class="panel tag-guide">
          <summary class="panel-head">
            {{ $t('settings.tagGuideTitle') }}
            <span class="sub">{{ $t('settings.tagGuideToggle') }}</span>
          </summary>
          <div class="panel-body">
            <h4>{{ $t('settings.tagGuideHowTitle') }}</h4>
            <ul>
              <li>{{ $t('settings.tagGuideHow1') }}</li>
              <li>{{ $t('settings.tagGuideHow2') }}</li>
              <li>{{ $t('settings.tagGuideHow3') }}</li>
            </ul>
            <h4>{{ $t('settings.tagGuideConfTitle') }}</h4>
            <ul>
              <li>{{ $t('settings.tagGuideConf1') }}</li>
              <li>{{ $t('settings.tagGuideConf2') }}</li>
              <li>{{ $t('settings.tagGuideConf3') }}</li>
              <li>{{ $t('settings.tagGuideConf4') }}</li>
            </ul>
            <h4>{{ $t('settings.tagGuideFixTitle') }}</h4>
            <ul>
              <li>{{ $t('settings.tagGuideFix1') }}</li>
              <li>{{ $t('settings.tagGuideFix2') }}</li>
              <li>{{ $t('settings.tagGuideFix3') }}</li>
            </ul>
            <h4>{{ $t('settings.tagGuideDictTitle') }}</h4>
            <ul>
              <li>{{ $t('settings.tagGuideDict1') }}</li>
              <li>{{ $t('settings.tagGuideDict2') }}</li>
              <li>{{ $t('settings.tagGuideDict3') }}</li>
            </ul>
          </div>
        </details>

        <div class="panel">
          <div class="panel-head">
            {{ $t('settings.tagRulesTitle') }}
            <span class="sub">{{ $t('settings.tagRulesSub') }}</span>
            <button class="btn tiny ghost" style="margin-left:auto" @click="askAssistant">
              {{ $t('settings.askAssistant') }}
            </button>
          </div>
          <div class="panel-body">
            <div class="field-row checkbox">
              <label>{{ $t('settings.tagDeriveEnabled') }}</label>
              <label class="toggle">
                <input type="checkbox" v-model="cfg.tags.derive_enabled" /><span class="track"></span>
              </label>
            </div>
            <p class="muted sm">{{ $t('settings.tagDeriveHint') }}</p>
            <div class="field-row">
              <label>{{ $t('settings.tagMinConfidence') }}</label>
              <div class="hstack">
                <input type="number" min="0" max="100" v-model="cfg.tags.min_confidence" style="width:100px" />
                <span class="muted">{{ $t('settings.tagMinConfidenceHint') }}</span>
              </div>
            </div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">
            {{ $t('settings.tagRuleList') }}
            <span class="sub">{{ $t('settings.tagRuleListSub') }}</span>
          </div>
          <div class="panel-body">
            <div v-for="rule in rulesList" :key="rule.id" class="tag-rule">
              <div class="field-row">
                <label class="toggle">
                  <input type="checkbox" v-model="ruleState[rule.id].enabled" /><span class="track"></span>
                </label>
                <div class="hstack grow">
                  <b>{{ rule.tag }}</b>
                  <code>{{ rule.id }}</code>
                  <span class="muted sm">{{ rule.group }}</span>
                </div>
                <input type="number" min="0" max="100" v-model="ruleState[rule.id].confidence" style="width:90px" />
                <span class="muted sm">{{ $t('settings.tagRuleConfidence') }}</span>
              </div>
              <details class="adv">
                <summary>{{ $t('settings.tagRulePattern') }}</summary>
                <p class="hint">{{ $t('settings.tagRulePatternHint') }}</p>
                <textarea v-model="ruleState[rule.id].pattern" rows="2" spellcheck="false"></textarea>
                <div class="hstack" style="margin-top:6px">
                  <button class="link-btn" @click="resetRulePattern(rule)">
                    {{ $t('settings.tagRulePatternReset') }}
                  </button>
                  <span v-if="rulePatternError(rule)" class="tag-err">
                    {{ $t('settings.tagRulePatternBad', { msg: rulePatternError(rule) }) }}
                  </span>
                </div>
              </details>
            </div>
            <p v-if="!rulesList.length" class="muted">{{ $t('settings.tagRuleEmpty') }}</p>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">
            {{ $t('settings.tagTestTitle') }}
            <span class="sub">{{ $t('settings.tagTestSub') }}</span>
          </div>
          <div class="panel-body">
            <p class="hint">{{ $t('settings.tagTestHint') }}</p>
            <div class="hstack">
              <input v-model="tagTestName" :placeholder="$t('settings.tagTestPh')"
                     style="flex:1 1 auto;min-width:220px" />
              <button class="btn" :disabled="tagTesting" @click="runTagRuleTest">
                {{ tagTesting ? $t('settings.tagTesting') : $t('settings.tagTestBtn') }}
              </button>
            </div>
            <p v-if="tagTestMsg" class="muted sm">{{ tagTestMsg }}</p>
            <div v-if="tagTestHits.length" class="tag-test-list">
              <div v-for="hit in tagTestHits" :key="hit.name" class="tag-test-row">
                <b>{{ hit.name }}</b>
                <span class="badge ok">{{ hit.confidence }}%</span>
                <span class="muted sm">{{ hit.group }} · {{ hit.rule_id }}</span>
                <span class="muted sm ellipsis" :title="hit.evidence">{{ hit.evidence }}</span>
              </div>
            </div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.tagCustomTitle') }}</div>
          <div class="panel-body">
            <p class="hint">{{ $t('settings.tagCustomHint') }}</p>
            <div class="field">
              <label>{{ $t('settings.tagExtraStudios') }}</label>
              <textarea v-model="extraStudiosText" rows="4" spellcheck="false"
                        :placeholder="$t('settings.tagExtraStudiosPh')"></textarea>
            </div>
            <div class="field">
              <label>{{ $t('settings.tagExtraCodes') }}</label>
              <textarea v-model="extraCodesText" rows="4" spellcheck="false"
                        :placeholder="$t('settings.tagExtraCodesPh')"></textarea>
            </div>
          </div>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveTagRules">
              {{ $t('settings.tagRulesSave') }}
            </button>
          </div>
        </div>
      </template>

      <template v-else-if="tab === 'subtitles'">
        <div class="panel">
          <div class="panel-head">
            {{ $t('settings.subSourcesTitle') }}
            <span class="sub">{{ $t('settings.subSourcesSub') }}</span>
          </div>
          <div class="panel-body">
            <div class="field-row checkbox">
              <label>{{ $t('settings.subEnabled') }}</label>
              <label class="toggle"><input type="checkbox" v-model="cfg.subtitles.enabled" /><span class="track"></span></label>
            </div>
            <div v-for="s in subSources" :key="s.id" class="prov">
              <label class="toggle"><input type="checkbox" v-model="subOn[s.id]" /><span class="track"></span></label>
              <div class="prov-main">
                <div class="prov-name">
                  {{ s.label }} <code>{{ s.id }}</code>
                  <span v-if="s.needs_key && s.configured" class="badge ok">{{ $t('settings.subKeySet') }}</span>
                  <span v-else-if="s.needs_key" class="badge">{{ $t('settings.subKeyMissing') }}</span>
                </div>
                <div class="prov-desc">{{ $t('settings.subSourceDesc.' + s.id) }}</div>
              </div>
              <div v-if="SUB_KEY_OF[s.id]" class="field">
                <input v-model="subKeys[SUB_KEY_OF[s.id]]" type="password" autocomplete="new-password"
                       :placeholder="s.configured ? $t('settings.subKeySaved') : $t('settings.subKeyPh')" />
              </div>
            </div>
            <div class="prov">
              <label class="toggle"><input type="checkbox" v-model="subOn.custom" /><span class="track"></span></label>
              <div class="prov-main">
                <div class="prov-name">{{ $t('settings.subCustom') }} <code>custom</code></div>
                <div class="prov-desc">{{ $t('settings.subSourceDesc.custom') }}</div>
              </div>
            </div>
            <p class="muted">{{ $t('settings.subParallelHint') }}</p>
          </div>
        </div>

        <div v-if="subOn.custom" class="panel">
          <div class="panel-head">
            {{ $t('settings.subCustomTitle') }}
            <span class="sub">{{ $t('settings.subCustomSub') }}</span>
          </div>
          <div class="panel-body">
            <div v-for="(s, i) in cfg.subtitles.custom_sources" :key="i" class="site">
              <div class="field">
                <label>{{ $t('settings.subCustomName') }}</label>
                <input v-model="s.name" :placeholder="$t('settings.subCustomNamePh')" />
                <label class="toggle"><input type="checkbox" v-model="s.enabled" /><span class="track"></span></label>
                <button class="btn tiny ghost" @click="cfg.subtitles.custom_sources.splice(i, 1)">
                  {{ $t('settings.subCustomDel') }}
                </button>
              </div>
              <div class="field"><label>{{ $t('settings.subCustomUrl') }}</label>
                <input v-model="s.url" placeholder="https://example.com/api?q={code}" /></div>
              <div class="field"><label>{{ $t('settings.subCustomRoot') }}</label>
                <input v-model="s.root" placeholder="data.items" /></div>
              <div class="field"><label>{{ $t('settings.subCustomFields') }}</label>
                <input v-model="s.field_map" placeholder="name,url,lang,ext" /></div>
              <div class="field"><label>{{ $t('settings.subCustomHosts') }}</label>
                <input v-model="s.hosts" placeholder="example.com, cdn.example.com" /></div>
            </div>
            <button class="btn tiny" @click="addCustomSource">{{ $t('settings.subCustomAdd') }}</button>
          </div>
        </div>

        <div class="panel">
          <details class="adv">
          <summary class="panel-head">{{ $t('settings.subPerfTitle') }} <span class="sub">{{ $t('settings.advOptions') }}</span></summary>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.subTimeout') }}</label>
              <div class="hstack"><input type="number" min="2" max="60" v-model="cfg.subtitles.search_timeout" style="width:100px" /><span class="muted">{{ $t('settings.subTimeoutSub') }}</span></div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.subWorkers') }}</label>
              <div class="hstack"><input type="number" min="1" max="32" v-model="cfg.subtitles.max_workers" style="width:100px" /><span class="muted">{{ $t('settings.subWorkersSub') }}</span></div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.subVariants') }}</label>
              <div class="hstack"><input type="number" min="1" max="8" v-model="cfg.subtitles.max_variants" style="width:100px" /><span class="muted">{{ $t('settings.subVariantsSub') }}</span></div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.subMaxCandidates') }}</label>
              <div class="hstack"><input type="number" min="1" max="100" v-model="cfg.subtitles.max_candidates" style="width:100px" /><span class="muted">{{ $t('settings.subMaxCandidatesSub') }}</span></div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.subCacheTtl') }}</label>
              <div class="hstack"><input type="number" min="0" max="86400" v-model="cfg.subtitles.cache_ttl" style="width:100px" /><span class="muted">{{ $t('settings.subCacheTtlSub') }}</span></div>
            </div>
          </div>
          </details>
          <div class="panel-foot">
            <button class="btn primary" :disabled="saving" @click="saveSubtitles">{{ $t('settings.subSave') }}</button>
          </div>
        </div>
      </template>

      <!-- ============ 扩展组件（FFmpeg / 语音识别依赖 / 模型） ============ -->
      <ExtPanel v-else-if="tab === 'ext'" />

      <!-- ============ 隐私 ============ -->
      <template v-else-if="tab === 'privacy'">
        <!-- 隐私保护：桌面防窥（见 docs/安全与隐私设计.md 的 L4） -->
        <div class="panel">
          <div class="panel-head">{{ $t('privacy.title') }}</div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('privacy.idleMinutes') }}</label>
              <input class="inp" type="number" min="0" style="max-width:110px" v-model.number="cfg.privacy.idle_lock_minutes" @input="scheduleSavePrivacy()" />
            </div>
            <span class="hint">{{ $t('privacy.idleHint') }}</span>

            <div class="field col">
              <label>{{ $t('privacy.unlockTitle') }}</label>
              <div class="hstack">
                <input class="inp mono" v-model="pinInput" :type="showPin ? 'text' : 'password'" name="avm-code" autocomplete="new-password" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore data-bwignore :placeholder="$t('privacy.pinSetPh')" style="max-width:280px" />
                <button class="btn tiny ghost" @click="showPin = !showPin">{{ showPin ? '🙈' : '👁' }}</button>
                <button class="btn tiny" :disabled="savingPin" @click="savePin">{{ $t('privacy.pinSet') }}</button>
                <button class="btn tiny ghost" :disabled="savingPin || !hasPin" @click="clearPin">{{ $t('privacy.pinClear') }}</button>
                <span class="muted sm">{{ hasPin ? $t('privacy.pinHas') : $t('privacy.pinNone') }}</span>
              </div>
              <span class="hint">{{ $t('privacy.unlockHint') }}</span>
            </div>

            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.privacy.neutral_title" @change="scheduleSavePrivacy()" /><span class="track"></span>
              </label>
              <span>{{ $t('privacy.neutralTitle') }}</span>
              <span class="hint">{{ $t('privacy.neutralTitleHint') }}</span>
            </div>
            <div class="field col">
              <label>{{ $t('privacy.siteSubtitle') }}</label>
              <input class="inp" v-model="cfg.privacy.site_subtitle" :placeholder="$t('privacy.siteSubtitlePh')" style="max-width:320px" @input="scheduleSavePrivacy()" />
              <span class="hint">{{ $t('privacy.siteSubtitleHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.privacy.pause_when_hidden" @change="scheduleSavePrivacy()" /><span class="track"></span>
              </label>
              <span>{{ $t('privacy.pauseHidden') }}</span>
              <span class="hint">{{ $t('privacy.pauseHiddenHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.privacy.lock_on_start" @change="scheduleSavePrivacy()" /><span class="track"></span>
              </label>
              <span>{{ $t('privacy.lockOnStart') }}</span>
              <span class="hint">{{ $t('privacy.lockOnStartHint') }}</span>
            </div>
            <div class="field col">
              <label>{{ $t('privacy.panicKey') }}</label>
              <input class="inp mono" v-model="cfg.privacy.panic_key" placeholder="Ctrl+Shift+H" style="max-width:260px" @input="scheduleSavePrivacy()" />
              <span class="hint">{{ $t('privacy.panicKeyHint') }}</span>
            </div>
            <div class="field col">
              <label>{{ $t('privacy.testTitle') }}</label>
              <div class="hstack" style="align-items:center;gap:10px;flex-wrap:wrap">
                <button class="btn tiny" @click="testLock">{{ $t('privacy.testBtn') }}</button>
                <span class="hint">{{ $t('privacy.testHint') }}</span>
              </div>
            </div>
            <span class="hint">{{ savingPrivacy ? $t('settings.saving') : $t('privacy.autoSaved') }}</span>
          </div>
        </div>

        <!-- 受信设备：勾选「记住此设备 30 天」的机器，可一键全部忘记 -->
        <div class="panel">
          <div class="panel-head">{{ $t('privacy.trustedTitle') }}</div>
          <div class="panel-body">
            <p class="hint">{{ $t('privacy.trustedHint') }}</p>
            <div class="hstack" style="align-items:center;gap:10px;flex-wrap:wrap">
              <span>{{ $t('privacy.trustedCount', { n: trusted.length }) }}</span>
              <button class="btn tiny" :disabled="!trusted.length" @click="forgetTrusted">
                {{ $t('privacy.trustedForget') }}
              </button>
            </div>
            <div v-if="trusted.length" class="field col" style="margin-top:10px">
              <div v-for="(d, i) in trusted" :key="i" class="sec-row">
                <span class="mono">{{ d.ip || '-' }}</span>
                <span class="muted sm sec-grow ellipsis">{{ d.ua }}</span>
                <span class="muted sm tabular" :title="fmtDateTime(d.last)">{{ fmtAgo(d.last) }}</span>
              </div>
            </div>
          </div>
        </div>
      </template>

      <!-- ============ 通用（语言 / 外观 / 网络） ============ -->
      <template v-else-if="tab === 'general'">

        <!-- 网络：所有出站请求共用这一个出口 -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.netTitle') }}</div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.netProxy') }}</label>
              <input class="inp" v-model="cfg.network.proxy" placeholder="http://127.0.0.1:7890" @change="saveNetwork" style="max-width:320px" />
              <span class="hint">{{ $t('settings.netProxyHint') }}</span>
            </div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">{{ $t('settings.themeDisplay') }}</div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.language') }}</label>
              <select :value="i18nState.lang" @change="setLang($event.target.value)" style="width:160px">
                <option v-for="l in LANGUAGES" :key="l.code" :value="l.code">{{ l.label }}</option>
              </select>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.theme') }}</label>
              <div class="btn-group">
                <button class="btn tiny" :class="{ active: state.theme === 'dark' }" @click="state.theme = 'dark'">{{ $t('settings.themeDark') }}</button>
                <button class="btn tiny" :class="{ active: state.theme === 'light' }" @click="state.theme = 'light'">{{ $t('settings.themeLight') }}</button>
              </div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.density') }}</label>
              <div class="btn-group">
                <button class="btn tiny" :class="{ active: state.density === 'cozy' }" @click="state.density = 'cozy'">{{ $t('settings.densityCozy') }}</button>
                <button class="btn tiny" :class="{ active: state.density === 'compact' }" @click="state.density = 'compact'">{{ $t('settings.densityCompact') }}</button>
              </div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.detailLayout') }}</label>
              <div class="btn-group">
                <button class="btn tiny" :class="{ active: state.detailLayout === 'hero' }"
                        @click="state.detailLayout = 'hero'">{{ $t('settings.detailLayoutHero') }}</button>
                <button class="btn tiny" :class="{ active: state.detailLayout === 'split' }"
                        @click="state.detailLayout = 'split'">{{ $t('settings.detailLayoutSplit') }}</button>
                <button class="btn tiny" :class="{ active: state.detailLayout === 'compact' }"
                        @click="state.detailLayout = 'compact'">{{ $t('settings.detailLayoutCompact') }}</button>
              </div>
            </div>
            <span class="hint">{{ $t('settings.detailLayoutHint') }}</span>
            <div class="field-row">
              <label>{{ $t('settings.cardSize') }}</label>
              <div class="btn-group">
                <button class="btn tiny" :class="{ active: state.cardSize === 'dense' }" @click="state.cardSize = 'dense'">{{ $t('settings.cardSizeSmall') }}</button>
                <button class="btn tiny" :class="{ active: state.cardSize === 'normal' }" @click="state.cardSize = 'normal'">{{ $t('settings.cardSizeNormal') }}</button>
                <button class="btn tiny" :class="{ active: state.cardSize === 'large' }" @click="state.cardSize = 'large'">{{ $t('settings.cardSizeLarge') }}</button>
              </div>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.pageSize') }}</label>
              <select v-model.number="state.page_size" style="width:120px">
                <option :value="30">30</option>
                <option :value="60">60</option>
                <option :value="120">120</option>
                <option :value="240">240</option>
              </select>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.playerMode') }}</label>
              <div class="btn-group">
                <button class="btn tiny" :class="{ active: state.playerMode === 'auto' }" @click="state.playerMode = 'auto'" :title="$t('settings.playerModeAutoHint')">{{ $t('settings.playerModeAuto') }}</button>
                <button class="btn tiny" :class="{ active: state.playerMode === 'web' }" @click="state.playerMode = 'web'">{{ $t('settings.playerModeWeb') }}</button>
                <button class="btn tiny" :class="{ active: state.playerMode === 'external' }" @click="state.playerMode = 'external'">{{ $t('settings.playerModeExternal') }}</button>
              </div>
            </div>
            <span class="hint">{{ $t('settings.playerModeHint') }}</span>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="state.recentOpenPlaylist" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.recentOpenPlaylist') }}</span>
              <span class="hint">{{ $t('settings.recentOpenPlaylistHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="state.recentAutoPlay" :disabled="!state.recentOpenPlaylist" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.recentAutoPlay') }}</span>
              <span class="hint">{{ $t('settings.recentAutoPlayHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="state.aiFab" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.aiFab') }}</span>
              <span class="hint">{{ $t('settings.aiFabHint') }}</span>
            </div>
          </div>
        </div>

        <!-- 桌面集成：托盘（固定启用）/ 开机自启 / 退出服务（仅 Windows 打包版显示） -->
        <div class="panel" v-if="desktop.tray_supported || desktop.autostart_supported">
          <div class="panel-head">{{ $t('settings.desktopTitle') }}</div>
          <div class="panel-body">
            <div class="field" v-if="desktop.tray_supported">
              <span>{{ $t('settings.trayEnabled') }}</span>
              <span class="hint">{{ $t('settings.trayHint') }}</span>
            </div>
            <div class="field" v-if="desktop.autostart_supported">
              <label class="toggle">
                <input type="checkbox" :checked="desktop.autostart" @change="setDesktop({ autostart: $event.target.checked })" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.autoStart') }}</span>
              <span class="hint">{{ $t('settings.autoStartHint') }}</span>
            </div>
            <div class="field" v-if="desktop.tray_supported">
              <div class="hstack">
                <button class="btn tiny danger" :disabled="quitting" @click="quitService">{{ $t('settings.quitService') }}</button>
              </div>
              <span class="hint">{{ $t('settings.quitServiceHint') }}</span>
            </div>
          </div>
        </div>
      </template>

      <!-- ============ 通知推送 ============ -->
      <template v-else-if="tab === 'notify'">
        <div class="panel">
          <div class="panel-head">{{ $t('settings.notifyTitle') }} <span class="sub">{{ $t('settings.notifySub') }}</span></div>
          <div class="panel-body">
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="notifyCfg.enabled" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.notifyEnabled') }}</span>
            </div>
            <div class="field">
              <label>{{ $t('settings.notifyEvents') }}</label>
              <div class="notify-events">
                <label v-for="ev in NOTIFY_EVENTS" :key="ev.key" class="chk">
                  <input type="checkbox" v-model="notifyCfg.events[ev.key]" />
                  <span>{{ $t(ev.label) }}</span>
                </label>
              </div>
            </div>
          </div>
        </div>

        <div class="panel">
          <div class="panel-head">
            {{ $t('settings.notifyChannels') }}
            <div class="spacer"></div>
            <select v-model="newChannelType" class="sel" style="width:180px">
              <option v-for="ty in NOTIFY_TYPES" :key="ty.key" :value="ty.key">{{ $t(ty.label) }}</option>
            </select>
            <button class="btn tiny primary" @click="addNotifyChannel">{{ $t('settings.notifyAdd') }}</button>
          </div>
          <div class="panel-body">
            <p v-if="!notifyCfg.channels.length" class="muted sm">{{ $t('settings.notifyNoChannels') }}</p>
            <div v-for="(ch, idx) in notifyCfg.channels" :key="ch.id || idx" class="notify-ch">
              <div class="notify-ch-head">
                <label class="toggle">
                  <input type="checkbox" v-model="ch.enabled" /><span class="track"></span>
                </label>
                <b>{{ typeLabel(ch.type) }}</b>
                <input class="inp" v-model="ch.name" :placeholder="$t('settings.notifyNamePh')" style="max-width:200px" />
                <div class="spacer"></div>
                <button class="btn tiny" :disabled="notifyTesting" @click="testNotifyChannel(ch)">{{ $t('settings.notifyTest') }}</button>
                <button class="btn tiny ghost" @click="notifyCfg.channels.splice(idx, 1)">{{ $t('settings.notifyRemove') }}</button>
              </div>
              <div class="notify-fields">
                <template v-if="ch.type === 'webhook'">
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldWebhookUrl') }}</label>
                    <input class="inp" v-model="ch.url" :placeholder="ch.url_set ? $t('settings.notifySecretSet') : 'https://…'" />
                  </div>
                </template>
                <template v-else-if="ch.type === 'bark'">
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldBarkServer') }}</label>
                    <input class="inp" v-model="ch.server" placeholder="https://api.day.app" />
                  </div>
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldBarkKey') }}</label>
                    <input class="inp" v-model="ch.key" :placeholder="ch.key_set ? $t('settings.notifySecretSet') : ''" />
                  </div>
                </template>
                <template v-else-if="ch.type === 'ntfy'">
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldNtfyServer') }}</label>
                    <input class="inp" v-model="ch.server" placeholder="https://ntfy.sh" />
                  </div>
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldNtfyTopic') }}</label>
                    <input class="inp" v-model="ch.topic" placeholder="avm" />
                  </div>
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldNtfyToken') }}</label>
                    <input class="inp" v-model="ch.token" :placeholder="ch.token_set ? $t('settings.notifySecretSet') : ''" />
                  </div>
                </template>
                <template v-else-if="ch.type === 'telegram'">
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldTgToken') }}</label>
                    <input class="inp" v-model="ch.token" :placeholder="ch.token_set ? $t('settings.notifySecretSet') : '123456:ABC…'" />
                  </div>
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldTgChat') }}</label>
                    <input class="inp" v-model="ch.chat_id" placeholder="-1001234567890" />
                  </div>
                </template>
                <template v-else-if="ch.type === 'wecom'">
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldWecomUrl') }}</label>
                    <input class="inp" v-model="ch.url" :placeholder="ch.url_set ? $t('settings.notifySecretSet') : 'https://qyapi.weixin.qq.com/…'" />
                  </div>
                </template>
                <template v-else-if="ch.type === 'feishu'">
                  <div class="field-row">
                    <label>{{ $t('settings.notifyFieldFeishuUrl') }}</label>
                    <input class="inp" v-model="ch.url" :placeholder="ch.url_set ? $t('settings.notifySecretSet') : 'https://open.feishu.cn/…'" />
                  </div>
                </template>
              </div>
            </div>
          </div>
          <div class="panel-foot">
            <button class="btn" :disabled="notifyTesting" @click="testNotifyAll">{{ $t('settings.notifyTestAll') }}</button>
            <button class="btn primary" :disabled="notifySaving" @click="saveNotify">{{ $t('common.save') }}</button>
          </div>
        </div>
      </template>

      <BackupPanel v-else-if="tab === 'backup'" />

      <!-- ============ 远程（访问与远程） ============ -->
      <template v-else-if="tab === 'remote'">
        <!-- ===== ① 访问保护 / ② 访问令牌 / ③ 扫码（用户只需理解这三件事） ===== -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.access') }}</div>
          <div class="panel-body">
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="requireToken" @change="saveRequireToken" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.requireToken') }}</span>
              <span class="hint">{{ $t('settings.requireTokenHint') }}</span>
            </div>
            <div class="fw-tip" v-if="!requireToken">
              <div class="fw-tip-title">⚠️ {{ $t('settings.protectOffTitle') }}</div>
              <div class="fw-tip-body">{{ $t('settings.protectOffBody') }}</div>
            </div>

            <div class="field col">
              <label>{{ $t('settings.accessToken') }}</label>
              <div class="tok-row">
                <input class="inp mono" readonly :value="revealValue || serverInfo.access_token" />
                <span v-if="revealValue" class="muted sm tabular">{{ revealLeft }}s</span>
                <button class="btn tiny ghost" :disabled="!!confirmAct" @click="askConfirm('reveal')">{{ $t('settings.tokenShow') }}</button>
                <button class="btn tiny ghost" :disabled="!revealValue" @click="copyText(revealValue)">{{ $t('settings.copy') }}</button>
              </div>
              <span class="muted">{{ $t('settings.tokenHint') }}</span>
              <span class="hint">{{ $t('settings.tokenRevealHint') }}</span>
            </div>

            <div class="fw-tip" v-if="confirmAct">
              <div class="fw-tip-title">
                {{ confirmAct === 'rotate' ? $t('settings.tokenRotateConfirm') : $t('settings.tokenRevealConfirm') }}
              </div>
              <div class="hstack">
                <input class="inp mono" v-model="confirmInput" type="password" :placeholder="$t('settings.tokenPh')" style="max-width:240px" @keyup.enter="runConfirm" />
                <button class="btn tiny primary" :disabled="confirmBusy" @click="runConfirm">{{ $t('common.confirm') }}</button>
                <button class="btn tiny ghost" @click="confirmAct = ''">{{ $t('common.cancel') }}</button>
              </div>
            </div>

            <div class="field col" v-if="!confirmAct && !serverInfo.token_env_locked">
              <label>{{ $t('settings.tokenSetNew') }}</label>
              <div class="hstack">
                <input class="inp mono" v-model="tokInput" :type="showTok ? 'text' : 'password'" name="avm-code" autocomplete="new-password" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore data-bwignore :placeholder="$t('settings.tokenPh')" style="max-width:260px" />
                <button class="btn tiny ghost" @click="showTok = !showTok">{{ showTok ? '🙈' : '👁' }}</button>
                <button class="btn tiny" :disabled="savingTok || !tokInput.trim()" @click="saveToken">{{ savingTok ? $t('settings.saving') : $t('common.save') }}</button>
                <button class="btn tiny danger" :disabled="savingTok" @click="askConfirm('rotate')">{{ $t('settings.tokenRotate') }}</button>
              </div>
              <span class="hint">{{ $t('settings.tokenRotateHint') }}</span>
            </div>
            <div class="fw-tip" v-else-if="!confirmAct && serverInfo.token_env_locked">
              <div class="fw-tip-title">{{ $t('settings.tokenEnvLocked') }}</div>
              <div class="fw-tip-body">{{ $t('settings.tokenEnvLockedHint') }}</div>
            </div>

            <div class="field">
              <label>{{ $t('settings.listenAddr') }}</label>
              <span class="mono">{{ serverInfo.host }}:{{ serverInfo.port }}</span>
            </div>

            <div class="field col lan-share" v-if="lanUrls.length">
              <label>{{ $t('settings.lanAccess') }}</label>
              <div class="lan-share-body">
                <div class="qr-wrap" v-if="qrAvailable">
                  <img class="qr-img" :src="qrUrl" alt="QR" />
                  <div class="muted sm center">{{ $t('settings.scanHint') }}</div>
                </div>
                <div class="qr-off" v-else>
                  <div class="qr-off-title">{{ $t('settings.qrUnavailable') }}</div>
                  <div class="muted sm">{{ $t('settings.qrNeedLogin') }}</div>
                </div>
                <div class="lan-urls">
                  <div
                    v-for="u in lanUrls"
                    :key="u"
                    class="url-row"
                    :class="{ active: qrAvailable && qrAddr === u }"
                    @click="qrAddr = u"
                  >
                    <code class="mono url">{{ u }}</code>
                    <button class="btn tiny ghost" @click.stop="copyText(u)">{{ $t('settings.copy') }}</button>
                  </div>
                  <span class="muted sm" v-if="qrAvailable">{{ $t('settings.tapToQr') }}</span>
                </div>
              </div>
            </div>
            <div class="fw-tip" v-if="lanUrls.length">
              <div class="fw-tip-title">⚠️ {{ $t('settings.fwTitle') }}</div>
              <div class="fw-tip-body">{{ $t('settings.fwBody') }}</div>
              <code class="fw-cmd mono">netsh advfirewall firewall add rule name="AVM" dir=in action=allow protocol=TCP localport={{ serverInfo.port }} profile=any edge=yes</code>
            </div>
          </div>
        </div>

        <!-- ===== ④ 已登录设备 ===== -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.secSessions') }}</div>
          <div class="panel-body">
            <div class="field col" v-if="sessions.length">
              <div v-for="s in sessions" :key="s.id" class="sec-row">
                <span class="mono">{{ s.ip || '-' }}</span>
                <span class="muted sm sec-grow">{{ s.ua }}</span>
                <span class="muted sm tabular" :title="fmtDateTime(s.last)">{{ fmtAgo(s.last) }}</span>
                <span v-if="s.current" class="muted sm">· {{ $t('settings.secCurrent') }}</span>
                <button v-else class="btn tiny ghost" @click="kickSession(s.id)">{{ $t('settings.secRevoke') }}</button>
              </div>
              <span class="hint">{{ $t('settings.secSessionsHint') }}</span>
            </div>

            <div class="field col">
              <label>{{ $t('settings.secAudit') }}</label>
              <div v-if="audit.length">
                <div v-for="(a, i) in audit" :key="i" class="sec-row">
                  <span class="mono">{{ a.ip || '-' }}</span>
                  <span class="muted sm">{{ a.event }}</span>
                  <span class="muted sm sec-grow">{{ a.detail }}</span>
                  <span class="muted sm tabular" :title="fmtDateTime(a.ts)">{{ fmtAgo(a.ts) }}</span>
                </div>
              </div>
              <span v-else class="muted">{{ $t('settings.secAuditEmpty') }}</span>
            </div>

            <div class="hstack">
              <button class="btn tiny ghost" @click="doLogout">{{ $t('settings.secLogout') }}</button>
              <button class="btn tiny ghost" @click="doLogoutAll">{{ $t('settings.secLogoutAll') }}</button>
            </div>
          </div>
        </div>

        <!-- ===== 高级（默认折叠：会话策略 / 两步验证 / API Key） ===== -->
        <details class="adv">
          <summary>{{ $t('settings.advanced') }}</summary>

          <div class="panel">
            <div class="panel-head">{{ $t('settings.secTitle') }}</div>
          <div class="panel-body">
            <div class="field-row">
              <label>{{ $t('settings.secIdleDays') }}</label>
              <input class="inp" type="number" min="0" style="max-width:110px" v-model.number="cfg.server.session_idle_days" />
              <label>{{ $t('settings.secAbsDays') }}</label>
              <input class="inp" type="number" min="0" style="max-width:110px" v-model.number="cfg.server.session_abs_days" />
            </div>
            <span class="hint">{{ $t('settings.secExpHint') }}</span>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.server.session_persist" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.secPersist') }}</span>
              <span class="hint">{{ $t('settings.secPersistHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.server.expose_docs" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.secExposeDocs') }}</span>
              <span class="hint">{{ $t('settings.secExposeDocsHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.server.insecure_skip_verify" @change="onToggleInsecureTls" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.secInsecureTls') }}</span>
              <span class="hint">{{ $t('settings.secInsecureTlsHint') }}</span>
            </div>
            <div class="field col">
              <label>{{ $t('settings.secTrustedProxies') }}</label>
              <input class="inp mono" v-model="trustedProxiesText" placeholder="127.0.0.1, ::1" />
              <span class="hint">{{ $t('settings.secTrustedProxiesHint') }}</span>
            </div>
            <div class="hstack">
              <button class="btn tiny primary" :disabled="savingSec" @click="saveSecurity">{{ $t('common.save') }}</button>
            </div>
          </div>
          </div>

        <!-- 两步验证（TOTP） -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.totpTitle') }}</div>
          <div class="panel-body">
            <div class="field">
              <span>{{ totp.enabled ? $t('settings.totpOn') : $t('settings.totpOff') }}</span>
              <span class="hint">{{ $t('settings.totpHint') }}</span>
            </div>

            <template v-if="!totp.enabled">
              <div v-if="!totpSetupInfo" class="hstack">
                <button class="btn tiny primary" :disabled="busyTotp" @click="startTotpBind">{{ $t('settings.totpBind') }}</button>
              </div>
              <div v-else class="totp-bind">
                <img class="qr-img" :src="totpQrUrl" alt="TOTP" />
                <div class="totp-bind-side">
                  <span class="hint">{{ $t('settings.totpScanHint') }}</span>
                  <div class="field col">
                    <label>{{ $t('settings.totpSecret') }}</label>
                    <div class="hstack">
                      <input class="inp mono" :value="totpSetupInfo.secret" readonly @focus="$event.target.select()" />
                      <button class="btn tiny ghost" @click="copyText(totpSetupInfo.secret)">{{ $t('settings.copy') }}</button>
                    </div>
                    <span class="hint">{{ $t('settings.totpSecretGroup', { s: groupSecret(totpSetupInfo.secret) }) }}</span>
                  </div>
                  <div class="field col">
                    <label>{{ $t('settings.totpCode') }}</label>
                    <input class="inp mono" v-model="totpCodeInput" inputmode="numeric" maxlength="12" :placeholder="$t('settings.totpCodePh')" @keyup.enter="confirmTotpBind" />
                    <span class="hint mono">{{ $t('settings.totpServerTime', { t: serverClockText }) }}</span>
                  </div>
                  <div class="fw-tip">
                    <div class="fw-tip-title">📱 {{ $t('settings.totpMsTitle') }}</div>
                    <div class="fw-tip-body">{{ $t('settings.totpMsHint') }}</div>
                  </div>
                  <div class="hstack">
                    <button class="btn tiny primary" :disabled="busyTotp" @click="confirmTotpBind">{{ $t('settings.totpConfirm') }}</button>
                    <button class="btn tiny ghost" @click="cancelTotpBind">{{ $t('common.cancel') }}</button>
                  </div>
                </div>
              </div>
            </template>

            <template v-else>
              <div class="field col" v-if="recoveryCodes.length">
                <label>{{ $t('settings.totpRecovery') }}</label>
                <code class="mono rec-codes">{{ recoveryCodes.join('   ') }}</code>
                <span class="hint">{{ $t('settings.totpRecoveryHint') }}</span>
                <div class="hstack">
                  <button class="btn tiny ghost" @click="copyText(recoveryCodes.join('\n'))">{{ $t('settings.copy') }}</button>
                </div>
              </div>
              <div class="field col">
                <label>{{ $t('settings.totpCode') }}</label>
                <input class="inp mono" v-model="totpCodeInput" inputmode="numeric" maxlength="20" :placeholder="$t('settings.totpOffPh')" />
                <span class="hint">{{ $t('settings.totpRecoveryLeft', { n: totp.recovery_left }) }}</span>
              </div>
              <div class="hstack">
                <button class="btn tiny danger" :disabled="busyTotp" @click="disableTotp">{{ $t('settings.totpDisable') }}</button>
              </div>
            </template>
          </div>
        </div>

        <!-- 事务 API Key -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.keyTitle') }}</div>
          <div class="panel-body">
            <span class="hint">{{ $t('settings.keyHint') }}</span>
            <div class="hstack">
              <input class="inp" v-model="newKeyName" :placeholder="$t('settings.keyNamePh')" style="max-width:200px" />
              <select class="inp" v-model="newKeyScope" style="max-width:170px">
                <option value="full">{{ $t('settings.keyScopeFull') }}</option>
                <option value="read">{{ $t('settings.keyScopeRead') }}</option>
              </select>
              <button class="btn tiny primary" :disabled="busyKey" @click="doCreateKey">{{ $t('settings.keyCreate') }}</button>
            </div>
            <div v-if="createdKey" class="fw-tip">
              <div class="fw-tip-title">🔑 {{ $t('settings.keyCreatedTitle') }}</div>
              <code class="fw-cmd mono">{{ createdKey }}</code>
              <div class="hstack">
                <button class="btn tiny ghost" @click="copyText(createdKey)">{{ $t('settings.copy') }}</button>
                <button class="btn tiny ghost" @click="createdKey = ''">{{ $t('common.cancel') }}</button>
              </div>
              <div class="fw-tip-body">{{ $t('settings.keyCreatedHint') }}</div>
            </div>
            <div class="field col" v-if="apiKeys.length">
              <div v-for="k in apiKeys" :key="k.id" class="sec-row">
                <span class="mono">{{ k.id }}</span>
                <span class="sec-grow">{{ k.name }}</span>
                <span class="muted sm">{{ k.scope === 'read' ? $t('settings.keyScopeRead') : $t('settings.keyScopeFull') }}</span>
                <span class="muted sm tabular" :title="k.last_used ? fmtDateTime(k.last_used) : ''">{{ k.last_used ? fmtAgo(k.last_used) : $t('settings.keyNever') }}</span>
                <button class="btn tiny ghost" @click="doRevokeKey(k.id)">{{ $t('settings.secRevoke') }}</button>
              </div>
            </div>
            <span v-else class="muted">{{ $t('settings.keyEmpty') }}</span>
          </div>
        </div>

        </details>
      </template>

      <!-- ============ 浏览器接入 ============ -->
      <template v-else-if="tab === 'ingest'">
        <div class="panel">
          <div class="panel-head">{{ $t('settings.ingestTitle') }} <span class="sub">{{ $t('settings.ingestDesc') }}</span></div>
          <div class="panel-body">
            <div class="field">
              <label class="toggle">
                <input type="checkbox" v-model="cfg.ingest.enabled" /><span class="track"></span>
              </label>
              <span>{{ $t('settings.ingestEnable') }}</span>
              <span class="hint">{{ $t('settings.ingestEnableHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle"><input type="checkbox" v-model="cfg.ingest.allow_create" /><span class="track"></span></label>
              <span>{{ $t('settings.ingestAllowCreate') }}</span>
            </div>
            <div class="field">
              <label class="toggle"><input type="checkbox" v-model="cfg.ingest.auto_scrape" /><span class="track"></span></label>
              <span>{{ $t('settings.ingestAutoScrape') }}</span>
              <span class="hint">{{ $t('settings.ingestAutoScrapeHint') }}</span>
            </div>
            <div class="field">
              <label class="toggle"><input type="checkbox" v-model="cfg.ingest.verify_on_link" /><span class="track"></span></label>
              <span>{{ $t('settings.ingestVerify') }}</span>
            </div>
            <div class="field">
              <label class="toggle"><input type="checkbox" v-model="cfg.ingest.auto_failover" /><span class="track"></span></label>
              <span>{{ $t('settings.ingestFailover') }}</span>
            </div>
            <div class="field">
              <label>{{ $t('settings.ingestTtl') }}</label>
              <input class="inp" type="number" min="1" max="168" v-model.number="cfg.ingest.stale_ttl_hours" style="max-width:120px" />
            </div>
            <details class="adv">
              <summary>{{ $t('settings.advOptions') }}</summary>
              <div class="field col" style="margin-top: 8px">
                <label>{{ $t('settings.ingestCors') }}</label>
                <input class="inp" v-model="corsText" placeholder="https://example.com, http://127.0.0.1:5173" />
                <span class="hint">{{ $t('settings.ingestCorsHint') }}</span>
              </div>
            </details>
            <div class="hstack">
              <button class="btn tiny primary" :disabled="saving" @click="saveIngest">{{ $t('common.save') }}</button>
            </div>
          </div>
        </div>

        <div v-if="!localMode" class="panel">
          <div class="panel-head">{{ $t('settings.ingestPair') }}</div>
          <div class="panel-body">
            <span class="hint">{{ $t('settings.ingestPairHint') }}</span>
            <div class="field col">
              <label>{{ $t('settings.ingestServer') }}</label>
              <div v-for="u in ingestUrls" :key="u" class="url-row">
                <code class="mono url">{{ u }}</code>
                <button class="btn tiny ghost" @click="copyText(u)">{{ $t('settings.copy') }}</button>
              </div>
            </div>
            <div class="hstack">
              <button class="btn tiny primary" :disabled="ingestKeyBusy" @click="createIngestKey">{{ $t('settings.ingestCreateKey') }}</button>
            </div>
            <div v-if="ingestKey" class="fw-tip">
              <div class="fw-tip-title">🔑 {{ $t('settings.keyCreatedTitle') }}</div>
              <code class="fw-cmd mono">{{ ingestKey }}</code>
              <div class="hstack">
                <button class="btn tiny ghost" @click="copyText(ingestKey)">{{ $t('settings.copy') }}</button>
                <button class="btn tiny ghost" @click="ingestKey = ''">{{ $t('settings.ingestKeyHide') }}</button>
              </div>
              <div class="fw-tip-body">{{ $t('settings.ingestKeyHint') }}</div>
            </div>
          </div>
        </div>
      </template>

      <!-- ============ 关于 ============ -->
      <template v-else>
        <!-- 主视觉：品牌 + 版本 + 操作 -->
        <div class="about-hero">
          <img class="about-logo" :src="logoUrl" :alt="$t('settings.brand')" />
          <div class="about-brand">{{ $t('settings.brand') }}</div>
          <div class="about-sub">{{ $t('settings.aboutSub') }}</div>
          <div class="about-ver">
            <span class="about-ver-tag">{{ $t('settings.curVersion') }}</span>
            <span class="about-ver-num mono">{{ appVersion || '—' }}</span>
            <span class="about-build muted">{{ buildDate || '' }}</span>
          </div>
          <div class="about-actions">
            <button class="btn ghost" :disabled="checkingUpdate" @click="doCheckUpdate">
              <span v-if="checkingUpdate" class="spinner sm"></span>
              {{ checkingUpdate ? $t('settings.checking') : $t('settings.checkUpdate') }}
            </button>
            <a class="btn ghost" :href="repoUrl" target="_blank" rel="noopener">{{ $t('settings.homepage') }}</a>
          </div>
          <p class="about-local muted">{{ $t('settings.aboutLocal') }}</p>
          <div v-if="updateState === 'upToDate'" class="about-update ok">
            {{ $t('settings.upToDate') }} · v{{ appVersion }}
          </div>
          <div v-else-if="updateState === 'newVersion'" class="about-update warn">
            <span>{{ $t('settings.newVersion') }}：v{{ updateInfo.latest }}<template v-if="updateInfo.released">（{{ updateInfo.released }}）</template></span>
            <a class="btn tiny primary" :href="updateInfo.downloadUrl || releaseUrl" target="_blank" rel="noopener">{{ $t('settings.download') }}</a>
            <button v-if="desktop.self_update && updateInfo.assetUrl" class="btn tiny primary" :disabled="updating" @click="startUpdate">
              {{ updating ? ((updatePct || 0) + '% ' + (updateMsg || $t('settings.updating'))) : $t('settings.updateNow') }}
            </button>
            <p v-if="updateInfo.notes" class="about-notes">{{ updateInfo.notes }}</p>
          </div>
          <div v-else-if="updateState === 'error'" class="about-update err">
            <span>{{ $t('settings.updateFailed') }}</span>
            <a class="btn tiny" :href="releaseUrl" target="_blank" rel="noopener">{{ $t('settings.goRelease') }}</a>
          </div>
        </div>

        <!-- 次：日志与诊断 -->
        <div class="panel log-panel">
          <div class="panel-head">
            {{ $t('settings.logsTitle') }}
            <span class="sub mono log-dir" :title="logInfo.dir">{{ logInfo.dir }}</span>
          </div>
          <div class="panel-body">
            <div class="log-meta muted">
              {{ $t('settings.logsUsage', {
                size: fmtSize(logInfo.total_bytes), days: logInfo.keep_days,
                errorDays: logInfo.error_keep_days, accessDays: logInfo.access_keep_days,
                max: logInfo.max_total_mb,
              }) }}
            </div>
            <div class="field">
              <div class="hstack log-actions">
                <select class="inp log-level" :value="logInfo.level" @change="changeLogLevel($event.target.value)">
                  <option value="INFO">{{ $t('settings.logLevelInfo') }}</option>
                  <option value="DEBUG">{{ $t('settings.logLevelDebug') }}</option>
                </select>
                <button class="btn tiny" :disabled="logsBusy" @click="loadLogs">{{ $t('settings.logRefresh') }}</button>
                <button class="btn tiny primary" :disabled="diagBusy" @click="exportDiagnostics">{{ diagBusy ? $t('settings.logExporting') : $t('settings.logExport') }}</button>
                <button v-if="desktop.tray_supported" class="btn tiny ghost" @click="openLogsDir">{{ $t('settings.logOpenDir') }}</button>
                <button class="btn tiny danger" @click="clearAllLogs">{{ $t('settings.logClear') }}</button>
              </div>
              <label class="log-chk"><input type="checkbox" v-model="diagRedact" />{{ $t('settings.logRedactPaths') }}</label>
              <span class="hint">{{ $t('settings.logHint') }}</span>
            </div>
            <div class="log-cats">
              <button class="btn tiny" :class="logCat === '' ? 'primary' : 'ghost'" @click="logCat = ''; loadLogs()">{{ $t('settings.logCatAll') }}</button>
              <button v-for="c in LOG_CATS" :key="c" class="btn tiny" :class="logCat === c ? 'primary' : 'ghost'" @click="logCat = c; loadLogs()">{{ $t('settings.logCat_' + c) }}</button>
            </div>
            <ul class="log-list">
              <li v-for="f in logFiles" :key="f.file" @click="openLogFile(f)">
                <span class="log-cat" :class="'cat-' + f.category">{{ $t('settings.logCat_' + f.category) }}</span>
                <span class="mono ellipsis">{{ f.name }}</span>
                <span class="muted log-size">{{ fmtSize(f.size) }}</span>
                <span class="muted log-time">{{ fmtDateTime(f.mtime) }}</span>
              </li>
              <li v-if="!logFiles.length" class="muted nohover">{{ $t('settings.logEmpty') }}</li>
            </ul>
          </div>
        </div>

        <!-- 次：数据管理 -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.dataMgmt') }}</div>
          <div class="panel-body">
            <div class="sub-block">
              <div class="sub-title">{{ $t('settings.exportData') }}</div>
              <p class="muted">{{ $t('settings.exportCsvDesc') }}</p>
              <a class="btn tiny" :href="csvUrl()" target="_blank">{{ $t('settings.exportCsv') }}</a>
            </div>
            <div class="sub-block">
              <div class="sub-title">{{ $t('settings.backupMig') }}</div>
              <p class="muted">{{ $t('settings.backupMigDesc') }}</p>
              <ul class="tips">
                <li><b>{{ $t('settings.tipUpgrade').split('：')[0] }}</b>：{{ $t('settings.tipUpgrade').split('：').slice(1).join('：') }}</li>
                <li><b>{{ $t('settings.tipMove').split('：')[0] }}</b>：{{ $t('settings.tipMove').split('：').slice(1).join('：') }}</li>
                <li><b>{{ $t('settings.tipCustom').split('：')[0] }}</b>：{{ $t('settings.tipCustom').split('：').slice(1).join('：') }}</li>
                <li><b>{{ $t('settings.tipCsv').split('：')[0] }}</b>：{{ $t('settings.tipCsv').split('：').slice(1).join('：') }}</li>
              </ul>
            </div>
          </div>
        </div>

        <!-- 次：快捷键 -->
        <div class="panel">
          <div class="panel-head">{{ $t('settings.shortcuts') }}</div>
          <div class="panel-body">
            <div class="kbd-list">
              <div class="kb"><kbd>Ctrl</kbd>+<kbd>K</kbd> 或 <kbd>/</kbd><span>{{ $t('settings.focusSearch') }}</span></div>
              <div class="kb"><kbd>Esc</kbd><span>{{ $t('settings.closeModal') }}</span></div>
              <div class="kb"><kbd>←</kbd> <kbd>→</kbd><span>{{ $t('settings.swipeSkip') }}</span></div>
              <div class="kb"><kbd>1</kbd>–<kbd>5</kbd><span>{{ $t('settings.swipeRate') }}</span></div>
              <div class="kb"><kbd>F</kbd> / <kbd>Z</kbd><span>{{ $t('settings.swipeFav') }}</span></div>
            </div>
          </div>
        </div>
      </template>
      </div>
    </div>

    <!-- 目录浏览器 -->
    <Teleport to="body">
      <div v-if="browser.open" class="modal-mask" @click.self="browser.open = false">
        <div class="modal">
          <div class="modal-head">{{ $t('settings.selectDir') }}</div>
          <div class="modal-body">
            <div class="bc">
              <button class="btn tiny ghost" @click="browse('')">{{ $t('settings.rootDir') }}</button>
              <code class="bc-path">{{ browser.path || '/' }}</code>
            </div>
            <ul class="dir-list">
              <li v-for="d in browser.dirs" :key="d.path" @click="browse(d.path)">
                <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" /></svg>
                <span class="ellipsis">{{ d.name }}</span>
              </li>
              <li v-if="!browser.dirs.length" class="muted nohover">{{ $t('settings.noSubDir') }}</li>
            </ul>
          </div>
          <div class="modal-foot">
            <button class="btn" @click="browser.open = false">{{ $t('common.cancel') }}</button>
            <button class="btn primary" :disabled="!browser.path" @click="pickDir">{{ $t('settings.chooseCurrentDir') }}</button>
          </div>
        </div>
      </div>
    </Teleport>
    <!-- 日志查看器 -->
    <Teleport to="body">
      <div v-if="logViewer.open" class="modal-mask" @click.self="logViewer.open = false">
        <div class="modal log-modal">
          <div class="modal-head">
            {{ $t('settings.logViewerTitle') }}
            <span class="mono log-viewer-file">{{ logViewer.file }}</span>
          </div>
          <div class="modal-body">
            <pre class="log-pre">{{ logViewer.loading ? $t('settings.logLoading') : (logViewer.text || $t('settings.logEmpty')) }}</pre>
            <span v-if="logViewer.truncated" class="hint">{{ $t('settings.logTruncated') }}</span>
          </div>
          <div class="modal-foot">
            <button class="btn tiny" @click="downloadLog(logViewer.file)">{{ $t('settings.logDownload') }}</button>
            <button class="btn" @click="logViewer.open = false">{{ $t('settings.logClose') }}</button>
          </div>
        </div>
      </div>
    </Teleport>
  </section>
</template>

<style scoped>
/* 设置页：左栏竖排导航 + 右侧内容 */
.set-shell { flex: 1; min-height: 0; display: flex; }
/* 文件名标签：教程、规则行与测试结果 */
.tag-guide > summary { list-style: none; cursor: pointer; }
.tag-guide > summary::-webkit-details-marker { display: none; }
.tag-guide > summary:hover { color: var(--c-text); }
.tag-guide[open] > summary { border-bottom: 1px solid var(--c-line); }
.tag-guide h4 { margin: 10px 0 4px; font-size: var(--fs-sm); color: var(--c-text); }
.tag-guide h4:first-child { margin-top: 0; }
.tag-guide ul { margin: 0 0 8px; padding-left: 18px; color: var(--c-text-2); font-size: var(--fs-sm); line-height: 1.7; }
.tag-rule { padding-bottom: 8px; margin-bottom: 8px; border-bottom: 1px dashed var(--c-line); }
.tag-rule:last-child { border-bottom: 0; margin-bottom: 0; padding-bottom: 0; }
.tag-err { color: var(--c-danger, #e5484d); font-size: 11.5px; }
.tag-test-list { display: flex; flex-direction: column; gap: 6px; margin-top: 10px; }
.tag-test-row {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 6px 8px; border: 1px solid var(--c-line);
  border-radius: var(--r-sm); background: var(--c-surface-2);
}
.set-rail {
  flex: none; width: 152px; display: flex; flex-direction: column; gap: 2px;
  padding: 10px 8px;
  border-right: 1px solid var(--c-line);
  overflow-y: auto; scrollbar-gutter: stable;
}
.rail-item {
  display: flex; align-items: center; gap: 8px; width: 100%;
  padding: 7px 9px; border: 0; border-radius: var(--r-sm);
  background: none; color: var(--c-text-2); font: inherit; font-size: var(--fs-sm);
  text-align: left; cursor: pointer;
  transition: background .12s, color .12s;
}
.rail-item:hover { background: var(--c-surface-2); color: var(--c-text); }
.rail-item.on {
  background: var(--c-primary-soft); color: var(--c-primary-h);
  font-weight: 600; box-shadow: inset 2px 0 0 var(--c-primary);
}
.rail-item .t-ico { width: 18px; height: 18px; display: block; flex: none; }
.rail-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.set-shell .view-body { min-width: 0; }
/* 窄屏：左栏转成横向滚动条 */
@media (max-width: 560px) {
  .set-shell { flex-direction: column; }
  .set-rail {
    width: 100%; flex-direction: row;
    padding: 6px; overflow-x: auto; overflow-y: hidden;
    border-right: 0; border-bottom: 1px solid var(--c-line);
  }
  .rail-item { width: auto; flex: none; }
}
/* 安全面板：活跃会话 / 登录记录行 */
.sec-row { display: flex; align-items: center; gap: 10px; padding: 5px 0; border-bottom: 1px solid var(--c-line, rgba(128,128,128,.18)); }
.sec-row:last-child { border-bottom: none; }
.sec-grow { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* 两步验证绑定：左侧二维码 + 右侧密钥与验证码 */
.totp-bind { display: flex; gap: var(--sp-4, 16px); align-items: flex-start; flex-wrap: wrap; }
.totp-bind-side { flex: 1; min-width: 220px; display: flex; flex-direction: column; gap: var(--sp-2, 8px); }
.rec-codes { display: block; padding: var(--sp-2, 8px); border-radius: var(--r-sm, 6px); background: var(--c-surface-2, rgba(128,128,128,.12)); word-spacing: 10px; user-select: all; }
/* 竖版海报批量进度条 */
.poster-progress { padding: 0 var(--sp-4) var(--sp-3); display: flex; flex-direction: column; gap: 4px; }
.poster-bar { height: 6px; border-radius: 3px; background: var(--c-surface-2); overflow: hidden; }
.poster-bar-in { height: 100%; background: var(--c-primary); transition: width .3s ease; }

/* 居中 + 固定列宽 + 滚动条槽位常驻：内容加载 / 切换标签时不再左右闪烁。
   width 固定（而非 max-width），scrollbar-gutter 让滚动条出现与否都不挤占内容区。 */
.view-body {
  width: min(900px, 100%);
  margin: 0 auto;
  scrollbar-gutter: stable;
  padding: var(--sp-5) var(--sp-6) var(--sp-10);
  display: block;
}
.view-body .panel { margin-bottom: var(--sp-5); }
.view-body .panel:last-child { margin-bottom: 0; }

.path-list { display: flex; flex-direction: column; gap: var(--sp-1); }
.path-list li {
  display: flex; align-items: center; gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--r-sm);
  background: var(--c-surface-2);
}
.pp { flex: 1; min-width: 0; font-family: 'JetBrains Mono', monospace; font-size: var(--fs-sm); }

.prov {
  display: flex; align-items: center; gap: var(--sp-3);
  padding: var(--sp-3);
  border-radius: var(--r-md);
  background: var(--c-surface-2);
  cursor: grab;
  transition: opacity var(--t-base), box-shadow var(--t-base);
}
.prov:active { cursor: grabbing; }
.prov.dragging { opacity: .35; }
.prov.drop-target { box-shadow: inset 0 2px 0 var(--c-primary); }
.drag-dot {
  flex: none; color: var(--c-text-3); font-size: 12px; line-height: 1;
  cursor: grab; user-select: none; padding: 2px 1px;
}
.prov-main { flex: 1; min-width: 0; }
.prov-name { display: flex; align-items: center; gap: var(--sp-2); font-weight: 500; }
.prov-name code { font-size: var(--fs-xs); color: var(--c-text-3); }
.prov-desc { font-size: var(--fs-sm); color: var(--c-text-3); margin-top: 2px; }
.prov-ord { display: flex; gap: 2px; align-items: center; flex-shrink: 0; }
.prov-test-btn { margin-right: 4px; white-space: nowrap; }
.prov-param-btn { margin-right: 2px; white-space: nowrap; }
.prov-param-btn.on { color: var(--c-primary); background: var(--c-primary-soft); border-color: var(--c-primary); }
.prov.params-open { flex-wrap: wrap; align-items: flex-start; cursor: default; }
.prov-params {
  flex: 1 1 100%; min-width: 0;
  display: flex; flex-direction: column; gap: var(--sp-2);
  padding: var(--sp-3);
  border: 1px solid var(--c-line);
  border-radius: var(--r-sm);
  background: var(--c-surface);
  cursor: default;
}
.prov-params .hint { margin: 0; }
.prov-params textarea { font-family: 'JetBrains Mono', monospace; font-size: var(--fs-sm); }
.prov-res { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 6px; font-size: 11.5px; line-height: 1.6; color: var(--c-text-2); }
.pr-badge { padding: 0 7px; border-radius: 999px; font-size: 11px; font-weight: 600; background: var(--c-surface-3, rgba(128,128,128,.16)); color: var(--c-text-2); }
.prov-res.st-ok .pr-badge { background: var(--c-ok-soft); color: var(--c-ok); }
.prov-res.st-blocked .pr-badge { background: rgba(229,72,77,.14); color: var(--c-danger, #e5484d); }
.prov-res.st-neterr .pr-badge { background: rgba(255,180,84,.14); color: var(--c-warn, #ffb454); }
.prov-res.st-parse_err .pr-badge { background: var(--c-primary-soft); color: var(--c-primary); }
.prov-res.st-disabled .pr-badge, .prov-res.st-skipped .pr-badge { color: var(--c-text-3); }
.pr-meta { color: var(--c-text-3); white-space: nowrap; }
.pr-code { font-family: 'JetBrains Mono', monospace; }
.pr-msg { flex: 1 1 100%; min-width: 0; color: var(--c-text-2); word-break: break-word; }
.diag-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.diag-code { flex: 1; min-width: 180px; max-width: 360px; }
.diag-sum { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 6px; }
.diag-tip { margin: 0 0 10px; }
.sum-chip { display: inline-flex; align-items: center; padding: 0 8px; border-radius: 999px; font-size: 11px; line-height: 1.8; color: var(--c-text-2); border: 1px solid var(--c-line); background: var(--c-surface-2); }
.sum-chip.st-ok { color: var(--c-ok); border-color: var(--c-ok); }
.sum-chip.st-blocked { color: var(--c-danger, #e5484d); border-color: var(--c-danger, #e5484d); }
.sum-chip.st-neterr { color: var(--c-warn, #ffb454); border-color: var(--c-warn, #ffb454); }
.sum-chip.st-parse_err { color: var(--c-primary); border-color: var(--c-primary); }

.site > b { font-size: var(--fs-md); }
.chk-line { display: flex; align-items: center; gap: 6px; font-size: var(--fs-sm); color: var(--c-text-2); cursor: pointer; }
.chk-line input { accent-color: var(--c-primary); }

.adv summary { cursor: pointer; font-size: var(--fs-md); color: var(--c-text-2); padding: var(--sp-1) 0; }
.adv summary:hover { color: var(--c-text); }
.adv textarea { margin-top: var(--sp-2); font-family: 'JetBrains Mono', monospace; font-size: var(--fs-sm); }

.ver-check { margin-top: var(--sp-4); padding-top: var(--sp-4); border-top: 1px dashed var(--c-border, #2a2a2a); }
.ver-row { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.ver-now { font-size: var(--fs-sm); color: var(--c-text-2); }
.ver-now b { color: var(--c-text); }
.ver-msg { margin-top: var(--sp-2); font-size: var(--fs-sm); }
.ver-msg.upd { color: var(--c-warn, #ffb454); }
.ver-msg.ok { color: var(--c-ok, #4caf50); }
.ver-dl { margin-left: var(--sp-2); color: var(--c-accent, #5b9dff); text-decoration: underline; }
.ver-notes { margin-top: var(--sp-1); color: var(--c-text-3); white-space: pre-wrap; line-height: 1.5; }

.test-out {
  margin: 0;
  padding: var(--sp-3);
  border-radius: var(--r-md);
  background: var(--c-bg-sunken);
  border: 1px solid var(--c-line);
  font-size: var(--fs-sm);
  line-height: 1.7;
  white-space: pre-wrap;
  max-height: 260px;
  overflow-y: auto;
}
.test-out.ok  { border-color: var(--c-ok); }
.test-out.err { border-color: var(--c-err); }

.ptable { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.ptable th, .ptable td { text-align: left; padding: var(--sp-2); border-bottom: 1px solid var(--c-line); }
.ptable th { color: var(--c-text-3); font-weight: 500; }
.ptable .pin { max-width: 340px; font-family: 'JetBrains Mono', monospace; font-size: var(--fs-xs); }

.bc { display: flex; align-items: center; gap: var(--sp-2); }
.bc-path { font-size: var(--fs-sm); color: var(--c-text-2); overflow: hidden; text-overflow: ellipsis; }
.dir-list { max-height: 320px; overflow-y: auto; display: flex; flex-direction: column; gap: 1px; }
.dir-list li {
  display: flex; align-items: center; gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--r-sm);
  cursor: pointer;
  font-size: var(--fs-md);
}
.dir-list li:hover:not(.nohover) { background: var(--c-surface-3); }
.dir-list li.nohover { cursor: default; }

.kbd-list { margin-top: var(--sp-3); }
.kb { display: flex; align-items: center; gap: var(--sp-2); padding: 3px 0; font-size: var(--fs-sm); }
.kb span { color: var(--c-text-3); margin-left: var(--sp-2); }
.tips { margin: 0; padding-left: 1.2em; line-height: 1.7; }
.tips li { margin: 4px 0; font-size: var(--fs-sm); color: var(--c-text-2); }
.tips b { color: var(--c-text); }
kbd {
  padding: 1px 6px;
  border-radius: var(--r-xs);
  border: 1px solid var(--c-line-strong);
  background: var(--c-surface-2);
  font-size: var(--fs-xs);
}

/* ---- 关于页：主视觉（与 .panel 卡片风格一致） ---- */
.about-hero {
  padding: var(--sp-5);
  border-radius: var(--r-lg);
  background: var(--c-surface);
  border: 1px solid var(--c-line);
  margin-bottom: var(--sp-4);
}
.about-logo {
  width: 112px; height: 112px;   /* 正方形 logo */
  display: block;
  margin-bottom: var(--sp-3);
  border-radius: var(--r-lg);
  box-shadow: 0 8px 22px rgba(224, 53, 90, .28);
}
.about-brand { font-size: 1.9rem; font-weight: 700; letter-spacing: .02em; }
.about-sub { margin-top: var(--sp-1); color: var(--c-text-2); font-size: var(--fs-md); }
.about-ver { margin-top: var(--sp-4); display: flex; align-items: baseline; gap: var(--sp-2); flex-wrap: wrap; }
.about-build { font-size: var(--fs-sm); color: var(--c-text-3); }
.about-ver-tag { font-size: var(--fs-sm); color: var(--c-text-3); }
.about-ver-num { font-size: 1.4rem; font-weight: 700; color: var(--c-accent, #5b9dff); }
.about-actions { margin-top: var(--sp-4); display: flex; gap: var(--sp-2); flex-wrap: wrap; }
.about-local { margin-top: var(--sp-4); font-size: var(--fs-sm); }

/* ---- 关于页：次区块 ---- */
.sub-block { padding: var(--sp-3) 0; border-bottom: 1px solid var(--c-line); }
.sub-block:first-child { padding-top: 0; }
.sub-block:last-child { padding-bottom: 0; border-bottom: none; }
.sub-title { font-weight: 600; margin-bottom: var(--sp-1); }
.sub-block .btn.tiny { margin-top: var(--sp-1); }

/* ---- 远程：防火墙提示 ---- */
.fw-tip {
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--c-warn-line, #6b5320);
  background: var(--c-warn-soft, rgba(255,180,84,.10));
  border-radius: var(--r-md);
}
.fw-tip-title { font-weight: 700; color: var(--c-warn, #ffb454); margin-bottom: var(--sp-1); }
.fw-tip-body { font-size: var(--fs-sm); color: var(--c-text-2); line-height: 1.6; }
.fw-cmd {
  display: block;
  margin-top: var(--sp-2);
  padding: var(--sp-2);
  background: var(--c-surface-2);
  border-radius: var(--r-sm);
  font-size: var(--fs-xs);
  color: var(--c-text);
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-all;
}

/* ---- 常用在线站点 ---- */
.sites-toolbar { margin-bottom: var(--sp-3); }
.sites-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: var(--sp-2); }
.sites-item {
  display: flex; align-items: center; gap: var(--sp-3);
  padding: var(--sp-3); border: 1px solid var(--c-line); border-radius: var(--r-lg);
  background: var(--c-surface);
}
.sites-item .sites-info { flex: 1; min-width: 0; }
.sites-name { font-weight: 600; display: flex; align-items: center; gap: 6px; }
/* 站点类别：元数据查询 / 在线观看 */
.sites-kind {
  font-size: 11px; font-weight: 500; padding: 1px 6px; border-radius: 999px;
  border: 1px solid var(--c-line); color: var(--c-text-3);
}
.sites-kind.watch { color: var(--c-primary); border-color: var(--c-primary); }
.sites-url { font-size: var(--fs-sm); color: var(--c-text-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.sites-actions { display: flex; gap: var(--sp-2); flex-shrink: 0; }
.btn.sm { padding: 4px 10px; font-size: var(--fs-sm); }
.btn.ghost { background: transparent; border-color: var(--c-line); color: var(--c-text-2); }
.btn.ghost:hover { color: var(--c-text-1); border-color: var(--c-text-3); }
.btn.ghost.danger:hover { color: #e6355a; border-color: #e6355a; }
.empty-hint { color: var(--c-text-3); padding: var(--sp-4) 0; }
.form-actions { margin-top: var(--sp-4); }
/* switch 开关（小号） */
.switch { position: relative; display: inline-flex; align-items: center; cursor: pointer; }
.switch.sm { --w: 34px; --h: 18px; }
.switch input { position: absolute; opacity: 0; width: 0; height: 0; }
.switch .track {
  width: var(--w); height: var(--h); border-radius: 999px; background: var(--c-line);
  transition: background .15s; position: relative; flex: none;
}
.switch .track::after {
  content: ''; position: absolute; top: 2px; left: 2px; width: calc(var(--h) - 4px); height: calc(var(--h) - 4px);
  border-radius: 50%; background: #fff; transition: transform .15s;
}
.switch input:checked + .track { background: var(--c-primary); }
.switch input:checked + .track::after { transform: translateX(calc(var(--w) - var(--h))); }
/* modal 弹窗 */
.modal-mask { position: fixed; inset: 0; background: rgba(0,0,0,.45); display: flex; align-items: center; justify-content: center; z-index: 200; }
.modal { width: min(460px, 92vw); background: var(--c-bg-pop); border: 1px solid var(--c-line); border-radius: var(--r-lg); box-shadow: 0 18px 50px rgba(0,0,0,.35); overflow: hidden; }
.modal-head { padding: var(--sp-4) var(--sp-4) 0; font-size: 1.05rem; font-weight: 700; }
.modal-body { padding: var(--sp-4); display: flex; flex-direction: column; gap: var(--sp-3); }
.modal-foot { padding: var(--sp-3) var(--sp-4); display: flex; justify-content: flex-end; gap: var(--sp-2); border-top: 1px solid var(--c-line); }
.form-row { display: flex; flex-direction: column; gap: 6px; }
.form-row > label { font-size: var(--fs-sm); color: var(--c-text-2); }
.form-row input { padding: 8px 10px; border-radius: var(--r-md); border: 1px solid var(--c-line); background: var(--c-bg-input); color: var(--c-text-1); }
.form-row.inline { flex-direction: row; align-items: center; gap: 8px; }
.form-hint { font-size: var(--fs-sm); color: var(--c-text-3); }
.preview-box { padding: var(--sp-3); border: 1px dashed var(--c-line); border-radius: var(--r-md); background: var(--c-surface); }
.preview-title { font-size: var(--fs-sm); color: var(--c-text-2); margin-bottom: 6px; }
.preview-link { color: var(--c-primary); word-break: break-all; font-size: var(--fs-sm); }

/* 通知渠道编辑 */
.notify-events { display: flex; flex-wrap: wrap; gap: 10px 18px; }
.notify-events .chk { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-sm); color: var(--c-text-2); cursor: pointer; }
.notify-ch { border: 1px solid var(--c-line); border-radius: var(--r-md); padding: var(--sp-3); margin-bottom: var(--sp-3); background: var(--c-surface-2); display: flex; flex-direction: column; gap: var(--sp-2); }
.notify-ch-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.notify-ch-head b { font-size: var(--fs-sm); color: var(--c-text); }
.notify-fields { display: flex; flex-direction: column; gap: 6px; }
.notify-fields .field-row { display: flex; align-items: center; gap: 10px; }
.notify-fields .field-row > label { width: 150px; flex: none; font-size: var(--fs-xs); color: var(--c-text-3); }
.notify-fields .inp { flex: 1; min-width: 0; }

/* 日志与诊断 */
.log-dir { font-size: 11px; font-weight: 400; color: var(--c-text-3); margin-left: 6px; word-break: break-all; }
.log-meta { font-size: var(--fs-sm); }
.log-actions { flex-wrap: wrap; align-items: center; }
.log-level { width: auto; padding: 4px 8px; font-size: var(--fs-xs); }
.log-chk { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-sm); color: var(--c-text-2); cursor: pointer; }
.log-cats { display: flex; flex-wrap: wrap; gap: 6px; }
.log-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; border: 1px solid var(--c-line); border-radius: var(--r-md); overflow: hidden; max-height: 280px; overflow-y: auto; }
.log-list li { display: flex; align-items: center; gap: 8px; padding: 7px 10px; font-size: var(--fs-sm); cursor: pointer; border-bottom: 1px solid var(--c-line); }
.log-list li:last-child { border-bottom: 0; }
.log-list li:hover { background: var(--c-surface-2); }
.log-list li.nohover { cursor: default; }
.log-cat { flex: none; font-size: 11px; padding: 1px 6px; border-radius: 999px; background: var(--c-surface-2); color: var(--c-text-2); }
.log-cat.cat-error { color: var(--c-err); }
.log-size, .log-time { flex: none; font-size: var(--fs-xs); white-space: nowrap; }
.log-modal { width: min(920px, 94vw); }
.log-viewer-file { font-size: var(--fs-xs); font-weight: 400; color: var(--c-text-3); margin-left: 6px; word-break: break-all; }
.log-pre { margin: 0; padding: 10px; max-height: 56vh; overflow: auto; background: var(--c-bg-input, var(--c-surface-2)); border: 1px solid var(--c-line); border-radius: var(--r-md); font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 12px; line-height: 1.55; white-space: pre-wrap; word-break: break-all; }
</style>
