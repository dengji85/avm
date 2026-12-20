<template>
  <div>
          <div class="aic-bar">
            <span class="hint">{{ $t('aiCenter.extHint') }}</span>
            <span class="hint">· {{ $t('aiCenter.extPackagesHint') }}</span>
            <div class="aic-bar-ops">
              <button class="btn tiny ghost" :disabled="ext.loading" @click="loadExt">
                {{ $t('aiCenter.extRecheck') }}
              </button>
              <button class="btn tiny ghost" :disabled="upd.loading" @click="checkUpdates(true)">
                {{ upd.loading ? $t('aiCenter.extCheckingUpdates') : $t('aiCenter.extCheckUpdates') }}
              </button>
              <button class="btn tiny ghost" :disabled="task.running" @click="startImport('bundle')">
                {{ $t('aiCenter.extBundleBtn') }}
              </button>
            </div>
          </div>
          <p v-if="upd.checked && !upd.ok" class="hint ext-upd-err">
            {{ $t('aiCenter.extUpdatesFailed', { msg: upd.error }) }}
          </p>
          <p v-else-if="upd.ok && ext.components.length && !missingBundle.length && !updatableIds.length"
             class="hint ext-upd-ok">
            {{ $t('aiCenter.extAllLatest', { date: upd.date || '-' }) }}
          </p>

          <!-- 新用户：一键装齐全部组件（整合包不含语音模型，模型单独安装） -->
          <div v-if="upd.ok && missingBundle.length" class="aic-card ext-quick">
            <div class="aic-card-head">
              <strong>{{ $t('aiCenter.extQuickTitle') }}</strong>
              <span v-if="upd.bundle.size" class="hint">≈ {{ fmtSize(upd.bundle.size) }}</span>
            </div>
            <p class="hint">{{ $t('aiCenter.extQuickDesc', { size: upd.bundle.size ? fmtSize(upd.bundle.size) : '~224 MB' }) }}</p>
            <p class="hint">{{ $t('aiCenter.extQuickModelNote') }}</p>
            <div class="aic-bar-ops ext-ops">
              <button class="btn tiny primary" :disabled="task.running" @click="installAll">
                {{ $t('aiCenter.extInstallAll', { n: missingBundle.length }) }}
              </button>
              <button class="btn tiny ghost" :disabled="task.running" @click="startImport('bundle')">
                {{ $t('aiCenter.extBundleBtn') }}
              </button>
            </div>
          </div>

          <!-- 老用户升级：只更新有变化的组件 -->
          <div v-else-if="upd.ok && updatableIds.length" class="aic-card ext-quick">
            <div class="aic-card-head">
              <strong>{{ $t('aiCenter.extUpdateTitle', { n: updatableIds.length }) }}</strong>
              <span v-if="updateBytes" class="hint">≈ {{ fmtSize(updateBytes) }}</span>
            </div>
            <p class="hint">{{ $t('aiCenter.extUpdateDesc', { list: updatableNames }) }}</p>
            <div class="aic-bar-ops ext-ops">
              <button class="btn tiny primary" :disabled="task.running" @click="updateAll">
                {{ $t('aiCenter.extUpdateAll', { n: updatableIds.length }) }}
              </button>
            </div>
          </div>

          <!-- 批量任务（一键装齐 / 全部更新）进度：不挂在某张组件卡上 -->
          <div v-if="isBulkTask" class="aic-card ext-bulk">
            <div class="aic-card-head">
              <strong>{{ bulkTaskTitle }}</strong>
              <span class="spacer"></span>
              <button class="btn tiny ghost" @click="cancelExt">{{ $t('aiCenter.extCancel') }}</button>
            </div>
            <div class="ext-progress">
              <div class="ext-bar">
                <div class="ext-bar-in" :style="{ width: taskPercent + '%' }"
                     :class="{ indet: !task.total }"></div>
              </div>
              <span class="hint">
                {{ task.message }}<template v-if="task.total">
                  · {{ fmtSize(task.downloaded) }} / {{ fmtSize(task.total) }}</template>
              </span>
            </div>
            <div v-if="task.log && task.log.length" class="ext-log">
              <div v-for="(l, i) in task.log" :key="i">{{ l }}</div>
            </div>
          </div>

          <template v-for="g in groups" :key="g.key">
            <div class="ext-group-head">{{ $t('aiCenter.extGroup.' + g.key) }}</div>
            <p v-if="g.key === 'speech'" class="hint ext-group-hint">{{ $t('aiCenter.extSpeechHint') }}</p>
            <div v-for="c in g.items" :key="c.id" class="aic-card"
                 :class="{ 'aic-hl': state.extHighlight === c.id }">
            <div class="aic-card-head">
              <strong>{{ $t('aiCenter.extName.' + c.id) }}</strong>
              <span class="aic-badge" :class="c.state">{{ extStateText(c) }}</span>
              <span v-if="isOutdated(c.id)" class="aic-badge update">{{ $t('aiCenter.extState.update') }}</span>
              <span v-if="c.version" class="hint">{{ c.version }}<template v-if="isOutdated(c.id) && remoteVer(c.id)"> → {{ remoteVer(c.id) }}</template></span>
              <span class="spacer"></span>
              <span v-if="c.size" class="hint">{{ fmtSize(c.size) }}</span>
            </div>
            <p class="hint">{{ $t('aiCenter.extDesc.' + c.id) }}</p>
            <p v-if="c.path && c.state === 'ready'" class="hint ext-path">{{ c.path }}</p>

            <!-- MetaTube：服务配置与启停（安装/卸载走通用按钮） -->
            <div v-if="c.id === 'metatube'" class="ext-mt">
              <div class="field-row checkbox">
                <label>{{ $t('aiCenter.mtEnable') }}</label>
                <label class="toggle">
                  <input type="checkbox" v-model="mt.enabled" /><span class="track"></span>
                </label>
              </div>
              <div class="field-row">
                <label>{{ $t('aiCenter.mtMode') }}</label>
                <select v-model="mt.mode" class="aic-sel-sm" style="width: 200px">
                  <option value="external">{{ $t('aiCenter.mtModeExternal') }}</option>
                  <option value="managed">{{ $t('aiCenter.mtModeManaged') }}</option>
                </select>
              </div>
              <div class="field">
                <label>{{ $t('aiCenter.mtUrl') }}</label>
                <input v-model="mt.base_url" placeholder="http://127.0.0.1:18080" />
              </div>
              <div class="field">
                <label>{{ $t('aiCenter.mtToken') }}</label>
                <input v-model="mt.token" type="password" autocomplete="new-password"
                       :placeholder="c.token_set ? $t('aiCenter.mtTokenSet') : $t('aiCenter.mtTokenPh')" />
              </div>
              <p v-if="c.error" class="hint">{{ c.error }}</p>
              <div class="aic-bar-ops">
                <button class="btn tiny primary" :disabled="mtBusy" @click="saveMt">
                  {{ $t('common.save') }}
                </button>
                <button class="btn tiny" :disabled="mtBusy" @click="doMtTest">
                  {{ $t('settings.testBtn') }}
                </button>
                <button v-if="!c.running && c.installed" class="btn tiny"
                        :disabled="mtBusy" @click="doMtStart">
                  {{ $t('aiCenter.mtStart') }}
                </button>
                <button v-if="c.running" class="btn tiny ghost" @click="doMtStop">
                  {{ $t('aiCenter.mtStop') }}
                </button>
                <span v-if="mtMsg" class="hint">{{ mtMsg }}</span>
              </div>
            </div>

            <div v-if="c.id === 'ffmpeg'" class="field">
              <label>{{ $t('settings.ffmpegPath') }}</label>
              <input v-model="ffPath" :placeholder="$t('aiCenter.extFfmpegPh')" />
              <span class="hint">{{ $t('aiCenter.extFfmpegHint') }}</span>
              <button class="btn tiny" :disabled="ffPath === (extFf.custom || '')" @click="saveFfPath">
                {{ $t('common.save') }}
              </button>
            </div>
            <div v-if="task.running && task.cid === c.id" class="ext-progress">
              <div class="ext-bar">
                <div class="ext-bar-in" :style="{ width: taskPercent + '%' }"
                     :class="{ indet: !task.total }"></div>
              </div>
              <span class="hint">
                {{ task.message }}<template v-if="task.total">
                  · {{ fmtSize(task.downloaded) }} / {{ fmtSize(task.total) }}</template>
              </span>
              <button class="btn tiny ghost" @click="cancelExt">{{ $t('aiCenter.extCancel') }}</button>
              <div v-if="task.log && task.log.length" class="ext-log">
                <div v-for="(l, i) in task.log" :key="i">{{ l }}</div>
              </div>
            </div>
            <div v-else class="aic-bar-ops ext-ops">
              <button v-if="c.state !== 'ready' && !c.manual_only" class="btn tiny" @click="installExt(c.id)">
                {{ $t('aiCenter.extInstall') }}
              </button>
              <button v-if="c.state === 'ready' && isOutdated(c.id)" class="btn tiny" @click="installExt(c.id)">
                {{ $t('aiCenter.extUpdate') }}
              </button>
              <span v-if="c.state !== 'ready' && c.manual_only" class="hint">{{ $t('aiCenter.extManualOnly') }}</span>
              <button class="btn tiny ghost" @click="startImport(c.id)">
                {{ $t('aiCenter.extImport') }}
              </button>
              <button v-if="c.state === 'ready' && c.source === 'ext'" class="btn tiny ghost"
                      @click="uninstallExt(c.id)">
                {{ $t('aiCenter.extUninstall') }}
              </button>
              <span v-if="c.state === 'ready' && c.source && c.source !== 'ext'" class="hint">
                {{ $t('aiCenter.extSource.' + c.source) }}
              </span>
              <!-- 自检：真实验证能不能用，出问题时直接告诉你缺什么 / 从哪加载 -->
              <span class="spacer"></span>
              <button class="btn tiny ghost" :disabled="test.busy" @click="runTest(c.id)">
                {{ test.busy && test.cid === c.id ? $t('aiCenter.extTestRun') : $t('aiCenter.extSelftest') }}
              </button>
            </div>
            <div v-if="test.cid === c.id && test.result" class="ext-test" :class="test.result.ok ? 'ok' : 'bad'">
              <div v-for="(chk, i) in test.result.checks" :key="i" class="ext-test-row">
                <span class="ext-test-mark">{{ chk.ok ? '✓' : '✗' }}</span>
                <b>{{ chk.name }}</b>
                <span class="ext-test-detail">{{ chk.detail }}</span>
              </div>
            </div>
          </div>
          </template>
          <div v-if="imp.cid" class="aic-card">
            <div class="aic-card-head">
              <strong>{{ $t('aiCenter.extImportTitle', { name: $t('aiCenter.extName.' + imp.cid) }) }}</strong>
            </div>
            <p class="hint">{{ $t('aiCenter.extImportSteps', { dir: imp.defaultDir || 'data/ext/packages' }) }}</p>
            <div class="aic-bar-ops" style="margin-bottom:6px">
              <select v-model="imp.dir" class="ext-import-input" :disabled="imp.busy"
                      @change="onPickPackage">
                <option value="">{{ $t('aiCenter.extImportPickLocal') }}</option>
                <option v-for="f in imp.packages" :key="f.path" :value="f.path">
                  {{ f.name }}（{{ fmtSize(f.size) }}）
                </option>
              </select>
              <span class="hint">
                {{ imp.sameHost ? $t('aiCenter.extImportSameHost') : $t('aiCenter.extImportRemoteDir') }}
              </span>
            </div>
            <div v-if="!imp.packages.length" class="hint">
              {{ $t('aiCenter.extImportEmpty', { dir: imp.defaultDir || 'data/ext/packages' }) }}
              <button class="btn tiny ghost" :disabled="imp.busy" @click="refreshPackages">
                {{ $t('aiCenter.extImportRefresh') }}
              </button>
            </div>
            <div class="aic-bar-ops">
              <button class="btn tiny" :disabled="imp.busy || (!imp.file && !imp.dir)" @click="doImport">
                {{ imp.busy ? $t('aiCenter.extImportBusy') : $t('aiCenter.extImportGo') }}
              </button>
              <button class="btn tiny ghost" :disabled="imp.busy" @click="imp.cid = ''">{{ $t('common.cancel') }}</button>
            </div>
            <div v-if="imp.busy && imp.progress > 0" class="ext-progress" style="margin-top:6px">
              <div class="ext-bar"><div class="ext-bar-in" :style="{ width: imp.progress + '%' }"></div></div>
              <span class="hint">{{ $t('aiCenter.extImportUploading') }} {{ imp.progress }}%</span>
            </div>
            <details style="margin-top:8px">
              <summary style="cursor:pointer;opacity:.7;font-size:12px">{{ $t('aiCenter.extImportAdvanced') }}</summary>
              <p class="hint" style="margin:8px 0 4px">{{ $t('aiCenter.extImportCustomDir') }}</p>
              <div class="aic-bar-ops">
                <input v-model="imp.customDir" class="ext-import-input"
                       :placeholder="$t('aiCenter.extImportCustomDirPh')" />
                <button class="btn tiny ghost" :disabled="imp.busy" @click="refreshPackages">
                  {{ $t('aiCenter.extImportRefresh') }}
                </button>
              </div>
              <p class="hint" style="margin:8px 0 4px">{{ $t('aiCenter.extImportUploadAdv') }}</p>
              <div class="aic-bar-ops">
                <input type="file" accept=".zip,.tar.gz,.tgz,.tar" @change="onPickFile"
                       :disabled="imp.busy" />
                <span class="hint">{{ $t('aiCenter.extImportNasHint') }}</span>
              </div>
              <div v-if="imp.fileName" class="hint">{{ $t('aiCenter.extImportPicked') }}：{{ imp.fileName }}</div>
              <p class="hint" style="margin:8px 0 4px">{{ $t('aiCenter.extImportServerPath') }}</p>
              <div class="aic-bar-ops">
                <input v-model="imp.dir" class="ext-import-input"
                       :placeholder="$t('aiCenter.extImportPh')" />
              </div>
            </details>
          </div>

          <!-- 语音识别的使用配置：组件安装与参数设置合并成一页 -->
          <div class="aic-card">
            <div class="aic-card-head">
              <strong>{{ $t('aiCenter.extAsrTitle') }}</strong>
              <span class="hint">{{ $t('aiCenter.extAsrHint') }}</span>
            </div>
            <div class="field-row">
              <label>{{ $t('settings.asrSize') }}</label>
              <select v-model="speech.model" class="aic-sel-sm">
                <option value="small">small</option>
                <option value="medium">medium</option>
              </select>
              <label>{{ $t('settings.asrLang') }}</label>
              <select v-model="speech.language" class="aic-sel-sm">
                <option value="ja">日本語</option>
                <option value="zh">中文</option>
                <option value="en">English</option>
                <option value="auto">{{ $t('settings.asrAuto') }}</option>
              </select>
              <label>{{ $t('aiCenter.asrQuality') }}</label>
              <select v-model="speech.quality" class="aic-sel-sm">
                <option value="accurate">{{ $t('aiCenter.asrQualityAccurate') }}</option>
                <option value="fast">{{ $t('aiCenter.asrQualityFast') }}</option>
              </select>
              <span class="hint">{{ $t('aiCenter.asrQualityTip') }}</span>
            </div>
            <div class="field">
              <label>{{ $t('settings.asrTmp') }}</label>
              <input v-model="speech.tmp_dir" :placeholder="$t('settings.asrTmpPh')" />
            </div>
            <!-- 自定义路径平铺（原先藏在「高级」折叠里，用户找不到）：依赖 / 模型都可指定任意盘位置 -->
            <div class="field">
              <label>{{ $t('settings.asrLibs') }}</label>
              <input v-model="speech.libs_dir" :placeholder="$t('aiCenter.extAsrLibsPh')" />
            </div>
            <div class="field">
              <label>{{ $t('settings.asrModelDir') }}</label>
              <input v-model="speech.model_dir" :placeholder="$t('aiCenter.extAsrModelPh')" />
            </div>
            <button class="btn tiny" :disabled="speechSaving" @click="saveSpeech">
              {{ $t('common.save') }}
            </button>
          </div>

          <!-- 使用教程与常见问题：排查不求人 -->
          <details class="ext-help">
            <summary><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4h7a3 3 0 0 1 3 3v13a3 3 0 0 0-3-3H4zM20 4h-3a3 3 0 0 0-3 3v13a3 3 0 0 1 3-3h3z"/></svg> {{ $t('aiCenter.extHelpTitle') }}</summary>
            <div class="ext-help-body">
              <p><b>{{ $t('aiCenter.extHelpInstallT') }}</b>{{ $t('aiCenter.extHelpInstall') }}</p>
              <p><b>{{ $t('aiCenter.extHelpFfmpegT') }}</b>{{ $t('aiCenter.extHelpFfmpeg') }}</p>
              <p><b>{{ $t('aiCenter.extHelpModelT') }}</b>{{ $t('aiCenter.extHelpModel') }}</p>
              <p><b>{{ $t('aiCenter.extHelpStrmT') }}</b>{{ $t('aiCenter.extHelpStrm') }}</p>
              <p><b>{{ $t('aiCenter.extHelpOfflineT') }}</b>{{ $t('aiCenter.extHelpOffline') }}</p>
            </div>
          </details>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'

import { state } from '../state.js'

import {
  extCancel, extImport, extBundleImport, extInstall, extSelftest, extStatus, extTask, extUninstall, getConfig, putConfig,
  extUpload, extBundleUpload, extUploadWithProgress, extPackages,
  extUpdates, extInstallAll, extUpdateAll,
  mtStart, mtStop, mtTest,
} from '../api.js'
import { t } from '../i18n/index.js'
import { confirmDialog, toast } from '../utils.js'

const ext = reactive({ components: [], ext_dir: '', container: false, pip: false, loading: false })
/* 远端组件清单（bundle-latest.json）：各组件最新版本 / 是否有更新 / 整合包大小 */
const upd = reactive({
  loading: false, checked: false, ok: false, error: '', date: '',
  bundle: { file: '', size: 0 }, components: {}, updatable: [],
})
const ffPath = ref('')
const extFf = computed(() => ext.components.find((c) => c.id === 'ffmpeg') || {})
const task = reactive({
  running: false, cid: '', state: '', percent: 0, message: '',
  downloaded: 0, total: 0, speed: 0, log: [],
})
const imp = reactive({ cid: '', dir: '', file: null, fileName: '', busy: false, progress: 0,
  packages: [], sameHost: false, defaultDir: '', customDir: '' })
let extTimer = null

/* ---------- 组件分组：新增组件只要在组件对象上带 group 字段就会归组 ---------- */
const GROUP_ORDER = ['basic', 'speech', 'scraper']
const groups = computed(() => GROUP_ORDER
  .map((key) => ({ key, items: ext.components.filter((c) => (c.group || 'basic') === key) }))
  .filter((g) => g.items.length))

/* ---------- 一键装齐 / 增量更新：按远端清单判断缺什么、哪些有更新 ---------- */
const BUNDLE_IDS = ['ffmpeg', 'asr-libs', 'facedet', 'metatube']   // 整合包内含的组件（不含语音模型）
const missingBundle = computed(() => {
  if (!ext.components.length) return []
  return BUNDLE_IDS.filter((id) => {
    const c = ext.components.find((x) => x.id === id)
    return c && c.state !== 'ready'
  })
})
const updatableIds = computed(() => upd.updatable || [])
const updateBytes = computed(() => updatableIds.value
  .reduce((n, id) => n + Number((upd.components[id] || {}).size || 0), 0))
const updatableNames = computed(() => updatableIds.value
  .map((id) => t('aiCenter.extName.' + id)).join(', '))
const isBulkTask = computed(() => task.running && !ext.components.some((c) => c.id === task.cid))
const bulkTaskTitle = computed(() => (task.cid === 'update'
  ? t('aiCenter.extTaskUpdate') : t('aiCenter.extTaskBundle')))
function isOutdated(cid) {
  return !!(upd.components[cid] && upd.components[cid].outdated)
}
function remoteVer(cid) {
  return (upd.components[cid] && upd.components[cid].version) || ''
}

async function checkUpdates(force = false) {
  if (upd.loading) return
  upd.loading = true
  try {
    const r = await extUpdates(force)
    upd.checked = true
    upd.ok = !!r.ok
    upd.error = r.error || ''
    upd.date = r.date || ''
    upd.bundle = r.bundle || { file: '', size: 0 }
    upd.components = r.components || {}
    upd.updatable = r.updatable || []
  } catch (e) {
    upd.checked = true
    upd.ok = false
    upd.error = (e && e.message) || ''
    upd.components = {}
    upd.updatable = []
  } finally {
    upd.loading = false
  }
}

async function installAll() {
  try {
    await extInstallAll()
    startExtPoll()
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  }
}

async function updateAll() {
  try {
    await extUpdateAll()
    startExtPoll()
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  }
}

/* ---------- MetaTube 服务配置（安装/卸载走上面的通用按钮） ---------- */
const mt = reactive({
  enabled: false, mode: 'external',
  base_url: 'http://127.0.0.1:18080', token: '',
})
const mtBusy = ref(false)
const mtMsg = ref('')

function fmtSize(n) {
  const v = Number(n) || 0
  if (v >= 1073741824) return (v / 1073741824).toFixed(1) + ' GB'
  if (v >= 1048576) return (v / 1048576).toFixed(0) + ' MB'
  if (v >= 1024) return (v / 1024).toFixed(0) + ' KB'
  return v + ' B'
}

function extStateText(c) {
  if (task.running && task.cid === c.id) return t('aiCenter.extState.installing')
  if (c.id === 'metatube') {
    if (c.running) return t('aiCenter.mtStateRunning')
    if (c.reachable) return t('aiCenter.mtStateReachable')
    if (c.installed) return t('aiCenter.mtStateStopped')
    return t('aiCenter.extState.missing')
  }
  if (c.state === 'ready') return t('aiCenter.extState.ready')
  return t('aiCenter.extState.missing')
}

const taskPercent = computed(() => {
  if (!task.total) return task.percent || 0
  return Math.min(100, Math.round((task.downloaded * 100) / task.total))
})

function syncTask(ts) {
  const running = !!(ts && ts.running)
  if (running) {
    Object.assign(task, {
      running: true, cid: ts.cid, state: ts.state, percent: ts.percent || 0,
      message: ts.message || '', downloaded: ts.downloaded || 0, total: ts.total || 0,
      speed: ts.speed || 0, log: ts.log || [],
    })
  } else if (task.running) {
    task.running = false
    loadExt()
    checkUpdates(false)
    if (ts && ts.state === 'done') toast(t('aiCenter.extDone', { msg: ts.message || '' }), 'ok', 5000)
    else if (ts && ts.state === 'failed') toast(t('aiCenter.extFailed', { msg: ts.message || '' }), 'err', 6000)
  }
  // 非运行状态（done/failed/cancelled 的历史残留）不弹打扰提示：组件状态以 status 为准
}

/* ---------- 组件自检：真实验证可用性，结果就地展示 ---------- */
const test = reactive({ cid: '', busy: false, result: null })
async function runTest(cid) {
  if (test.busy) return
  test.cid = cid
  test.busy = true
  test.result = null
  try {
    test.result = await extSelftest(cid)
  } catch (e) {
    test.result = { ok: false, checks: [{ name: t('aiCenter.extSelftest'), ok: false, detail: e.message }] }
  } finally {
    test.busy = false
  }
}

async function loadExt() {
  ext.loading = true
  try {
    const r = await extStatus()
    ext.components = r.components || []
    ext.ext_dir = r.ext_dir || ''
    ext.container = !!r.container
    ext.pip = !!r.pip_available
    const ff = ext.components.find((c) => c.id === 'ffmpeg')
    if (ff) ffPath.value = ff.custom || ''
    const mtc = ext.components.find((c) => c.id === 'metatube')
    if (mtc) {
      Object.assign(mt, {
        enabled: !!mtc.enabled,
        mode: mtc.mode || 'external',
        base_url: mtc.base_url || 'http://127.0.0.1:18080',
        token: '',
      })
    }
    syncTask(r.task)
    if (r.task && r.task.running) startExtPoll()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    ext.loading = false
  }
}

function startExtPoll() {
  if (extTimer) return
  extTimer = setInterval(async () => {
    try {
      const ts = await extTask()
      syncTask(ts)
      if (!(ts && ts.running)) stopExtPoll()
    } catch (e) { /* 轮询失败不打扰，下轮再试 */ }
  }, 1500)
}

function stopExtPoll() {
  if (extTimer) { clearInterval(extTimer); extTimer = null }
}

async function installExt(cid) {
  try {
    await extInstall(cid, 'auto')
    startExtPoll()
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  }
}

async function cancelExt() {
  try { await extCancel() } catch (e) { toast(e.message, 'err') }
}

async function loadPackages(dir = '') {
  try {
    const r = await extPackages(dir)
    imp.sameHost = !!r.same_host
    imp.defaultDir = r.default_dir || ''
    imp.packages = (r.groups || []).flatMap(g => g.files.map(f => ({ ...f, group: g.dir })))
  } catch (e) { /* 列表不可用时静默退化为上传 / 路径 */ }
}

async function startImport(cid) {
  imp.cid = cid
  imp.dir = ''
  imp.file = null
  imp.fileName = ''
  imp.busy = false
  imp.progress = 0
  imp.packages = []
  imp.sameHost = false
  imp.defaultDir = ''
  imp.customDir = ''
  await loadPackages()
}

function refreshPackages() {
  loadPackages(imp.customDir.trim())
}

function onPickFile(e) {
  imp.file = (e.target.files && e.target.files[0]) || null
  imp.fileName = imp.file ? imp.file.name : ''
  if (imp.file) imp.dir = ''   // 上传优先，清掉服务端路径避免混淆
}

function onPickPackage() {
  imp.file = null              // 选了服务端已有包 → 零上传
  imp.fileName = ''
}

async function doImport() {
  if (imp.busy) return
  imp.busy = true
  try {
    // 优先走「选择文件」：浏览器直传，服务器与浏览器不在同一台机器（NAS / Docker）也能用
    if (imp.file) {
      const fd = new FormData()
      fd.append('file', imp.file)
      imp.progress = 0
      const path = imp.cid === 'bundle' ? '/ext/bundle/upload' : `/ext/${imp.cid}/upload`
      await extUploadWithProgress(path, fd, (p) => { imp.progress = p })
      if (imp.cid === 'bundle') {
        imp.cid = ''
        startExtPoll()
        await loadExt()
        return
      }
      toast(t('aiCenter.extImported'), 'ok')
      imp.cid = ''
      await loadExt()
      return
    }
    if (!imp.dir) return
    if (imp.cid === 'bundle') {
      // 整合包导入是后台任务（解压 + 逐组件搬运，可能一两分钟），走进度轮询
      await extBundleImport(imp.dir)
      imp.cid = ''
      startExtPoll()
      await loadExt()
      return
    }
    await extImport(imp.cid, imp.dir)
    toast(t('aiCenter.extImported'), 'ok')
    imp.cid = ''
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    imp.busy = false
  }
}

async function uninstallExt(cid) {
  const ok = await confirmDialog(
    t('aiCenter.extUninstall'), t('aiCenter.extUninstallConfirm'), { danger: true })
  if (!ok) return
  try {
    await extUninstall(cid)
    toast(t('aiCenter.extRemoved'), 'ok')
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  }
}

async function saveFfPath() {
  try {
    await putConfig({ ffmpeg_path: ffPath.value.trim() })
    toast(t('aiCenter.saved'), 'ok')
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  }
}

/* ---------- 语音识别参数 ---------- */
const speech = reactive({
  libs_dir: '', model_dir: '', tmp_dir: '', model: 'small', language: 'ja',
  quality: 'accurate',
})
const speechSaving = ref(false)
let speechLoaded = false

async function loadSpeech() {
  if (speechLoaded) return
  try {
    const cfg = await getConfig()
    Object.assign(speech, cfg.asr || {})
    speechLoaded = true
  } catch (e) {
    toast(e.message, 'err')
  }
}

async function saveSpeech() {
  speechSaving.value = true
  try {
    await putConfig({
      asr: {
        libs_dir: (speech.libs_dir || '').trim(),
        model_dir: (speech.model_dir || '').trim(),
        tmp_dir: (speech.tmp_dir || '').trim(),
        model: speech.model || 'small',
        language: speech.language || 'ja',
        quality: speech.quality === 'fast' ? 'fast' : 'accurate',
      },
    })
    toast(t('aiCenter.speechSaved'), 'ok')
    loadExt()          // 模型档位变了 → 上面组件卡的「使用中」标记要跟着刷新
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    speechSaving.value = false
  }
}

/* ---------- MetaTube：保存配置 / 连接测试 / 启停 ---------- */
async function saveMt() {
  mtBusy.value = true
  try {
    await putConfig({
      metatube: {
        enabled: !!mt.enabled,
        mode: mt.mode || 'external',
        base_url: (mt.base_url || '').trim(),
        token: (mt.token || '').trim(),
      },
    })
    toast(t('aiCenter.mtSaved'), 'ok')
    // 托管模式：启用后若已安装但没跑，顺手拉起
    const c = ext.components.find((x) => x.id === 'metatube')
    if (mt.enabled && mt.mode === 'managed' && c && c.installed && !c.running) {
      try { await mtStart() } catch { /* 失败让状态行显示 */ }
    }
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    mtBusy.value = false
  }
}

async function doMtTest() {
  mtBusy.value = true
  mtMsg.value = ''
  try {
    await putConfig({
      metatube: {
        enabled: !!mt.enabled,
        mode: mt.mode || 'external',
        base_url: (mt.base_url || '').trim(),
        token: (mt.token || '').trim(),
      },
    })
    const r = await mtTest({ base_url: mt.base_url, token: mt.token })
    mtMsg.value = r.ok
      ? `${t('aiCenter.mtTestOk')}: ${r.app} ${r.version || ''}`
      : `${t('aiCenter.mtTestFail')}: ${r.error || ''}`
  } catch (e) {
    mtMsg.value = e.message
  } finally {
    mtBusy.value = false
    await loadExt()
  }
}

async function doMtStart() {
  mtBusy.value = true
  try {
    await mtStart()
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    mtBusy.value = false
  }
}

async function doMtStop() {
  try {
    await mtStop()
    await loadExt()
  } catch (e) {
    toast(e.message, 'err')
  }
}

onMounted(() => { loadExt(); loadSpeech(); checkUpdates(false) })
onBeforeUnmount(() => { stopExtPoll() })

/* ---------- 跨页面「去安装」高亮：state.extHighlight 指到谁就滚到谁 ---------- */
watch(() => state.extHighlight, (v) => {
  if (!v) return
  loadExt()
  nextTick(() => {
    const el = document.querySelector('.aic-hl')
    if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' })
  })
  setTimeout(() => { state.extHighlight = '' }, 6000)
})
</script>

<style scoped>
/* 卡片与文字基元：全局没有 .hint/.aic-card 这些定义，这里补齐（与 AI 中心同一套视觉） */
.hint { margin: 0; font-size: var(--fs-sm); line-height: 1.6; color: var(--c-text-3); }
.aic-bar {
  display: flex; align-items: center; justify-content: space-between;
  gap: 12px; flex-wrap: wrap; margin-bottom: 12px;
}
.aic-bar .hint { margin: 0; }
.aic-bar-ops { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.aic-card {
  background: var(--c-surface); border: 1px solid var(--c-line);
  border-radius: 12px; padding: 14px 16px; margin-bottom: 12px;
}
/* 跨页面「去安装」跳转进来时的高亮脉冲（6s 后由 JS 清掉 class） */
.aic-hl {
  border-color: var(--c-primary);
  animation: aic-hl-pulse 1.2s ease-in-out 4;
}
@keyframes aic-hl-pulse {
  0%, 100% { box-shadow: 0 0 0 0 transparent; }
  50% { box-shadow: 0 0 0 4px var(--c-primary-soft, rgba(224, 53, 90, .25)); }
}
.aic-card-head {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px;
}
.aic-card-head strong { color: var(--c-text); }
.aic-badge {
  display: inline-block; margin-left: 6px; padding: 1px 7px; border-radius: 999px;
  font-size: 11px; background: var(--c-primary-soft); color: var(--c-primary-h);
}
.aic-sel-sm { width: 130px; }
.ext-group-head {
  margin: 14px 0 8px; padding-top: 10px; border-top: 1px solid var(--c-line);
  font-size: 11px; font-weight: 600; letter-spacing: .08em;
  color: var(--c-text-3); text-transform: uppercase;
}
.ext-group-head:first-child { margin-top: 0; padding-top: 0; border-top: none; }
.ext-mt { margin-top: 8px; padding-top: 8px; border-top: 1px dashed var(--c-line); }
.ext-mt .field { margin-bottom: 6px; }
.ext-mt .hint { color: var(--c-text-3); }
.ext-path { font-family: ui-monospace, Consolas, monospace; font-size: 11px; word-break: break-all; }
.ext-progress { margin-top: 8px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.ext-bar { flex: 1 1 220px; height: 8px; border-radius: 999px; background: var(--c-bg-sunken); overflow: hidden; }
.ext-bar-in { height: 100%; border-radius: 999px; background: var(--c-primary); transition: width .4s; }
.ext-bar-in.indet { width: 40% !important; animation: extIndet 1.2s ease-in-out infinite; }
@keyframes extIndet {
  0% { margin-left: -40%; } 100% { margin-left: 100%; }
}
.ext-log { flex-basis: 100%; max-height: 110px; overflow: auto; padding: 6px 10px;
  border-radius: 8px; background: var(--c-bg-sunken);
  font-family: ui-monospace, Consolas, monospace; font-size: 11px; color: var(--c-text-3); }
.ext-import-input { flex: 1 1 260px; }
.ext-ops { margin-top: 6px; }
.ext-adv { margin: 8px 0; }
.ext-adv summary { cursor: pointer; user-select: none; }
.ext-adv .field { margin-top: 8px; }
/* 状态徽标（与 AI 中心同一套视觉） */
.aic-badge.ready { background: rgba(46, 160, 67, .18); color: #3fb950; }
.aic-badge.missing { background: var(--c-surface-2); color: var(--c-text-3); }
.aic-badge.installing { background: var(--c-primary-soft-strong); color: var(--c-primary-h); }
.aic-badge.update { background: rgba(210, 153, 34, .2); color: #d29922; }
.ext-upd-err { margin: 0 0 10px; color: #d29922; }
.ext-upd-ok { margin: 0 0 10px; color: var(--c-text-3); }
.ext-quick { border-color: var(--c-primary); }
.ext-quick .hint { margin: 0 0 4px; }
.ext-bulk .ext-progress { margin-top: 6px; }
.ext-bulk .ext-log { margin-top: 8px; }
.ext-group-hint { margin: -4px 0 8px; }
/* 自检结果：✓/✗ 逐项列出，一眼定位缺什么 */
.ext-test {
  border: 1px solid var(--c-line); border-radius: var(--r-sm);
  padding: 6px 10px; display: flex; flex-direction: column; gap: 4px;
  font-size: var(--fs-sm);
}
.ext-test.ok { border-color: rgba(46, 160, 67, .45); }
.ext-test.bad { border-color: rgba(229, 72, 77, .5); }
.ext-test-row { display: flex; gap: 8px; align-items: baseline; min-width: 0; }
.ext-test-mark { flex: 0 0 auto; font-weight: 700; }
.ext-test.ok .ext-test-mark { color: #3fb950; }
.ext-test.bad .ext-test-mark { color: #e5484d; }
.ext-test-detail { color: var(--c-text-3); font-family: ui-monospace, Consolas, monospace;
  font-size: 11px; word-break: break-all; }
/* 教程折叠区 */
.ext-help { margin-top: var(--sp-3); border-top: 1px dashed var(--c-line); padding-top: var(--sp-2); }
.ext-help summary { cursor: pointer; user-select: none; color: var(--c-text-2); }
.ext-help-body { padding: var(--sp-2) 0 0; display: flex; flex-direction: column; gap: 6px; }
.ext-help-body p { margin: 0; }
.ext-help-body b { color: var(--c-text-1); }
</style>
<!-- @@STYLE@@ -->
