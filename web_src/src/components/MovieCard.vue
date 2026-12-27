<script setup>
import { computed, ref } from 'vue'
import { state, openMoviePlayer, applyFacet } from '../state.js'
import { coverThumbUrl, toggleFlag } from '../api.js'
import { coverFallback, fmtMin, fmtSize, toast, qualityTag } from '../utils.js'
import { t } from '../i18n/index.js'
import AddToCollectionBtn from './AddToCollectionBtn.vue'

const props = defineProps({
  movie: { type: Object, required: true },
  selectable: { type: Boolean, default: true },
  mode: { type: String, default: 'grid' }, // 'grid' | 'waterfall'
  reason: { type: String, default: '' },   // 推荐理由（猜你喜欢场景，可选）
})
const emit = defineEmits(['open', 'changed'])

const m = computed(() => props.movie)
const loaded = ref(false)
// 始终通过 id 向后端请求封面：后端无图时 404，由 @error 回退占位。
// 不再依赖列表 item 的 cover 字段（详情页走单独接口，列表字段可能未携带，导致有封面却不显示）。
// 卡片列宽随网格变化，按 1x / 2x 两档取图：2x 屏用 720 宽，
// 避免把 360 的图放大（之前后端忽略 w，实际一直在用全尺寸图）
const coverSrc = computed(() => coverThumbUrl(m.value.id, 360))
const coverSrcset = computed(() =>
  `${coverThumbUrl(m.value.id, 360)} 1x, ${coverThumbUrl(m.value.id, 720)} 2x`)

const selected = computed(() => state.selected.has(m.value.id))
const quality = computed(() => qualityTag(m.value.resolution))

/* 来源角标：本地 / 双源 / 在线 / 仅页面；小圆点表示可用性（绿=可播，黄=仅回源站） */
const SRC_LABEL = {
  local: 'card.srcLocal', hybrid: 'card.srcHybrid',
  online: 'card.srcOnline', page: 'card.srcPage', empty: 'card.srcEmpty',
}
const srcLabel = computed(() => SRC_LABEL[m.value.source_state] || '')
const srcTitle = computed(() => (m.value.source_sites || []).join(' / '))
const availDot = computed(() => (m.value.online_playable ? 'ok' : 'page'))

/** 观看进度百分比 */
const watchPct = computed(() => {
  const pos = Number(m.value.progress_seconds || m.value.last_position) || 0
  const dur = Number(m.value.duration_seconds) || 0
  if (pos <= 0 || dur <= 0) return 0
  return Math.min(100, Math.round((pos / dur) * 100))
})
const progressFinished = computed(() => !!m.value.progress_finished)

const subtitle = computed(() => {
  const parts = []
  if (m.value.code) parts.push(m.value.code)
  return parts
})

/** 卡片展示的类型/标签：genres 最多 3 个，tags（自定义标签）至多 4 个，超出的折叠 */
const cardTags = computed(() => {
  const genres = (m.value.genres || []).slice(0, 3)
  const tags = (m.value.tags || []).slice(0, 4)
  return { genres, tags }
})
const genreOverflow = computed(() => ((m.value.genres || []).length || 0) - cardTags.value.genres.length)
const tagOverflow = computed(() => ((m.value.tags || []).length || 0) - cardTags.value.tags.length)
const allTagsTitle = computed(() => {
  const g = (m.value.genres || []).join(' / ')
  const t = (m.value.tags || []).join(' / ')
  return [g, t].filter(Boolean).join('；')
})

/** 点击标签快速筛选（.stop.prevent 已在模板处理，这里再兜底，抑制移动端点击穿透） */
function onTagClick(e, kind, name) {
  if (e && e.stopPropagation) e.stopPropagation()
  if (e && e.preventDefault) e.preventDefault()
  applyFacet(kind, name)
}

function onCardClick(e) {
  if (state.selMode) { pick(e); return }
  emit('open', m.value.id)
}

function pick(e) {
  e.stopPropagation()
  const s = new Set(state.selected)
  if (s.has(m.value.id)) s.delete(m.value.id)
  else s.add(m.value.id)
  state.selected = s
  if (s.size && !state.selMode) state.selMode = true
}

async function fav(e) {
  e.stopPropagation()
  try {
    const r = await toggleFlag(m.value.id, 'favorite')
    m.value.favorite = r && r.value != null ? r.value : !m.value.favorite
    emit('changed', m.value.id)
  } catch (err) { toast(err.message, 'err') }
}

async function play(e) {
  e.stopPropagation()
  try {
    const used = await openMoviePlayer(m.value)
    if (used === 'external') toast(t('player.launchedExternal'), 'ok')
    // web：打开全局网络播放器，无需 toast
  } catch (err) { toast(err.message, 'err') }
}
</script>

<template>
  <article
    class="card"
    :class="{ selected, waterfall: mode === 'waterfall' }"
    @click="onCardClick"
    :title="m.title_tr ? `${m.title_tr} · ${m.title || ''}` : (m.title || m.code)"
  >
    <div class="thumb">
      <img
        :src="coverSrc"
        :srcset="coverSrcset"
        :class="{ loading: !loaded }"
        loading="lazy"
        decoding="async"
        referrerpolicy="no-referrer"
        alt=""
        @load="(e) => { loaded = true }"
        @error="(e) => { loaded = true; coverFallback(e) }"
      />
      <div v-if="!loaded" class="skeleton abs"></div>

      <!-- 续播进度条 -->
      <div v-if="watchPct > 0 && !progressFinished" class="progress" :title="`已看 ${watchPct}%`">
        <i :style="{ width: watchPct + '%' }"></i>
      </div>
      <div v-else-if="progressFinished" class="done-badge" title="已看完">✓</div>

      <!-- 左上：多选（番号移到卡片信息区，不再压在封面上） -->
      <input
        v-if="selectable"
        class="pick"
        type="checkbox"
        :checked="selected"
        @click="pick"
      />

      <!-- 右上：收藏 + 加片单 -->
      <div class="tr">
        <AddToCollectionBtn :movie-id="m.id" variant="card" />
        <button class="fav" :class="{ on: m.favorite }" @click="fav" :data-tip="m.favorite ? '取消收藏' : '收藏'">
          <svg v-if="m.favorite" class="ic" viewBox="0 0 24 24" fill="currentColor"><path d="M12 21C7.2 16.6 3 13.2 3 9.3 3 6.6 5.1 4.5 7.8 4.5c1.7 0 3.2.9 4.2 2.3 1-1.4 2.5-2.3 4.2-2.3 2.7 0 4.8 2.1 4.8 4.8 0 3.9-4.2 7.3-9 11.7z"/></svg>
  <svg v-else class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M12 21C7.2 16.6 3 13.2 3 9.3 3 6.6 5.1 4.5 7.8 4.5c1.7 0 3.2.9 4.2 2.3 1-1.4 2.5-2.3 4.2-2.3 2.7 0 4.8 2.1 4.8 4.8 0 3.9-4.2 7.3-9 11.7z"/></svg>
        </button>
      </div>

      <!-- 中央播放（按播放偏好：网页播放或系统播放器） -->
      <button
        class="play-fab"
        @click="play"
        :data-tip="state.playerMode === 'external' ? $t('player.external') : $t('player.playBtn')"
      ><svg class="ic" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l10.5-6.5z"/></svg></button>

      <!-- 底部标记 -->
      <div class="bl-tags">
        <span v-if="m.has_subtitle" class="tag sub">{{ $t('flag.subtitleShort') }}</span>
        <span v-if="m.embed_sub_zh" class="tag sub embed" :title="$t('flag.embedZh')">内字</span>
        <span v-if="m.uncensored" class="tag unc">无码</span>
        <span v-if="quality" class="tag hd">{{ quality }}</span>
        <span v-if="m.cold_at" class="tag cold" :class="{ off: m.cold_offline }"
              :title="m.cold_offline ? $t('flag.coldOffline') : $t('flag.coldArchived')">{{ m.cold_offline ? $t('flag.coldOfflineShort') : $t('flag.coldShort') }}</span>
        <span v-if="m.duration_minutes" class="tag">{{ fmtMin(m.duration_minutes) }}</span>
        <span v-if="srcLabel" class="tag src" :class="m.source_state" :title="srcTitle">
          {{ $t(srcLabel) }}<i v-if="m.site_count" class="src-dot" :class="availDot"></i>
        </span>
      </div>

      <!-- 观看进度 -->
      <div v-if="watchPct > 0" class="watch-bar"><i :style="{ width: watchPct + '%' }"></i></div>
    </div>

    <div class="meta">
      <div class="title">{{ m.title_tr || m.title || m.code || '未命名' }}</div>
      <div v-if="m.title_tr && m.title" class="title-orig" :title="m.title">{{ m.title }}</div>
      <div v-if="m.actresses && m.actresses.length" class="meta-act" :title="m.actresses.join(' / ')">
        <span v-for="a in m.actresses.slice(0, 3)" :key="a" class="act" @click.stop.prevent="onTagClick($event, 'actress', a)">{{ a }}</span>
        <span v-if="m.actresses.length > 3" class="more">+{{ m.actresses.length - 3 }}</span>
      </div>
      <div v-if="cardTags.genres.length || cardTags.tags.length" class="meta-tags" :title="allTagsTitle">
        <span v-for="g in cardTags.genres" :key="'g' + g" class="tag genre" @click.stop.prevent="onTagClick($event, 'genre', g)">{{ g }}</span>
        <span v-if="genreOverflow > 0" class="tag more">+{{ genreOverflow }}</span>
        <span v-for="t in cardTags.tags" :key="'t' + t" class="tag custom" @click.stop.prevent="onTagClick($event, 'tag', t)">{{ t }}</span>
        <span v-if="tagOverflow > 0" class="tag more">+{{ tagOverflow }}</span>
      </div>
      <div class="sub">
        <span v-if="m.code" class="cd" :title="m.code">{{ m.code }}</span>
        <span v-if="m.rating" class="rate">★ {{ m.rating }}</span>
        <span v-if="m.studio" class="ellipsis">{{ m.studio }}</span>
        <span v-else-if="m.site_count" class="dim">{{ $t('card.siteCount', { n: m.site_count }) }}</span>
        <span v-else class="dim">{{ fmtSize(m.size_bytes) }}</span>
      </div>
      <div v-if="reason" class="card-reason" :title="reason"><span class="cr-ico">✦</span>{{ reason }}</div>
    </div>
  </article>
</template>

<style scoped>
.skeleton.abs { position: absolute; inset: 0; border-radius: 0; }
.rate { color: var(--c-gold); flex: none; font-variant-numeric: tabular-nums; }
/* 来源角标：文字 + 可用性小圆点；与本地/在线区分色系 */
.bl-tags .tag.src { display: inline-flex; align-items: center; gap: 4px; }
.bl-tags .tag.src.local { color: var(--c-text-2); }
.bl-tags .tag.src.hybrid { color: var(--c-accent); border-color: var(--c-accent); }
.bl-tags .tag.src.online { color: var(--c-primary); border-color: var(--c-primary); }
.bl-tags .tag.src.page { color: var(--c-warn, #d29922); border-color: var(--c-warn, #d29922); }
.bl-tags .tag.src.empty { color: var(--c-text-3); opacity: .75; }
.bl-tags .tag.cold { color: var(--c-accent); border-color: var(--c-accent); }
.bl-tags .tag.cold.off { color: var(--c-err, #f85149); border-color: var(--c-err, #f85149); }
.src-dot { width: 6px; height: 6px; border-radius: 50%; display: inline-block; }
.src-dot.ok { background: var(--c-success, #3fb950); }
.src-dot.page { background: var(--c-warn, #d29922); }
.pick { position: absolute; }
.progress { position: absolute; left: 0; right: 0; bottom: 0; height: 4px; background: rgba(0,0,0,.35); z-index: 3; }
.progress > i { display: block; height: 100%; background: linear-gradient(90deg, var(--c-accent), var(--c-accent-2)); }
.done-badge { position: absolute; left: 6px; bottom: 6px; z-index: 3; width: 18px; height: 18px; border-radius: 50%; background: var(--c-success, #3fb950); color: #fff; font-size: 11px; line-height: 18px; text-align: center; }

.card .thumb img.placeholder {
  filter: grayscale(100%) opacity(.55) contrast(.92);
}
[data-theme='light'] .card .thumb img.placeholder {
  filter: grayscale(80%) opacity(.45) contrast(.92);
}

/* 卡片 meta 区：类型/标签快速筛选条 */
.title-orig {
  margin-top: 2px;
  font-size: 11px;
  line-height: 1.3;
  color: var(--c-text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.meta-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
  max-height: 20px;
  overflow: hidden;
}
.meta-tags .tag {
  font-size: 10px;
  line-height: 1;
  padding: 2px 6px;
  border-radius: 4px;
  cursor: pointer;
  white-space: nowrap;
  touch-action: manipulation; /* 消除移动端点击延迟，抑制穿透 */
}
.meta-tags .tag.genre {
  color: var(--c-text-3);
  background: var(--c-bg-hover, rgba(255, 255, 255, .06));
  border: 1px solid var(--c-border, rgba(255, 255, 255, .1));
}
.meta-tags .tag.custom {
  color: var(--c-accent);
  background: rgba(66, 133, 244, .12);
  border: 1px solid rgba(66, 133, 244, .35);
}
.meta-tags .tag.more {
  color: var(--c-text-4, #888);
  cursor: default;
}
.meta-tags .tag.genre:hover,
.meta-tags .tag.custom:hover {
  filter: brightness(1.2);
  opacity: 1;
}

/* 推荐理由（猜你喜欢） */
.card-reason {
  display: flex; align-items: center; gap: 4px;
  margin-top: 4px;
  font-size: 10px;
  line-height: 1.35;
  color: var(--c-text-3);
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
}
.card-reason .cr-ico { color: var(--c-gold, #f0b429); flex: none; }

/* 卡片 meta 区：女优可点击筛选 */
.meta-act {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
  max-height: 20px;
  overflow: hidden;
}
.meta-act .act {
  font-size: 11px;
  line-height: 1;
  padding: 2px 6px;
  border-radius: 4px;
  cursor: pointer;
  white-space: nowrap;
  touch-action: manipulation; /* 消除移动端点击延迟，抑制穿透 */
  color: var(--c-accent);
  background: color-mix(in srgb, var(--c-accent) 15%, transparent);
  border: 1px solid color-mix(in srgb, var(--c-accent) 40%, transparent);
}
.meta-act .act:hover {
  filter: brightness(1.2);
}
.meta-act .more {
  font-size: 10px;
  color: var(--c-text-4, #888);
  padding: 2px 4px;
  line-height: 1;
  align-self: center;
}
</style>
