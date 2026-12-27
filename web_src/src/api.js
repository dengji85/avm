// 统一 API 请求封装。开发期由 vite proxy 转发 /api 到后端。
import { ref } from 'vue'
import { t } from './i18n/index.js'
export const API = '/api'
const TOKEN_KEY = 'avm_access_token'
// 后端不可达（服务未启动 / 连接被拒）时的全局状态，供 UI 显示离线横幅
export const serverOffline = ref(false)

/**
 * 访问令牌不再保存在浏览器中。
 *
 * 改为「令牌换会话」：登录时把令牌交给后端，由后端下发 **HttpOnly 会话 Cookie**
 * （`avm_session`）。浏览器会自动携带该 Cookie —— 包括 <img> / <video> 这类无法
 * 自定义请求头的请求，所以封面与播放不会再 401。令牌本身只留在服务端，前端读不到，
 * 会话的过期、登出与「容器重启失效」才能真正生效（见 docs/安全与隐私设计.md）。
 */
export function getToken() {
  return '' // 兼容旧调用：不再提供已保存的令牌
}

export function setToken() {
  clearLegacyToken() // 兼容旧调用：立即清除残留的本地令牌
}

/** 清理旧版本遗留的长期凭据（localStorage 令牌 + 可被 JS 读取的 avm_token Cookie）。 */
export function clearLegacyToken() {
  try { localStorage.removeItem(TOKEN_KEY) } catch (e) {}
  try { document.cookie = 'avm_token=; path=/; max-age=0; SameSite=Lax' } catch (e) {}
}

// 打开页面即清理一次历史遗留令牌
clearLegacyToken()
// 远程访问被拒时由 App 注册的回调触发登录模态
let _onNoToken = null
export function onNoToken(cb) { _onNoToken = cb }
// 服务端隐私锁定时（HTTP 423）触发遮挡层
let _onLocked = null
export function onLocked(cb) { _onLocked = cb }

export async function api(path, options = {}) {
  const opts = Object.assign({ headers: {} }, options)
  if (opts.body && !(opts.body instanceof FormData)) {
    opts.headers['Content-Type'] = 'application/json'
    opts.body = JSON.stringify(opts.body)
  }
  // 认证改走 HttpOnly 会话 Cookie（浏览器自动携带），不再手动注入令牌头
  let res
  try {
    res = await fetch(API + path, opts)
  } catch (e) {
    // 网络层失败：通常是后端服务未启动或连接被拒绝
    serverOffline.value = true
    const err = new Error(t('guide.networkError'))
    err.code = 'NETWORK'
    err.offline = true
    throw err
  }
  // 能成功拿到响应即说明后端在线，清除离线标记
  serverOffline.value = false
  let data = null
  try { data = await res.json() } catch (e) { data = null }
  if (!res.ok) {
    if (res.status === 401 && data && data.code === 'NO_TOKEN') {
      if (_onNoToken) _onNoToken()
      const err = new Error(t('guide.noToken'))
      err.code = 'NO_TOKEN'
      throw err
    }
    if (res.status === 423) {
      // 服务端隐私锁定：内容被拒绝返回，前端切到遮挡层（刷新也无法绕过）
      if (_onLocked) _onLocked()
      const err = new Error(t('guide.locked'))
      err.code = 'LOCKED'
      throw err
    }
    const detail = data && (data.detail || (data.errors && data.errors[0] && data.errors[0].msg))
    throw new Error(typeof detail === 'string' ? detail : t('guide.requestFailed', { code: res.status }))
  }
  return data
}

/** 构造查询串，自动跳过空值（避免后端 422） */
function qstr(qs) {
  if (!qs) return ''
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(qs)) {
    if (v === '' || v == null) continue
    sp.append(k, v)
  }
  const s = sp.toString()
  return s ? '?' + s : ''
}

export const get = (p, qs) => api(p + qstr(qs))
export const post = (p, body) => api(p, { method: 'POST', body })
export const put = (p, body) => api(p, { method: 'PUT', body })
export const patch = (p, body) => api(p, { method: 'PATCH', body })
export const del = (p, qs) => api(p + qstr(qs), { method: 'DELETE' })

/* ---------------- 静态资源地址 ---------------- */
/* 图片地址版本号：登录 / 隐私解锁成功后 +1。
 *
 * 为什么需要：封面加载失败时 <img> 已被 @error 换成占位图（见 utils.coverFallback），
 * 而 Vue 只有在 src 变化时才重新赋值。未登录 / 锁定时请求全部 401/423，解锁后列表
 * 重新拉到了数据，但卡片 key（影片 id）没变、src 也没变，浏览器就不会重新取图 ——
 * 表现就是「输完令牌 / 解锁后封面不显示，必须手动刷新页面」。带上这个版本号后，
 * 解锁瞬间所有图片 URL 都变了，Vue 会重新赋值 src，图片自然重试。
 */
export const imageEpoch = ref(0)
export function bumpImageEpoch() { imageEpoch.value += 1 }
const imgVer = () => `v=${imageEpoch.value}`

export const coverUrl = (id) => `${API}/cover/${id}?${imgVer()}`
/* 卡片用竖版海报（后端没有海报时自动回退原图）：2:3 容器里显示完整竖图，不再裁中间 */
/* 批量生成竖版海报（不重刮元数据）：force=true 强制重生成 */
export const genPosters = (force = false, upgrade = false) =>
  post('/covers/posters', { force, upgrade })
/* 竖版海报批量：后台任务（启动 / 轮询进度 / 取消） */
export const posterTaskStart = (force = false, upgrade = false) =>
  post('/covers/posters/task', { force, upgrade })
export const posterTaskState = () => get('/covers/posters/task')
export const posterTaskCancel = () => post('/covers/posters/task/cancel', {})
export const coverThumbUrl = (id, w = 360) => `${API}/cover/${id}?w=${w}&poster=1&${imgVer()}`
export const previewUrl = (movieId, fname) => `${API}/covers/preview/${movieId}/${encodeURIComponent(fname)}?${imgVer()}`
export const streamUrl = (id) => `${API}/stream/${id}`
/* .strm 的 HLS 播放列表（服务端已把分片改写成同源地址，供 video.js / VHS 直接播） */
export const strmHlsUrl = (id) => `${API}/strm/hls/${id}`
/* 分片缓存进度：已缓存的片内时间区间（秒），播放器画「已缓存」用 */
export const strmCacheProgress = (id) => get(`/strm/cache/${id}`)
/* 分片缓存规模：内存条数 / 磁盘占用 / 上限（设置页展示已用多少） */
export const strmCacheStats = () => get('/strm/cache-stats')
/* 清空分片缓存（内存 + 磁盘）：返回删掉的文件数 */
export const clearStrmCache = () => post('/strm/cache-clear', {})
/* 暂停时的延伸预取：paused=true 让服务端从当前位置往后预下；false = 停 */
export const strmPrefetch = (id, payload) => post(`/strm/prefetch/${id}`, payload)
export const strmPrefetchState = (id) => get(`/strm/prefetch/${id}`)

/* ---------------- 播放兼容：浏览器不认的容器/音轨 → 重封装为 MP4 后再播 ---------------- */
export const playbackInfo = (id) => get(`/movies/${id}/playback-info`)
/* 轻量判断：是否网络串流 / 是否 HLS（不做 ffprobe，播放前调用不拖慢） */
export const streamInfo = (id) => get(`/movies/${id}/stream-info`)
export const prepareStream = (id) => post(`/movies/${id}/prepare-stream`, {})
export const prepareStreamStatus = (id) => get(`/movies/${id}/prepare-stream/status`)
export const streamCacheStats = () => get('/stream-cache')
export const clearStreamCache = () => post('/stream-cache/clear', {})
export const csvUrl = () => `${API}/export/csv`

/* ---------------- 登录 / 会话（见 docs/安全与隐私设计.md） ---------------- */
/* 登录成功后图片版本号 +1：登录前失败的封面（401）会随 URL 变化自动重试 */
export const login = (token, totp = '', remember = false) =>
  post('/auth/login', { token, totp, remember }).then((r) => { bumpImageEpoch(); return r })
export const trustedDevices = () => get('/auth/trusted')
export const revokeTrusted = () => post('/auth/trusted/revoke-all', {})
export const logout = () => post('/auth/logout', {})
export const logoutAll = () => post('/auth/logout-all', {})
export const getSession = () => get('/auth/session')
export const listSessions = () => get('/auth/sessions')
export const revokeSession = (sid) => del(`/auth/sessions/${encodeURIComponent(sid)}`)
export const getAudit = (limit = 50) => get(`/auth/audit?limit=${encodeURIComponent(limit)}`)
/* 隐私解锁：快速解锁码（只存哈希在服务端；校验统一走 /privacy/unlock） */
export const setPin = (pin) => post('/auth/set-pin', { pin })
/* 两步验证（TOTP）：密钥与备用码只存在服务端，前端仅提交验证码 */
export const totpStatus = () => get('/auth/totp')
export const totpSetup = () => post('/auth/totp/setup', {})
export const totpEnable = (code) => post('/auth/totp/enable', { code })
export const totpDisable = (code) => post('/auth/totp/disable', { code })
/* 事务 API Key：明文只在创建时返回一次 */
export const listApiKeys = () => get('/auth/keys')
export const createApiKey = (name, scope) => post('/auth/keys', { name, scope })
export const revokeApiKey = (id) => del(`/auth/keys/${encodeURIComponent(id)}`)

/* 隐私锁定：状态存服务端，刷新页面无法绕过 */
export const privacyState = () => get('/privacy/state')
export const privacyLock = (reason = 'manual') => post('/privacy/lock', { reason })
/* 解锁成功后图片版本号 +1：锁定期间失败的封面会随 URL 变化自动重试 */
export const privacyUnlock = (credential = '') =>
  post('/privacy/unlock', { credential }).then((r) => { bumpImageEpoch(); return r })

/* ---------------- 服务/访问控制 ---------------- */
export const getServerInfo = () => get('/server/info')
/* 容器内已挂载的目录（宿主机 X → 容器 Y），供首次向导 / 设置页挑选媒体库路径 */
export const fsMounts = () => get('/fs/mounts')
/* 查看 / 更换令牌都要再输一次当前令牌（防会话被劫持后抄走长期凭据） */
export const revealToken = (token) => post('/server/reveal-token', { token })
export const rotateToken = (token) => post('/server/reset-token', { token })
export const checkUpdate = (channel = 'stable') => get(`/server/check-update?channel=${encodeURIComponent(channel)}`)

/* 女优头像 / 影片背景大图（fanart）：统一走后端接口，兼容本地文件名与远程 URL（墙内代理） */
export const avatarUrl = (avatar) => avatar ? `${API}/avatar/${encodeURIComponent(avatar)}?${imgVer()}` : ''
export const fanartUrl = (movieId) => `${API}/fanart/${movieId}?${imgVer()}`

/* ---------------- 影片 ---------------- */
export const listMovies = (params) => get('/movies', params)
export const getMovie = (id) => get(`/movies/${id}`)
export const updateMovie = (id, patch) => put(`/movies/${id}`, patch)
export const deleteMovie = (id, deleteFile = false, trashFile = false) =>
  del(`/movies/${id}`, { delete_file: deleteFile || undefined, trash_file: trashFile || undefined })
export const toggleFlag = (id, field) => post(`/movies/${id}/toggle`, { field })
export const playMovie = (id, body = {}) => post(`/movies/${id}/play`, body)
export const markPlayed = (id) => post(`/movies/${id}/played`)
export const startSession = (id, body = {}) => post(`/movies/${id}/session/start`, body)
export const updateSession = (id, sid, body = {}) => post(`/movies/${id}/session/${sid}/update`, body)
export const endSession = (id, sid, body = {}) => post(`/movies/${id}/session/${sid}/end`, body)
export const scrapeOne = (id, body = {}) => post(`/movies/${id}/scrape`, body)
export const scrapePreview = (id, body = {}) => post(`/movies/${id}/scrape/preview`, body)
export const scrapeApply = (id, body = {}) => post(`/movies/${id}/scrape/apply`, body)
export const updateFieldLocks = (id, locks) => put(`/movies/${id}/locks`, { locks })
export const exportNfo = (id, body = {}) => post(`/movies/${id}/nfo`, body)
/* 批量导出 NFO/封面到影片目录（给 Emby / Jellyfin 用），后台任务 + 轮询 */
export const exportNfoBatch = (body = {}) => post('/nfo/export', body)
export const exportNfoStatus = () => get('/nfo/export/status')
export const exportNfoCancel = () => post('/nfo/export/cancel', {})

/* ---------------- 广告片检测（内容级：片头/片尾/全片的文字条抽帧统计） ----------------
   判据见 app/adcheck.py；结果里 level = clean / suspect / likely，
   证据图 adSheetUrl(id) 是一张抽帧缩略图墙，可疑帧带红框。 */
export const adCheckStart = (force = false, movieIds = []) =>
  post('/adcheck/start', { force, movie_ids: movieIds })
export const adCheckStatus = () => get('/adcheck/status')
export const adCheckCancel = () => post('/adcheck/cancel', {})
export const adCheckResults = (params = {}) => get('/adcheck/results', params)
export const adCheckCounts = () => get('/adcheck/counts')
export const adCheckResult = (id) => get(`/adcheck/${id}`)
export const adCheckRunOne = (id) => post(`/adcheck/${id}/run`, {})
export const adCheckIgnore = (id, ignored = true) => post(`/adcheck/${id}/ignore`, { ignored })
export const adCheckDelete = (id) => del(`/adcheck/${id}`)
export const adCheckClear = () => post('/adcheck/clear', {})
export const adSheetUrl = (id) => `${API}/adcheck/${id}/sheet?${imgVer()}`
/* Emby 联动（只做「刮削后刷新媒体库」，不参与播放） */
export const embyStatus = () => get('/emby/status')
export const embyTest = (body = {}) => post('/emby/test', body)
export const embyRefresh = () => post('/emby/refresh', {})
export const getPreviews = (id, generate = false) => get(`/movies/${id}/previews`, { generate: generate || undefined })
export const genPreviews = (id, force = false) => post(`/movies/${id}/previews/generate`, { force: force || undefined })
export const regenAllPreviews = () => post('/previews/regenerate-all', {})
export const getSimilar = (id, limit = 12) => get(`/movies/${id}/similar`, { limit })
export const setProgress = (id, body) => put(`/movies/${id}/progress`, body)
export const batchMovies = (body) => post('/movies/batch', body)

/* ---------------- 封面 ---------------- */
export const setCover = (id, body) => post(`/movies/${id}/cover`, body)
export const clearCover = (id) => del(`/movies/${id}/cover`)
export const sniffCovers = () => post('/covers/local-sniff', {})
export const extractCover = (id) => post(`/movies/${id}/extract-cover`, {})
export const extractAllCovers = () => post('/covers/extract-all', {})
export function uploadCover(id, file) {
  const fd = new FormData()
  fd.append('file', file)
  return api(`/movies/${id}/cover/upload`, { method: 'POST', body: fd })
}

/* ---------------- 观看会话 / 进度 ---------------- */
export const getSessions = (id, limit = 60) => get(`/movies/${id}/sessions`, { limit })
export const getWatchAnalytics = () => get('/watch-analytics')
export const getContinueWatching = (limit = 20) => get('/continue-watching', { limit })
export const getRecentWatched = (params = {}) => get('/recent-watch', params)
export const clearContinueWatching = () => del('/continue-watching')

/* ---------------- 分面 / 女优 ---------------- */
export const getFacets = (limit = 300) => get('/facets', { limit })
export const listActresses = (params) => get('/actresses', params)
export const getActress = (id, page = 1, pageSize = 24, sort = 'date') => get(`/actresses/${encodeURIComponent(id)}`, { page, page_size: pageSize, sort })
export const updateActress = (id, patch) => put(`/actresses/${id}`, patch)
export const renameActress = (id, name) => post(`/actresses/${id}/rename`, { name })
export const mergeActress = (targetId, sourceId) => post(`/actresses/${targetId}/merge`, { source_id: sourceId })
export const pluginFetch = (actressId, pluginId) => post(`/actresses/${actressId}/plugin-fetch`, { plugin_id: pluginId })
export const fillAvatarsGfriends = (limit = 0) => post(`/actresses/fill-avatars-gfriends?limit=${limit}`, {})
export const actressFetchStatus = () => get('/actresses/fetch-status')
export const actressFetchCancel = () => post('/actresses/fetch-cancel', {})
export const listPlugins = () => get('/plugins')
export const togglePlugin = (pluginId) => post(`/plugins/${pluginId}/toggle`, {})
export const toggleActressFav = (ident) => post(`/actresses/${encodeURIComponent(ident)}/favorite`, {})
export const toggleActressFollow = (ident) => post(`/actresses/${encodeURIComponent(ident)}/follow`, {})

/* ---------------- 片单 ---------------- */
export const listCollections = () => get('/collections')
export const createCollection = (body) => post('/collections', body)
export const updateCollection = (cid, body) => put(`/collections/${cid}`, body)
export const deleteCollection = (cid) => del(`/collections/${cid}`)
export const getCollection = (cid, qs) => get(`/collections/${cid}`, qs)
export const addToCollection = (cid, movieId) => post(`/collections/${cid}/movies`, { movie_id: movieId })
export const removeFromCollection = (cid, movieId) => del(`/collections/${cid}/movies/${movieId}`)
export const reorderCollection = (cid, ids) => post(`/collections/${cid}/order`, { ids })
export const setCollectionPlayhead = (cid, movieId) => post(`/collections/${cid}/playhead`, { movie_id: movieId })

/* ---------------- 标签字典 ---------------- */
export const listTags = async () => {
  const r = await get('/tags')
  return (r && r.items) || []
}
export const renameTag = (oldName, newName) => post('/tags/rename', { old: oldName, new: newName })
export const deleteTag = (name) => post('/tags/delete', { name })
/* 标签分类 / 外观（颜色等）：只提交要改的字段 */
export const updateTag = (id, patch) => put(`/tags/${id}`, patch)
/* 批量归类：把选中的标签统一改成 meta / custom / derived / ai / ''（未分类） */
export const classifyTags = (ids, kind) => post('/tags/classify', { ids, kind })
/* 初始化历史标签：未分类标签按来源或指定分类归类，并补全旧关联的来源 */
export const initTags = (kind = 'meta', backfillOrigin = true) =>
  post('/tags/init', { kind, backfill_origin: backfillOrigin })
/* 待整理：疑似重复分组 / 疑似化名 / 未分类 */
export const tagReview = () => get('/tags/review')
/* 文件名标签内置规则及当前生效值（设置页编辑用） */
export const tagRules = () => get('/tags/rules')
export const saveTagRules = (body) => put('/tags/rules', body)
export const testTagRules = (body) => post('/tags/rules/test', body)
/* 批量合并到目标标签 */
export const mergeTags = (sourceIds, targetId) =>
  post('/tags/merge', { source_ids: sourceIds, target_id: targetId })
/* 撤销最近一次（或指定）标签合并 */
export const undoMergeTags = (logId = 0) => post('/tags/merge/undo', { log_id: logId })
/* 批量隐藏 / 恢复标签（只影响展示） */
export const hideTags = (ids, hidden = true) => post('/tags/hide', { ids, hidden })
/* 本片标签固定（locked）或忽略（suppressed）：忽略后自动流程不再加回 */
export const setMovieTagState = (movieId, tagId, patch) => put(`/movies/${movieId}/tags/${tagId}`, patch)
/* 按文件名重算全库推导标签（后台任务 + 进度轮询） */
export const rebuildDerivedTags = () => post('/tags/rebuild-derived', {})
export const derivedTagsStatus = () => get('/tags/rebuild-derived/status')
export const cancelDerivedTags = () => post('/tags/rebuild-derived/cancel', {})
/* AI 建议转正：新标签以 source='ai' 入库（供后期批量清理）；返回更新后的影片详情 */
export const aiPromoteTags = (movieId, names) => post(`/movies/${movieId}/tags/ai-promote`, { names })
/* AI 批量标签：待审阅 / 忽略 / 批量转正 / 撤销 */
export const aiTagsPending = (limit = 100, offset = 0) =>
  get('/ai/tags/pending', { limit, offset })
export const aiTagsReject = (movieId, names) => post('/ai/tags/reject', { movie_id: movieId, names })
export const aiTagsPromote = (items) => post('/ai/tags/promote', { items })
export const aiTagsUndo = (opId = '') => post('/ai/tags/undo', { op_id: opId })
export const cleanupTags = (source) => post('/tags/cleanup', { source })
/* 组件自检：真实验证可用性（ffmpeg 跑 -version / 依赖 import / 模型文件核对） */
export const extSelftest = (cid) => post(`/ext/${cid}/selftest`, {})

/* ---------------- 统计 / 存储 ---------------- */
export const getProfile = () => get('/profile')
export const getStats = () => get('/stats')
export const getStatsEnhanced = () => get('/stats-enhanced')
export const getTasteProfile = (year = 0) => get('/stats/taste-profile', { year: year || undefined })
export const getRecommend = (params = {}) => get('/movies/recommend', params)
export const getYearInReview = (year) => get('/year-in-review?year=' + encodeURIComponent(year))
export const getMonthlyReport = (month = '') => get('/stats/monthly-report', { month })
export const getRankings = (kind = 'watched', limit = 30) => get('/rankings', { kind, limit })
export const getWatchHistory = (params = {}) => get('/watch-history', params)
export const getStorage = () => get('/storage')
export const getIntegrity = () => get('/integrity')
export const getHealthCheck = () => get('/health-check')
export const getSoftwareStorage = () => get('/storage/software')
export const cleanSoftwareStorage = (targets) => post('/storage/software/clean', { targets })
export const getDedup = () => get('/dedup')
export const getPhashDup = (params = {}) => get('/dedup/phash', params)
export const resolveDedup = (body) => post('/dedup/resolve', body)
// 劣质片筛查「清理」：只删点名的文件记录，不做同体积推断
export const deleteDedupFiles = (fileIds, deleteFiles = true) =>
  post('/dedup/files/delete', { file_ids: fileIds, delete_files: deleteFiles })
export const movieVersions = (id) => get(`/movies/${id}/versions`)
export const getQuality = () => get('/quality')
/* 通知出口（设置 → 通知） */
export const getNotifyConfig = () => get('/notify/config')
export const saveNotifyConfig = (body) => put('/notify/config', body)
export const testNotify = (body = {}) => post('/notify/test', body)
export const getNotifyLog = (limit = 20) => get(`/notify/log?limit=${limit}`)
/* 整理（维护 → 整理） */
export const organizePreview = (body) => post('/organize/preview', body)
export const organizeApply = (body) => post('/organize/apply', body)
export const organizeStatus = () => get('/organize/status')
export const organizeCancel = () => post('/organize/cancel', {})
export const organizeUndo = () => post('/organize/undo', {})
export const organizeLog = () => get('/organize/log')
/* 最近删除（维护 → 最近删除） */
export const listTrash = (limit = 100) => get(`/trash?limit=${limit}`)
export const restoreTrash = (id) => post(`/trash/${id}/restore`, {})
export const purgeTrash = () => post('/trash/purge', {})
/* 桌面集成 / 应用内更新 */
export const getDesktop = () => get('/server/desktop')
export const setDesktop = (body) => post('/server/desktop', body)
export const shutdownServer = () => post('/server/shutdown', {})
export const applyUpdate = () => post('/server/apply-update', {})
export const applyUpdateStatus = () => get('/server/apply-update/status')
/* 日志与诊断 */
export const getLogSummary = () => get('/logs/summary')
export const listLogFiles = (category = '') => get('/logs/files', { category: category || undefined })
export const tailLog = (file, lines = 400) => get('/logs/tail', { file, lines })
export const clearLogs = () => post('/logs/clear', {})
export const setLogLevel = (level) => post('/logs/level', { level })
export const openLogDir = () => post('/logs/open-dir', {})
export const logDownloadUrl = (file) => `${API}/logs/download?file=${encodeURIComponent(file)}`
export const diagnosticsUrl = ({ redactPaths = false, includeAccess = false } = {}) =>
  `${API}/logs/diagnostics?redact_paths=${redactPaths ? 1 : 0}&include_access=${includeAccess ? 1 : 0}`
export const cacheAvatars = () => post('/media/cache-avatars', {})
export const fillActressAvatars = () => post('/actresses/cache-avatars', {})
export const fetchActressProfile = (limit = 0) => post(`/actresses/fetch-profile?limit=${limit}`, {})
export const fetchOneActressProfile = (id) => post(`/actresses/${id}/fetch-profile`, {})
export const rescanLocalCovers = () => post('/scan/local-covers', {})

/* ---------------- 扫描 / 刮削任务 ---------------- */
export const startScan = (body = {}) => post('/scan', body)
export const scanStatus = () => get('/scan/status')
export const cancelScan = () => post('/scan/cancel', {})
export const startScrape = (body = {}) => post('/scrape', body)
export const scrapeStatus = () => get('/scrape/status')
export const cancelScrape = () => post('/scrape/cancel', {})
export const scrapeTasks = (limit = 50) => get('/scrape/tasks', { limit })
export const scrapeLogs = (qs = {}) => get('/scrape/logs', qs)
export const scrapeLogsClear = (qs = {}) => del('/scrape/logs', qs)
export const scrapeSkips = () => get('/scrape/skips')
export const scrapeSkipsClear = (movie_id = 0) => del('/scrape/skips', { movie_id })
export const scrapeFailures = (qs = {}) => get('/scrape/failures', qs)
export const scrapeRetryNeterr = (body = {}) => post('/scrape/retry-neterr', body)
export const scrapeRetryWithProvider = (body = {}) => post('/scrape/retry-with-provider', body)
export const openFile = (path) => post('/open-file', { path })
export const maintenanceSummary = () => get('/maintenance/summary')
export const checkMissing = () => post('/maintenance/check-missing', {})
export const storageRoots = () => get('/maintenance/storage-roots')
export const missingOverview = () => get('/maintenance/missing')
export const resolveMissing = (body = {}) => post('/maintenance/missing/resolve', body)
export const archiveList = (qs = {}) => get('/archive', qs)
export const restoreArchived = (movieId) => post(`/archive/${movieId}/restore`, {})
export const getArchiveStats = () => get('/archive/stats')
export const providersHealth = (days = 30) => get('/maintenance/providers-health', { days })
export const normalizeGenres = () => post('/maintenance/genres/normalize', {})
export const getOrphans = () => get('/maintenance/orphans')
export const cleanOrphans = (body = {}) => post('/maintenance/orphans/clean', body)
export const reparseCodes = (body = {}) => post('/reparse-codes', body)
export const matchSubtitles = (body) => post('/subtitles/match', body)
export const alignSubtitles = (body) => post('/subtitles/align', body)
export const uploadAndMatchSubtitles = (formData) =>
  post('/subtitles/upload-and-match', formData, { headers: { 'Content-Type': 'multipart/form-data' } })

/* ---------------- AI 增强 ---------------- */
export const aiStatus = () => get('/ai/status')
export const aiGenerateSynopsis = (id, preview = false) => post(`/ai/generate-synopsis/${id}`, { preview })
/* 采用预览生成的简介：写入 plot 并标记来源（不重新调用模型） */
export const aiApplyPlot = (id, plot, source) => post(`/ai/plot/apply/${id}`, { plot, source })
export const aiSuggestTags = (id) => post(`/ai/suggest-tags/${id}`, {})

/* AI 字幕翻译：单部同步生成 */
/* 单部字幕翻译：启动后台任务 → 轮询进度 → 可取消 */
/* subId：指定翻译某条已登记字幕（在线采纳后「翻译这一条」），不传则自动取材 */
export const aiTranslate = (id, target = 'zh-Hans', bilingual = false, subId = null) =>
  post(`/ai/translate/${id}?target=${encodeURIComponent(target)}&bilingual=${bilingual ? '1' : '0'}` +
       (subId ? `&sub_id=${encodeURIComponent(subId)}` : ''), {})
export const aiTranslateStatus = (id) => get(`/ai/translate/${id}`)
export const aiTranslateCancel = (id) => post(`/ai/translate/${id}/cancel`, {})
export const aiDeleteSubtitle = (id, subId) => del(`/movies/${id}/subtitles/${subId}`)

/* ---- 模型池 ---- */
export const aiModels = () => get('/ai/models')
export const aiModelSave = (body) => post('/ai/models', body)
export const aiModelDelete = (name) => del(`/ai/models/${encodeURIComponent(name)}`)
export const aiModelSetDefault = (name) => post(`/ai/models/${encodeURIComponent(name)}/default`, {})
export const aiModelTest = (name) => post(`/ai/models/${encodeURIComponent(name)}/test`, {})
/* 播放器字幕轨（内嵌轨 + 已登记字幕，均转 VTT）与片头片尾跳过点 */
export const subtitleTracks = (id) => get(`/movies/${id}/subtitle-tracks`)
/* 扫描视频同目录的外挂字幕并登记（幂等） */
export const scanMovieSubtitles = (id) => post(`/movies/${id}/subtitles/scan`, {})
/* 在线字幕匹配：按番号搜索候选 → 用户选一条，由后端下载 / 质检 / 登记 */
export const searchOnlineSubtitles = (id) => post(`/movies/${id}/subtitles/online-search`, {})
export const fetchOnlineSubtitle = (id, candidateId) =>
  post(`/movies/${id}/subtitles/online-fetch`, { candidate_id: candidateId })
/* 采纳前预览候选内容：服务端只下载到内存解析，不落盘、不登记 */
/* offset/limit/q：滚动到底自动加载下一页；后续页走服务端内存缓存，不再联网 */
export const previewOnlineSubtitle = (id, candidateId, params = {}) =>
  post(`/movies/${id}/subtitles/online-preview`, { candidate_id: candidateId, ...params })
/* 设置页：可选字幕源、启用状态与凭据是否已配置（不回显密钥） */
export const listSubtitleSources = () => get('/subtitles/sources')
/* 字幕校准：自动建议（只读）与保存本片偏移 / 缩放 / 屏幕位置 */
export const suggestSubtitleSync = (id, subId) =>
  post(`/movies/${id}/subtitles/${subId}/sync/suggest`, {})
/* 一键锚点：把字幕第 N 条对齐到当前播放时间（只算 offset，不写库） */
export const anchorSubtitleSync = (id, subId, body) =>
  post(`/movies/${id}/subtitles/${subId}/sync/anchor`, body)
/* 字幕条目列表（原始时间轴）：供用户挑出「应该对齐到当前画面」的那一句 */
export const subtitleCueList = (id, subId, params = {}) =>
  get(`/movies/${id}/subtitles/${subId}/cues`, params)
export const saveSubtitleSync = (id, subId, body) =>
  patch(`/movies/${id}/subtitles/${subId}/sync`, body)
export const setSkipPoints = (id, body) => put(`/movies/${id}/skip`, body)
/* 精彩时刻：多段区间标记（播放器画在进度条上，详情页可删） */
export const movieMarkers = (id) => get(`/movies/${id}/markers`)
export const addMovieMarker = (id, body) => post(`/movies/${id}/markers`, body)
export const updateMovieMarker = (id, markerId, body) => put(`/movies/${id}/markers/${markerId}`, body)
export const deleteMovieMarker = (id, markerId) => del(`/movies/${id}/markers/${markerId}`)
/* 标记墙：跨影片列出标记，tag 传逗号分隔的标签名（OR 匹配） */
export const allMovieMarkers = (params = {}) => get('/markers', params)
/* AI 剧情问答与相似推荐 */
export const aiAsk = (id, question) => post(`/ai/ask/${id}`, { question })
export const aiAskHistory = (id, limit = 10) => get(`/ai/ask/${id}`, { limit })
export const aiSimilar = (id, limit = 5) => get(`/ai/similar/${id}`, { limit })
/* 语音对白提取（只喂给 AI 剧情，不产出字幕） */
export const aiAsrStatus = () => get('/ai/asr/status')
/* 可选扩展组件（ffmpeg / 语音识别依赖 / 模型） */
export const extStatus = () => get('/ext/status')
export const extUpdates = (refresh = false) => get('/ext/updates', { refresh: refresh ? 1 : undefined })
export const extInstallAll = () => post('/ext/install-all', {})
export const extUpdateAll = () => post('/ext/update', {})
export const extTask = () => get('/ext/task')
/* 服务端可访问的离线包（同机选择免上传；NAS 共享目录同样适用） */
export const extPackages = (dir = '') => get('/ext/packages' + (dir ? `?dir=${encodeURIComponent(dir)}` : ''))
export const extInstall = (cid, source = 'auto') => post(`/ext/${cid}/install`, { source })
export const extCancel = () => post('/ext/task/cancel', {})
export const extImport = (cid, dir) => post(`/ext/${cid}/import`, { dir })
export const extBundleImport = (dir) => post('/ext/bundle/import', { dir })
/* 离线包文件上传：浏览器直传，服务器与浏览器不必在同一台机器 */
export const extUpload = (cid, fd) => post(`/ext/${cid}/upload`, fd)
export const extBundleUpload = (fd) => post('/ext/bundle/upload', fd)
/* 带进度的上传：ffmpeg / 模型包可达数百 MB，NAS 或远程部署时必须有可见进度 */
export function extUploadWithProgress(path, fd, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', API + path)
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) onProgress(Math.round(e.loaded / e.total * 100))
    }
    xhr.onload = () => {
      let data = null
      try { data = JSON.parse(xhr.responseText) } catch (e) { /* 非 JSON 响应 */ }
      if (xhr.status >= 200 && xhr.status < 300) return resolve(data)
      const detail = data && (data.detail || data.message)
      reject(new Error(typeof detail === 'string' ? detail : 'HTTP ' + xhr.status))
    }
    xhr.onerror = () => reject(new Error('上传失败：网络错误'))
    xhr.send(fd)   // 同源请求自动携带会话 Cookie
  })
}
export const extUninstall = (cid) => post(`/ext/${cid}/uninstall`, {})
/* MetaTube 刮削引擎（可选数据源）：状态 / 安装 / 启停 / 连接测试 */
export const mtStart = () => post('/metatube/start', {})
export const mtStop = () => post('/metatube/stop', {})
export const mtTest = (body = {}) => post('/metatube/test', body)
export const mtProviders = () => get('/metatube/providers')
export const movieDialog = (id, preview = 0) => get(`/movies/${id}/dialog`, { preview })
export const startMovieDialog = (id, body = {}) => post(`/movies/${id}/dialog`, body)
export const deleteMovieDialog = (id) => del(`/movies/${id}/dialog`)
/* 中途停止提取，保留已提取的内容（删除会连结果一起清掉） */
export const cancelMovieDialog = (id) => post(`/movies/${id}/dialog/cancel`, {})
/* 把提取的对白导出成草稿 SRT，并登记为字幕 */
export const exportDialogSrt = (id) => post(`/movies/${id}/dialog/export-srt`, {})
/* AI 提示词审查 / 修改，以及每次调用的提示词与原始返回 */
export const aiPrompts = () => get('/ai/prompts')
export const aiSavePrompt = (id, system) => put(`/ai/prompts/${id}`, { system })
export const aiResetPrompt = (id) => del(`/ai/prompts/${id}`)
export const aiTraces = (limit = 20, purpose = '') => get('/ai/traces', { limit, purpose })
export const aiTracesClear = () => del('/ai/traces')
/* DLNA 投屏 */
export const dlnaDevices = () => get('/dlna/devices')
export const dlnaAddDevice = (ip, port = 1900) => post('/dlna/devices', { ip, port })
export const dlnaCast = (id, usn) => post('/dlna/cast', { movie_id: id, usn })
export const dlnaStop = (usn) => post('/dlna/stop', { usn })
export const subtitleFileUrl = (id, subId) => `${API}/movies/${id}/subtitles/${subId}/file`
/* AI 批量任务 */
/* AI 批量任务：批次为单位的预览 / 提交 / 明细 / 重试 / 取消 / 删除 */
export const aiJobs = (params = {}) => get('/ai/jobs', params)
export const aiJobsCreate = (body) => post('/ai/jobs', body)
export const aiJobsPreview = (body = {}) => post('/ai/jobs/preview', body)
export const aiJobsDetail = (batchId, params = {}) => get(`/ai/jobs/${encodeURIComponent(batchId)}`, params)
export const aiJobsRetry = (batchId, body = {}) => post(`/ai/jobs/${encodeURIComponent(batchId)}/retry`, body)
export const aiJobsCancelBatch = (batchId) => post(`/ai/jobs/${encodeURIComponent(batchId)}/cancel`, {})
export const aiJobsDelete = (batchId) => del(`/ai/jobs/${encodeURIComponent(batchId)}`)
export const aiJobsCancel = () => post('/ai/jobs/cancel', {})
/* 术语表 */
export const aiGlossary = () => get('/ai/glossary')
export const aiGlossarySave = (items) => put('/ai/glossary', { items })
/* 从库里的女优 / 系列生成术语候选（只返回建议，不落库） */
export const aiGlossarySuggest = (params = {}) => get('/ai/glossary/suggest', params)
export const aiSearchIntent = (query) => post('/ai/search-intent', { query })
export const aiLibraryQa = (question, history = []) => post('/ai/library-qa', { question, history })
/* 内置 agent：多步工具调用（查库字典 → 检索 → 换词重试 → 结论），返回 items/rows/steps */
export const aiAgent = (question) => post('/ai/agent', { question })
/* AI 助手待确认变更：模型只生成草稿，应用 / 撤销由这里的前端按钮触发 */
export const aiActionList = (params = {}) => get('/ai/actions', params)
export const aiActionGet = (id) => get(`/ai/actions/${id}`)
export const aiActionApply = (id, nonce, accept = null) =>
  post(`/ai/actions/${id}/apply`, accept ? { nonce, accept } : { nonce })
export const aiActionTestSamples = (id, limit = 20) =>
  post(`/ai/actions/${id}/test-samples`, { limit })
export const aiActionUndo = (id) => post(`/ai/actions/${id}/undo`)
export const aiActionCancel = (id) => post(`/ai/actions/${id}/cancel`)
export const aiWebsearchStatus = () => get('/ai/websearch/status')
export const aiWebsearchCheck = (query) => post('/ai/websearch/check', { query })

/**
 * 内置 agent 的流式版本：每完成一次工具调用回调一条 step，结论逐字回调 delta。
 *
 * 用 fetch + ReadableStream 而不是 EventSource——EventSource 只能 GET，发不了问题。
 * 返回 done 事件的载荷；onEvent 会收到所有事件（step / delta / answer / done）。
 */
export async function aiAgentStream(question, onEvent, movie = null, history = [], signal = null) {
  const res = await fetch(API + '/ai/agent/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ question, ...(movie ? { movie } : {}), history }),
    signal,
  })
  if (!res.ok) {
    let msg = `HTTP ${res.status}`
    try {
      const d = await res.json()
      if (d && d.detail) msg = d.detail
    } catch (e) { /* 非 JSON 错误体，保留状态码 */ }
    const err = new Error(msg)
    err.code = res.status === 401 ? 'NO_TOKEN' : 'HTTP'
    throw err
  }
  if (!res.body) throw new Error('当前浏览器不支持流式响应')

  const reader = res.body.getReader()
  const dec = new TextDecoder()
  let buf = ''
  let final = null
  let failure = ''

  const handle = (raw) => {
    let ev
    try { ev = JSON.parse(raw) } catch (e) { return }
    if (ev.type === 'done') final = ev
    else if (ev.type === 'error') failure = ev.message || 'AI 调用失败'
    if (onEvent) onEvent(ev)
  }

  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buf += dec.decode(value, { stream: true })
    let idx
    while ((idx = buf.indexOf('\n\n')) >= 0) {
      const chunk = buf.slice(0, idx)
      buf = buf.slice(idx + 2)
      for (const line of chunk.split('\n')) {
        if (line.startsWith('data:')) handle(line.slice(5).trim())
      }
    }
  }
  if (failure) throw new Error(failure)
  return final
}
/* 按结构化规格执行问库查询（快捷提问用）：不走模型，AI 关闭时也能用 */
export const aiLibraryRun = (body) => post('/ai/library-run', body)

/* ---------------- 配置 ---------------- */
export const getConfig = () => get('/config')
export const putConfig = (patch) => put('/config', patch)
export const setupDone = () => put('/config', { server: { setup_done: true } })
export const listProviders = () => get('/providers')
export const testScraper = (body) => post('/scraper/test', body)
export const parsePreview = (names) => post('/parse-preview', { names })
export const fsList = (path = '') => get('/fs/list', { path })

/* ---------------- 浏览器接入 / 在线来源 ---------------- */
export const ingestCapabilities = () => get('/ingest/capabilities')
export const ingestMatch = (params) => get('/ingest/match', params)
export const ingestLink = (body) => post('/ingest/link', body)
export const ingestEvent = (body) => post('/ingest/events', body)
export const movieSources = (id) => get(`/movies/${id}/sources`)
/* 元数据翻译：标题 / 简介译成目标语言（后端按源文本缓存，不改原文） */
export const metaTranslate = (id, body = {}) => post(`/movies/${id}/meta-translate`, body)
export const setPrimarySource = (id) => put(`/sources/${id}/primary`)
export const deleteSource = (id) => del(`/sources/${id}`)
export const addMovieSource = (id, body) => post(`/movies/${id}/sources`, body)
export const toggleSource = (id, available) => patch(`/sources/${id}`, { available })
export const checkSource = (id) => get(`/sources/${id}/check`)
export const refreshSource = (id, body = {}) => post(`/sources/${id}/refresh`, body)
/* 维护 → 文本导入：从论坛帖子 / Excel 粘贴区域批量提取番号建档 */
export const importText = (text, scrape = true) => post('/ingest/import/text', { text, scrape })
/* 文本导入「片名/番号 + 播放地址」：逐行入库并返回每行结果 */
export const importLinks = (text, scrape = true) => post('/ingest/import/links', { text, scrape })
export const reportSourceFailure = (movieId, reason = '') =>
  post('/ingest/source-failed', { movie_id: movieId, reason })
/* 维护 → 来源体检：全库来源列表与批量操作 */
export const listAllSources = (params = {}) => get('/sources', params)
export const batchSources = (action, ids) => post('/sources/batch', { action, ids })
/* 在线来源巡检：后台批量重新解析过期 / 失效的播放地址（长任务，轮询进度） */
export const patrolStart = () => post('/sources/patrol/start', {})
export const patrolState = () => get('/sources/patrol/state')
export const patrolCancel = () => post('/sources/patrol/cancel', {})
/* 清晰度 / 中文字幕探测：单条同步探测 + 全库后台批量（长任务，轮询进度） */
export const probeSource = (id) => post(`/sources/${id}/probe`, {})
export const probeStart = (body = {}) => post('/sources/probe/start', body)
export const probeState = () => get('/sources/probe/state')
export const probeCancel = () => post('/sources/probe/cancel', {})

/* ---------------- 订阅（女优 / 系列）新片提醒 ---------------- */
export const subTargets = () => get('/subscriptions/targets')
export const subLibraryOptions = (params = {}) => get('/subscriptions/library-options', params)
export const subTargetFromLibrary = (body) => post('/subscriptions/targets/from-library', body)
export const subTargetsFromLibraryBulk = (body = {}) => post('/subscriptions/targets/from-library/bulk', body)
export const subTargetCreate = (body) => post('/subscriptions/targets', body)
export const subTargetUpdate = (id, body) => patch(`/subscriptions/targets/${id}`, body)
export const subTargetDelete = (id) => del(`/subscriptions/targets/${id}`)
export const subFindings = (params = {}) => get('/subscriptions/findings', params)
export const subFindingActresses = (params = {}) => get('/subscriptions/findings/actresses', params)
// 封面走后端缓存（外站图片直链在浏览器里常被墙 / 防盗链）
// v：缓存版本（用探测时间）；size=large 取官方大图（拿不到后端自动退回缩略图）
export const subFindingCover = (id, v = '', size = '') => {
  const q = []
  if (size) q.push('size=' + encodeURIComponent(size))
  if (v) q.push('v=' + encodeURIComponent(v))
  return `${API}/subscriptions/findings/${id}/cover` + (q.length ? '?' + q.join('&') : '')
}
export const subRead = (id) => post(`/subscriptions/findings/${id}/read`, {})
export const subMarkUnread = (id) => post(`/subscriptions/findings/${id}/unread`, {})
export const subSeen = () => post('/subscriptions/seen', {})
export const subIgnore = (id) => post(`/subscriptions/findings/${id}/ignore`, {})
export const subRestore = (id) => post(`/subscriptions/findings/${id}/restore`, {})
export const subSave = (id) => post(`/subscriptions/findings/${id}/save`, {})
// 批量改状态：read / unread / ignore / restore / archive
export const subBulk = (ids, action) => post('/subscriptions/findings/bulk', { ids, action })
export const subResources = (id) => get(`/subscriptions/findings/${id}/resources`)
export const subRules = (targetId) => get('/subscriptions/rules', { target_id: targetId })
export const subRuleCreate = (body) => post('/subscriptions/rules', body)
export const subRuleUpdate = (id, body) => patch(`/subscriptions/rules/${id}`, body)
export const subRuleDelete = (id) => del(`/subscriptions/rules/${id}`)
export const subRulesPreview = (body) => post('/subscriptions/rules/preview', body)
export const subScanStart = (body = {}) => post('/subscriptions/scan', body)
export const subScanState = () => get('/subscriptions/scan/state')
// 自动扫描的定时状态：上次 / 下次时间、cron 是否合法
export const subSchedule = () => get('/subscriptions/schedule')
// 校验 cron 表达式并预览接下来几次触发时间
export const subSchedulePreview = (expr, count = 3) => get('/subscriptions/schedule/preview', { expr, count })
export const subScanCancel = () => post('/subscriptions/scan/cancel', {})
export const subProbeStart = (body = {}) => post('/subscriptions/probe', body)
export const subProbeState = () => get('/subscriptions/probe/state')
export const subProbeCancel = () => post('/subscriptions/probe/cancel', {})
// 单条立即重探（同步，秒级）：卡片上的「重新探测」
export const subProbeOne = (id) => post(`/subscriptions/findings/${id}/probe`, {})
export const subUnread = () => get('/subscriptions/unread-count')

/* ---------------- 全量备份 / 一键恢复 / 异地备份 ---------------- */
export const getBackup = () => get('/backup')
export const backupState = () => get('/backup/state')
export const backupStart = (body = {}) => post('/backup/start', body)
export const backupCancel = () => post('/backup/cancel', {})
export const backupDelete = (name) => del(`/backup/${encodeURIComponent(name)}`)
export const backupDownloadUrl = (name) => `${API}/backup/download/${encodeURIComponent(name)}`
export const backupInspect = (name) => post('/backup/inspect', { name })
export const backupRestore = (name, confirm_token, scope = 'all') =>
  post('/backup/restore', { name, confirm_token, scope })
export const backupImport = (file) => {
  const fd = new FormData()
  fd.append('file', file)
  return post('/backup/import', fd)
}
export const backupTestDest = (dest) => post('/backup/destinations/test', dest)
export const backupSchedulePreview = (expr, count = 3) =>
  get('/backup/schedule/preview', { expr, count })

/* ---------------- 容量视图 / 冷归档 ---------------- */
export const getCapacity = () => get('/capacity')
export const capacitySnapshot = () => post('/capacity/snapshot', {})
export const coldCandidates = (params = {}) => get('/cold/candidates', params)
export const coldPlan = (body) => post('/cold/plan', body)
export const coldRestorePlan = (body) => post('/cold/restore-plan', body)
export const coldStart = (plan_token) => post('/cold/start', { plan_token })
export const coldState = () => get('/cold/state')
export const coldCancel = () => post('/cold/cancel', {})
export const coldBatches = (limit = 30) => get('/cold/batches', { limit })
export const coldUndo = (batchId) => post(`/cold/undo/${batchId}`, {})
export const coldStatus = (force = false) => get('/cold/status', { force: force ? 1 : 0 })

/* 屏蔽 / 黑名单规则 */
export const blacklistList = () => get('/blacklist')
export const blacklistAdd = (body) => post('/blacklist', body)
export const blacklistUpdate = (id, body) => put(`/blacklist/${id}`, body)
export const blacklistDelete = (id) => del(`/blacklist/${id}`)

/* 影片级重复合并与撤销 */
export const mergeCandidates = () => get('/merge/candidates')
export const mergeMovie = (sourceId, body) => post(`/movies/${sourceId}/merge`, body)
export const mergeLogs = (limit = 30) => get('/merge/logs', { limit })
export const mergeUndo = (logId) => post(`/merge/undo/${logId}`, {})

/* JSON 全量导出 / 智能合并导入 */
export const dataExport = () => get('/data/export')
export const dataImport = (body) => post('/data/import', body)

/* ---------------- 全量哈希 / 坏片巡检 / 同内容副本整合 ---------------- */
export const getHashCheck = () => get('/hashcheck')
export const integrityState = () => get('/hashcheck/state')
export const integrityStart = (body = {}) => post('/hashcheck/start', body)
export const integrityRepair = (body = {}) => post('/hashcheck/repair', body)
export const integrityCancel = () => post('/hashcheck/cancel', {})
export const integrityIssues = (params = {}) => get('/hashcheck/issues', params)
export const integrityResolve = (issueId) => post(`/integrity/issues/${issueId}/resolve`, {})
export const integrityDuplicates = () => get('/hashcheck/duplicates')
export const integrityConsolidate = (body) => post('/hashcheck/consolidate', body)
export const integrityBatches = (limit = 30) => get('/hashcheck/batches', { limit })
export const integrityUndo = (batchId) => post(`/integrity/undo/${batchId}`, {})
export const integritySchedulePreview = (expr, count = 3) =>
  get('/hashcheck/schedule/preview', { expr, count })
