<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount } from 'vue'
import {
  getCapacity, capacitySnapshot, coldCandidates, coldPlan, coldRestorePlan,
  coldStart, coldState, coldCancel, coldBatches, coldUndo, getConfig,
} from '../../api.js'
import { toast, confirmDialog, fmtSize } from '../../utils.js'
import { t } from '../../i18n/index.js'

const loading = ref(false)
const busy = ref(false)
const cap = reactive({ volumes: [], totals: {}, by_studio: [], by_year: [],
  by_resolution: [], by_folder: [], by_actress: [], largest: [],
  redundancy: {}, cold: {}, history: [] })
const rankKind = ref('by_studio')
const rankRows = computed(() => {
  const src = cap[rankKind.value] || []
  return src.map((x) => ({ name: x.name || x.code || String(x.movie_id),
    bytes: x.bytes || x.size || 0, count: x.count || 1, cold: !!x.cold }))
})

const filters = reactive({ days_since_watch: 180, min_rating: 0, min_size_mb: 0, studio: '', include_cold: false })
const candidates = ref([])
const selected = ref([])
const rootOptions = ref([])
const form = reactive({ target_root: '', mode: 'move', restore_root: '__origin__' })
const plan = ref(null)
const restorePlanData = ref(null)
const batches = ref([])
const job = reactive({ running: false, percent: 0, message: '', phase: '', action: '', failed: 0 })
let timer = null

const selectedIds = computed(() => selected.value.map((x) => Number(x)))
const selectedBytes = computed(() => candidates.value
  .filter((x) => selected.value.includes(String(x.id)))
  .reduce((a, b) => a + Number(b.size || 0), 0))
const running = computed(() => !!job.running)

const RANK_LABELS = {
  by_folder: 'maint.arcRankFolder', by_studio: 'maint.arcRankStudio',
  by_year: 'maint.arcRankYear', by_resolution: 'maint.arcRankResolution',
  by_actress: 'maint.arcRankActress', largest: 'maint.arcRankLargest',
}
function pctText(v) { return (Number(v) || 0).toFixed(1) + '%' }
function kindLabel(k) { return t(RANK_LABELS[k] || k) }
function isSelected(id) { return selected.value.includes(String(id)) }
function toggle(id) {
  const s = String(id)
  selected.value = isSelected(s) ? selected.value.filter((x) => x !== s) : [...selected.value, s]
}
function selectAll() { selected.value = candidates.value.map((x) => String(x.id)) }
function clearSel() { selected.value = [] }

async function load() {
  loading.value = true
  try {
    const [c, cfg] = await Promise.all([getCapacity(), getConfig()])
    Object.assign(cap, c)
    const roots = [...((cfg.archive || {}).cold_roots || []), ...((cfg.library || {}).paths || [])]
    rootOptions.value = roots.filter((x, i) => x && roots.indexOf(x) === i)
    if (!form.target_root && rootOptions.value.length) form.target_root = rootOptions.value[0]
    await Promise.all([loadCandidates(), loadBatches()])
    const st = await coldState()
    Object.assign(job, st)
    if (running.value) startPoll()
  } catch (e) { toast(e.message, 'err') } finally { loading.value = false }
}

async function loadCandidates() {
  try {
    const r = await coldCandidates(filters)
    candidates.value = r.items || []
    const valid = new Set(candidates.value.map((x) => String(x.id)))
    selected.value = selected.value.filter((x) => valid.has(x))
  } catch (e) { toast(e.message, 'err') }
}

async function loadBatches() {
  try { batches.value = ((await coldBatches(30)) || {}).items || [] } catch (e) { batches.value = [] }
}

async function doSnapshot() {
  try { await capacitySnapshot(); toast(t('maint.arcSnapDone'), 'ok'); await load() } catch (e) { toast(e.message, 'err') }
}

async function doPlan() {
  if (!form.target_root.trim()) { toast(t('maint.arcNeedRoot'), 'err'); return }
  if (!selectedIds.value.length) { toast(t('maint.arcNeedSel'), 'err'); return }
  try {
    busy.value = true
    plan.value = await coldPlan({ movie_ids: selectedIds.value,
      target_root: form.target_root.trim(), mode: form.mode })
    restorePlanData.value = null
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doRestorePlan() {
  let ids = selectedIds.value
  if (!ids.length) {
    try {
      const r = await coldCandidates({ include_cold: true, limit: 300 })
      ids = (r.items || []).filter((x) => x.cold_at).map((x) => x.id)
    } catch (e) { toast(e.message, 'err'); return }
  }
  if (!ids.length) { toast(t('maint.arcNoCold'), 'err'); return }
  try {
    busy.value = true
    restorePlanData.value = await coldRestorePlan({ movie_ids: ids,
      target_root: form.restore_root, mode: form.mode })
    plan.value = null
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function doStart(p) {
  if (!p || !p.token) return
  if (!p.space_ok) { toast(t('maint.arcNoSpace'), 'err'); return }
  try {
    busy.value = true
    await coldStart(p.token)
    plan.value = null
    restorePlanData.value = null
    startPoll()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

function startPoll() {
  if (timer) return
  timer = setInterval(async () => {
    try {
      const st = await coldState()
      Object.assign(job, st)
      if (!st.running) {
        stopPoll()
        await load()
        toast(st.message || 'OK', st.failed ? 'err' : 'ok')
      }
    } catch (e) { stopPoll() }
  }, 1000)
}
function stopPoll() { if (timer) { clearInterval(timer); timer = null } }

async function doCancel() {
  try { await coldCancel(); toast(t('maint.arcCancelHint'), 'ok') } catch (e) { toast(e.message, 'err') }
}

async function doUndo(b) {
  const ok = await confirmDialog(t('maint.arcUndo'), t('maint.arcUndoHint', { n: b.count }), { danger: true })
  if (!ok) return
  try {
    busy.value = true
    const r = await coldUndo(b.id)
    toast(t('maint.arcUndoDone', { n: r.restored }), r.failed && r.failed.length ? 'err' : 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

onMounted(load)
onBeforeUnmount(stopPoll)
</script>

<template>
  <div>
    <!-- ============ 容量视图 ============ -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('maint.arcCapTitle') }} <span class="sub">{{ $t('maint.arcCapSub') }}</span>
      </div>
      <div class="panel-body">
        <div class="arc-stats">
          <div class="arc-stat"><strong>{{ fmtSize(cap.totals.media_bytes) }}</strong><span>{{ $t('maint.arcTotal') }}</span></div>
          <div class="arc-stat"><strong>{{ fmtSize(cap.totals.hot_bytes) }}</strong><span>{{ $t('maint.arcHot') }}</span></div>
          <div class="arc-stat"><strong>{{ fmtSize(cap.totals.cold_bytes) }}</strong><span>{{ $t('maint.arcCold') }}</span></div>
          <div class="arc-stat"><strong>{{ fmtSize(cap.totals.free_bytes) }}</strong><span>{{ $t('maint.arcFree') }}</span></div>
          <div class="arc-stat"><strong>{{ cap.totals.title_count || 0 }}</strong><span>{{ $t('maint.arcTitles') }}</span></div>
        </div>
        <div v-if="cap.redundancy && cap.redundancy.groups" class="hint arc-dup">
          {{ $t('maint.arcDupHint', { n: cap.redundancy.groups, size: fmtSize(cap.redundancy.wasted_bytes) }) }}
        </div>
        <div class="hstack arc-ops">
          <button class="btn tiny ghost" :disabled="busy" @click="doSnapshot">{{ $t('maint.arcSnapBtn') }}</button>
          <span v-if="cap.cold && cap.cold.offline && cap.cold.offline.length" class="hint arc-warn">
            {{ $t('maint.arcColdOffline', { n: cap.cold.offline.length }) }}
          </span>
        </div>

        <div class="arc-vols">
          <div v-for="v in cap.volumes" :key="v.key" class="arc-vol">
            <div class="arc-vol-head">
              <strong class="ellipsis">{{ v.label }}</strong>
              <span v-if="v.state !== 'ok'" class="badge">{{ v.state }}</span>
            </div>
            <div class="arc-bar"><i :style="{ width: pctText(v.percent) }"></i></div>
            <div class="hint">
              {{ $t('maint.arcUsed') }} {{ pctText(v.percent) }} ·
              {{ $t('maint.arcFree') }} {{ fmtSize(v.free) }} / {{ fmtSize(v.total) }}
            </div>
            <div class="hint">
              {{ $t('maint.arcMedia') }} {{ fmtSize(v.media_bytes) }}
              <template v-if="v.cold_bytes">（{{ $t('maint.arcCold') }} {{ fmtSize(v.cold_bytes) }}）</template>
            </div>
            <div class="hint ellipsis" :title="v.roots.join(' · ')">{{ v.roots.join(' · ') }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- 占用排行 -->
    <div class="panel">
      <div class="panel-head">{{ $t('maint.arcRankTitle') }}</div>
      <div class="panel-body">
        <div class="btn-group arc-rank-tabs">
          <button v-for="k in ['by_folder','by_studio','by_year','by_resolution','by_actress','largest']"
                  :key="k" class="btn tiny" :class="{ active: rankKind === k }" @click="rankKind = k">
            {{ kindLabel(k) }}
          </button>
        </div>
        <table class="arc-table">
          <thead><tr><th>{{ $t('maint.arcName') }}</th><th>{{ $t('maint.arcMedia') }}</th><th>{{ $t('maint.arcCount') }}</th></tr></thead>
          <tbody>
            <tr v-for="(r, i) in rankRows" :key="i">
              <td class="ellipsis">{{ r.name }} <span v-if="r.cold" class="badge">{{ $t('flag.coldShort') }}</span></td>
              <td class="num">{{ fmtSize(r.bytes) }}</td>
              <td class="num">{{ r.count }}</td>
            </tr>
            <tr v-if="!rankRows.length"><td colspan="3" class="hint">{{ $t('maint.arcEmpty') }}</td></tr>
          </tbody>
        </table>
        <div v-if="cap.history && cap.history.length" class="arc-history">
          <div class="hint">{{ $t('maint.arcTrend') }}</div>
          <div v-for="h in cap.history.slice(-8)" :key="h.captured_at" class="hint">
            {{ h.captured_at }} · {{ $t('maint.arcMedia') }} {{ fmtSize(h.media_bytes) }} ·
            {{ $t('maint.arcCold') }} {{ fmtSize(h.cold_bytes) }} ·
            {{ $t('maint.arcFree') }} {{ fmtSize(h.free_bytes) }}
          </div>
        </div>
      </div>
    </div>

    <!-- ============ 冷归档 ============ -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('maint.arcTitle') }} <span class="sub">{{ $t('maint.arcSub') }}</span>
      </div>
      <div class="panel-body">
        <div v-if="running" class="arc-progress">
          <div class="arc-bar"><i :style="{ width: Math.max(0, Math.min(100, Number(job.percent) || 0)) + '%' }"></i></div>
          <span class="hint">{{ job.message }} · {{ job.percent }}%</span>
          <button class="btn tiny ghost" @click="doCancel">{{ $t('maint.arcCancel') }}</button>
        </div>

        <div class="field-row arc-filter">
          <label>{{ $t('maint.arcIdleDays') }}</label>
          <input class="inp" type="number" min="0" v-model.number="filters.days_since_watch" style="width:86px" />
          <label>{{ $t('maint.arcMinRating') }}</label>
          <input class="inp" type="number" min="0" max="10" step="0.5" v-model.number="filters.min_rating" style="width:76px" />
          <label>{{ $t('maint.arcMinSize') }} MB</label>
          <input class="inp" type="number" min="0" v-model.number="filters.min_size_mb" style="width:86px" />
          <label class="toggle"><input type="checkbox" v-model="filters.include_cold" /><span class="track"></span></label>
          <span>{{ $t('maint.arcShowCold') }}</span>
          <button class="btn tiny ghost" :disabled="busy || running" @click="loadCandidates">{{ $t('maint.arcFind') }}</button>
        </div>

        <div class="hstack arc-ops">
          <button class="btn tiny ghost" :disabled="busy || running" @click="selectAll">{{ $t('maint.arcSelAll') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running" @click="clearSel">{{ $t('maint.arcSelNone') }}</button>
          <span class="hint">{{ $t('maint.arcSelected', { n: selected.length, size: fmtSize(selectedBytes) }) }}</span>
        </div>

        <div class="arc-list">
          <label v-for="m in candidates" :key="m.id" class="arc-item">
            <input type="checkbox" :checked="isSelected(m.id)" @change="toggle(m.id)" />
            <span class="arc-code">{{ m.code || '—' }}</span>
            <span class="arc-title ellipsis">{{ m.title || $t('maint.arcNoTitle') }}</span>
            <span v-if="m.cold_at" class="badge">{{ $t('flag.coldShort') }}</span>
            <span v-if="m.idle_days !== null" class="hint">{{ m.idle_days }}d</span>
            <span class="num">{{ fmtSize(m.size) }}</span>
          </label>
          <p v-if="!candidates.length && !loading" class="hint">{{ $t('maint.arcEmpty') }}</p>
        </div>

        <div class="field-row arc-form">
          <label>{{ $t('maint.arcTarget') }}</label>
          <input class="inp" v-model="form.target_root" list="arc-roots" style="flex:1;min-width:180px"
                 :placeholder="$t('maint.arcTargetPh')" />
          <datalist id="arc-roots">
            <option v-for="r in rootOptions" :key="r" :value="r" />
          </datalist>
          <label>{{ $t('maint.arcMode') }}</label>
          <select class="inp" v-model="form.mode" style="width:110px">
            <option value="move">{{ $t('maint.orgModeMove') }}</option>
            <option value="copy">{{ $t('maint.orgModeCopy') }}</option>
            <option value="hardlink">{{ $t('maint.orgModeHardlink') }}</option>
          </select>
          <button class="btn tiny primary" :disabled="busy || running" @click="doPlan">{{ $t('maint.arcPreview') }}</button>
          <button class="btn tiny ghost" :disabled="busy || running || !cap.cold.movie_count" @click="doRestorePlan">
            {{ $t('maint.arcRestorePlan') }}
          </button>
          <select class="inp" v-model="form.restore_root" style="width:150px" :title="$t('maint.arcRestoreRoot')">
            <option value="__origin__">{{ $t('maint.arcRestoreOrigin') }}</option>
            <option v-for="r in rootOptions" :key="r" :value="r">{{ r }}</option>
          </select>
        </div>
        <p class="hint">{{ $t('maint.arcModeHint') }}</p>

        <div v-if="plan || restorePlanData" class="arc-plan">
          <div class="arc-plan-head">
            <strong>{{ restorePlanData ? $t('maint.arcRestoreConfirm') : $t('maint.arcConfirm') }}</strong>
            <button class="btn tiny primary" :disabled="busy || running || !(plan || restorePlanData).space_ok"
                    @click="doStart(plan || restorePlanData)">{{ $t('maint.arcExecute') }}</button>
          </div>
          <div class="hint">
            {{ $t('maint.arcPlanInfo', { n: (plan || restorePlanData).total,
              size: fmtSize((plan || restorePlanData).bytes),
              free: fmtSize((plan || restorePlanData).free_bytes),
              skipped: (plan || restorePlanData).skipped }) }}
          </div>
          <div v-if="!(plan || restorePlanData).space_ok" class="hint arc-warn">{{ $t('maint.arcNoSpace') }}</div>
          <div v-for="(it, i) in (plan || restorePlanData).items.slice(0, 10)" :key="i" class="hint ellipsis">
            {{ it.code }} · {{ it.src }} → {{ it.dst }}
          </div>
        </div>
      </div>
    </div>

    <!-- 批次记录 / 撤销 -->
    <div class="panel">
      <div class="panel-head">{{ $t('maint.arcBatches') }}</div>
      <div class="panel-body">
        <div v-for="b in batches" :key="b.id" class="arc-batch">
          <div class="arc-batch-main">
            <strong>{{ b.action === 'archive' ? $t('maint.arcActionArchive') : $t('maint.arcActionRestore') }}</strong>
            <span class="hint">{{ b.created_at }} · {{ b.count }} {{ $t('maint.arcFiles') }} · {{ fmtSize(b.bytes) }} · {{ b.note }}</span>
          </div>
          <button v-if="!b.undone_at" class="btn tiny ghost" :disabled="busy || running" @click="doUndo(b)">
            {{ $t('maint.arcUndo') }}
          </button>
          <span v-else class="hint">{{ $t('maint.arcUndone') }}</span>
        </div>
        <p v-if="!batches.length" class="hint">{{ $t('maint.arcNoBatches') }}</p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.arc-stats { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 10px; }
.arc-stat { flex: 1; min-width: 110px; padding: 8px 10px; border-radius: var(--r-sm); background: var(--c-surface-2); display: flex; flex-direction: column; gap: 2px; }
.arc-stat strong { font-size: var(--fs-md); }
.arc-stat span, .arc-history, .arc-dup { font-size: var(--fs-xs); color: var(--c-text-3); }
.arc-ops { gap: 8px; flex-wrap: wrap; margin: 8px 0; }
.arc-vols { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 8px; margin-top: 10px; }
.arc-vol { padding: 10px; border-radius: var(--r-sm); border: 1px solid var(--c-line); background: var(--c-surface-2); display: flex; flex-direction: column; gap: 4px; }
.arc-vol-head { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
.arc-bar { height: 6px; border-radius: 3px; background: var(--c-surface-3, var(--c-surface-2)); overflow: hidden; }
.arc-bar > i { display: block; height: 100%; background: var(--c-primary); transition: width .3s ease; }
.arc-rank-tabs { margin-bottom: 10px; flex-wrap: wrap; }
.arc-table { width: 100%; border-collapse: collapse; font-size: var(--fs-sm); }
.arc-table th { text-align: left; font-weight: 500; color: var(--c-text-3); padding: 5px 6px; border-bottom: 1px solid var(--c-line); }
.arc-table td { padding: 5px 6px; border-bottom: 1px dashed var(--c-line); }
.arc-table .num { text-align: right; font-variant-numeric: tabular-nums; }
.arc-history { margin-top: 10px; display: flex; flex-direction: column; gap: 3px; }
.arc-progress { display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px; }
.arc-filter, .arc-form { flex-wrap: wrap; gap: 8px; align-items: center; }
.arc-list { max-height: 260px; overflow-y: auto; border: 1px solid var(--c-line); border-radius: var(--r-sm); margin: 8px 0; }
.arc-item { display: flex; align-items: center; gap: 8px; padding: 5px 8px; border-bottom: 1px dashed var(--c-line); cursor: pointer; font-size: var(--fs-sm); }
.arc-item:last-child { border-bottom: 0; }
.arc-item:hover { background: var(--c-surface-2); }
.arc-code { font-family: 'JetBrains Mono', monospace; color: var(--c-primary-h); flex: none; }
.arc-title { flex: 1; min-width: 80px; color: var(--c-text-2); }
.arc-item .num { flex: none; font-variant-numeric: tabular-nums; }
.arc-plan, .arc-batch { margin-top: 10px; padding: 10px; border-radius: var(--r-sm); border: 1px solid var(--c-line); background: var(--c-surface-2); display: flex; flex-direction: column; gap: 4px; }
.arc-plan-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.arc-warn { color: var(--c-warn, #d29922); }
.arc-batch { flex-direction: row; align-items: center; justify-content: space-between; }
.arc-batch-main { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
</style>
