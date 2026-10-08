<!--
  文件路径: frontend/src/components/Director/DirectorLogs.vue
  用途: 导演操作日志 —— 最近 50 条操作的「时间 / 操作 / 目标 / 详情」。

  需求对照
  ------------------------------------------------------------------
   · 显示最近 50 条操作            → 默认 limit=50
   · 字段：时间、操作、目标、详情   → 见下方「四列怎么来的」

  ★★ 三个关键设计决定

  1) **「目标」这一列是从 detail 里提取的，不是后端单独给的字段**
     后端 `DirectorLogOut` 只有 `{id, action, detail, ip, created_at}` ——
     目标信息（user_id / username）**在 detail 里面**（后端刻意如此：
     不同类型的操作目标不同：改价的目标是品种、强平的目标是玩家、
     公告的目标是「全体」）。
     因此本组件按 action 从 detail 里提取「目标」文案，
     **不做任何推测**：取不到就显示「—」，而不是编一个。

     ⚠️ 这也是为什么不同 action 的目标列长得不一样（见 targetText()），
        那不是 bug，是「如实反映这次操作动了什么」。

  2) **时间用本地时区显示，且解析时补 Z**
     后端 `created_at` 是无时区的 UTC（DateTime 列不存时区）。
     不补 Z 会被浏览器按本地时区解释 → UTC+8 机器上时间会早 8 小时，
     表现为「日志的时间比我操作的时间早了一整天」。复用 parseServerTime。

  3) **危险操作在列表里高亮**
     强平 / 改资金 / 踢人 是**不可逆**的。日志面板的价值之一就是
     「这一针是谁插的、什么时候」的复盘，因此危险操作整行淡红，
     让导演扫一眼就能看到自己做过哪些不可逆的事。
-->

<script setup lang="ts">
import { computed } from 'vue'

import { useDirectorStore } from '@/stores'
import { parseServerTime } from '@/utils/assetCurve'

const directorStore = useDirectorStore()

/** 日志列表（store 已按时间倒序） */
const logs = computed(() => directorStore.logs)

/**
 * action → 中文。
 *
 * ⚠️ 与后端 `DIRECTOR_ACTION_LABELS` 对应。
 *    未命中的 action **原样显示**（而不是显示「未知」）——
 *    后端加新动作时前端不该把它藏起来，显示原文更能帮助排查。
 */
const ACTION_LABELS: Record<string, string> = {
  set_price: '改价',
  trigger_event: '触发事件',
  pin: '插针',
  liquidate: '强平玩家',
  balance: '修改资金',
  announce: '广播公告',
  start: '开始频道',
  pause: '暂停频道',
  resume: '恢复频道',
  end: '结束频道',
  kick: '踢出玩家',
}

/** 危险（不可逆）动作 —— 整行高亮 */
const DANGEROUS_ACTIONS = new Set(['liquidate', 'balance', 'kick', 'end'])

function actionLabel(action: string | null | undefined): string {
  if (!action) return '—'
  return ACTION_LABELS[action] ?? action
}

/** 是否危险动作 */
function isDangerous(action: string | null | undefined): boolean {
  return action ? DANGEROUS_ACTIONS.has(action) : false
}

/**
 * 从 detail 里提取「目标」文案。
 *
 * 每种操作的目标不同（见文件头说明 1），因此按 action 分支。
 * 取不到一律返回 null（界面显示「—」），**绝不编造**。
 *
 * ⚠️⚠️ 下面这些键名都是从后端 `api/director.py` 的 `_write_director_log(...)`
 *      调用处**逐个核对**来的。实测踩过：我一开始根据接口响应猜键名，
 *      写成 `old_price` / `new_price` / `victims` / `delivered_news` —— 全部不存在，
 *      而日志面板**不会报错**，只会静默退化成「把 detail 的键名当值显示」。
 *      真实键名（后端写入 director_logs.detail 的内容）：
 *        set_price     {symbol, old, new}
 *        trigger_event {event_type, label, symbols, magnitude, news_count}
 *        pin           {symbol, pct, shift_path, affected, liquidated}
 *        liquidate     {user_id, username, reason, position_count, closed_count, total_pnl}
 *        balance       {user_id, username, amount, balance_before, balance_after, reason}
 *        announce      {content, delivered}
 *        start/pause/resume/end {from, to, mode}
 *        kick          {user_id, username, reason, close_positions, closed_count}
 *      改后端日志字段时**必须回头改这里**（或至少保持键名不变）。
 */
function targetText(log: { action?: string | null; detail?: Record<string, unknown> | null }): string | null {
  const detail = log.detail ?? {}
  const action = log.action ?? ''

  // 针对玩家的操作
  if (action === 'liquidate' || action === 'balance' || action === 'kick') {
    const username = typeof detail.username === 'string' ? detail.username : null
    if (username) return username
    const userId = typeof detail.user_id === 'number' ? detail.user_id : null
    return userId !== null ? `#${userId}` : null
  }

  // 改价 / 插针（插针的「全部品种」在后端写成 "*"）
  if (action === 'set_price' || action === 'pin') {
    const symbol = typeof detail.symbol === 'string' ? detail.symbol : null
    if (!symbol) return null
    if (symbol === '*') return '全部品种'
    return symbol
  }

  // 事件（后端同时写了 event_type 与中文 label，优先用 label）
  if (action === 'trigger_event') {
    const label = typeof detail.label === 'string' ? detail.label : null
    const eventType = typeof detail.event_type === 'string' ? detail.event_type : null
    const symbols = Array.isArray(detail.symbols) ? detail.symbols : null
    const count = symbols ? symbols.length : 0
    const base = label ?? eventType
    if (!base) return null
    return count > 0 ? `${base} · ${count} 个品种` : base
  }

  // 公告
  if (action === 'announce') {
    return '全体玩家'
  }

  // 状态切换
  if (['start', 'pause', 'resume', 'end'].includes(action)) {
    const from = typeof detail.from === 'string' ? detail.from : null
    const to = typeof detail.to === 'string' ? detail.to : null
    if (from && to) return `${from} → ${to}`
    return null
  }

  return null
}

/** 从 detail 里取数字（兼容后端可能写成字符串的情况） */
function numOrNull(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string') {
    const parsed = Number.parseFloat(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

/**
 * 从 detail 里提取「详情」摘要（一行短文本）。
 *
 * 同样按 action 分支，且**只读后端确实写了的字段**（键名见 targetText 的核对表）。
 */
function detailText(log: { action?: string | null; detail?: Record<string, unknown> | null }): string {
  const detail = log.detail ?? {}
  const action = log.action ?? ''
  const parts: string[] = []

  if (action === 'set_price') {
    // ⚠️ 键名是 old / new（不是 old_price / new_price）
    const oldPrice = numOrNull(detail.old)
    const newPrice = numOrNull(detail.new)
    if (oldPrice !== null) parts.push(`旧 ${oldPrice}`)
    if (newPrice !== null) parts.push(`新 ${newPrice}`)
  } else if (action === 'pin') {
    const pct = numOrNull(detail.pct)
    if (pct !== null) parts.push(`幅度 ${(pct * 100).toFixed(2)}%`)
    // ⚠️ 键名是 liquidated（一个 user_id 数组），不是 victims
    if (Array.isArray(detail.liquidated) && detail.liquidated.length > 0) {
      parts.push(`打爆 ${detail.liquidated.length} 人`)
    }
    const affected = numOrNull(detail.affected)
    if (affected !== null) parts.push(`影响 ${affected} 个品种`)
    if (detail.shift_path === false) parts.push('未平移路径')
  } else if (action === 'liquidate') {
    const closed = numOrNull(detail.closed_count)
    if (closed !== null) parts.push(`平仓 ${closed} 笔`)
    const pnl = numOrNull(detail.total_pnl)
    if (pnl !== null) parts.push(`盈亏 ${pnl}`)
    if (typeof detail.reason === 'string') parts.push(`原因 ${detail.reason}`)
  } else if (action === 'balance') {
    const amount = numOrNull(detail.amount)
    if (amount !== null) parts.push(`变动 ${amount > 0 ? '+' : ''}${amount}`)
    const before = numOrNull(detail.balance_before)
    const after = numOrNull(detail.balance_after)
    if (before !== null && after !== null) parts.push(`${before} → ${after}`)
  } else if (action === 'announce') {
    if (typeof detail.content === 'string') parts.push(detail.content)
    const delivered = numOrNull(detail.delivered)
    if (delivered !== null) parts.push(`推送 ${delivered}`)
  } else if (action === 'trigger_event') {
    const magnitude = numOrNull(detail.magnitude)
    if (magnitude !== null) parts.push(`幅度 ${(magnitude * 100).toFixed(2)}%`)
    // ⚠️ 键名是 news_count（不是 delivered_news）
    const newsCount = numOrNull(detail.news_count)
    if (newsCount !== null) parts.push(`新闻 ${newsCount} 条`)
  } else if (action === 'kick') {
    if (typeof detail.reason === 'string') parts.push(`原因 ${detail.reason}`)
    const closed = numOrNull(detail.closed_count)
    if (closed !== null) parts.push(`平仓 ${closed} 笔`)
    if (detail.close_positions === false) parts.push('未平仓')
  } else if (['start', 'pause', 'resume', 'end'].includes(action)) {
    const mode = typeof detail.mode === 'string' ? detail.mode : null
    if (mode) parts.push(`Mode ${mode}`)
  }

  if (parts.length === 0) {
    // 兜底：把 detail 的键名列出来。
    // ⚠️ 这一步**不应该经常发生** ——
    //    看到「symbol, old, new」这种输出就说明这里漏了一个 action 的解析，
    //    那是需要修的代码，而不是“后端字段变了”的常态。
    const keys = Object.keys(detail)
    return keys.length > 0 ? keys.join(', ') : '—'
  }
  return parts.join(' · ')
}


/** 时间格式化（UTC 字符串 → 本地时间；见文件头说明 2） */
function formatTime(value: string | null | undefined): string {
  const ms = parseServerTime(value)
  if (ms <= 0) return '—'
  const date = new Date(ms)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`
}
</script>

<template>
  <section class="flex min-h-0 flex-col rounded-card border border-border bg-bg-primary">
    <!-- ================= 头部 ================= -->
    <header class="flex shrink-0 items-center justify-between gap-2 border-b border-border px-3 py-1.5">
      <div class="flex items-center gap-2">
        <h3 class="text-title-sm text-text-primary">操作日志</h3>
        <span class="num-mono text-[11px] text-text-disabled">{{ logs.length }} 条</span>
      </div>
      <button
        type="button"
        class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
        @click="directorStore.fetchLogs()"
      >
        刷新
      </button>
    </header>

    <!-- ================= 空状态 ================= -->
    <div
      v-if="logs.length === 0"
      class="flex flex-col items-center justify-center gap-1 py-6"
    >
      <span class="text-lg">📜</span>
      <span class="text-[11px] text-text-secondary">还没有操作记录</span>
      <span class="text-[10px] text-text-disabled">
        你的每一次改价 / 插针 / 强平都会记在这里
      </span>
    </div>

    <!-- ================= 列表 ================= -->
    <div v-else class="scrollbar-thin min-h-0 max-h-[260px] overflow-y-auto">
      <!-- 表头 -->
      <div
        class="sticky top-0 z-10 grid grid-cols-[5.5rem_4.5rem_5rem_1fr] items-center gap-2 border-b border-border bg-bg-primary px-3 py-1 text-[10px] text-text-disabled"
      >
        <div>时间</div>
        <div>操作</div>
        <div>目标</div>
        <div>详情</div>
      </div>

      <ul>
        <li
          v-for="log in logs"
          :key="log.id"
          class="grid grid-cols-[5.5rem_4.5rem_5rem_1fr] items-start gap-2 border-b border-border/40 px-3 py-1 text-[10px] transition-colors"
          :class="isDangerous(log.action) ? 'bg-danger/[0.05]' : 'hover:bg-bg-tertiary/40'"
        >
          <div class="num-mono text-text-disabled">{{ formatTime(log.created_at) }}</div>

          <div>
            <span
              class="rounded-tag border px-1"
              :class="
                isDangerous(log.action)
                  ? 'border-danger/40 text-danger'
                  : 'border-border text-text-secondary'
              "
            >
              {{ actionLabel(log.action) }}
            </span>
          </div>

          <div class="truncate-1 text-text-secondary" :title="targetText(log) ?? ''">
            {{ targetText(log) ?? '—' }}
          </div>

          <div class="min-w-0 break-words text-text-disabled" :title="detailText(log)">
            {{ detailText(log) }}
          </div>
        </li>
      </ul>
    </div>

    <!-- ================= 底部说明 ================= -->
    <footer class="shrink-0 border-t border-border px-3 py-1">
      <p class="text-[10px] leading-relaxed text-text-disabled">
        红底行为<b>不可逆</b>操作（强平 / 改资金 / 踢人 / 结束频道）。
        日志由后端记录，前端无法修改 —— 这是「刚才发生了什么」的凭证。
      </p>
    </footer>
  </section>
</template>
