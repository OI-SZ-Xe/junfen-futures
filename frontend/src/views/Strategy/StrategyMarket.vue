<!--
  文件路径: frontend/src/views/Strategy/StrategyMarket.vue
  用途: 策略市场 —— 三张卡片（T1/T2/T3），含 AI 自述、六维能力表、解锁/创建入口。

  ★ 这个页面的信息层级（按玩家的决策顺序排）
    1) **AI 名称 + 等级**：先知道"我在买什么档次"；
    2) **一句话简介**：它能干什么；
    3) **AI 自述**（斜体、次要色）：它的性格与**弱点**；
    4) **六维能力表**：横向量化对比；
    5) **单次算力 / 解锁价**：最后才谈钱。
    ★ 为什么把"弱点"（自述里的负面句子）放在价格之前：
      这套玩法的教育目标是"AI 不是必胜的"。若把缺点藏到价格后面，
      玩家会在掏钱之后才发现——那不是教学，那是套路。

  ★★ 按钮状态为什么必须由**后端**的 active_strategy_code 决定
    "活跃"的定义（running / paused / **insufficient_funds**）只在后端一处维护。
    前端若自己按 status 过滤，一旦后端调整定义，就会出现
    "按钮能点、点了报 409"——玩家看到的是一个坏掉的按钮。

  ★★★ 三张卡片必须区分“谁是我的活跃策略”（2026-10-18，A298）

    旧实现用**一个全局布尔**判断：
        hasActive = activeStrategyId !== null
    然后在 hasActive 时，三张卡片**全部**渲染成置灰的“已有运行中的策略”。

    但 active_strategy_id 是**全局值**（三张卡上一样），它只能回答
    “我有没有活跃策略”，回答不了“它属于哪张卡”。于是：
      · 那一张卡本来应变成「管理此策略」—— 却也被置灰；
      · 玩家因此**没有任何入口**进入运行面板；
      · 而面板里的入金 / 出金 / 暂停 / 停止**全部存在且正常**，
        只是根本走不到 —— 这是一个纯粹的“导航死锁”。

    现在的判据是**逐卡片**的：item.active_strategy_code === item.code
      · 命中的那一张 → 「管理此策略」（可点，跳 /strategy/:id）
      · 其余已解锁的 → 仍置灰（每人只能有 1 个活跃策略，这是对的）
-->

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import PasswordConfirm from '@/components/Strategy/PasswordConfirm.vue'
import { useStrategyStore } from '@/stores'
import type { StrategyMarketItem } from '@/types/strategy'
import { formatMoney } from '@/utils/format'
import {
  CAPABILITY_ROWS,
  capabilityColumn,
} from '@/utils/strategyLabels'

const router = useRouter()
const store = useStrategyStore()

/** 正在弹出密码框的策略（null = 弹窗关闭） */
const pendingUnlock = ref<StrategyMarketItem | null>(null)

onMounted(() => {
  void store.fetchMarket()
})

/** 是否有已存在的活跃策略（有 → 其余卡片的"创建"按钮禁用） */
const hasActive = computed(() => store.activeStrategyId !== null)

/**
 * 我的活跃策略属于哪张卡片（策略代码）。
 *
 * ★ 用它而不是 hasActive 来做"管理"按钮的判据：
 *   hasActive 只能告诉"有"，会误伤全部三张。
 */
const activeCode = computed(() => store.activeStrategyCode)

/** 这张卡片是不是我的活跃策略（→ 按钮必须是可点的「管理此策略」） */
function isMyActive(item: StrategyMarketItem): boolean {
  return activeCode.value !== null && item.code === activeCode.value
}

/**
 * 进入运行面板（策略详情）。
 *
 * ★ 用**路由名** + params 而不是拼 `/strategy/${id}`：
 *   路径将来改了也不会漏改（与 goConfig 同一理由）。
 * ★ id 取 store 的 activeStrategyId（后端下发的实体 ID），而不是卡片上的：
 *   卡片上的字段是全局值，取哪张都一样 —— 但用 store 更明确表达"只去活跃那个"。
 */
function goPanel(): void {
  const id = store.activeStrategyId
  if (id === null) return
  void router.push({ name: 'strategy-panel', params: { id } })
}

/** 点「解锁」 */
function askUnlock(item: StrategyMarketItem): void {
  store.clearError()
  pendingUnlock.value = item
}

/** 密码确认后真正解锁 */
async function confirmUnlock(password: string): Promise<void> {
  const item = pendingUnlock.value
  if (!item) return
  const ok = await store.unlock(item.code, password)
  if (ok) pendingUnlock.value = null
}

/**
 * 点「创建策略」→ 去配置页。
 *
 * ★ 通过路由名 + params 跳转（不拼路径字面量）：路径改动不会漏改。
 * ★ query 带上 code：配置页靠自己拉市场也能知道，但多一次请求才能拿到
 *   params_meta；带上 code 可以让配置页**先用缓存渲染**，再后台拉全量。
 */
function goConfig(item: StrategyMarketItem): void {
  void router.push({ name: 'strategy-config', query: { code: item.code } })
}

/** 某一维的星级（0~5） */
function starScore(item: StrategyMarketItem, index: number): number {
  const row = CAPABILITY_ROWS[index]
  const column = capabilityColumn(item.code)
  return row.scores[column] ?? 0
}

/** 某一维的文字（仅「单次算力」那一行） */
function rowText(item: StrategyMarketItem, index: number): string {
  const row = CAPABILITY_ROWS[index]
  if (!row.texts) return ''
  return row.texts[capabilityColumn(item.code)] ?? ''
}

/** 解锁价展示（0 → 免费） */
function unlockCostText(item: StrategyMarketItem): string {
  return item.unlock_cost > 0 ? `${formatMoney(item.unlock_cost)} 币` : '免费'
}
</script>

<template>
    <!--
    ★ 根容器必须自带 h-full + overflow-y-auto（2026-10-18，A301）
      本页与 StrategyPanel 是同一批写的，一起漏了 —— 全项目 26 个页面里
      **只有这 3 个**没有 h-full/overflow，其余 23 个都有。
      后果：页面被挂在 App.vue 的 <main class="... overflow-hidden"> 里，
      内容超过可视区就被**直接剪掉**，且没有滚动条、不报错。
  -->
  <div class="scrollbar-thin mx-auto h-full w-full overflow-y-auto px-3 py-4 desktop:px-6">
    <!-- ================= 标题 ================= -->
    <header class="mb-4">
      <h1 class="text-title-lg text-text-primary">AI 量化策略</h1>
      <p class="mt-1 text-body text-text-secondary">
        让 AI 帮你盯盘。按算力计费，用多少花多少。
      </p>
      <!--
        ★ 这句提示不是装饰：它是"AI 不是必胜的"这条产品立场的唯一常驻位置。
          没有它，卡片上的自述看起来只是卖点文案。
      -->
      <p class="mt-1 text-caption text-text-disabled">
        策略全部为模拟交易。AI 不是必胜的，参数与行情不匹配时会亏钱。
      </p>
    </header>

    <!-- ================= 错误横幅 ================= -->
    <div
      v-if="store.error && !pendingUnlock"
      class="mb-3 rounded-card border border-danger/40 bg-danger/10 px-3 py-2 text-body text-danger"
      data-testid="strategy-market-error"
    >
      {{ store.error }}
    </div>

    <!-- ================= 加载态 ================= -->
    <div
      v-if="store.marketLoading && store.market.length === 0"
      class="py-10 text-center text-body text-text-secondary"
    >
      正在加载策略…
    </div>

    <!-- ================= 三张卡片 ================= -->
    <div v-else class="grid grid-cols-1 gap-3 desktop:grid-cols-3">
      <article
        v-for="item in store.market"
        :key="item.code"
        class="flex flex-col rounded-card border border-border bg-bg-secondary p-4"
        :data-strategy-code="item.code"
        data-testid="strategy-card"
      >
        <!-- 顶部：名称 + 等级 -->
        <div class="mb-1 flex items-start justify-between gap-2">
          <h2 class="text-title-md text-text-primary">{{ item.name }}</h2>
          <span
            class="shrink-0 rounded-tag border border-accent/40 px-1.5 py-0.5 text-[11px] font-medium text-accent"
          >
            {{ item.tier }}
          </span>
        </div>

        <!-- 一句话简介 -->
        <p v-if="item.tagline" class="mb-2 text-caption text-text-secondary">
          {{ item.tagline }}
        </p>

        <!-- AI 自述（斜体 + 次要色；★ 这段文案来自后端，前端只排版） -->
        <blockquote
          class="mb-3 border-l-2 border-border pl-2 text-caption italic leading-relaxed text-text-secondary"
          data-testid="strategy-self-statement"
        >
          “{{ item.self_statement }}”
        </blockquote>

        <!-- 六维能力表 -->
        <table class="mb-3 w-full text-caption">
          <tbody>
            <tr v-for="(row, index) in CAPABILITY_ROWS" :key="row.label">
              <th
                scope="row"
                class="py-0.5 pr-2 text-left font-normal text-text-secondary"
              >
                {{ row.label }}
              </th>
              <td class="py-0.5 text-right">
                <!-- 星级：点亮用 warning，未点亮用 text-disabled（深色/浅色都由令牌切换） -->
                <span
                  v-if="row.texts === undefined"
                  class="inline-flex gap-0.5"
                  :aria-label="`${row.label}：${starScore(item, index)} 星（满分 5 星）`"
                >
                  <span
                    v-for="n in 5"
                    :key="n"
                    :class="
                      n <= starScore(item, index) ? 'text-warning' : 'text-text-disabled'
                    "
                    aria-hidden="true"
                  >
                    ★
                  </span>
                </span>
                <span v-else class="num-mono text-text-primary">
                  {{ rowText(item, index) }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>

        <!-- 底部信息 + 按钮（用 mt-auto 贴底，三张卡片按钮对齐） -->
        <div class="mt-auto border-t border-border pt-3">
          <div class="mb-2 flex items-center justify-between text-caption">
            <span class="text-text-secondary">单次算力</span>
            <span class="num-mono text-text-primary">
              {{ formatMoney(item.cost_per_call) }} 点/分钟
            </span>
          </div>
          <div class="mb-3 flex items-center justify-between text-caption">
            <span class="text-text-secondary">解锁价</span>
            <span
              class="num-mono"
              :class="item.unlocked ? 'text-success' : 'text-text-primary'"
            >
              {{ item.unlocked ? '已解锁' : unlockCostText(item) }}
            </span>
          </div>

          <!-- 未解锁 → 解锁 -->
          <button
            v-if="!item.unlocked"
            type="button"
            class="min-h-touch w-full rounded-btn bg-accent px-3 text-body font-medium text-white transition-opacity disabled:opacity-50"
            :disabled="store.pendingAction !== null"
            :data-testid="`strategy-unlock-${item.code}`"
            @click="askUnlock(item)"
          >
            解锁
          </button>

          <!--
            已解锁的卡片按优先级分三种：
              ① 这张卡就是我的活跃策略 → 「管理此策略」（可点，进运行面板）
              ② 别的卡是活跃的 → 置灰（每人只能有 1 个，这条限制是对的）
              ③ 空闲 → 「创建策略」
            ★ ① 必须排在 ② 前面：旧实现缺了这一档，导致关键入口被自己置灰（A298）。
          -->

          <!-- ① 这是我的活跃策略 → 管理（必须可点） -->
          <button
            v-else-if="isMyActive(item)"
            type="button"
            class="min-h-touch w-full rounded-btn bg-accent px-3 text-body font-medium text-white transition-opacity hover:opacity-90"
            :data-testid="`strategy-manage-${item.code}`"
            @click="goPanel"
          >
            管理此策略 →
          </button>

          <!-- ② 已有别的活跃策略 → 禁用（不提供第二入口，限制仍是每人 1 个） -->
          <button
            v-else-if="hasActive"
            type="button"
            class="min-h-touch w-full cursor-not-allowed rounded-btn border border-border px-3 text-body text-text-disabled"
            disabled
            :data-testid="`strategy-busy-${item.code}`"
          >
            已有运行中的策略
          </button>

          <!-- 已解锁且空闲 → 创建 -->
          <button
            v-else
            type="button"
            class="min-h-touch w-full rounded-btn border border-accent px-3 text-body font-medium text-accent transition-colors hover:bg-accent/10"
            :data-testid="`strategy-create-${item.code}`"
            @click="goConfig(item)"
          >
            创建策略
          </button>
        </div>
      </article>
    </div>

    <!-- ================= 解锁密码确认 ================= -->
    <PasswordConfirm
      :model-value="pendingUnlock !== null"
      title="确认解锁"
      :description="
        pendingUnlock
          ? `${pendingUnlock.name}：${
              pendingUnlock.unlock_cost > 0
                ? `将从主账户扣除 ${formatMoney(pendingUnlock.unlock_cost)} 币，`
                : '免费解锁，'
            }解锁后永久可用。`
          : ''
      "
      confirm-text="解锁"
      :loading="store.pendingAction === 'unlock'"
      :error="store.error"
      @update:model-value="(open: boolean) => { if (!open) pendingUnlock = null }"
      @confirm="confirmUnlock"
    />
  </div>
</template>
