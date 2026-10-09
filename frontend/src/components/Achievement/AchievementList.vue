<!--
  文件路径: frontend/src/components/Achievement/AchievementList.vue
  用途: 成就墙 —— 网格布局展示全部成就，已解锁彩色、未解锁灰色、隐藏成就不显示。

  需求对照
  ------------------------------------------------------------------
   · 网格布局展示所有成就            → grid（3~5 列自适应）
   · 已解锁：彩色图标 + 名称 + 描述   → unlocked 分支
   · 未解锁：灰色锁图标 + "???" + 隐藏描述 → locked 分支
   · 隐藏成就：完全不显示，解锁后才出现 → 由**后端**保证（见下）
   · 点击成就弹出详情                → 点击弹 ElMessageBox

  ★★ 三个关键设计决定

  1) **隐藏成就不在列表里，不是前端过滤掉的**
     后端 `/api/achievement/list` 直接**不返回**未解锁的隐藏成就
     （只返回一个数量 locked_hidden_count）。因此：
       · 本组件**不做**任何「isHidden 就隐藏」的过滤 —— 没有这样的数据
       · 但**必须**显示那 N 个的占位说明，否则玩家不知道还有隐藏内容
     我在这里只渲染一个「? 还有 N 个隐藏成就」的格子，
     **不点开、不编造内容**：后端没给这些成就的定义，
     编一段占位描述就是假的（而且会剧透）。

  2) **不显示触发条件**（后端刻意不下发 trigger，见 schemas/achievement.py）
     所以未解锁成就只显示「未解锁」，绝不写「达成条件：XXX」——
     那条信息前端根本拿不到，写出来只能是编的。
     这也是本项目「不发明规则」原则的直接体现。

  3) **未解锁的描述用「???」而不是隐藏字符**
     需求要求「隐藏描述」。我用固定三问号而不是留空：
     留空会让卡片塌陷成一条线，看不出「这里本来有内容」；
     三问号保留了版式的完整感，又确实没泄露任何信息。

  ★ 图案为什么用 emoji 而不是图标库
     成就共数十条，一条一个图标需要引入图标组件库（体积代价大）。
     emoji 随系统字体渲染，零体积、两种主题下都清晰。
     `code` → emoji 的映射是**纯展示**，与后端判定无关；
     未在映射里的 code 用兜底奖杯字符，不会渲染出空白。
-->

<script setup lang="ts">
import { ElMessageBox } from 'element-plus'
import { computed, onMounted, ref } from 'vue'

import { useAchievementStore } from '@/stores'
import { formatPercent } from '@/utils/format'
import type { Achievement } from '@/types/model'

const props = withDefaults(
  defineProps<{
    /** 是否显示顶部进度条 */
    showProgress?: boolean
    /** 是否显示筛选（全部 / 已解锁 / 未解锁） */
    showFilter?: boolean
  }>(),
  {
    showProgress: true,
    showFilter: true,
  },
)

const achievementStore = useAchievementStore()

/** 筛选条件 */
const filter = ref<'all' | 'unlocked' | 'locked'>('all')

// ===========================================================================
// 成就图标（纯展示映射，见文件头说明）
// ===========================================================================
/**
 * code → emoji。
 *
 * 这些 code 来自后端的成就定义（backend/app/constants.py）。
 * ⚠️ 映射表**不需要**覆盖全部 code：命中不到就用兜底图标，
 *    因此后端新增成就时前端不会出现「空白图标」，
 *    只是暂时显示通用奖杯 —— 这是刻意的降级设计。
 */
const ACHIEVEMENT_ICONS: Record<string, string> = {
  // 天台 / 爆仓系列
  first_rooftop: '🏙️',
  rooftop_advanced: '🌃',
  // 重置系列
  reset_5: '🔄',
  // 杠杆
  leverage_10: '⚖️',
  leverage_100: '🚀',
  leverage_1000: '💥',
  // 余额
  balance_double: '💰',
  balance_zero: '🕳️',
  negative: '📉',
  // 贷款
  first_loan: '🏦',
  big_loan: '💳',
  // 交易
  first_trade: '🎯',
  win_streak: '🔥',
  loss_streak: '🧊',
  // 导演相关
  insert_pin_victim: '📍',
}

/** 取图标（命中不到给兜底奖杯） */
function iconOf(code: string): string {
  return ACHIEVEMENT_ICONS[code] ?? '🏆'
}

// ===========================================================================
// 列表
// ===========================================================================
/** 全部可见成就 */
const allItems = computed(() => achievementStore.items)

/** 按筛选条件过滤后的列表（**只做解锁状态筛选，不碰隐藏逻辑**，见文件头说明 1） */
const visibleItems = computed<Achievement[]>(() => {
  switch (filter.value) {
    case 'unlocked':
      return achievementStore.unlockedItems
    case 'locked':
      return achievementStore.lockedItems
    default:
      return allItems.value
  }
})

/** 未解锁的隐藏成就数量（后端给的数量，前端只展示） */
const lockedHiddenCount = computed(() => achievementStore.lockedHiddenCount)

/**
 * 进度百分比文本。
 *
 * ⚠️ progressRatio 是 0~1 的小数比率，formatPercent 内部已 ×100 ——
 *    旧代码 `formatPercent(progressRatio * 100, 0)` 会显示成 5000%（历史 P0 同源）。
 */
const progressText = computed(() => formatPercent(achievementStore.progressRatio, 0))

/** 筛选按钮配置 */
const filterOptions = computed(() => [
  { key: 'all' as const, label: '全部', count: allItems.value.length },
  { key: 'unlocked' as const, label: '已解锁', count: achievementStore.unlockedItems.length },
  { key: 'locked' as const, label: '未解锁', count: achievementStore.lockedItems.length },
])

// ===========================================================================
// 详情
// ===========================================================================
/**
 * 点击成就 → 弹出详情。
 *
 * ⚠️ 详情里**不包含触发条件**（后端不下发 trigger，见文件头说明 2）。
 *    只显示：名称、描述（未解锁则打码）、解锁状态。
 */
async function openDetail(item: Achievement): Promise<void> {
  const title = item.unlocked ? item.name : '未解锁成就'

  // 未解锁：描述打码（不泄露任何信息）
  const description = item.unlocked
    ? (item.description || '（这个成就没有额外说明）')
    : '???'

  const status = item.unlocked ? '✅ 已解锁' : '🔒 尚未解锁'

  // 不编造条件：明确告诉玩家条件不可见，而不是留一句会被误解为空白的文字。
  // ⚠️ 这里必须是普通转义的 \n（字符串字面量里的真实换行会直接报语法错误）。
  const conditionLine = item.unlocked
    ? ''
    : '\n\n（解锁条件不公开 —— 这是本游戏的刻意设计，避免剧透。）'

  try {
    await ElMessageBox.alert(
      `${status}\n\n${description}${conditionLine}`,
      title,
      {
        confirmButtonText: '知道了',
        customClass: 'pre-line-message',
      },
    )
  } catch {
    // alert 只会被 resolve；reject 的情况（点 X）忽略即可
  }
}

// ===========================================================================
// 生命周期
// ===========================================================================
onMounted(() => {
  // 幂等：已加载过就不重复请求（玩家可能在页面间来回切）
  if (!achievementStore.loaded) {
    void achievementStore.fetchList()
  }
  // 已解锁列表用于「解锁时间」，与列表分开拉
  void achievementStore.fetchUnlocked()
})
</script>

<template>
  <section class="flex min-h-0 flex-col">
    <!-- ================= 进度 ================= -->
    <div v-if="props.showProgress" class="shrink-0 rounded-card border border-border bg-bg-secondary p-3">
      <div class="flex items-baseline justify-between">
        <div class="flex items-baseline gap-2">
          <span class="text-title-sm text-text-primary">成就</span>
          <span class="num-mono text-num-sm text-accent">
            {{ achievementStore.unlockedCount }}
            <span class="text-text-disabled">/ {{ achievementStore.total }}</span>
          </span>
        </div>
        <span class="num-mono text-[11px] text-text-secondary">{{ progressText }}</span>
      </div>

      <!-- 进度条 -->
      <div class="mt-2 h-1.5 overflow-hidden rounded-full bg-bg-tertiary">
        <div
          class="h-full rounded-full bg-warning transition-all duration-500"
          :style="{ width: `${achievementStore.progressRatio * 100}%` }"
        />
      </div>

      <!-- 隐藏成就数量：只给数量，不给内容（见文件头说明 1） -->
      <p v-if="lockedHiddenCount > 0" class="mt-1.5 text-[11px] text-text-disabled">
        还有
        <span class="num-mono text-warning">{{ lockedHiddenCount }}</span>
        个隐藏成就未解锁（解锁后才会出现）
      </p>
    </div>

    <!-- ================= 筛选 ================= -->
    <div v-if="props.showFilter" class="mt-2 flex shrink-0 gap-1">
      <button
        v-for="option in filterOptions"
        :key="option.key"
        type="button"
        class="rounded-btn border px-2 py-0.5 text-[11px] transition-colors"
        :class="
          filter === option.key
            ? 'border-accent/60 bg-accent/15 text-accent'
            : 'border-border text-text-secondary hover:bg-bg-tertiary hover:text-text-primary'
        "
        @click="filter = option.key"
      >
        {{ option.label }}
        <span class="num-mono">({{ option.count }})</span>
      </button>
    </div>

    <!-- ================= 网格 ================= -->
    <div class="scrollbar-thin mt-2 min-h-0 flex-1 overflow-y-auto pb-2">
      <!-- 加载中（首次） -->
      <div
        v-if="achievementStore.loading && allItems.length === 0"
        class="flex h-32 items-center justify-center"
      >
        <span class="text-caption text-text-secondary">加载成就中…</span>
      </div>

      <!-- 空状态（筛选后为空 / 完全没有成就） -->
      <div
        v-else-if="visibleItems.length === 0"
        class="flex h-32 flex-col items-center justify-center gap-1"
      >
        <span class="text-xl">🏆</span>
        <span class="text-caption text-text-secondary">
          {{ allItems.length === 0 ? '成就尚未载入' : '该分类下没有成就' }}
        </span>
        <span v-if="allItems.length === 0" class="text-[11px] text-text-disabled">
          若后台未灌入成就数据，这里会是空的（需执行 seed 脚本）
        </span>
      </div>

      <!-- 成就卡片网格：窄屏 2 列 → 宽屏 5 列 -->
      <ul v-else class="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5">
        <li
          v-for="item in visibleItems"
          :key="item.code"
          class="cursor-pointer rounded-card border p-2.5 transition-all"
          :class="
            item.unlocked
              ? 'border-warning/40 bg-warning/[0.06] hover:border-warning/70 hover:shadow-low'
              : 'border-border bg-bg-secondary opacity-70 hover:opacity-100'
          "
          :title="item.unlocked ? item.name : '未解锁'"
          @click="openDetail(item)"
        >
          <!-- 图标：已解锁彩色，未解锁灰锁 -->
          <div class="mb-1.5 flex items-center gap-2">
            <span
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-title-sm"
              :class="item.unlocked ? 'bg-warning/15' : 'bg-bg-tertiary grayscale'"
            >
              {{ item.unlocked ? iconOf(item.code) : '🔒' }}
            </span>
            <!-- 已解锁小标记 -->
            <span
              v-if="item.unlocked"
              class="rounded-tag border border-warning/50 px-1 text-[9px] text-warning"
            >
              已解锁
            </span>
          </div>

          <!-- 名称：未解锁显示 ??? -->
          <div
            class="truncate-1 text-caption font-medium"
            :class="item.unlocked ? 'text-text-primary' : 'text-text-disabled'"
          >
            {{ item.unlocked ? item.name : '???' }}
          </div>

          <!-- 描述：未解锁打码（三个问号，保留版式但不泄露信息） -->
          <p
            class="mt-0.5 line-clamp-2 text-[10px] leading-relaxed"
            :class="item.unlocked ? 'text-text-secondary' : 'text-text-disabled'"
          >
            {{ item.unlocked ? item.description || '—' : '???' }}
          </p>
        </li>

        <!--
          隐藏成就占位（仅一个格子，代表"还有 N 个"）。
          ⚠️ 刻意**不可点击**：后端没有下发这些成就的定义，
             点开只能显示编造的内容（见文件头说明 1）。
        -->
        <li
          v-if="lockedHiddenCount > 0 && filter !== 'unlocked'"
          class="cursor-default rounded-card border border-dashed border-border bg-bg-secondary/60 p-2.5"
          title="隐藏成就：解锁后才会显示内容"
        >
          <div class="mb-1.5 flex items-center gap-2">
            <span
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-bg-tertiary text-title-sm grayscale"
            >
              ❓
            </span>
          </div>
          <div class="text-caption text-text-disabled">???</div>
          <p class="mt-0.5 text-[10px] text-text-disabled">
            还有 <span class="num-mono">{{ lockedHiddenCount }}</span> 个隐藏成就
          </p>
        </li>
      </ul>
    </div>
  </section>
</template>
