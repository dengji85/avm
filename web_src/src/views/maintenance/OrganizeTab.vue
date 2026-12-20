<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount } from 'vue'
import { getConfig, organizePreview, organizeApply, organizeStatus, organizeCancel, organizeUndo, organizeLog } from '../../api.js'
import { toast, confirmDialog, fmtSize } from '../../utils.js'
import { t } from '../../i18n/index.js'

const roots = ref([])
const form = reactive({
  root: '',
  template: '{actress}/{code}',
  mode: 'move',
  subtitle: 'none',
})
const preview = ref(null)
const previewing = ref(false)
const applying = ref(false)
const job = reactive({ running: false, total: 0, done: 0, percent: 0, message: '', error: '', done_count: 0, failed: 0, fallback: 0 })
const logs = ref([])
let timer = null

const MODES = [
  { key: 'move', label: 'maint.orgModeMove' },
  { key: 'copy', label: 'maint.orgModeCopy' },
  { key: 'hardlink', label: 'maint.orgModeHardlink' },
  { key: 'symlink', label: 'maint.orgModeSymlink' },
]
const SUBTITLES = [
  { key: 'none', label: 'maint.orgSubNone' },
  { key: 'zh', label: 'maint.orgSubZh' },
  { key: 'all', label: 'maint.orgSubAll' },
]

async function loadRoots() {
  try {
    const c = await getConfig()
    roots.value = ((c && c.library && c.library.paths) || []).slice()
    if (!form.root && roots.value.length) form.root = roots.value[0]
  } catch (e) { /* 忽略 */ }
}
async function loadLogs() {
  try { logs.value = ((await organizeLog()) || {}).items || [] } catch (e) { logs.value = [] }
}

async function doPreview() {
  if (!form.root.trim() || !form.template.trim()) { toast(t('maint.orgNeedParams'), 'err'); return }
  previewing.value = true
  try {
    const r = await organizePreview({ root: form.root.trim(), template: form.template.trim(), mode: form.mode, subtitle: form.subtitle })
    preview.value = r
    toast(t('maint.orgPreviewDone', { n: r.total || 0 }), 'ok')
  } catch (e) { preview.value = null; toast(e.message, 'err') } finally { previewing.value = false }
}

function stopTimer() { if (timer) { clearInterval(timer); timer = null } }

async function poll() {
  try {
    const s = await organizeStatus()
    Object.assign(job, s)
    if (!s.running) {
      stopTimer()
      applying.value = false
      if (s.error) toast(t('maint.orgFailed') + '：' + s.error, 'err')
      else toast(s.message || t('maint.orgDone'), 'ok')
      await loadLogs()
      preview.value = null
    }
  } catch (e) { /* 忽略瞬时错误 */ }
}

async function doApply() {
  const n = (preview.value && preview.value.total) || 0
  if (!n) return
  const modeLabel = t((MODES.find((m) => m.key === form.mode) || MODES[0]).label)
  const ok = await confirmDialog(t('maint.orgApplyTitle'),
    t('maint.orgApplyDesc', { n, mode: modeLabel, root: form.root.trim() }), { danger: form.mode === 'move' })
  if (!ok) return
  applying.value = true
  try {
    await organizeApply({ root: form.root.trim(), template: form.template.trim(), mode: form.mode, subtitle: form.subtitle })
    stopTimer()
    timer = setInterval(poll, 1000)
    poll()
  } catch (e) { applying.value = false; toast(e.message, 'err') }
}

async function doCancel() {
  try { await organizeCancel() } catch (e) { /* 忽略 */ }
}

const lastUndoable = computed(() => (logs.value || []).find((x) => !x.undone_at))
async function doUndo() {
  const last = lastUndoable.value
  if (!last) return
  const ok = await confirmDialog(t('maint.orgUndoTitle'), t('maint.orgUndoDesc', { n: last.count || 0 }), { danger: true })
  if (!ok) return
  try {
    const r = await organizeUndo()
    toast(t('maint.orgUndoDone', { n: (r.restored || 0) + (r.removed || 0) }), 'ok')
    preview.value = null
    await loadLogs()
  } catch (e) { toast(e.message, 'err') }
}

onMounted(async () => { await loadRoots(); await loadLogs() })
onBeforeUnmount(stopTimer)
</script>

<template>
  <div class="org">
    <div class="panel">
      <div class="panel-head">
        {{ $t('maint.orgTitle') }}
        <span class="sub">{{ $t('maint.orgSub') }}</span>
        <div class="spacer"></div>
        <button v-if="lastUndoable" class="btn tiny" :disabled="job.running" @click="doUndo">
          {{ $t('maint.orgUndoBtn') }}（{{ lastUndoable.count }}）
        </button>
      </div>
      <div class="panel-body">
        <div class="field-row">
          <label>{{ $t('maint.orgRoot') }}</label>
          <input class="inp" v-model="form.root" list="org-roots" :placeholder="$t('maint.orgRootPh')" />
          <datalist id="org-roots">
            <option v-for="r in roots" :key="r" :value="r" />
          </datalist>
        </div>
        <div class="field-row">
          <label>{{ $t('maint.orgTemplate') }}</label>
          <input class="inp" v-model="form.template" placeholder="{actress}/{code}" />
        </div>
        <p class="muted sm org-hint">{{ $t('maint.orgTemplateHint') }}</p>
        <div class="field-row">
          <label>{{ $t('maint.orgMode') }}</label>
          <div class="btn-group">
            <button v-for="m in MODES" :key="m.key" class="btn tiny" :class="{ active: form.mode === m.key }"
                    :disabled="job.running" @click="form.mode = m.key">{{ $t(m.label) }}</button>
          </div>
        </div>
        <div class="field-row">
          <label>{{ $t('maint.orgSubtitle') }}</label>
          <div class="btn-group">
            <button v-for="s in SUBTITLES" :key="s.key" class="btn tiny" :class="{ active: form.subtitle === s.key }"
                    :disabled="job.running" @click="form.subtitle = s.key">{{ $t(s.label) }}</button>
          </div>
        </div>
        <p class="muted sm org-hint">{{ $t('maint.orgModeHint') }}</p>
      </div>
      <div class="panel-foot">
        <button class="btn" :disabled="previewing || job.running" @click="doPreview">
          {{ previewing ? $t('maint.checking') : $t('maint.orgPreview') }}
        </button>
        <button class="btn primary" :disabled="!preview || !preview.total || applying || job.running" @click="doApply">
          {{ job.running ? $t('maint.orgApplying') : $t('maint.orgApply') }}
        </button>
        <button v-if="job.running" class="btn danger" @click="doCancel">{{ $t('maint.orgCancel') }}</button>
      </div>
    </div>

    <div v-if="job.running || job.message" class="panel">
      <div class="panel-body">
        <div class="org-progress">
          <div class="bar"><i :style="{ width: (job.percent || 0) + '%' }"></i></div>
          <span class="muted sm">{{ job.message }}</span>
        </div>
      </div>
    </div>

    <div v-if="preview" class="panel">
      <div class="panel-head">
        {{ $t('maint.orgPlan') }}
        <span class="badge" :class="preview.total ? 'warn' : 'ok'">{{ preview.total }} {{ $t('maint.files') }}</span>
        <span v-if="preview.subtitle_count" class="muted sm">· {{ $t('maint.orgSubCount', { n: preview.subtitle_count }) }}</span>
      </div>
      <div class="panel-body">
        <p v-if="!preview.total" class="muted sm">{{ $t('maint.orgNothing') }}</p>
        <ul v-else class="org-list">
          <li v-for="(it, i) in preview.items" :key="i">
            <div class="org-src ellipsis" :title="it.src">{{ it.src }}</div>
            <div class="org-dst ellipsis" :title="it.dst">→ {{ it.dst }}</div>
            <div v-if="(it.subs || []).length" class="org-subs muted sm">
              + {{ it.subs.length }} {{ $t('maint.orgSubs') }}
            </div>
          </li>
        </ul>
        <p v-if="preview.truncated" class="muted sm">{{ $t('maint.orgTruncated', { n: 300 }) }}</p>
      </div>
    </div>

    <div v-if="logs.length" class="panel">
      <div class="panel-head">{{ $t('maint.orgHistory') }}</div>
      <div class="panel-body">
        <ul class="org-log">
          <li v-for="l in logs.slice(0, 10)" :key="l.id">
            <span class="mono">#{{ l.id }}</span>
            <span>{{ t((MODES.find((m) => m.key === l.mode) || MODES[0]).label) }}</span>
            <span class="muted sm">{{ l.count }} {{ $t('maint.files') }}</span>
            <span class="muted sm">{{ l.created_at }}</span>
            <span v-if="l.undone_at" class="badge ok">{{ $t('maint.orgUndone') }}</span>
            <span v-else class="badge accent">{{ $t('maint.orgCanUndo') }}</span>
          </li>
        </ul>
      </div>
    </div>
  </div>
</template>

<style scoped>
.org { display: flex; flex-direction: column; gap: var(--sp-4); }
.org .field-row { display: flex; align-items: center; gap: var(--sp-2); margin-bottom: var(--sp-2); flex-wrap: wrap; }
.org .field-row > label { width: 110px; flex: none; font-size: var(--fs-sm); color: var(--c-text-2); }
.org .inp { flex: 1; min-width: 220px; }
.org-hint { margin: -4px 0 var(--sp-2) 118px; }
.org-progress { display: flex; flex-direction: column; gap: 6px; }
.org-progress .bar { height: 6px; border-radius: 3px; background: var(--c-surface-3); overflow: hidden; }
.org-progress .bar i { display: block; height: 100%; background: var(--c-primary); transition: width .2s; }
.org-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 4px; max-height: 360px; overflow-y: auto; }
.org-list li { padding: 6px 8px; border-radius: var(--r-xs); background: var(--c-surface-2); font-size: var(--fs-xs); min-width: 0; }
.org-src { color: var(--c-text-2); font-family: var(--font-mono, monospace); }
.org-dst { color: var(--c-primary); font-family: var(--font-mono, monospace); }
.org-log { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 4px; }
.org-log li { display: flex; align-items: center; gap: var(--sp-2); font-size: var(--fs-sm); flex-wrap: wrap; }
</style>
