<script setup>
import { ref, computed, onMounted } from 'vue'
import { listTrash, restoreTrash, purgeTrash } from '../../api.js'
import { toast, confirmDialog, fmtSize } from '../../utils.js'
import { t } from '../../i18n/index.js'

const items = ref([])
const keepDays = ref(30)
const loading = ref(false)
const busy = ref(0)
const onlyRestorable = ref(false)

async function load() {
  loading.value = true
  try {
    const r = await listTrash(200)
    items.value = (r && r.items) || []
    keepDays.value = Number(r && r.keep_days) || 30
  } catch (e) { toast(e.message, 'err') } finally { loading.value = false }
}
const shown = computed(() => (onlyRestorable.value ? items.value.filter((x) => x.restorable) : items.value))
const restorableCount = computed(() => items.value.filter((x) => x.restorable).length)

const MODE_LABEL = { app: 'maint.trashModeApp', system: 'maint.trashModeSystem', permanent: 'maint.trashModePermanent' }
function modeLabel(m) { return t(MODE_LABEL[m] || 'maint.trashModeApp') }

async function doRestore(it) {
  busy.value = it.id
  try {
    const r = await restoreTrash(it.id)
    if (r && r.ok) {
      toast(t('maint.trashRestoredMsg', { path: r.path || '' }), 'ok')
      await load()
    } else {
      toast((r && r.message) || t('maint.trashRestoreFail'), 'err')
    }
  } catch (e) { toast(e.message, 'err') } finally { busy.value = 0 }
}

async function doPurge() {
  const ok = await confirmDialog(t('maint.trashPurgeTitle'),
    t('maint.trashPurgeDesc', { d: keepDays.value }), { danger: true })
  if (!ok) return
  try {
    const r = await purgeTrash()
    toast(t('maint.trashPurgeDone', { n: (r && r.removed) || 0 }), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') }
}

onMounted(load)
</script>

<template>
  <div class="trash">
    <div class="panel">
      <div class="panel-head">
        {{ $t('maint.trashTitle') }}
        <span class="sub">{{ $t('maint.trashSub', { d: keepDays }) }}</span>
        <div class="spacer"></div>
        <label class="chk">
          <input type="checkbox" v-model="onlyRestorable" />
          <span>{{ $t('maint.trashOnlyRestorable') }}（{{ restorableCount }}）</span>
        </label>
        <button class="btn tiny" :disabled="loading" @click="load">{{ $t('maint.missRefresh') }}</button>
        <button class="btn tiny danger" :disabled="loading" @click="doPurge">{{ $t('maint.trashPurgeBtn') }}</button>
      </div>
      <div class="panel-body">
        <div v-if="loading && !items.length" class="empty compact"><span class="spinner large"></span></div>
        <p v-else-if="!shown.length" class="muted sm">{{ $t('maint.trashEmpty') }}</p>
        <ul v-else class="tr-list">
          <li v-for="it in shown" :key="it.id" class="tr-item" :class="{ restored: it.restored_at }">
            <div class="tr-main">
              <div class="tr-line">
                <b v-if="it.code" class="badge code">{{ it.code }}</b>
                <span class="tr-title ellipsis" :title="it.title">{{ it.title || '—' }}</span>
                <span class="badge" :class="it.mode === 'app' ? 'accent' : it.mode === 'permanent' ? 'err' : ''">{{ modeLabel(it.mode) }}</span>
                <span class="tr-size muted sm">{{ fmtSize(it.size) }}</span>
              </div>
              <div class="tr-path ellipsis" :title="it.path">{{ it.path }}</div>
              <div class="tr-meta muted sm">
                {{ $t('maint.trashDeletedAt') }}：{{ it.deleted_at }}
                <template v-if="it.restored_at"> · {{ $t('maint.trashRestoredAt') }}：{{ it.restored_at }}</template>
              </div>
            </div>
            <div class="tr-actions">
              <button v-if="it.restorable" class="btn tiny primary" :disabled="busy === it.id" @click="doRestore(it)">
                {{ busy === it.id ? $t('maint.checking') : $t('maint.trashRestore') }}
              </button>
              <span v-else-if="it.restored_at" class="muted sm">{{ $t('maint.trashRestored') }}</span>
              <span v-else-if="it.mode === 'system'" class="muted sm">{{ $t('maint.trashSystemHint') }}</span>
              <span v-else class="muted sm">{{ $t('maint.trashGone') }}</span>
            </div>
          </li>
        </ul>
      </div>
    </div>
  </div>
</template>

<style scoped>
.trash { display: flex; flex-direction: column; gap: var(--sp-4); }
.trash .chk { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-xs); color: var(--c-text-2); }
.tr-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
.tr-item { display: flex; align-items: center; gap: var(--sp-3); padding: var(--sp-2) var(--sp-3); border-radius: var(--r-md); background: var(--c-surface-2); border: 1px solid var(--c-line); }
.tr-item.restored { opacity: .6; }
.tr-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.tr-line { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
.tr-title { font-size: var(--fs-sm); color: var(--c-text); max-width: 420px; }
.tr-path { font-family: var(--font-mono, monospace); font-size: var(--fs-xs); color: var(--c-text-2); }
.tr-meta { font-size: var(--fs-xs); }
.tr-actions { flex: none; }
.badge.code { font-family: var(--font-mono, monospace); background: var(--c-accent-soft); color: var(--c-accent); }
.badge.accent { background: var(--c-accent-soft); color: var(--c-accent); }
.badge.err { background: var(--c-err-soft); color: var(--c-err); }
</style>
