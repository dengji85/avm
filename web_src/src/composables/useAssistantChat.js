import { computed, ref, reactive } from 'vue'
import {
  aiAgentStream, aiActionApply, aiActionCancel, aiActionGet, aiActionList, aiActionUndo,
  aiLibraryQa, aiLibraryRun, getMovie, putConfig,
} from '../api.js'
import { confirmDialog, recommendReason } from '../utils.js'
import { t } from '../i18n/index.js'
import { state } from '../state.js'

/**
 * 助手会话：一句话 → 一个技能 → 一张结果卡。
 *
 * 与 useAiAssistant 的分工：
 * - useAiAssistant 管「原子动作」（生成简介 / 建议标签 / 翻译字幕 / 问答 / 相似），
 *   每个动作自己维护 loading / error / 结果；
 * - 这里只管「读一句话，决定调哪个原子动作，然后把结果摆到会话流里」。
 *
 * 为什么不把解析放到后端：这一版还没有 /api/ai/assistant，路由全是本地关键词 +
 * 显式 chip。好处是零 token、离线可用、点一下立刻有反应；等后端有了统一入口，
 * 只需要把 resolve() 换掉，会话流与结果卡都不用动。
 */

/** 自由输入 → 技能。顺序即优先级：先认明确动词，再认「看资料」，最后才认问句。 */
const RULES = [
  // 联网意图最具体，放最前：避免「网上查查这部片的资料」被资料卡（本机元数据）截走
  { kind: 'web', re: /联网|网上|上网|web搜索|联网搜/i },
  { kind: 'tags', re: /标签|打标|tag/i },
  { kind: 'subs', re: /字幕|翻译|中字|translate|subtitle/i },
  { kind: 'similar', re: /类似|相似|像这样|同款|推荐相似|差不多的/i },
  { kind: 'plot', re: /简介|剧情|讲什么|说什么|讲了什么|概括|概要|梗概|故事|重写|写一段/i },
  // 「资料」必须排在问句之前：问「这个女优是谁」「片长多久」要的是元数据，不是字幕问答
  {
    kind: 'info',
    re: /资料|信息|详情|番号|片商|厂商|厂牌|系列|女优|演员|出演|谁演|时长|多长|多久|体积|多大|大小|分辨率|清晰度|评分|几分|发行|哪年|几几年|什么时候出|入库|文件/,
  },
  { kind: 'ask', re: /[?？]|吗|为什么|结局|后来|谁|什么时候|几分钟|哪一段|转折|怎么回事/i },
]

/**
 * 整库问题本地就能答（统计 / 口味 / 体检），不该一律甩一张影片列表。
 * 这些查询全部走 /api/ai/library-run，本机 SQLite 执行，不花 token、没有模型也能用。
 */
const LIB_RULES = [
  { kind: 'health', re: /健康|体检|磁盘|容量|剩余|组件|没简介|没封面|没女优|缺简介|缺封面|没刮削|刮削失败/i },
  { kind: 'taste', re: /口味|偏好|最常看|喜欢什么|类型分布|画像|常看哪/i },
  { kind: 'watch_stats', re: /看了多少|看过多少|看了几|几场|场次|累计|看了多久|观看时长|有多少部|有几部/i },
  { kind: 'recent', re: /最近入库|最新入库|刚入库|最近添加|最近加/i },
  { kind: 'recommend', re: /今晚看什么|看什么好|推荐点|推荐几部|推荐一些/i },
]

/** 「找一下…」：明确在找片，按本地条件筛（不花 token，没配模型也能用） */
const FIND_RE = /找一下|找找|帮我找|给我找|找点|搜一下|搜搜|来点|来几部|挑几部|筛一下|有没有.*(片|的)|有什么.*(片|的)|有哪些|想看/

/**
 * 管理类诉求：设置、正则、订阅规则、批量任务。
 * 这些必须交给 agent（它可以查白名单、测正则、生成草稿），不能被「标签 / 字幕」
 * 这类影片级技能截走——尤其是开着详情页的时候。
 */
const MANAGE_RE = /设置|配置|正则|规则|置信度|最低置信|扫描间隔|cron|订阅|排除|include|exclude|预算|并发|文件名标签|标签规则|批量任务|AI 批次|字符预算|任务进度|在跑|诊断|多版本|版本对比|刮削失败|没封面|缺封面|改了什么|变更记录|上次的草稿/i

/** 批量 / 整库动作：这类即使命中「健康」关键词，也不能用本地健康卡糊弄 */
const BATCH_RE = /所有|全部|批量|整库|这些片|每部|逐部|没简介的片|没封面的片/
const ACTION_RE = /生成|翻译|改写|重写|打标签|重算|重试|修复|处理|提交|执行|跑一遍|导出/

/** 结构性条件 → 检索 flag。命中后要把这些词从「题材词」里剔掉，否则会被当成 LIKE 关键词 */
const FIND_FLAGS = [
  { re: /中文字幕|中字|有字幕/, flag: 'subtitle' },
  { re: /无码|無碼|无修正/, flag: 'uncensored' },
  { re: /4k|高清|高画质/i, flag: 'hd4k' },
  { re: /收藏|收藏夹/, flag: 'favorite' },
  { re: /没看过|未看|没看/, flag: 'unwatched' },
]

export function useAssistantChat({ ai, movie }) {
  const messages = ref([])
  const input = ref('')
  const busy = ref(false)
  const current = ref('')
  /** 会话清空 / 上下文切换后递增，面板据此把输入框重新聚焦 */
  const focusRequest = ref(0)
  let seq = 0

  /* ---------------- 找片偏好：本地记住「以后默认带上中文字幕 / 4K / 未看」 ---------------- */
  const PREF_KEY = 'avm.asst.prefs'
  const CLOUD_ACK_KEY = 'avm.asst.cloudAck'
  const PREF_FLAGS = ['subtitle', 'hd4k', 'unwatched']
  function cloudAck() {
    try { return localStorage.getItem(CLOUD_ACK_KEY) === '1' } catch (e) { return false }
  }
  function readPrefs() {
    try { return JSON.parse(localStorage.getItem(PREF_KEY) || '{}') || {} } catch (e) { return {} }
  }
  const prefs = reactive(readPrefs())
  const hasPrefs = computed(() => PREF_FLAGS.some((k) => !!prefs[k]))
  const prefText = computed(() => {
    const names = []
    if (prefs.subtitle) names.push(t('ai.chat.prefSubtitle'))
    if (prefs.hd4k) names.push(t('ai.chat.prefHd4k'))
    if (prefs.unwatched) names.push(t('ai.chat.prefUnwatched'))
    return names.join(' / ')
  })
  function savePrefs() {
    try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)) } catch (e) { /* 隐私模式写不了，忽略 */ }
  }
  function clearPrefs() {
    for (const k of PREF_FLAGS) delete prefs[k]
    savePrefs()
    pushBot(t('ai.chat.prefCleared'), [])
  }
  /** 识别「以后找片默认带上中文字幕」这类偏好，命中就记下来，不再当成一次检索 */
  function rememberPrefs(text) {
    const s = String(text || '')
    if (/清除偏好|别记|不要记住|忘掉偏好|取消偏好|clear preference|forget preference|リセット|忘れて/i.test(s)) {
      if (!hasPrefs.value) return false
      clearPrefs()
      return true
    }
    if (!/(以后|默认|记住|记得|from now on|by default|remember|今後|これから|デフォルト)/i.test(s)
        || /别|不要|不想|不看|don't|do not/i.test(s)) return false
    const next = {}
    if (/中文字幕|中字|字幕|subtitle/i.test(s)) next.subtitle = true
    if (/4k|高清|uhd/i.test(s)) next.hd4k = true
    if (/没看过|未看|没看|unwatched|not watched/i.test(s)) next.unwatched = true
    if (!Object.keys(next).length) return false
    Object.assign(prefs, next)
    savePrefs()
    pushBot(t('ai.chat.prefSaved', { what: prefText.value }), [])
    return true
  }

  /* ---------------- 常用操作：按使用习惯与当前情境排序 ---------------- */
  const HABIT_KEY = 'avm.asst.habits.v1'
  const HABIT_HALF_LIFE_MS = 14 * 24 * 3600 * 1000
  const MAX_QUICK_ACTIONS = 6
  function readHabits() {
    try {
      const raw = JSON.parse(localStorage.getItem(HABIT_KEY) || 'null')
      const scores = {}
      const last = {}
      if (raw && typeof raw === 'object') {
        for (const [id, v] of Object.entries(raw.scores || {})) {
          const n = Number(v)
          if (Number.isFinite(n) && n > 0) scores[id] = n
        }
        for (const [id, v] of Object.entries(raw.last || {})) {
          const n = Number(v)
          if (Number.isFinite(n) && n > 0) last[id] = n
        }
      }
      return { scores, last }
    } catch (e) { return { scores: {}, last: {} } }
  }
  const habits = reactive(readHabits())
  /** 记录一次操作：旧分数按半衰期衰减后 +1，偶尔用一次的老习惯会慢慢让位给新习惯 */
  function recordAction(id) {
    if (!id) return
    const now = Date.now()
    const prev = Number(habits.scores[id]) || 0
    const last = Number(habits.last[id]) || 0
    const decay = last ? Math.pow(0.5, Math.max(0, now - last) / HABIT_HALF_LIFE_MS) : 0
    habits.scores[id] = Math.min(60, prev * decay + 1)
    habits.last[id] = now
    try {
      localStorage.setItem(HABIT_KEY, JSON.stringify({ scores: habits.scores, last: habits.last }))
    } catch (e) { /* 隐私模式写不了，忽略：本次会话内仍会按习惯排序 */ }
  }
  function habitBonus(id, now) {
    const s = Number(habits.scores[id]) || 0
    if (!(s > 0)) return 0
    const last = Number(habits.last[id]) || now
    const decayed = s * Math.pow(0.5, Math.max(0, now - last) / HABIT_HALF_LIFE_MS)
    // 对数压缩：点得多不会永久霸榜，但足够把常用操作稳定排到前面
    return Math.min(7, Math.log1p(decayed) * 2.4)
  }
  /** 对话路由落到的操作 id：让聊天里做的也算使用习惯，不只统计点 chip */
  const SKILL_ACTION = {
    plot: 'mv_plot', ask: 'mv_ask', similar: 'mv_similar', tags: 'mv_tags',
    info: 'mv_info', subs: 'mv_subs', web: 'mv_web',
  }
  const LIB_ACTION = {
    recommend: 'lib_recommend', recent: 'lib_recent', taste: 'lib_taste',
    watch_stats: 'lib_watch', health: 'lib_health',
  }
  /** 从找片原话里识别「其实点的是哪个常用操作」 */
  function recordFindHabit(text) {
    const s = String(text || '')
    if (/没封面|缺封面|无封面/.test(s)) return recordAction('lib_nocover')
    if (/还没看|未看|没看过/.test(s) && /收藏|喜欢/.test(s)) return recordAction('lib_fav_unwatched')
    if (/4k|高清|高画质/i.test(s)) return recordAction('lib_4k')
    if (/中文字幕|中字|有字幕/.test(s)) return recordAction('lib_sub')
  }

  /* ---------------- 主动摘要：打开面板时先给一眼库况 ---------------- */
  const digest = reactive({ loading: false, ready: false, total: 0, noCover: 0, noPlot: 0 })
  async function loadDigest() {
    if (digest.loading || digest.ready) return
    digest.loading = true
    try {
      const res = await aiLibraryRun({ kind: 'health', params: {} })
      const rows = res.rows || []
      const num = (key) => {
        const row = rows.find((x) => x && x.key === key)
        const n = Number(String((row && row.value) || '').replace(/[^\d.-]/g, ''))
        return Number.isFinite(n) ? n : 0
      }
      digest.total = num('total_movies')
      digest.noCover = num('no_cover')
      digest.noPlot = num('no_plot')
      digest.ready = true
    } catch (e) {
      /* 摘要只是锦上添花，失败不打扰 */
    } finally {
      digest.loading = false
    }
  }
  function digestAction(kind) {
    if (busy.value) return
    if (kind === 'nocover') {
      recordAction('lib_nocover')
      pushUser(t('ai.chat.digestNocover'))
      return runPreset({ kind: 'search', params: { flags: ['nocover'], sort: 'added_desc', page_size: 8 } })
    }
    recordAction('lib_health')
    pushUser(t('ai.chat.digestHealth'))
    return runPreset({ kind: 'health', params: {} })
  }
  /** 库况里的「批量补封面」：直接走管理请求，生成刮削草稿再让用户确认 */
  function digestScrape() {
    if (busy.value) return
    recordAction('lib_cover_batch')
    const ask = t('ai.chat.digestScrapeAsk')
    pushUser(ask)
    return runManage(ask)
  }

  /* ---------------- 多轮：第 N 部 / 同女优 / 同系列 / 再来一批 ---------------- */
  function ordinalIndex(text) {
    const map = { 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10 }
    const s = String(text || '')
    let m = /第\s*(\d{1,2})\s*(?:部|个|条|片|项)/.exec(s)
    if (m) return Number(m[1])
    m = /第\s*([一二两三四五六七八九十])\s*(?:部|个|条|片|项)/.exec(s)
    if (m) return map[m[1]]
    if (/最后(?:一)?(?:部|个|片)/.test(s)) return -1
    return 0
  }
  function followKind(text) {
    const s = String(text || '')
    if (/同女优|她还有|这个女优|这名女优|这个演员/.test(s)) return 'actress'
    if (/同系列|这个系列还有/.test(s)) return 'series'
    if (/同片商|同厂牌|这个片商/.test(s)) return 'studio'
    return ''
  }
  /** 基于上一次结果继续查；fromCard=false 表示 send 已经推过用户气泡 */
  async function followUp(kind, { fromCard = true } = {}) {
    if (busy.value) return
    const first = (library.items || [])[0]
    if (!first) {
      pushBot(t('ai.chat.noResultCtx'), [])
      return
    }
    let params = null
    let label = ''
    if (kind === 'actress') {
      const a = Array.isArray(first.actresses)
        ? first.actresses[0]
        : String(first.actresses || '').split(/[,，]/)[0].trim()
      if (!a) {
        pushBot(t('ai.chat.noActress'), [])
        return
      }
      params = { actress: a, sort: 'added_desc', page_size: 8 }
      label = `${t('ai.chat.moreActress')} · ${a}`
    } else {
      let d = null
      try { d = await getMovie(first.id) } catch (e) { /* 详情取不到时按缺少处理 */ }
      const val = d && (kind === 'series' ? d.series : d.studio)
      if (!val) {
        pushBot(t(kind === 'series' ? 'ai.chat.noSeries' : 'ai.chat.noStudio'), [])
        return
      }
      params = { [kind]: val, sort: 'added_desc', page_size: 8 }
      label = `${t(kind === 'series' ? 'ai.chat.moreSeries' : 'ai.chat.moreStudio')} · ${val}`
    }
    if (fromCard) pushUser(label)
    recordAction('mv_more_' + kind)
    return runPreset({ kind: 'search', params })
  }
  function moreResults({ fromCard = true } = {}) {
    if (busy.value || library.kind !== 'search' || !library.params) return
    if (fromCard) pushUser(t('ai.chat.moreResults'))
    const page = Number(library.params.page || 1) + 1
    return runPreset({ kind: 'search', params: { ...library.params, page } })
  }

  /** 问库结果：只有一张卡在用，所以不挂在消息上，避免每张卡各存一份 */
  const library = reactive({
    loading: false, error: '', note: '', items: [], rows: [], answer: '',
    privacy: 'off', polishError: '', polishing: false, done: false,
    kind: '', params: {}, question: '', warning: '',
    // agent 的执行步骤 / 是否正在流式输出：步骤实时上屏靠这两个字段
    steps: [], streaming: false,
    // agent 工具返回的深链（维护中心 / AI 中心 / 影片详情）
    links: [],
    // 最新一条待确认变更（设置 / 标签规则 / 订阅规则 / 批量任务）；只展示一张
    action: null,
  })

  const hasMovie = computed(() => !!(movie.value && movie.value.id))

  const busyText = computed(() => {
    if (!busy.value) return ''
    const keys = {
      plot: 'ai.chat.busyPlot',
      tags: 'ai.chat.busyTags',
      similar: 'ai.chat.busySimilar',
      ask: 'ai.chat.busyAsk',
      library: 'ai.chat.busyLibrary',
    }
    return t(keys[current.value] || 'ai.chat.thinking')
  })

  /**
   * 常用操作目录：按当前上下文（打开影片 / 整库）取候选，再叠加
   * 基础热度 + 使用习惯（半衰期衰减）+ 情境加成（缺封面、字幕有无、找片偏好、模型是否就绪）。
   */
  function rankedActions() {
    const now = Date.now()
    const aiKnown = !!ai.ready || !ai.checking
    const aiPenalty = aiKnown && !ai.ready ? -3.6 : 0
    const localBonus = aiKnown && !ai.ready ? 0.8 : 0
    const list = []
    const add = (id, label, extra, base) => {
      list.push({ id, label, ...extra, score: base + habitBonus(id, now), order: list.length })
    }
    if (hasMovie.value) {
      const m = movie.value || {}
      const tags = Array.isArray(m.tags) ? m.tags.length : 0
      const hasSub = !!ai.hasSubtitles
      const hasActress = Array.isArray(m.actresses) ? m.actresses.length > 0 : !!m.actresses
      add('mv_plot', t('ai.chat.chipPlot'), { action: 'skill', skill: 'plot' },
        6.0 + (m.plot ? 0 : 2.2) + aiPenalty)
      add('mv_info', t('ai.chat.chipInfo'), { action: 'skill', skill: 'info' }, 5.2 + localBonus)
      add('mv_tags', t('ai.chat.chipTags'), { action: 'skill', skill: 'tags' },
        4.6 + (tags ? 0 : 1.2) + aiPenalty)
      add('mv_similar', t('ai.chat.chipSimilar'), { action: 'skill', skill: 'similar' }, 4.8 + aiPenalty)
      add('mv_ask', t('ai.chat.chipAsk'), { action: 'skill', skill: 'ask', ask: t('ai.askQuick1') },
        4.0 + (hasSub ? 1.8 : -0.8) + aiPenalty)
      add('mv_subs', t('ai.chat.chipSubs'), { action: 'skill', skill: 'subs' },
        3.7 + (hasSub ? 0.3 : 0.9) + aiPenalty)
      if (hasActress) {
        add('mv_more_actress', t('ai.chat.moreActress'), { action: 'more', value: 'actress' }, 4.2 + localBonus)
      }
      if (m.series) {
        add('mv_more_series', t('ai.chat.moreSeries'), { action: 'more', value: 'series' }, 3.4 + localBonus)
      }
      if (m.studio) {
        add('mv_more_studio', t('ai.chat.moreStudio'), { action: 'more', value: 'studio' }, 3.2 + localBonus)
      }
      add('mv_web', t('ai.chat.chipWeb'), { action: 'skill', skill: 'web' }, 2.6 + aiPenalty)
    } else {
      add('lib_recommend', t('ai.libTonight'),
        { action: 'preset', preset: { kind: 'recommend', params: { limit: 8 } } }, 6.0)
      add('lib_recent', t('ai.libRecent'),
        { action: 'preset', preset: { kind: 'recent', params: { limit: 8 } } }, 5.6)
      add('lib_health', t('ai.chat.digestHealth'), { action: 'digest', value: 'health' }, 5.4)
      add('lib_taste', t('ai.libP_taste'),
        { action: 'preset', preset: { kind: 'taste', params: {} } }, 5.0)
      add('lib_sub', t('ai.chat.chipCnSub'),
        { action: 'preset', preset: { kind: 'search', params: { flags: ['subtitle'], sort: 'added_desc', page_size: 8 } } },
        4.6 + (prefs.subtitle ? 2 : 0))
      add('lib_watch', t('ai.chat.chipWatchN'),
        { action: 'preset', preset: { kind: 'watch_stats', params: {} } }, 4.2)
      add('lib_fav_unwatched', t('ai.libP_favUnwatched'),
        { action: 'preset', preset: { kind: 'search', params: { flags: ['favorite', 'unwatched'], sort: 'added_desc', page_size: 8 } } },
        4.0 + (prefs.unwatched ? 2 : 0))
      add('lib_nocover', t('ai.chat.digestNocover'), { action: 'digest', value: 'nocover' },
        3.6 + (digest.noCover > 0 ? 2.2 : 0))
      add('lib_4k', t('ai.chat.chipHd4k'),
        { action: 'preset', preset: { kind: 'search', params: { flags: ['hd4k'], sort: 'added_desc', page_size: 8 } } },
        3.4 + (prefs.hd4k ? 2 : 0))
      if (ai.ready) {
        add('lib_cover_batch', t('ai.chat.digestScrape'), { action: 'digest', value: 'scrape' },
          3.2 + (digest.noCover > 0 ? 2.4 : 0))
      }
    }
    return list.sort((a, b) => (b.score - a.score) || (a.order - b.order))
  }

  /** 输入框上方的常用操作：随上下文与使用习惯动态排序取前 6 个，其余交给大白话输入 */
  const quickChips = computed(() => rankedActions()
    .slice(0, MAX_QUICK_ACTIONS)
    .map(({ score, order, ...action }) => action))

  /* ---------------- 消息流 ---------------- */

  function pushUser(text) {
    messages.value.push({ id: ++seq, role: 'user', text })
  }

  /** 追加一条助手消息；同类结果卡只留最新一张，旧卡换成一句「已收起」 */
  function pushBot(say, cards = []) {
    const replacingAction = cards.includes('action')
    for (const m of messages.value) {
      if (m.role !== 'bot' || !m.cards || !m.cards.length) continue
      // 待确认变更卡不会因为新一轮库查询被顶掉；只有新草稿到来时才替换它
      const keep = m.cards.filter(
        (c) => !cards.includes(c) || (c === 'action' && !replacingAction),
      )
      if (keep.length !== m.cards.length) {
        m.cards = keep
        m.archived = true
      }
    }
    const msg = { id: ++seq, role: 'bot', say, cards, archived: false }
    messages.value.push(msg)
    return msg
  }

  function clearMessages() {
    messages.value = []
  }

  /** 换片：卡片读的是 ai.* 的实时状态，旧卡必须收起，否则会拿新片的数据骗人 */
  function invalidate() {
    for (const m of messages.value) {
      if (!m.cards || !m.cards.length) continue
      const keep = m.cards.filter((c) => c === 'library')
      if (keep.length !== m.cards.length) {
        m.cards = keep
        m.archived = true
      }
    }
    library.action = null
    library.links = []
  }

  function reset() {
    clearMessages()
    input.value = ''
    busy.value = false
    current.value = ''
    library.action = null
    resetLibrary()
  }

  function focus() {
    if (typeof window !== 'undefined' && window.innerWidth <= 720) return
    focusRequest.value++
  }

  /* ---------------- 技能路由 ---------------- */

  function resolve(text) {
    if (!hasMovie.value) return 'library'
    const s = String(text || '')
    for (const r of RULES) if (r.re.test(s)) return r.kind
    // 没有明确动词：有字幕就当成「问剧情」，没字幕只能写简介
    return ai.hasSubtitles ? 'ask' : 'plot'
  }

  function libIntent(text) {
    const s = String(text || '')
    for (const r of LIB_RULES) if (r.re.test(s)) return r.kind
    return ''
  }

  /**
   * 有影片上下文时，只有明确指向「这一部」的才按影片处理。
   * 「我看了多少」「有多少部没简介」这类即使开着详情页也问的是整库。
   */
  function isLibraryQuestion(text) {
    if (!hasMovie.value) return true
    return !/这部|这片|该片|本片|这一部|当前片|本片/.test(String(text || ''))
  }

  function presetOf(kind) {
    const withLimit = kind === 'recommend' || kind === 'recent'
    return { kind, params: withLimit ? { limit: 8 } : {} }
  }

  /**
   * 「这部讲什么」的指代问题：没打开影片时「这部」无法指代。
   * 此类句子若掉进找片分支，「讲什么」会被当成题材词去搜影片——答非所问。
   * 两个条件都要满足：指代词（这部/这个片）+ 在问内容（讲什么/怎么样），避免误伤
   * 「这个库有多少部」这类整库问题。
   */
  const THIS_RE = /这部|这片|这个片|这个影片|本片|该片|这一部|当前片|当前这部/
  const CONTENT_Q_RE = /讲什么|讲的是|什么剧情|什么故事|什么内容|剧情|简介|结局|好不好看|值得看|怎么样|如何|什么意思|字幕|女优|评分|多少分钟|多久/

  /** 管理类诉求：需要模型才能查设置 / 生成草稿；没模型时明确说明，别拿去当检索词 */
  async function runManage(text) {
    if (!(await ensureReady())) {
      pushBot(t('ai.chat.sayNotReady'), ['setup'])
      return
    }
    // 云端模型：首次处理设置 / 规则前明确提示一次，避免用户不知道内容会外发
    if (ai.kind === 'cloud' && !cloudAck()) {
      const ok = await confirmDialog(
        t('ai.chat.cloudTitle'), t('ai.chat.cloudNotice'), { danger: false })
      if (!ok) {
        pushBot(t('ai.chat.cloudCancelled'), [])
        return
      }
      try { localStorage.setItem(CLOUD_ACK_KEY, '1') } catch (e) { /* 隐私模式写不了 */ }
    }
    return runQa(text, { manage: true })
  }

  /** 统一入口：用户按回车。顺序按「先本地能答、再交模型」排，避免大白话被固定规则截歪。 */
  async function send(raw) {
    const text = String(raw == null ? input.value : raw).trim()
    if (!text || busy.value) return
    input.value = ''
    pushUser(text)

    // 0. 本地记忆与多轮：偏好、第 N 部、同女优 / 系列 / 片商、再来一批
    if (rememberPrefs(text)) return
    const nth = ordinalIndex(text)
    if (nth) {
      const items = library.items || []
      if (!items.length) {
        pushBot(t('ai.chat.noResultCtx'), [])
        return
      }
      const i = nth < 0 ? items.length - 1 : nth - 1
      const hit = items[i]
      if (!hit) {
        pushBot(t('ai.chat.badOrdinal', { n: items.length }), [])
        return
      }
      pushBot(t('ai.chat.openNth', { n: i + 1, name: hit.code || hit.title || '' }), [])
      state.currentId = hit.id
      return
    }
    const follow = followKind(text)
    if (follow && library.items.length) return followUp(follow, { fromCard: false })
    if (/再来|换一批|还有吗|还有别的|再多|更多/.test(text)
        && library.kind === 'search' && library.params) {
      return moreResults({ fromCard: false })
    }

    // 「补封面 / 刮一遍」即使没写「所有 / 批量」，也是整库动作，不能被本地健康卡截走
    const scrapeAsk = /补封面|补一下封面|刮削|刮一遍|刮一下|重新刮|重抓|抓取|补元数据/.test(text)
    const batch = (BATCH_RE.test(text) && ACTION_RE.test(text)) || scrapeAsk
    const manage = MANAGE_RE.test(text) || batch
    const libKind = libIntent(text)
    const libOk = isLibraryQuestion(text)

    // 本机能答的统计 / 健康问题先答：不需要模型，也不会把「没封面」当成找片关键词。
    // 只有「所有 / 批量 + 生成 / 翻译」这类整库动作才让给 agent。
    if (libKind && libKind !== 'recommend' && libOk && !batch) {
      recordAction(LIB_ACTION[libKind])
      return runPreset(presetOf(libKind))
    }
    // 管理类诉求交给 agent：查设置、测正则、生成待确认草稿
    if (manage) return runManage(text)
    // 找片：「50岁以上」「有没有中文字幕的」这类本地条件优先，解析不出再交给模型
    if (FIND_RE.test(text) && libOk) return runFind(text)
    if (libKind === 'recommend' && libOk) {
      recordAction('lib_recommend')
      return runPreset(presetOf(libKind))
    }

    if (!hasMovie.value) {
      // 没开影片却问「这部讲什么」：指代落空，直接说清楚，绝不拿去当检索词
      if (THIS_RE.test(text) && CONTENT_Q_RE.test(text)) {
        pushBot(t('ai.chat.noMovieCtx'), ['setup'])
        return
      }
      // 库模式下短词本身就是检索条件
      if (libOk && text.length <= 10 && !/[?？]/.test(text)) return runFind(text)
      return runQa(text)
    }

    // 开着影片时：明确在说这一部才走影片技能；其余大白话交给 agent 理解
    if (THIS_RE.test(text) || RULES.some((r) => r.re.test(text))) {
      return runSkill(resolve(text), { askText: text })
    }
    if (await ensureReady()) return runQa(text)
    return runSkill(resolve(text), { askText: text })
  }

  /** 资料卡上的「同女优 / 同系列 / 同片商」：直接查库，不用再打字 */
  function runMore(target, name) {
    const m = movie.value
    if (!m || busy.value) return
    const params = { sort: 'added_desc', page_size: 8 }
    let label = ''
    if (target === 'actress') {
      const a = name || (m.actresses || [])[0]
      if (!a) return
      params.actress = a
      label = `${t('ai.chat.moreActress')} · ${a}`
    } else if (target === 'series' && m.series) {
      params.series = m.series
      label = `${t('ai.chat.moreSeries')} · ${m.series}`
    } else if (target === 'studio' && m.studio) {
      params.studio = m.studio
      label = `${t('ai.chat.moreStudio')} · ${m.studio}`
    } else {
      return
    }
    recordAction('mv_more_' + target)
    pushUser(label)
    return runPreset({ kind: 'search', params })
  }

  /** 点 chip：chip 自带技能，不再猜意图；使用习惯决定 chip 的排序 */
  function runChip(c) {
    if (!c || busy.value) return
    // digest / more 由各自的下游函数记录习惯（欢迎页摘要按钮共用同一批 id）
    if (c.action === 'digest') {
      return c.value === 'scrape' ? digestScrape() : digestAction(c.value)
    }
    if (c.action === 'more') return runMore(c.value)
    if (c.action === 'skill') {
      pushUser(c.label)
      return runSkill(c.skill || c.kind, { askText: c.ask || '', force: c.force !== false })
    }
    recordAction(c.id)
    pushUser(c.label)
    if (c.kind === 'library' || c.action === 'preset') {
      return runPreset(c.preset || { kind: 'recommend', params: {} })
    }
    return runSkill(c.kind, { askText: c.ask || '', force: c.force !== false })
  }

  /** 外部入口（详情页按钮）：打开面板并直接跑一个技能 */
  function start(kind) {
    if (!kind) return focus()
    const labels = {
      info: t('ai.chat.chipInfo'),
      tags: t('ai.chat.chipTags'),
      subs: t('ai.chat.chipSubs'),
    }
    pushUser(labels[kind] || t('ai.chat.chipPlot'))
    // 从详情页点进来时，已有草稿就只展示，不再白花一次调用
    return runSkill(kind, { force: false })
  }

  /** 状态探测是异步的：刚打开面板就点 chip 时等一会儿，别误报「未接入模型」 */
  async function ensureReady() {
    if (ai.ready) return true
    for (let i = 0; i < 8 && ai.checking; i++) {
      await new Promise((r) => setTimeout(r, 150))
    }
    return !!ai.ready
  }

  /** 联网查资料：走 agent（它自己决定搜什么、抓哪几页），结论必须带来源 */
  async function runWeb(text) {
    if (busy.value) return
    if (!(await ensureReady())) {
      pushBot(t('ai.chat.sayNotReady'), ['setup'])
      return
    }
    resetLibrary()
    busy.value = true
    current.value = 'library'
    library.loading = true
    pushBot(t('ai.chat.sayWeb'), ['library'])
    try {
      const res = await streamAgent(text)
      applyLibrary(res || { items: [], rows: [], steps: [], answer: '', note: '' },
        { kind: '', params: {}, question: text })
    } catch (e) {
      if (!isAbort(e)) library.error = e.message || t('ai.failed')
    } finally {
      busy.value = false
      current.value = ''
      library.loading = false
    }
  }

  async function runSkill(kind, { force = true, askText = '' } = {}) {
    if (busy.value) return
    recordAction(SKILL_ACTION[kind])

    // 联网查资料：需要模型与搜索后端，agent 会把未配置的原因转述出来
    if (kind === 'web') {
      if (!(await ensureReady())) {
        pushBot(t('ai.chat.sayNotReady'), ['setup'])
        return
      }
      return runWeb(askText || t('ai.chat.chipWebQ'))
    }

    // 资料卡是纯本机元数据：不花 token，也不需要模型，所以放在「未接入模型」判断之前
    if (kind === 'info') {
      pushBot(t('ai.chat.sayInfo'), ['info'])
      return
    }

    // 没有字幕时问答用不了：降级成简介，并把原因说清楚，而不是弹一个空答案
    if (kind === 'ask' && !ai.hasSubtitles && !ai.probing) {
      runPlotWithSay(t('ai.chat.noSubsAsk'), { force: false })
      return
    }
    // 刚打开面板时状态探测还没回来，别急着说「未接入模型」
    if (!(await ensureReady())) {
      pushBot(t('ai.chat.sayNotReady'), ['setup'])
      return
    }

    busy.value = true
    current.value = kind
    try {
      if (kind === 'plot') {
        pushBot(t('ai.chat.sayPlot'), ['plot'])
        if (force || !ai.plot.draft) await ai.generatePlot()
      } else if (kind === 'tags') {
        pushBot(t('ai.chat.sayTags'), ['tags'])
        if (force || !ai.tags.items.length) await ai.suggestTags()
      } else if (kind === 'subs') {
        // 翻译会落盘并消耗额度，只展示配置，由用户点按钮触发
        pushBot(t('ai.chat.saySubs'), ['subs'])
      } else if (kind === 'similar') {
        pushBot(t('ai.chat.saySimilar'), ['similar'])
        if (force || !ai.similar.items.length) await ai.loadSimilar()
      } else if (kind === 'ask') {
        pushBot(t('ai.chat.sayAsk'), ['ask'])
        ai.ask.question = askText || t('ai.askQuick1')
        await ai.sendAsk()
        ai.ask.question = ''
      }
    } finally {
      busy.value = false
      current.value = ''
    }
  }

  /** 简介的降级路径：先说原因，再出卡（不经过 runSkill，避免递归与 busy 互锁） */
  async function runPlotWithSay(say, { force = false } = {}) {
    busy.value = true
    current.value = 'plot'
    try {
      pushBot(say, ['plot'])
      if (force || !ai.plot.draft) await ai.generatePlot()
    } finally {
      busy.value = false
      current.value = ''
    }
  }

  /* ---------------- 问库（没有影片上下文 / 整库问题） ---------------- */

  function resetLibrary() {
    Object.assign(library, {
      loading: false, error: '', note: '', items: [], rows: [], answer: '',
      privacy: 'off', polishError: '', polishing: false, done: false,
      kind: '', params: {}, question: '', plan: null, repaired: false,
      steps: [], warning: '', streaming: false, links: [],
    })
  }

  function applyLibrary(res, meta) {
    library.note = res.note || ''
    library.items = (res.items || []).map((m) => ({
      ...m,
      __reason: m && m.reasons ? recommendReason(m.reasons, t) : '',
    }))
    library.rows = res.rows || []
    library.answer = res.answer || ''
    library.privacy = res.privacy || 'off'
    library.polishError = res.polish_error || ''
    library.kind = (meta && meta.kind) || ''
    library.params = (meta && meta.params) || {}
    library.question = (meta && meta.question) || ''
    // 模型对这句话的理解（可能经过一次自动修正），直接展示，避免「它到底搜了什么」不可见
    library.plan = res.plan || null
    library.repaired = !!res.repaired
    // agent 的执行过程：调了哪些工具、各拿到什么；折叠展示，默认不打扰
    library.steps = res.steps || []
    library.links = res.links || []
    library.warning = res.warning || ''
    // 非流式返回时 action 会在 steps 里；流式已经单独推过，避免重复
    const acted = (res.steps || []).find((s) => s && s.action)
    if (acted && !library.action) {
      library.action = { ...acted.action, status: acted.action.status || 'pending', busy: false, error: '' }
    }
    library.done = true
  }

  async function runPreset(p) {
    if (busy.value) return
    resetLibrary()
    busy.value = true
    current.value = 'library'
    library.loading = true
    pushBot(t('ai.chat.sayLibrary'), ['library'])
    try {
      const res = await aiLibraryRun({ kind: p.kind || 'search', params: p.params || {} })
      applyLibrary(res, { kind: p.kind, params: p.params, question: '' })
    } catch (e) {
      if (!isAbort(e)) library.error = e.message || t('ai.failed')
    } finally {
      busy.value = false
      current.value = ''
      library.loading = false
    }
  }

  /** 会话历史（最近 8 条纯文本）：让「再找两部」「那部呢」这类追问接得上上一轮 */
  function chatHistory() {
    const out = []
    for (const m of messages.value) {
      if (m.role === 'user' && m.text) out.push({ role: 'user', content: String(m.text).slice(0, 500) })
      else if (m.role === 'bot' && m.say) out.push({ role: 'assistant', content: String(m.say).slice(0, 500) })
    }
    return out.slice(-8)
  }

  async function runQa(text, { manage = false } = {}) {
    if (busy.value) return
    resetLibrary()
    busy.value = true
    current.value = 'library'
    library.loading = true
    pushBot(t('ai.chat.sayLibrary'), ['library'])
    const fallback = { page_size: 8, q: [text] }
    try {
      // 管理类请求只能走 agent：退回关键词检索会把「改设置」当成找片，答非所问
      const res = ai.ready
        ? (manage ? await streamAgent(text) : await runModelQuery(text, fallback))
        : await aiLibraryRun({ kind: 'search', params: fallback })
      applyLibrary(res, { kind: '', params: {}, question: text })
    } catch (e) {
      if (!isAbort(e)) library.error = e.message || t('ai.failed')
    } finally {
      busy.value = false
      current.value = ''
      library.loading = false
    }
  }

  /** 去掉动词与虚词，留下能拿去匹配类型/标签的词：「穿丝袜的」→「丝袜」 */
  function cleanTerm(raw) {
    const t = String(raw || '')
      .replace(/那种|这种|喜欢|爱看|想看|帮我|给我|找一下|找找|找点|搜一下|搜搜|来点|有没有|有什么|推荐|一些|几部|这部|这片|看看|哪些|的|穿|戴|有|是|个|部|一点|大一点|小一点|片|影片|片子|作品|电影|我|想|要/g, '')
      .replace(/[^\p{L}\p{N}]+/gu, '')
      .trim()
    return t && t.length <= 8 ? t : ''
  }

  /**
   * 从一句话里抽检索条件：年龄（数字或口语）+ 题材词 + 结构性 flag。
   * 全在本地完成——「找一下 50 岁以上的」不该先花一次模型调用。
   *
   * 关键约束：**绝不把整句塞进 q**。以前「我找一下穿丝袜的、年纪大一点的」会被当成
   * 一个关键词去 LIKE，必然 0 条；现在按分隔符拆成多个题材词。
   */
  function localFindParams(text) {
    const s = String(text || '')
    const params = { page_size: 8, sort: 'added_desc' }
    let rest = s

    const range = /(\d{2,3})\s*岁?\s*[-~到至]\s*(\d{2,3})\s*岁/.exec(s)
    if (range) {
      params.actress_age_min = Number(range[1])
      params.actress_age_max = Number(range[2])
      rest = rest.replace(range[0], ' ')
    } else {
      const over = /(\d{2,3})\s*岁?\s*(?:以上|及以上|起|往上|\+)/.exec(s)
      if (over) {
        params.actress_age_min = Number(over[1])
        rest = rest.replace(over[0], ' ')
      }
      const under = /(\d{2,3})\s*岁?\s*(?:以下|以内|及以下)/.exec(s)
      if (under) {
        params.actress_age_max = Number(under[1])
        rest = rest.replace(under[0], ' ')
      }
    }

    // 没有数字的口语年龄：阈值是经验值，结果卡上会写明按什么筛的
    if (!params.actress_age_min && /年纪大|年龄大|上了年纪|年长|熟女|中年|偏大|大一点/.test(s)) {
      params.actress_age_min = 40
      rest = rest.replace(/年纪大一点|年纪大|年龄大|上了年纪|年长|熟女|中年|偏大|大一点/g, ' ')
    }
    if (!params.actress_age_max && /年纪小|年轻|小姑娘|少女|嫩/.test(s)) {
      params.actress_age_max = 25
      rest = rest.replace(/年纪小|年轻|小姑娘|少女|嫩/g, ' ')
    }

    const flags = []
    for (const f of FIND_FLAGS) {
      if (f.re.test(s)) {
        flags.push(f.flag)
        // 命中的词要从「题材词」里剔掉，否则「中文字幕」会被当成类型去 LIKE
        rest = rest.replace(new RegExp(f.re.source, f.re.flags.includes('i') ? 'gi' : 'g'), ' ')
      }
    }
    // 记住的找片偏好作为默认条件；用户这句话里显式说的条件仍会叠加
    for (const key of PREF_FLAGS) {
      if (prefs[key] && !flags.includes(key)) flags.push(key)
    }
    if (flags.length) params.flags = flags

    const terms = rest
      .split(/[、,，。;；/|]|和|跟|还有|以及/)
      .map(cleanTerm)
      .filter(Boolean)
      .slice(0, 3)
    if (terms.length) params.like = terms
    return params
  }

  /**
   * 有模型时的查询顺序：内置 agent（多步）→ 单步规划 → 本地条件。
   * 逐级降级的原因：agent 需要端点支持 tools，规划需要端点能吐合法 JSON，
   * 两条都不行时至少还能按本地条件给结果，而不是报错。
   *
   * agent 返回 0 条时不直接认命：本地条件往往更"死"但更准，能补一次。
   */
  /** 当前 agent 请求的取消句柄：用户点「停止」时中断流，避免输入框被卡住的请求锁死 */
  const agentAbort = ref(null)
  const canStop = computed(() => !!agentAbort.value)
  function isAbort(e) {
    return !!(e && (e.name === 'AbortError' || e.code === 20))
  }

  /**
   * 流式跑 agent：每完成一次工具调用就把步骤推上屏，结论逐字出现。
   * 返回 done 载荷，供 applyLibrary 收尾；期间 library.steps / library.answer 已经实时更新。
   */
  async function streamAgent(text) {
    library.steps = []
    library.answer = ''
    library.streaming = false
    // 把「当前影片」告诉 agent：没有元数据时它才能拿番号去联网查
    const m = movie.value
    const ctx = (m && (m.code || m.title)) ? { code: m.code || '', title: m.title || '' } : null
    const history = chatHistory()
    const ctrl = typeof AbortController === 'function' ? new AbortController() : null
    agentAbort.value = ctrl
    try {
      return await aiAgentStream(text, (ev) => {
        if (ev.type === 'step' && ev.step) {
          library.steps = library.steps.concat([ev.step])
          if (ev.step.action) {
            library.action = {
              ...ev.step.action,
              status: ev.step.action.status || 'pending',
              busy: false,
              error: '',
            }
            pushBot('', ['action'])
          }
        } else if (ev.type === 'delta') {
          library.streaming = true
          library.answer += ev.text || ''
        } else if (ev.type === 'answer') {
          library.answer = ev.text || ''
        }
      }, ctx, history, ctrl ? ctrl.signal : null)
    } finally {
      // 旧请求的 finally 不能清掉新请求的控制器（停止后立刻重发时会发生）
      if (agentAbort.value === ctrl) agentAbort.value = null
      library.streaming = false
    }
  }

  /** 停止当前请求：中断 agent 流并立即复位 busy，让用户马上能重新输入 */
  function stop() {
    if (!busy.value && !library.loading) return
    if (agentAbort.value) {
      try { agentAbort.value.abort() } catch (e) { /* 已经结束 */ }
      agentAbort.value = null
    }
    busy.value = false
    current.value = ''
    library.loading = false
    library.streaming = false
    pushBot(t('ai.chat.stopped'), [])
  }

  async function runModelQuery(text, localParams) {
    let err = ''
    if (ai.ready) {
      try {
        const res = (await streamAgent(text))
          || { items: [], rows: [], steps: [], answer: '', note: '' }
        const empty = !(res.items || []).length && !(res.rows || []).length
        if (!empty || !hasFindFilter(localParams)) return res
        const local = await aiLibraryRun({ kind: 'search', params: localParams })
        return (local.items || []).length ? local : res
      } catch (e) {
        if (isAbort(e)) throw e
        err = (e && e.message) || String(e)
      }
      try {
        return await aiLibraryQa(text, chatHistory())
      } catch (e) {
        err = err || (e && e.message) || String(e)
      }
    }
    const local = await aiLibraryRun({ kind: 'search', params: localParams })
    // 模型路径全挂时把原因带回卡片：否则用户只看到「没结果」，会以为助手根本不会查
    return err ? { ...local, warning: String(err).slice(0, 200) } : local
  }

  function hasFindFilter(p) {
    return !!(p.actress_age_min || p.actress_age_max || (p.like && p.like.length)
      || (p.flags && p.flags.length) || (p.q && p.q.length))
  }

  /**
   * 找片。两条路：
   * - 短句且本地能解析出条件（「50岁以上」「丝袜」）→ 直接查库，零 token、瞬时；
   * - 长句 / 本地抽不出条件 → 交给模型，它会看到「库字典」里的真实类型名，
   *   跨语言对上（丝袜 → パンスト・タイツ），0 条时还会自动修正一次。
   */
  async function runFind(text) {
    if (busy.value) return
    const local = localFindParams(text)
    const canLocal = hasFindFilter(local)
    if (!canLocal && !ai.ready) {
      // 既抽不出条件、又没有模型：宁可说清楚，也不要返回整个库
      pushBot(t('ai.chat.localHint'), [])
      return
    }
    // 结构性条件（字幕 / 4K / 年龄 / 没封面）本地结果更可控，不必先烧一次模型；
    // 只有带自由题材词的句子才交给模型做跨语言匹配。
    const localConfident = canLocal
      && !(local.like && local.like.length)
      && !(local.q && local.q.length)
    const useModel = ai.ready && !localConfident
    // 纯结构性条件（中文字幕 / 4K / 没封面 / 收藏未看）也计入对应常用操作的习惯
    if (localConfident) recordFindHabit(text)
    resetLibrary()
    busy.value = true
    current.value = 'library'
    library.loading = true
    pushBot(t('ai.chat.sayLibrary'), ['library'])
    try {
      const res = useModel
        ? await runModelQuery(text, local)
        : await aiLibraryRun({ kind: 'search', params: local })
      // 本地条件检索要记住参数，下一句「再来一批」才能翻页
      applyLibrary(res, useModel
        ? { kind: '', params: {}, question: text }
        : { kind: 'search', params: { ...local }, question: text })
    } catch (e) {
      if (!isAbort(e)) library.error = e.message || t('ai.failed')
    } finally {
      busy.value = false
      current.value = ''
      library.loading = false
    }
  }

  /** 工具返回的深链：维护中心 / AI 中心 / 影片详情 */
  function openLink(link) {
    if (!link || typeof link !== 'object') return
    if (link.view === 'maintenance') {
      state.view = 'maintenance'
      state.maintTab = link.tab || 'overview'
    } else if (link.view === 'ai') {
      state.view = 'ai'
      state.aiSection = link.section || ''
    } else if (link.view === 'settings') {
      state.view = 'settings'
      state.settingsTab = link.tab || ''
    } else if (link.view === 'detail' && link.movie_id) {
      state.currentId = Number(link.movie_id) || null
    }
  }

  /* ---------------- 待确认变更 ---------------- */

  /** 打开面板 / 刷新后恢复最近一条未处理草稿；只在新会话里恢复，避免打断当前对话 */
  async function restoreAction() {
    if (library.action || messages.value.length) return
    try {
      const r = await aiActionList({ status: 'pending', limit: 1 })
      const item = ((r && r.items) || [])[0]
      if (!item) return
      const d = await aiActionGet(item.id)
      if (messages.value.length) return
      const action = (d && d.item) || item
      library.action = { ...action, status: 'pending', busy: false, error: '' }
      pushBot('', ['action'])
    } catch (e) {
      /* 恢复失败不打扰；用户仍可重新描述需求 */
    }
  }

  async function applyAction(paths = null) {
    const a = library.action
    if (!a || a.busy || busy.value) return
    a.busy = true
    a.error = ''
    try {
      const r = await aiActionApply(a.change_id, a.nonce, paths)
      Object.assign(a, r.action || {}, { busy: false, error: '' })
    } catch (e) {
      a.error = e.message || String(e)
      a.busy = false
    }
  }

  async function undoAction() {
    const a = library.action
    if (!a || a.busy || busy.value) return
    a.busy = true
    a.error = ''
    try {
      const r = await aiActionUndo(a.change_id)
      Object.assign(a, r.action || {}, { busy: false, error: '' })
    } catch (e) {
      a.error = e.message || String(e)
      a.busy = false
    }
  }

  async function cancelAction() {
    const a = library.action
    if (!a || a.busy || busy.value) return
    a.busy = true
    a.error = ''
    try {
      const r = await aiActionCancel(a.change_id)
      Object.assign(a, r.action || {}, { busy: false, error: '' })
    } catch (e) {
      a.error = e.message || String(e)
      a.busy = false
    }
  }

  /** 「AI 解读」：首次点击要说明会外发什么，确认后开开关并重跑上一次查询 */
  async function enablePolish() {
    if (library.polishing || busy.value) return
    const ok = await confirmDialog(t('ai.chat.polishTitle'), t('ai.chat.polishConfirm'), { danger: false })
    if (!ok) return
    library.polishing = true
    library.polishError = ''
    try {
      await putConfig({ ai: { insights: true } })
      let res
      if (library.kind) {
        res = await aiLibraryRun({
          kind: library.kind, params: library.params,
          polish: true, question: library.question,
        })
      } else if (library.question) {
        res = await aiLibraryQa(library.question)
      } else {
        return
      }
      applyLibrary(res, { kind: library.kind, params: library.params, question: library.question })
    } catch (e) {
      library.polishError = e.message || String(e)
    } finally {
      library.polishing = false
    }
  }

  return {
    messages, input, busy, busyText, quickChips, library, focusRequest, hasMovie, canStop,
    send, runChip, runMore, start, stop, reset, invalidate, focus, enablePolish, clearMessages,
    applyAction, undoAction, cancelAction, restoreAction, openLink,
    digest, loadDigest, digestAction, digestScrape, hasPrefs, prefText, clearPrefs,
    followUp, moreResults,
  }
}
