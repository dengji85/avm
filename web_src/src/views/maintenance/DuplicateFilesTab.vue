<script setup>
/**
 * 重复清理 → 重复文件。
 * 这里集中处理文件级的重复：
 * 1) 首尾采样快速查重：内容完全相同 + 同番号多版本（只看本地实体文件）；
 * 2) 全文件 SHA256 副本：逐字节完全相同的副本，可硬链接整合或删除（可撤销）。
 * 影片级的重复合并与封面相似查重在「重复影片」子页。
 */
import { ref, onMounted, onBeforeUnmount } from 'vue'
import {
  getDedup, resolveDedup, integrityDuplicates, integrityConsolidate,
  integrityBatches, integrityUndo, integrityState,
} from '../../api.js'
import { toast, confirmDialog, fmtSize } from '../../utils.js'
import { t } from '../../i18n/index.js'

const dedup = ref(null)
const dedupLoading = ref(false)
const dedupBusy = ref(false)

const groups = ref([])
const batches = ref([])
const hashLoading = ref(false)
const hashBusy = ref(false)
const running = ref(false)
const job = ref({ percent: 0, message: '', action: '' })
let pollTimer = null

async function runDedup() {
  dedupLoading.value = true
  try {
    dedup.value = await getDedup()
    toast(t('maint.detectDone'), 'ok')
  } catch (e) { toast(e.message, 'err') } finally { dedupLoading.value = false }
}

function toastCleaned(r) {
  const failed = (r && r.failed) || []
  if (failed.length) {
    toast(t('maint.cleanPartial', { n: (r && r.removed) || 0, m: failed.length }), 'err')
    return
  }
  toast(t('maint.cleaned', { n: (r && r.removed) || 0 }), 'ok')
}

async function keepFile(kind, fileId, group) {
  const ok = await confirmDialog(t('maint.keepFileTitle'),
    t('maint.keepFileDesc', { n: (group.files || []).length - 1 }),
    { danger: true, okText: t('maint.confirmClean') })
  if (!ok) return
  try {
    const body = { kind, keep_file_id: fileId, delete_files: true }
    let r = await resolveDedup(body)
    if (r && r.requires_confirm) {
      const ok2 = await confirmDialog(t('maint.dropOriginalTitle'),
        t('maint.dropOriginalDesc', { n: (r.original_files || []).length }),
        { danger: true, okText: t('maint.confirmClean') })
      if (!ok2) return
      r = await resolveDedup({ ...body, confirm_drop_original: true })
    }
    if (!r || r.ok === false) {
      toast((r && r.message) || t('maint.cleanFailed'), 'err')
      return
    }
    toastCleaned(r)
    await runDedup()
  } catch (e) { toast(e.message, 'err') }
}

const VERSION_LABEL_KEYS = {
  original: 'maint.versionOriginal', ltx: 'maint.versionLtx',
  subtitle: 'maint.versionSubtitle', uncensored: 'maint.versionUncensored',
  leak: 'maint.versionLeak', '4k': 'maint.version4k', vr: 'maint.versionVr',
  part: 'maint.volume',
}
function versionLabel(k) { return t(VERSION_LABEL_KEYS[k] || k) }
function versionTone(k) {
  if (k === 'original') return 'ok'
  if (k === 'ltx' || k === 'uncensored' || k === 'leak') return 'warn'
  if (k === '4k') return 'accent'
  return ''
}

async function loadHash() {
  hashLoading.value = true
  try {
    const [d, b] = await Promise.all([integrityDuplicates(), integrityBatches(40)])
    groups.value = d.groups || []
    // 这里只展示副本整合批次；修复批次保留在「坏片巡检」里
    batches.value = (b.items || []).filter((x) => x.action === 'hardlink' || x.action === 'delete')
  } catch (e) { toast(e.message, 'err') } finally { hashLoading.value = false }
}

function stopPoll() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null } }
function startPoll() {
  if (pollTimer) return
  pollTimer = setInterval(async () => {
    try {
      const st = await integrityState()
      job.value = st
      running.value = !!st.running
      if (!st.running) {
        stopPoll()
        hashBusy.value = false
        if (st.message) toast(st.message, st.phase === 'error' ? 'err' : 'ok')
        await loadHash()
      }
    } catch (e) { stopPoll(); running.value = false; hashBusy.value = false }
  }, 900)
}

async function doConsolidate(g, action) {
  const n = g.files.length - 1
  const keep = g.files.find((f) => f.id === g.keep_file_id)?.path || ''
  const desc = t('int.consolidateHint', { n, size: fmtSize(g.wasted_bytes), keep })
  const ok = await confirmDialog(action === 'hardlink' ? t('int.hardlinkGo') : t('int.deleteGo'),
    desc, { danger: action === 'delete' })
  if (!ok) return
  try {
    hashBusy.value = true
    await integrityConsolidate({
      action,
      groups: [{
        keep_file_id: g.keep_file_id,
        remove_file_ids: g.files.filter((f) => f.id !== g.keep_file_id).map((f) => f.id),
      }],
    })
    running.value = true
    startPoll()
  } catch (e) { hashBusy.value = false; toast(e.message, 'err') }
}

async function doUndo(b) {
  const ok = await confirmDialog(t('int.undo'), t('int.undoHint', { n: b.count }), { danger: true })
  if (!ok) return
  try {
    hashBusy.value = true
    const r = await integrityUndo(b.id)
    toast(t('int.undoDone', { n: r.restored }), r.failed ? 'err' : 'ok')
    await loadHash()
  } catch (e) { toast(e.message, 'err') } finally { hashBusy.value = false }
}

onMounted(async () => {
  await loadHash()
  try {
    const st = await integrityState()
    job.value = st
    running.value = !!st.running
    if (st.running) startPoll()
  } catch (e) { /* 后台任务状态读不到不影响本页 */ }
})
onBeforeUnmount(stopPoll)
</script>

<template>
  <div class="df">
    <!-- 快速查重：首尾采样 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('maint.dedupTitle') }}
        <span class="sub">{{ $t('maint.dedupSub') }}</span>
        <div class="spacer"></div>
        <button class="btn tiny" :disabled="dedupLoading || dedupBusy" @click="runDedup">
          {{ dedupLoading ? $t('maint.checking') : (dedup ? $t('maint.rerunDetect') : $t('maint.detectDup')) }}
        </button>
      </div>
      <div class="panel-body">
        <div v-if="!dedup && !dedupLoading" class="empty compact"><div class="desc">{{ $t('maint.clickToDedup') }}</div></div>
        <div v-else-if="dedupLoading" class="empty compact"><span class="spinner large"></span></div>
        <template v-else>
          <div class="dd-sec">
            <div class="dd-h">{{ $t('maint.exactSame') }} <span class="badge" :class="dedup.exact_groups ? 'warn' : 'ok'">{{ dedup.exact_groups || 0 }} {{ $t('maint.groups') }} · {{ $t('maint.canClean') }} {{ dedup.exact_redundant || 0 }} {{ $t('maint.files') }}</span></div>
            <p v-if="!(dedup.exact || []).length" class="muted sm">{{ $t('maint.noExactDup') }}</p>
            <div v-for="(g, gi) in dedup.exact || []" :key="'e' + gi" class="dd-group">
              <div class="dg-head">{{ fmtSize(g.size) }} × {{ (g.files || []).length }} {{ $t('maint.files') }}</div>
              <div v-for="f in g.files" :key="f.id" class="dg-file">
                <span class="dg-path ellipsis" :title="f.path">{{ f.path }}</span>
                <span class="badge">{{ f.resolution || '—' }}</span>
                <button class="btn tiny" @click="keepFile('exact', f.id, g)">{{ $t('maint.keepThis') }}</button>
              </div>
            </div>
          </div>
          <div class="dd-sec">
            <div class="dd-h">{{ $t('maint.sameCodeVer') }} <span class="badge" :class="dedup.version_groups ? 'accent' : 'ok'">{{ dedup.version_groups || 0 }} {{ $t('maint.groups') }} · {{ $t('maint.canMerge') }} {{ dedup.version_redundant || 0 }} {{ $t('maint.files') }}</span></div>
            <p v-if="!(dedup.version || []).length" class="muted sm">{{ $t('maint.noVersionDup') }}</p>
            <div v-for="(g, gi) in dedup.version || []" :key="'v' + gi" class="dd-group" :class="{ 'mp': g.multi_part }">
              <div class="dg-head"><b class="badge code">{{ g.code || '?' }}</b> {{ g.title || '' }}
                <span v-if="g.multi_part" class="badge mp" :title="$t('maint.volumeTip')">{{ $t('maint.volume') }}</span>
              </div>
              <div v-for="f in g.files" :key="f.id" class="dg-file"
                   :class="{ recommended: f.id === g.recommended_file_id }">
                <span class="dg-path ellipsis" :title="f.path">{{ f.path }}</span>
                <span class="badge">{{ f.resolution || '—' }}</span>
                <span v-for="lb in f.labels || []" :key="lb" class="badge" :class="versionTone(lb)">{{ versionLabel(lb) }}</span>
                <span v-if="f.id === g.recommended_file_id" class="badge ok">{{ $t('maint.recommendedKeep') }}</span>
                <button v-if="!g.multi_part" class="btn tiny" @click="keepFile('version', f.id, g)">{{ $t('maint.keepThis') }}</button>
                <span v-else class="muted sm">{{ $t('maint.volume') }}</span>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>

    <!-- 完全同内容副本：整文件 SHA256 -->
    <div class="panel">
      <div class="panel-head">
        {{ $t('int.dupTitle') }}
        <span class="sub">{{ $t('int.dupSub') }}</span>
        <div class="spacer"></div>
        <button class="btn tiny" :disabled="hashLoading || running" @click="loadHash">
          {{ hashLoading ? $t('maint.checking') : $t('maint.missRefresh') }}
        </button>
      </div>
      <div class="panel-body">
        <div v-if="running" class="int-progress">
          <div class="int-bar"><i :style="{ width: Math.max(0, Math.min(100, Number(job.percent) || 0)) + '%' }"></i></div>
          <span class="hint">{{ job.message }} · {{ job.percent }}%</span>
        </div>
        <p class="hint df-hint">{{ $t('maint.dupHashHint') }}</p>
        <p v-if="!groups.length && !hashLoading" class="hint">{{ $t('int.noDups') }}</p>
        <div v-for="(g, gi) in groups" :key="gi" class="int-group">
          <div class="int-group-head">
            <strong>{{ String(g.hash || '').slice(0, 12) }} · {{ fmtSize(g.size) }} × {{ g.files.length }}</strong>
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
            <button class="btn tiny primary" :disabled="hashBusy || running || !g.same_volume"
                    :title="g.same_volume ? '' : $t('int.crossVolHint')"
                    @click="doConsolidate(g, 'hardlink')">{{ $t('int.hardlinkGo') }}</button>
            <button class="btn tiny danger" :disabled="hashBusy || running"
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
            <strong>{{ b.action === 'hardlink' ? $t('int.hardlinkGo') : $t('int.deleteGo') }}</strong>
            <span class="hint"> · {{ b.created_at }} · {{ b.count }} {{ $t('int.files') }} · {{ fmtSize(b.freed_bytes) }}</span>
          </div>
          <button v-if="!b.undone_at" class="btn tiny ghost" :disabled="hashBusy || running" @click="doUndo(b)">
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
.df { display: flex; flex-direction: column; gap: var(--sp-4); }
.df-hint { margin: 0 0 var(--sp-2); }
.dd-sec { margin-bottom: var(--sp-4); }
.dd-h { display: flex; align-items: center; gap: var(--sp-2); font-weight: 600; margin-bottom: var(--sp-2); flex-wrap: wrap; }
.dd-group { margin-bottom: var(--sp-3); border: 1px solid var(--c-line); border-radius: var(--r-md); overflow: hidden; }
.dg-head { padding: var(--sp-2) var(--sp-3); background: var(--c-surface-2); font-size: var(--fs-sm); display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.dg-file { display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-2) var(--sp-3); border-top: 1px solid var(--c-line); font-size: var(--fs-sm); }
.dg-file.recommended { background: var(--c-primary-soft); }
.dg-path { flex: 1; min-width: 0; color: var(--c-text-2); font-family: 'JetBrains Mono', monospace; font-size: var(--fs-xs); }
.int-progress { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.int-bar { height: 6px; border-radius: 3px; background: var(--c-surface-3, var(--c-surface-2)); overflow: hidden; }
.int-bar > i { display: block; height: 100%; background: var(--c-primary); transition: width .3s ease; }
.int-acts { gap: 8px; flex-wrap: wrap; }
.int-group, .int-batch { margin-top: 8px; padding: 9px 10px; border-radius: var(--r-sm); border: 1px solid var(--c-line); background: var(--c-surface-2); }
.int-batch { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.int-code { font-family: 'JetBrains Mono', monospace; color: var(--c-primary-h); margin: 0 6px; }
.int-group { display: flex; flex-direction: column; gap: 5px; }
.int-group-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.int-file { display: flex; align-items: center; gap: 6px; font-size: var(--fs-sm); }
.int-file > span:last-child { color: var(--c-text-2); }
</style>
