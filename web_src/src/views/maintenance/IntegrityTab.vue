<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount } from 'vue'
import {
  getHashCheck, integrityState, integrityStart, integrityCancel,
  integrityIssues, integrityResolve, integrityDuplicates, integrityConsolidate,
  integrityBatches, integrityUndo, integritySchedulePreview, getConfig, putConfig,
  integrityRepair,
} from '../../api.js'
import { toast, confirmDialog, fmtSize } from '../../utils.js'
import { t } from '../../i18n/index.js'

const loading = ref(false)
const busy = ref(false)
const stat = reactive({ total_files: 0, hashed_files: 0, coverage: 0, dup_groups: 0,
  redundant_files: 0, reclaimable_bytes: 0, batch_count: 0, unresolved_issues: 0 })
const job = reactive({ running: false, percent: 0, message: '', phase: '', action: '' })
const issueList = ref([])
const issueCounts = reactive({})
const showResolved = ref(false)
const groups = ref([])
const batches = ref([])
const sched = reactive({ enabled: false, cron: '0 4 * * 0', mode: 'verify', notify_on_issues: true })
const cronPreview = ref([])
let timer = null

const running = computed(() => !!job.running)
const issueTotal = computed(() => Object.values(issueCounts).reduce((a, b) => a + Number(b || 0), 0))
const ISSUE_LABELS = {
  hash_mismatch: 'int.kindHash', probe_fail: 'int.kindProbe', decode_fail: 'int.kindDecode',
  io_error: 'int.kindIo', size_changed: 'int.kindSize', consolidate_fail: 'int.kindConsol',
}
function kindLabel(k) { return t(ISSUE_LABELS[k] || k) }
function shortHash(h) { return String(h || '').slice(0, 12) }

async function load() {
  loading.value = true
  try {
    const [o, i, d, b, c] = await Promise.all([
      getHashCheck(), integrityIssues({ unresolved_only: !showResolved.value, limit: 100 }),
      integrityDuplicates(), integrityBatches(30), getConfig(),
    ])
    Object.assign(stat, o)
    Object.assign(job, o.job || {})
    issueList.value = i.items || []
    Object.keys(issueCounts).forEach((k) => delete issueCounts[k])
    Object.assign(issueCounts, i.counts || {})
    groups.value = d.groups || []
    batches.value = b.items || []
    Object.assign(sched, c.integrity || sched)
    if (running.value) startPoll()
  } catch (e) { toast(e.message, 'err') } finally { loading.value = false }
}

async function reloadIssues() {
  try {
    const i = await integrityIssues({ unresolved_only: !showResolved.value, limit: 100 })
    issueList.value = i.items || []
    Object.keys(issueCounts).forEach((k) => delete issueCounts[k])
    Object.assign(issueCounts, i.counts || {})
  } catch (e) { toast(e.message, 'err') }
}

async function doStart(action, force = false) {
  if (action === 'decode') {
    const ok = await confirmDialog(t('int.decodeTitle'), t('int.decodeHint'), { okText: t('int.decodeGo') })
    if (!ok) return
  }
  if (action === 'hash' && force) {
    const ok = await confirmDialog(t('int.rebaseline'), t('int.rebaselineHint'))
    if (!ok) return
  }
  try {
    busy.value = true
    await integrityStart({ action, force })
    startPoll()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doCancel() {
  try { await integrityCancel(); toast(t('int.cancelHint'), 'ok') } catch (e) { toast(e.message, 'err') }
}

function startPoll() {
  if (timer) return
  timer = setInterval(async () => {
    try {
      const st = await integrityState()
      Object.assign(job, st)
      if (!st.running) {
        stopPoll()
        await load()
        toast(st.message || 'OK', st.phase === 'error' ? 'err' : 'ok')
      }
    } catch (e) { stopPoll() }
  }, 1000)
}
function stopPoll() { if (timer) { clearInterval(timer); timer = null } }

async function doResolve(id) {
  try {
    const r = await integrityResolve(id)
    if (!r.ok) toast(r.message, 'err')
    await reloadIssues()
    Object.assign(stat, await getHashCheck())
  } catch (e) { toast(e.message, 'err') }
}

/** 用同内容的健康副本修复损坏文件（issueIds 为空 = 修复全部可修复问题文件） */
async function doRepair(issueIds = null) {
  const n = issueIds ? issueIds.length : issueTotal.value
  if (!n) return
  const ok = await confirmDialog(
    issueIds ? t('int.repair') : t('int.repairAll'),
    issueIds ? t('int.repairHint') : t('int.repairAllHint', { n }),
    { danger: true })
  if (!ok) return
  try {
    busy.value = true
    await integrityRepair(issueIds ? { issue_ids: issueIds } : {})
    startPoll()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doConsolidate(g, action) {
  const n = g.files.length - 1
  const desc = t('int.consolidateHint', { n: n, size: fmtSize(g.wasted_bytes),
    keep: g.files.find((f) => f.id === g.keep_file_id)?.path || '' })
  const ok = await confirmDialog(
    action === 'hardlink' ? t('int.hardlinkGo') : t('int.deleteGo'), desc, { danger: action === 'delete' })
  if (!ok) return
  try {
    busy.value = true
    await integrityConsolidate({ action, groups: [{ keep_file_id: g.keep_file_id,
      remove_file_ids: g.files.filter((f) => f.id !== g.keep_file_id).map((f) => f.id) }] })
    startPoll()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doUndo(b) {
  const ok = await confirmDialog(t('int.undo'), t('int.undoHint', { n: b.count }), { danger: true })
  if (!ok) return
  try {
    busy.value = true
    const r = await integrityUndo(b.id)
    toast(t('int.undoDone', { n: r.restored }), r.failed ? 'err' : 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function saveSched() {
  try {
    busy.value = true
    await putConfig({ integrity: { ...sched } })
    toast(t('settings.saved'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}
async function previewCron() {
  try { cronPreview.value = ((await integritySchedulePreview(sched.cron, 3)) || {}).upcoming || [] }
  catch (e) { toast(e.message, 'err') }
}

onMounted(load)
onBeforeUnmount(stopPoll)
</script>

<template>
  <div>
    <!-- 概览与操作 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('int.title') }} <span class="sub">{{ $t('int.sub') }}</span>
      </div>
      <div class="panel-body">
        <div class="int-stats">
          <div class="int-stat"><strong>{{ stat.hashed_files }} / {{ stat.total_files }}</strong><span>{{ $t('int.hashed') }}（{{ stat.coverage }}%）</span></div>
          <div class="int-stat"><strong>{{ issueTotal }}</strong><span>{{ $t('int.issues') }}</span></div>
          <div class="int-stat"><strong>{{ stat.dup_groups }}</strong><span>{{ $t('int.dupGroups') }}</span></div>
          <div class="int-stat"><strong>{{ fmtSize(stat.reclaimable_bytes) }}</strong><span>{{ $t('int.reclaimable') }}</span></div>
        </div>
        <div v-if="running" class="int-progress">
          <div class="int-bar"><i :style="{ width: Math.max(0, Math.min(100, Number(job.percent) || 0)) + '%' }"></i></div>
          <span class="hint">{{ job.message }} · {{ job.percent }}%</span>
          <button class="btn tiny ghost" @click="doCancel">{{ $t('int.cancel') }}</button>
        </div>
        <div class="hstack int-ops">
          <button class="btn tiny primary" :disabled="busy || running" @click="doStart('full')">{{ $t('int.fullGo') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running" @click="doStart('verify')">{{ $t('int.verifyGo') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running" @click="doStart('probe')">{{ $t('int.probeGo') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running" @click="doStart('decode')">{{ $t('int.decodeGo') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running" @click="doStart('hash', true)">{{ $t('int.rebaseline') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running || !issueTotal"
                  :title="$t('int.repairAllHint', { n: issueTotal })"
                  @click="doRepair(null)">{{ $t('int.repairAll') }}</button>
        </div>
        <p class="hint">{{ $t('int.modeHint') }}</p>

        <div class="int-sched">
          <div class="field-row">
            <label class="toggle"><input type="checkbox" v-model="sched.enabled" /><span class="track"></span></label>
            <span>{{ $t('int.schedEnable') }}</span>
            <label>{{ $t('int.schedCron') }}</label>
            <input class="inp" v-model="sched.cron" style="width:130px" />
            <button class="btn tiny ghost" @click="previewCron">{{ $t('int.schedPreview') }}</button>
            <label>{{ $t('int.schedMode') }}</label>
            <select class="inp" v-model="sched.mode" style="width:110px">
              <option value="verify">{{ $t('int.verifyGo') }}</option>
              <option value="full">{{ $t('int.fullGo') }}</option>
            </select>
            <button class="btn tiny primary" :disabled="busy" @click="saveSched">{{ $t('settings.bkSave') }}</button>
          </div>
          <div v-if="cronPreview.length" class="hint">{{ cronPreview.join(' / ') }}</div>
        </div>
      </div>
    </div>

    <!-- 坏片 / 静默损坏 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('int.issuesTitle') }}
        <button class="btn tiny ghost" @click="showResolved = !showResolved; reloadIssues()">
          {{ showResolved ? $t('int.hideResolved') : $t('int.showResolved') }}
        </button>
      </div>
      <div class="panel-body">
        <p v-if="!issueList.length" class="hint">{{ $t('int.noIssues') }}</p>
        <div v-for="it in issueList" :key="it.id" class="int-issue">
          <div class="int-issue-main">
            <div>
              <span class="badge warn">{{ kindLabel(it.kind) }}</span>
              <span class="int-code">{{ it.code || '—' }}</span>
              <span class="ellipsis">{{ it.title || '' }}</span>
            </div>
            <div class="hint ellipsis" :title="it.path">{{ it.path }}</div>
            <div class="hint">{{ it.detail }} · {{ it.detected_at }}
              <span v-if="it.resolved_at"> · {{ $t('int.resolved') }}</span>
            </div>
          </div>
          <div v-if="!it.resolved_at" class="hstack">
            <button class="btn tiny ghost" :disabled="busy || running" :title="$t('int.repairHint')"
                    @click="doRepair([it.id])">{{ $t('int.repair') }}</button>
            <button class="btn tiny ghost" :disabled="busy || running"
                    @click="doResolve(it.id)">{{ $t('int.resolve') }}</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 完全同内容副本 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('int.dupTitle') }} <span class="sub">{{ $t('int.dupSub') }}</span>
      </div>
      <div class="panel-body">
        <p v-if="!groups.length" class="hint">{{ $t('int.noDups') }}</p>
        <div v-for="(g, gi) in groups" :key="gi" class="int-group">
          <div class="int-group-head">
            <strong>{{ shortHash(g.hash) }} · {{ fmtSize(g.size) }} × {{ g.files.length }}</strong>
            <span class="hint">{{ $t('int.groupSave') }} {{ fmtSize(g.wasted_bytes) }}
              · {{ g.same_volume ? $t('int.sameVol') : $t('int.crossVol') }}</span>
          </div>
          <div v-for="f in g.files" :key="f.id" class="int-file">
            <span v-if="f.id === g.keep_file_id" class="badge ok">{{ $t('int.keep') }}</span>
            <span v-else class="badge">{{ $t('int.dup') }}</span>
            <span class="int-code">{{ f.code || '—' }}</span>
            <span class="ellipsis" :title="f.path">{{ f.path }}</span>
          </div>
          <div class="hstack int-acts">
            <button class="btn tiny primary" :disabled="busy || running || !g.same_volume"
                    :title="g.same_volume ? '' : $t('int.crossVolHint')"
                    @click="doConsolidate(g, 'hardlink')">{{ $t('int.hardlinkGo') }}</button>
            <button class="btn tiny danger" :disabled="busy || running"
                    @click="doConsolidate(g, 'delete')">{{ $t('int.deleteGo') }}</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 整合批次 -->
    <div class="panel">
      <div class="panel-head">{{ $t('int.batches') }}</div>
      <div class="panel-body">
        <div v-for="b in batches" :key="b.id" class="int-batch">
          <div>
            <strong>{{ b.action === 'hardlink' ? $t('int.hardlinkGo') : (b.action === 'repair' ? $t('int.repair') : $t('int.deleteGo')) }}</strong>
            <span class="hint"> · {{ b.created_at }} · {{ b.count }} {{ $t('int.files') }}<template v-if="b.action !== 'repair'"> · {{ fmtSize(b.freed_bytes) }}</template></span>
          </div>
          <button v-if="!b.undone_at" class="btn tiny ghost" :disabled="busy || running" @click="doUndo(b)">
            {{ $t('int.undo') }}
          </button>
          <span v-else class="hint">{{ $t('int.resolved') }}</span>
        </div>
        <p v-if="!batches.length" class="hint">{{ $t('int.noBatches') }}</p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.int-stats { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 10px; }
.int-stat { flex: 1; min-width: 120px; padding: 8px 10px; border-radius: var(--r-sm); background: var(--c-surface-2); display: flex; flex-direction: column; gap: 2px; }
.int-stat strong { font-size: var(--fs-md); }
.int-stat span { font-size: var(--fs-xs); color: var(--c-text-3); }
.int-progress { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.int-bar { height: 6px; border-radius: 3px; background: var(--c-surface-3, var(--c-surface-2)); overflow: hidden; }
.int-bar > i { display: block; height: 100%; background: var(--c-primary); transition: width .3s ease; }
.int-ops, .int-acts { gap: 8px; flex-wrap: wrap; }
.int-sched { margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--c-line); }
.int-sched .field-row { flex-wrap: wrap; gap: 8px; align-items: center; }
.int-issue, .int-group, .int-batch { margin-top: 8px; padding: 9px 10px; border-radius: var(--r-sm); border: 1px solid var(--c-line); background: var(--c-surface-2); }
.int-issue, .int-batch { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.int-issue-main { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.int-code { font-family: 'JetBrains Mono', monospace; color: var(--c-primary-h); margin: 0 6px; }
.int-group { display: flex; flex-direction: column; gap: 5px; }
.int-group-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.int-file { display: flex; align-items: center; gap: 6px; font-size: var(--fs-sm); }
.int-file > span:last-child { color: var(--c-text-2); }
</style>
