<script setup>
import { onMounted, onBeforeUnmount, watch, ref, computed } from 'vue'
import { state, applyTheme, applyDiscreet, toggleDiscreet } from './state.js'
import { getFacets, getConfig, getServerInfo, getSession, onNoToken, serverOffline, privacyState, checkUpdate } from './api.js'
import { toast, setSiteTitle } from './utils.js'
import { t } from './i18n/index.js'
import { useTasks } from './composables/useTasks.js'
import {
  activeTip, showTip, closeTip, basicOnly, setBasicOnly,
} from './composables/useGuide.js'

import TopNav from './components/TopNav.vue'
import MobileNav from './components/MobileNav.vue'
import ToastLayer from './components/ToastLayer.vue'
import ConfirmDialog from './components/ConfirmDialog.vue'
import DetailDrawer from './components/DetailDrawer.vue'
import AiWorkbench from './components/AiWorkbench.vue'
import TokenGate from './components/TokenGate.vue'
import PlaylistPlayer from './components/PlaylistPlayer.vue'
import MiniPlayBar from './components/MiniPlayBar.vue'
import PrivacyLock from './components/PrivacyLock.vue'

const tokenGate = ref(null)

/* 未设置快速解锁码时的提示：首次出现一次；若用户已经两次用访问令牌解锁，
   再提醒一次（更具体的理由），避免每次都被长令牌卡住却不知道能改。 */
const pinTip = ref(false)
const pinTipNag = ref(false)
const PIN_TIP_KEY = 'avm.pinTipDismissed'
const PIN_NAG_KEY = 'avm.pinTipNagged'

async function checkPinTip() {
  try {
    const st = await privacyState()
    if (!st || st.has_pin) { pinTip.value = false; return }
    const dismissed = localStorage.getItem(PIN_TIP_KEY) === '1'
    const nagged = localStorage.getItem(PIN_NAG_KEY) === '1'
    if (!dismissed) {
      pinTip.value = true
      pinTipNag.value = false
    } else if (Number(st.token_unlocks || 0) >= 2 && !nagged) {
      pinTip.value = true
      pinTipNag.value = true
    }
  } catch (e) { /* 未登录 / 离线：忽略 */ }
}
function dismissPinTip() {
  localStorage.setItem(pinTipNag.value ? PIN_NAG_KEY : PIN_TIP_KEY, '1')
  pinTip.value = false
}
function goPrivacySettings() {
  dismissPinTip()
  state.settingsTab = 'privacy'
  state.view = 'settings'
}

import HomeView from './views/HomeView.vue'
import GalleryView from './views/GalleryView.vue'
import ActressView from './views/ActressView.vue'
import ActressDetailView from './views/ActressDetailView.vue'
import CollectionsView from './views/CollectionsView.vue'
import RecentView from './views/RecentView.vue'
import RankingsView from './views/RankingsView.vue'
import MarkersView from './views/MarkersView.vue'
import SubscriptionsView from './views/SubscriptionsView.vue'
import SwipeView from './views/SwipeView.vue'
import StatsView from './views/StatsView.vue'
import MaintenanceView from './views/MaintenanceView.vue'
import SettingsView from './views/SettingsView.vue'
import AiCenterView from './views/AiCenterView.vue'
import YearReviewView from './views/YearReviewView.vue'
import DiscoverView from './views/DiscoverView.vue'
import OnboardingView from './views/OnboardingView.vue'
import GuidePanel from './components/GuidePanel.vue'

const VIEWS = {
  home: HomeView,
  gallery: GalleryView,
  actress: ActressView,
  actressDetail: ActressDetailView,
  collections: CollectionsView,
  recent: RecentView,
  rankings: RankingsView,
  markers: MarkersView,
  subscriptions: SubscriptionsView,
  swipe: SwipeView,
  stats: StatsView,
  maintenance: MaintenanceView,
  settings: SettingsView,
  ai: AiCenterView,
  yearReview: YearReviewView,
  discover: DiscoverView,
}

/* 推荐首页是全屏布局：视图内自带悬浮在海报之上的菜单，隐藏经典导航与 AI 悬浮球 */
const fullBleed = computed(() => state.view === 'discover')

const tasks = useTasks()

/* 场景化首次提示：只在用户第一次进到某个页面时出现一条，可关掉且不再出现。
 * 首启向导没做完、或「? 上手指南」正开着时不打扰。 */
const TIP_KEYS = { gallery: 'gallery', detail: 'detail', settings: 'settings' }
const TIP_I18N = {
  gallery: ['guide.tipGalleryTitle', 'guide.tipGalleryDesc'],
  detail: ['guide.tipDetailTitle', 'guide.tipDetailDesc'],
  settings: ['guide.tipSettingsTitle', 'guide.tipSettingsDesc'],
}
const tipInfo = computed(() => {
  const k = activeTip.value
  if (!k || !TIP_I18N[k]) return null
  return { key: k, title: t(TIP_I18N[k][0]), desc: t(TIP_I18N[k][1]) }
})
function toggleBasicOnly() { setBasicOnly(!basicOnly.value) }

/* 全局队列当前播放项（供迷你播放条显示） */
const currentQueueItem = computed(() => {
  const q = state.playQueue.queue || []
  return q[Math.min(state.playQueue.idx, q.length - 1)] || null
})

async function loadFacets() {
  try { state.facets = await getFacets() } catch (e) { /* 非致命 */ }
}

async function loadConfig() {
  try {
    state.config = await getConfig()
    // 首次启动引导：config.server.setup_done 未置真则弹出引导遮罩
    const done = !!(state.config && state.config.server && state.config.server.setup_done)
    state.onboarded = done
    applyTitleFromConfig()
  } catch (e) { /* 非致命 */ }
}

/* 浏览器标题 = 品牌名 + 自定义后缀（混淆用，见 docs/安全与隐私设计.md 的 L4） */
function applyTitleFromConfig() {
  setSiteTitle(state.config && state.config.privacy && state.config.privacy.site_subtitle)
}

/* 设置页改动隐私配置后：重新拉配置并刷新标题（遮挡层也监听同一事件） */
async function onPrivacyChanged() {
  await loadConfig()
}

/* 运行环境能力：容器 / NAS 下隐藏「用系统播放器」「在文件夹中显示」等无效入口 */
async function loadServerCaps() {
  try {
    const info = await getServerInfo()
    if (info && info.capabilities) state.capabilities = info.capabilities
  } catch (e) { /* 非致命 */ }
}

/* ---- 升级自动提醒 ----
 * 每 24h 静默检查一次（localStorage 节流，多标签页共用）；
 * 有新版本且未被该版本「下次再说」过 → 顶部横幅；离线 / 未配置更新源 → 完全静默。
 * 用户升级到该版本后 latest 变化，横幅自然恢复。 */
const updateInfo = ref(null)
const UPD_CHECK_KEY = 'avm.updateCheckAt'
const UPD_SKIP_KEY = 'avm.updateDismissed'

async function checkForUpdate() {
  try {
    const last = Number(localStorage.getItem(UPD_CHECK_KEY) || 0)
    if (Date.now() - last < 24 * 3600 * 1000) return
    localStorage.setItem(UPD_CHECK_KEY, String(Date.now()))
    const r = await checkUpdate('stable')
    if (r && r.update_available && r.latest
        && r.latest !== (localStorage.getItem(UPD_SKIP_KEY) || '')) {
      updateInfo.value = r
    }
  } catch (e) { /* 离线 / 限流：静默，不打扰 */ }
}

function dismissUpdate() {
  if (updateInfo.value) localStorage.setItem(UPD_SKIP_KEY, updateInfo.value.latest)
  updateInfo.value = null
}

function openRelease() {
  const url = updateInfo.value && updateInfo.value.download_url
  if (url) window.open(url, '_blank', 'noopener')
}

function onGlobalRefresh() {
  loadFacets()
  window.dispatchEvent(new CustomEvent('avm-reload-view'))
}

/* 切换视图时回到顶部，并按需给一条场景化的首次提示 */
watch(() => state.view, (v) => {
  const el = document.querySelector('.view-body')
  if (el) el.scrollTop = 0
  activeTip.value = ''
  const k = TIP_KEYS[v]
  if (k && state.onboarded && !state.guideOpen) showTip(k)
})

/* 后端离线 / 恢复提示 */
watch(serverOffline, (off, was) => {
  if (off && !was) toast(t('guide.serverOfflineToast'), 'err', 4000)
  else if (!off && was) toast(t('guide.serverReconnected'), 'ok', 2500)
})

/* 主动确认登录状态：未登录时直接弹登录框，避免首屏一堆 401 请求之后才提示 */
async function checkSession() {
  try {
    const s = await getSession()
    if (s && !s.authenticated && tokenGate.value) tokenGate.value.open()
  } catch (e) { /* 后端离线等场景忽略，后续请求 401 会兜底 */ }
}

onMounted(async () => {
  applyTheme()
  applyDiscreet()
  onNoToken(() => tokenGate.value && tokenGate.value.open())
  await Promise.all([loadFacets(), loadConfig(), loadServerCaps()])
  checkSession()
  checkPinTip()
  if (state.onboarded) checkForUpdate()   // 引导没做完的库还谈不上升级
  tasks.start()
  window.addEventListener('avm-refresh', onGlobalRefresh)
  window.addEventListener('avm-privacy-changed', onPrivacyChanged)
  window.addEventListener('keydown', onGlobalKeydown)
})

onBeforeUnmount(() => {
  tasks.stop()
  window.removeEventListener('avm-refresh', onGlobalRefresh)
  window.removeEventListener('avm-privacy-changed', onPrivacyChanged)
  window.removeEventListener('keydown', onGlobalKeydown)
})

/* 全局快捷键：Ctrl+Shift+B 切换防窥模式（输入框内也生效，便于随手遮挡） */
function onGlobalKeydown(e) {
  if ((e.ctrlKey || e.metaKey) && e.shiftKey && !e.altKey && String(e.key || '').toLowerCase() === 'b') {
    e.preventDefault()
    const on = toggleDiscreet()
    toast(t(on ? 'nav.discreetOnToast' : 'nav.discreetOffToast'), 'ok', 1800)
  }
}

/* 让子视图能触发分面刷新 */
function onFilterChange() { /* 由各视图自行响应 state 变化 */ }
</script>

<template>
  <div class="app">
    <!-- 后端离线常驻横幅：服务未启动 / 连接被拒时显示，恢复后自动消失 -->
    <div v-if="serverOffline" class="offline-banner" role="alert">
      <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3L2 21h20L12 3zM12 9v5M12 17.5v.5"/></svg> {{ $t('guide.serverOffline') }}
    </div>
    <TopNav v-if="!fullBleed" />
    <MobileNav v-if="!fullBleed" />

    <!-- 未设置快速解锁码：提醒一次（被长令牌卡过两次再提醒一次） -->
    <div v-if="pinTip" class="pin-tip">
      <span class="pin-tip-ic"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 10V7a6 6 0 0 1 12 0v3M5 10h14a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1z"/></svg></span>
      <div class="pin-tip-body">
        <b>{{ $t('privacy.tipTitle') }}</b>
        <span>{{ pinTipNag ? $t('privacy.tipNag') : $t('privacy.tipDesc') }}</span>
      </div>
      <button class="btn tiny primary" @click="goPrivacySettings">{{ $t('privacy.tipGo') }}</button>
      <button class="btn tiny ghost" @click="dismissPinTip">{{ $t('common.close') }}</button>
    </div>

    <!-- 发现新版本：每 24h 静默检查一次，「下次再说」按版本号记忆 -->
    <div v-if="updateInfo" class="pin-tip upd-tip" role="status">
      <span class="pin-tip-ic"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M6 11l6-6 6 6"/></svg></span>
      <div class="pin-tip-body">
        <b>{{ $t('update.newVersion', { v: updateInfo.latest }) }}</b>
        <span>{{ $t('update.current', { v: updateInfo.current }) }}</span>
      </div>
      <button class="btn tiny primary" @click="openRelease">{{ $t('update.openRelease') }}</button>
      <button class="btn tiny ghost" @click="dismissUpdate">{{ $t('update.later') }}</button>
    </div>

    <!-- 场景化首次提示：每页最多一条，关掉后不再出现；设置页还能一键切到基础模式 -->
    <div v-if="tipInfo" class="pin-tip guide-tip" role="status">
      <span class="pin-tip-ic">?</span>
      <div class="pin-tip-body">
        <b>{{ tipInfo.title }}</b>
        <span>{{ tipInfo.desc }}</span>
      </div>
      <button v-if="tipInfo.key === 'settings'" class="btn tiny" @click="toggleBasicOnly">
        {{ basicOnly ? $t('guide.tipAll') : $t('guide.tipBasicOnly') }}
      </button>
      <button class="btn tiny primary" @click="closeTip(tipInfo.key)">{{ $t('guide.tipClose') }}</button>
    </div>

    <div class="app-main">
      <component :is="VIEWS[state.view] || VIEWS.home" />
    </div>

    <DetailDrawer />
    <!-- AI 助手浮窗：全局单例，任意页面都能弹出，层级高于抽屉与播放层 -->
    <AiWorkbench v-if="!fullBleed" />
    <ToastLayer />
    <ConfirmDialog />
    <TokenGate ref="tokenGate" />
    <PrivacyLock />

    <!-- 全局播放队列：全屏播放器（打开时）+ 迷你播放条（关闭但队列存在时） -->
    <PlaylistPlayer v-if="state.playQueue.open" />
    <MiniPlayBar
      v-if="!state.playQueue.open && state.playQueue.queue.length && currentQueueItem"
      :item="currentQueueItem"
    />

    <GuidePanel v-if="state.guideOpen" />
    <OnboardingView v-if="state.config && !state.onboarded" />
  </div>
</template>

<style scoped>
/* 后端离线常驻横幅：覆盖在顶部导航之上，恢复后由 v-if 自动移除 */
.offline-banner {
  position: fixed; top: 0; left: 0; right: 0; z-index: 900;
  background: #e5484d; color: #fff;
  text-align: center; padding: 9px 14px;
  font-size: 13px; font-weight: 600; line-height: 1.4;
  box-shadow: 0 2px 12px rgba(0,0,0,.35);
  animation: offbar-in .2s ease;
}
@keyframes offbar-in { from { transform: translateY(-100%); } to { transform: translateY(0); } }

/* 解锁码提示条：横向卡片，窄屏自动换行 */
.pin-tip {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  margin: 10px auto 0; padding: 10px 14px;
  width: min(1100px, calc(100% - 24px));
  background: var(--c-primary-soft);
  border: 1px solid var(--c-primary);
  border-radius: var(--r-md);
  font-size: var(--fs-sm);
}
.pin-tip-ic { font-size: 18px; }
.pin-tip-body { flex: 1; min-width: 200px; display: flex; flex-direction: column; gap: 2px; }
.pin-tip-body b { color: var(--c-text); }
.pin-tip-body span { color: var(--c-text-2); }
</style>
