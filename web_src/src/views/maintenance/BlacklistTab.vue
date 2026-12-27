<script setup>
import { ref, reactive, onMounted } from 'vue'
import { blacklistList, blacklistAdd, blacklistUpdate, blacklistDelete } from '../../api.js'
import { toast, confirmDialog } from '../../utils.js'
import { t } from '../../i18n/index.js'

const items = ref([])
const kinds = ref(['actress', 'tag', 'keyword', 'regex'])
const form = reactive({ kind: 'keyword', pattern: '', note: '' })
const busy = ref(false)

async function load() {
  try {
    const r = await blacklistList()
    items.value = r.items || []
    if (Array.isArray(r.kinds) && r.kinds.length) kinds.value = r.kinds
  } catch (e) { toast(e.message, 'err') }
}
function kindLabel(k) { return t('blacklist.kind.' + k) }

async function add() {
  if (!form.pattern.trim()) return
  try {
    busy.value = true
    await blacklistAdd({ kind: form.kind, pattern: form.pattern.trim(), note: form.note.trim() })
    form.pattern = ''
    form.note = ''
    toast(t('blacklist.added'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') } finally { busy.value = false }
}

async function toggle(it) {
  try {
    await blacklistUpdate(it.id, { enabled: !it.enabled })
    await load()
  } catch (e) { toast(e.message, 'err'); await load() }
}

async function remove(it) {
  const ok = await confirmDialog(t('blacklist.removeTitle'), it.pattern + ' · ' + kindLabel(it.kind), { danger: true })
  if (!ok) return
  try {
    await blacklistDelete(it.id)
    toast(t('blacklist.removed'), 'ok')
    await load()
  } catch (e) { toast(e.message, 'err') }
}

onMounted(load)
</script>

<template>
  <div>
    <div class="panel">
      <div class="panel-head">
        {{ $t('blacklist.title') }} <span class="sub">{{ $t('blacklist.sub') }}</span>
      </div>
      <div class="panel-body">
        <p class="hint">{{ $t('blacklist.hint') }}</p>
        <div class="hstack bl-form">
          <select class="inp" v-model="form.kind" style="width:130px">
            <option v-for="k in kinds" :key="k" :value="k">{{ kindLabel(k) }}</option>
          </select>
          <input class="inp" v-model="form.pattern" :placeholder="$t('blacklist.patternPh')"
                 @keydown.enter.prevent="add" />
          <input class="inp" v-model="form.note" :placeholder="$t('blacklist.notePh')" style="max-width:180px" />
          <button class="btn tiny primary" :disabled="busy || !form.pattern.trim()" @click="add">
            {{ $t('blacklist.add') }}
          </button>
        </div>
        <p v-if="!items.length" class="hint">{{ $t('blacklist.empty') }}</p>
        <div v-else class="bl-list">
          <div v-for="it in items" :key="it.id" class="bl-row" :class="{ off: !it.enabled }">
            <span class="badge">{{ kindLabel(it.kind) }}</span>
            <span class="bl-pattern" :title="it.pattern">{{ it.pattern }}</span>
            <span class="hint bl-note" :title="it.note">{{ it.note }}</span>
            <span class="spacer"></span>
            <label class="toggle">
              <input type="checkbox" :checked="it.enabled" @change="toggle(it)" /><span class="track"></span>
            </label>
            <button class="btn tiny ghost" @click="remove(it)">{{ $t('common.delete') }}</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.bl-form { gap: 8px; flex-wrap: wrap; margin: 10px 0; }
.bl-form .inp { flex: 1; min-width: 150px; max-width: 300px; }
.bl-list { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
.bl-row { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 8px; border: 1px solid var(--c-line); background: var(--c-surface-2); flex-wrap: wrap; }
.bl-row.off { opacity: .6; }
.bl-pattern { font-family: 'JetBrains Mono', monospace; color: var(--c-primary-h); overflow-wrap: anywhere; }
.bl-note { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
