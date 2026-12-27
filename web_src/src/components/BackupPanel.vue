<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount } from 'vue'
import {
  getBackup, backupState, backupStart, backupCancel, backupDelete,
  backupDownloadUrl, backupInspect, backupRestore, backupImport,
  backupTestDest, backupSchedulePreview,
} from '../api.js'
import { getConfig, putConfig } from '../api.js'
import { toast, confirmDialog, fmtSize } from '../utils.js'
import { t } from '../i18n/index.js'

const loading = ref(false)
const busy = ref(false)
const items = ref([])
const schedule = reactive({ enabled: false, cron: '0 3 * * *', keep: 7, last_run: '' })
const job = reactive({ running: false, percent: 0, message: '', phase: '' })

const inspected = ref(null)
const restoreBusy = ref(false)
const restoreScope = ref('all')
const includeSecrets = ref(false)
const cronPreview = ref([])

const dests = ref([])
const destDraft = reactive({ id: '', type: 'local', name: '', path: '', url: '', username: '', password: '', enabled: true })
const destEditing = ref(false)
const destTesting = ref('')

let pollTimer = null

const running = computed(() => !!job.running)
const pct = computed(() => Math.max(0, Math.min(100, Number(job.percent) || 0)))

function triggerLabel(tr) {
  const map = {
    manual: 'settings.bkTriggerManual',
    auto: 'settings.bkTriggerAuto',
    prerestore: 'settings.bkTriggerPre',
    import: 'settings.bkTriggerImport',
  }
  return map[tr] ? t(map[tr]) : tr
}

async function load() {
  loading.value = true
  try {
    const [b, c] = await Promise.all([getBackup(), getConfig()])
    items.value = b.items || []
    Object.assign(schedule, b.schedule || {})
    Object.assign(job, b.job || {})
    dests.value = ((c.backup || {}).destinations || []).map((d) => ({ ...d }))
    includeSecrets.value = !!(c.backup || {}).include_secrets
    if (running.value) startPoll()
  } catch (e) {
    toast(e.message, 'err')
  } finally {
    loading.value = false
  }
}

function startPoll() {
  if (pollTimer) return
  pollTimer = setInterval(async () => {
    try {
      const st = await backupState()
      Object.assign(job, st)
      if (!st.running) {
        stopPoll()
        await load()
        if (st.phase === 'done') toast(st.message || 'OK', 'ok')
        else if (st.phase === 'error') toast(st.message || 'Error', 'err')
      }
    } catch (e) { stopPoll() }
  }, 1000)
}
function stopPoll() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null }
}

async function doStart() {
  try {
    busy.value = true
    await backupStart({ include_secrets: !!includeSecrets.value })
    toast(t('settings.bkStarted'), 'ok')
    await load()
    startPoll()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doCancel() {
  try {
    await backupCancel()
    toast(t('settings.bkCancelHint'), 'ok')
  } catch (e) { toast(e.message, 'err') }
}

async function doDelete(name) {
  const ok = await confirmDialog(t('settings.bkDelete'), name, { danger: true })
  if (!ok) return
  try {
    await backupDelete(name)
    if (inspected.value && inspected.value.name === name) inspected.value = null
    toast(t('settings.bkDeleted'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') }
}

async function doInspect(name) {
  try {
    inspected.value = await backupInspect(name)
    restoreScope.value = 'all'
  } catch (e) {
    inspected.value = null
    toast(e.message, 'err')
  }
}

async function onUpload(ev) {
  const file = ev.target.files && ev.target.files[0]
  ev.target.value = ''
  if (!file) return
  try {
    busy.value = true
    const info = await backupImport(file)
    inspected.value = info
    restoreScope.value = 'all'
    toast(t('settings.bkImported'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doRestore() {
  const info = inspected.value
  if (!info) return
  const ok = await confirmDialog(t('settings.bkRestoreConfirm'), t('settings.bkRestoreWarn'),
    { okText: t('settings.bkRestore'), danger: true })
  if (!ok) return
  try {
    restoreBusy.value = true
    const res = await backupRestore(info.name, info.confirm_token, restoreScope.value)
    toast(res.message || t('settings.bkRestored'), 'ok')
    inspected.value = null
    await load()
    // 恢复可能改动了配置、令牌与库；提示刷新以加载新状态
    setTimeout(() => window.location.reload(), 1200)
  } catch (e) { toast(e.message, 'err') } finally { restoreBusy.value = false }
}

async function saveAuto() {
  try {
    busy.value = true
    await putConfig({ backup: { auto: { ...schedule } } })
    toast(t('settings.saved'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doCronPreview() {
  try {
    const res = await backupSchedulePreview(schedule.cron, 3)
    cronPreview.value = res.upcoming || []
  } catch (e) { toast(e.message, 'err') }
}

function resetDraft() {
  Object.assign(destDraft, { id: '', type: 'local', name: '', path: '', url: '', username: '', password: '', enabled: true })
  destEditing.value = false
}

function editDest(d) {
  Object.assign(destDraft, {
    id: d.id || '', type: d.type || 'local', name: d.name || '',
    path: d.path || '', url: d.url || '', username: d.username || '',
    password: '', enabled: d.enabled !== false,
  })
  destEditing.value = true
}

async function saveDest() {
  const type = destDraft.type
  if (!String(destDraft.name || '').trim()) return toast(t('settings.bkDestNameReq'), 'err')
  if (type === 'local' && !String(destDraft.path || '').trim()) return toast(t('settings.bkDestPathReq'), 'err')
  if (type === 'webdav' && !String(destDraft.url || '').trim()) return toast(t('settings.bkDestUrlReq'), 'err')
  const item = {
    id: destDraft.id || ('d' + Date.now()),
    type, name: String(destDraft.name).trim(),
    enabled: destDraft.enabled !== false,
  }
  if (type === 'local') item.path = String(destDraft.path).trim()
  else {
    item.url = String(destDraft.url).trim()
    item.username = String(destDraft.username || '').trim()
    if (String(destDraft.password || '').trim()) item.password = destDraft.password
    else if (destDraft.id) {
      const old = dests.value.find((x) => x.id === destDraft.id)
      if (old && old.has_password) item.password = ''
    }
  }
  const list = dests.value.filter((x) => x.id !== item.id)
  list.push(item)
  try {
    busy.value = true
    await putConfig({ backup: { destinations: list } })
    toast(t('settings.saved'), 'ok')
    resetDraft()
    await load()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function removeDest(id) {
  const ok = await confirmDialog(t('settings.bkDestRemove'), '', { danger: true })
  if (!ok) return
  const list = dests.value.filter((x) => x.id !== id)
  try {
    await putConfig({ backup: { destinations: list } })
    toast(t('settings.saved'), 'ok')
    if (destDraft.id === id) resetDraft()
    await load()
  } catch (e) { toast(e.message, 'err') }
}

async function testDest(d) {
  try {
    destTesting.value = d.name || 'draft'
    const res = await backupTestDest(d)
    toast(res.ok ? (res.message || 'OK') : (res.error || 'Fail'), res.ok ? 'ok' : 'err')
  } catch (e) { toast(e.message, 'err') } finally { destTesting.value = '' }
}

onMounted(load)
onBeforeUnmount(stopPoll)
</script>

<template>
  <div>
    <!-- 全量备份 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('settings.bkTitle') }} <span class="sub">{{ $t('settings.bkDesc') }}</span>
      </div>
      <div class="panel-body">
        <div class="hstack bk-ops">
          <button class="btn tiny primary" :disabled="busy || running" @click="doStart">
            {{ $t('settings.bkStart') }}
          </button>
          <button v-if="running" class="btn tiny ghost" @click="doCancel">{{ $t('settings.bkCancel') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running" @click="load">{{ $t('settings.bkRefresh') }}</button>
          <span v-if="schedule.last_run" class="hint">{{ $t('settings.bkLastRun') }}：{{ schedule.last_run }}</span>
        </div>
        <label class="hstack bk-secret-opt" :title="$t('settings.bkIncludeSecretsHint')">
          <input type="checkbox" v-model="includeSecrets" :disabled="busy || running" />
          <span>{{ $t('settings.bkIncludeSecrets') }}</span>
          <span class="hint">{{ $t('settings.bkIncludeSecretsHint') }}</span>
        </label>
        <div v-if="running" class="bk-progress">
          <div class="bk-bar"><div class="bk-bar-in" :style="{ width: pct + '%' }"></div></div>
          <span class="hint">{{ job.message }} · {{ pct }}%</span>
        </div>

        <p v-if="!items.length && !loading" class="hint">{{ $t('settings.bkEmpty') }}</p>
        <div v-else class="bk-list">
          <div v-for="it in items" :key="it.name" class="bk-row">
            <div class="bk-main">
              <div class="bk-name ellipsis" :title="it.name">{{ it.name }}</div>
              <div class="hint">
                {{ it.created_at }} · {{ fmtSize(it.size) }} · {{ triggerLabel(it.trigger) }}
              </div>
            </div>
            <div class="bk-acts">
              <button class="btn tiny ghost" @click="doInspect(it.name)">{{ $t('settings.bkInspect') }}</button>
              <a class="btn tiny ghost" :href="backupDownloadUrl(it.name)">{{ $t('settings.bkDownload') }}</a>
              <button class="btn tiny ghost" @click="doDelete(it.name)">{{ $t('settings.bkDelete') }}</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 一键恢复 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('settings.bkRestoreTitle') }} <span class="sub">{{ $t('settings.bkRestoreDesc') }}</span>
      </div>
      <div class="panel-body">
        <div class="hstack bk-ops">
          <label class="btn tiny ghost bk-upload">
            {{ $t('settings.bkImport') }}
            <input type="file" accept=".zip,application/zip" :disabled="busy || running" @change="onUpload" />
          </label>
          <span class="hint">{{ $t('settings.bkUploadHint') }}</span>
        </div>
        <p class="hint bk-warn">{{ $t('settings.bkRestoreWarn') }}</p>

        <div v-if="inspected" class="bk-inspect">
          <div class="bk-inspect-head">
            <strong class="ellipsis">{{ inspected.name }}</strong>
            <button class="btn tiny primary" :disabled="restoreBusy || running" @click="doRestore">
              {{ $t('settings.bkRestoreConfirm') }}
            </button>
          </div>
          <div class="hint">
            {{ $t('settings.bkCreated') }}：{{ inspected.created_at }} ·
            {{ inspected.app_version }} ·
            {{ $t('settings.bkFiles') }}：{{ inspected.file_count }} ·
            {{ fmtSize(inspected.total_bytes) }}
          </div>
          <div class="hint">
            {{ $t('settings.bkIntegrity') }}：{{ inspected.db_integrity || '-' }}
            <template v-if="inspected.db_tables && inspected.db_tables.movies !== undefined">
              · {{ $t('settings.bkMovies') }}：{{ inspected.db_tables.movies }}
            </template>
          </div>
          <div v-if="inspected.compare" class="hint">
            {{ $t('settings.bkDiffMovies', { a: inspected.compare.movies.backup, b: inspected.compare.movies.current }) }}
            · {{ $t('settings.bkDiffFiles', { a: inspected.compare.files.backup, b: inspected.compare.files.current }) }}
            · {{ (inspected.compare.config_changed || []).length
              ? $t('settings.bkDiffConfig', { keys: (inspected.compare.config_changed || []).join('、') })
              : $t('settings.bkDiffConfigNone') }}
          </div>
          <p class="hint" :class="{ 'bk-warn': inspected.secrets_included }">
            {{ inspected.secrets_included ? $t('settings.bkSecretsIncluded') : $t('settings.bkSecretsExcluded') }}
          </p>
          <div class="hstack wrap bk-scope-row">
            <label>{{ $t('settings.bkRestoreScope') }}</label>
            <select v-model="restoreScope" class="inp" style="max-width:260px">
              <option value="all">{{ $t('settings.bkScopeAll') }}</option>
              <option value="db">{{ $t('settings.bkScopeDb') }}</option>
              <option value="config">{{ $t('settings.bkScopeConfig') }}</option>
              <option value="assets">{{ $t('settings.bkScopeAssets') }}</option>
            </select>
          </div>
        </div>
      </div>
    </div>

    <!-- 定时自动备份 -->
    <div class="panel">
      <div class="panel-head">{{ $t('settings.bkAutoTitle') }}</div>
      <div class="panel-body">
        <div class="field">
          <label class="toggle">
            <input type="checkbox" v-model="schedule.enabled" /><span class="track"></span>
          </label>
          <span>{{ $t('settings.bkAutoEnable') }}</span>
        </div>
        <div class="field-row">
          <label>{{ $t('settings.bkCron') }}</label>
          <input class="inp" v-model="schedule.cron" style="max-width:180px" placeholder="0 3 * * *" />
          <button class="btn tiny ghost" @click="doCronPreview">{{ $t('settings.bkPreview') }}</button>
          <span v-if="cronPreview.length" class="hint">{{ cronPreview.join(' / ') }}</span>
        </div>
        <div class="field-row">
          <label>{{ $t('settings.bkKeep') }}</label>
          <input class="inp" type="number" min="1" max="60" v-model.number="schedule.keep" style="width:90px" />
          <button class="btn tiny primary" :disabled="busy" @click="saveAuto">{{ $t('settings.bkSave') }}</button>
        </div>
      </div>
    </div>

    <!-- 异地备份目标 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('settings.bkDestTitle') }} <span class="sub">{{ $t('settings.bkDestDesc') }}</span>
      </div>
      <div class="panel-body">
        <div v-for="d in dests" :key="d.id" class="bk-dest">
          <div class="bk-dest-main">
            <div><strong>{{ d.name }}</strong> <span class="badge">{{ d.type === 'webdav' ? 'WebDAV' : $t('settings.bkDestLocal') }}</span></div>
            <div class="hint ellipsis">{{ d.type === 'webdav' ? d.url : d.path }}</div>
          </div>
          <div class="bk-acts">
            <button class="btn tiny ghost" :disabled="destTesting === d.name" @click="testDest(d)">{{ $t('settings.bkDestTest') }}</button>
            <button class="btn tiny ghost" @click="editDest(d)">{{ $t('common.edit') }}</button>
            <button class="btn tiny ghost" @click="removeDest(d.id)">{{ $t('settings.bkDestRemove') }}</button>
          </div>
        </div>

        <div class="bk-dest-form">
          <div class="field-row">
            <label>{{ $t('settings.bkDestName') }}</label>
            <input class="inp" v-model="destDraft.name" style="max-width:180px" />
            <label>{{ $t('settings.bkDestType') }}</label>
            <select class="inp" v-model="destDraft.type" style="width:130px">
              <option value="local">{{ $t('settings.bkDestLocal') }}</option>
              <option value="webdav">WebDAV</option>
            </select>
          </div>
          <div class="field-row" v-if="destDraft.type === 'local'">
            <label>{{ $t('settings.bkDestPath') }}</label>
            <input class="inp" v-model="destDraft.path" style="flex:1" placeholder="/mnt/nas/backups 或 Z:\AVM备份" />
          </div>
          <template v-else>
            <div class="field-row">
              <label>{{ $t('settings.bkDestUrl') }}</label>
              <input class="inp" v-model="destDraft.url" style="flex:1" placeholder="https://nas.example.com/webdav/avm" />
            </div>
            <div class="field-row">
              <label>{{ $t('settings.bkDestUser') }}</label>
              <input class="inp" v-model="destDraft.username" style="max-width:180px" />
              <label>{{ $t('settings.bkDestPass') }}</label>
              <input class="inp" type="password" v-model="destDraft.password" style="max-width:180px"
                     :placeholder="destDraft.id ? (dests.find(x => x.id === destDraft.id)?.has_password ? $t('settings.bkDestPassSet') : '') : ''" />
            </div>
          </template>
          <div class="hstack bk-acts">
            <button class="btn tiny primary" :disabled="busy" @click="saveDest">
              {{ destEditing ? $t('common.save') : $t('settings.bkDestAdd') }}
            </button>
            <button v-if="destEditing" class="btn tiny ghost" @click="resetDraft">{{ $t('common.cancel') }}</button>
            <button class="btn tiny ghost" :disabled="destTesting === 'draft'" @click="testDest(destDraft)">
              {{ $t('settings.bkDestTest') }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.bk-ops { gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 10px; }
.bk-secret-opt { gap: 6px; font-size: var(--fs-sm); margin-bottom: 8px; cursor: pointer; flex-wrap: wrap; }
.bk-scope-row { gap: 8px; align-items: center; margin-top: 6px; }
.bk-upload { position: relative; overflow: hidden; cursor: pointer; }
.bk-upload input { position: absolute; inset: 0; opacity: 0; cursor: pointer; }
.bk-progress { display: flex; flex-direction: column; gap: 5px; margin: 8px 0 14px; }
.bk-bar { height: 6px; border-radius: 3px; background: var(--c-surface-2); overflow: hidden; }
.bk-bar-in { height: 100%; background: var(--c-primary); transition: width .3s ease; }
.bk-list, .bk-dest { display: flex; flex-direction: column; gap: 6px; }
.bk-row, .bk-dest {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 8px 10px; border-radius: var(--r-sm); background: var(--c-surface-2);
}
.bk-main, .bk-dest-main { flex: 1; min-width: 180px; }
.bk-name { font-family: 'JetBrains Mono', monospace; font-size: var(--fs-sm); }
.bk-acts { display: flex; gap: 6px; flex-wrap: wrap; }
.bk-warn { margin: 8px 0; }
.bk-inspect {
  margin-top: 10px; padding: 10px 12px; border-radius: var(--r-sm);
  border: 1px solid var(--c-line); background: var(--c-surface-2);
  display: flex; flex-direction: column; gap: 5px;
}
.bk-inspect-head { display: flex; align-items: center; gap: 10px; justify-content: space-between; }
.bk-dest-form {
  margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--c-line);
  display: flex; flex-direction: column; gap: 8px;
}
.bk-dest-form .field-row { flex-wrap: wrap; }
</style>
