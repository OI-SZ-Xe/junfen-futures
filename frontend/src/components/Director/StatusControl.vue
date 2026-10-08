<!--
  文件路径: frontend/src/components/Director/StatusControl.vue
  用途: 频道状态控制 —— 开始 / 暂停 / 恢复 / 结束。

  需求对照
  ------------------------------------------------------------------
   · POST /api/director/{start|pause|resume|end} → 四个独立端点
   · 按钮：开始、暂停、恢复、结束
   · 状态显示：waiting / running / paused / ended
   · 二次确认（结束不可逆）

  ★★ 三个关键设计决定

  1) **按钮的禁用状态来自前端映射，但裁决权在后端**
     `directorStore.canDoAction()` 按当前状态算「哪些动作合法」
     （waiting → 开始/结束；running → 暂停/结束；paused → 恢复/结束）。
     这不是第二份业务规则：后端对非法流转返回 **409 CONFLICT**，
     前端这份映射只是**提前把按钮变灰并说明原因** ——
     否则导演会点一个注定失败的按钮，然后以为是自己操作错了。
     万一前端映射过时，后端照样拦得住（不会出现「前端放行但后端不认」的漏洞）。

  2) **结束要打两次招呼**（确认框 + 明确后果）
     结束是**不可逆**的：`channel.ended_at` 被写入、引擎被回收（`drop_on_end=True`）、
     玩家不能再加入。一次误点的代价是整场游戏结束，因此：
       · 确认框里逐条列出后果（不是一句「确定吗」）
       · 确认按钮文案是「结束频道」而不是 OK
     另外把「已结束」状态下所有按钮都置灰，避免误点。

  3) **每个按钮都带 title 说明「现在为什么不能点」**
     导演在课堂上没时间猜。`actionDisabledReason()` 给出
     「当前状态「已暂停」下不能执行该操作」这种明确原因。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, ref } from 'vue'

import { useDirectorStore } from '@/stores'
import type { DirectorStatusAction } from '@/api/director'

const directorStore = useDirectorStore()

/** 正在等待确认/提交的动作（用于按钮 loading 态） */
const pendingAction = ref<DirectorStatusAction | null>(null)

/** 状态徽标 */
const statusMeta = computed(() => directorStore.statusMeta)

/** 按钮配置 */
interface ActionButton {
  key: DirectorStatusAction
  label: string
  /** 按下后的确认文案；null 表示不需要确认 */
  confirm: string | null
  /** 按钮配色（Tailwind 类） */
  cls: string
  /** 是否危险（用于确认框类型） */
  danger?: boolean
}

const ACTION_BUTTONS: ActionButton[] = [
  {
    key: 'start',
    label: '开始',
    confirm: '开始后玩家即可下单交易，行情开始推进。\n\n确认开始？',
    cls: 'border-up/50 text-up hover:bg-up/10',
  },
  {
    key: 'pause',
    label: '暂停',
    confirm:
      '暂停后：\n· 玩家不能下单（已填单也会被拒）\n· 行情停止推进\n· 现有持仓与价格**保留**，恢复后继续\n\n确认暂停？',
    cls: 'border-warning/50 text-warning hover:bg-warning/10',
  },
  {
    key: 'resume',
    label: '恢复',
    confirm: '恢复后玩家可以继续交易，行情继续推进。\n\n确认恢复？',
    cls: 'border-up/50 text-up hover:bg-up/10',
  },
  {
    key: 'end',
    label: '结束',
    confirm:
      '⚠️ 结束频道是**不可逆**的：\n· 玩家无法再加入该频道\n· 频道行情引擎被回收\n· 该频道不再产生新行情\n\n（玩家的持仓与余额不会被清空，它们属于玩家账户。）\n\n确认结束这个频道？',
    cls: 'border-danger/50 text-danger hover:bg-danger/10',
    danger: true,
  },
]

/** 某个按钮当前是否可用 */
function isEnabled(action: DirectorStatusAction): boolean {
  return directorStore.canDoAction(action)
}

function titleOf(button: ActionButton): string {
  if (isEnabled(button.key)) {
    return button.key === 'end' ? '结束频道（不可逆）' : `执行：${button.label}`
  }
  return directorStore.actionDisabledReason(button.key)
}

async function handleClick(button: ActionButton): Promise<void> {
  if (!isEnabled(button.key)) return

  if (button.confirm) {
    try {
      await ElMessageBox.confirm(button.confirm, `确认${button.label}频道`, {
        confirmButtonText: `确认${button.label}`,
        cancelButtonText: '取消',
        type: button.danger ? 'error' : 'warning',
        // pre-line-message 定义在 assets/styles/global.css（Teleport 到 body 的弹窗
        // 必须用全局样式，scoped 匹配不到）
        customClass: 'pre-line-message',
      })
    } catch {
      return // 取消
    }
  }

  pendingAction.value = button.key
  try {
    const result = await directorStore.switchStatus(button.key)
    if (!result) {
      ElMessage.error(directorStore.lastError ?? '操作失败')
      return
    }
    ElMessage.success(result.message || `已${button.label}频道`)
  } finally {
    pendingAction.value = null
  }
}

/** 运行时长展示（tick 数）—— 「引擎真的在跑吗」的最直接证据 */
const tickText = computed(() => String(directorStore.tickCount))
</script>

<template>
  <section class="rounded-card border border-border bg-bg-primary p-3">
    <!-- ================= 头部：状态 ================= -->
    <header class="mb-2 flex items-center justify-between">
      <h3 class="text-title-sm text-text-primary">频道控制</h3>
      <span class="rounded-tag border px-1.5 py-0.5 text-[10px]" :class="statusMeta.cls">
        {{ statusMeta.text }}
      </span>
    </header>

    <!-- ================= 状态机提示 ================= -->
    <p class="mb-2 text-[10px] leading-relaxed text-text-disabled">
      流程：等待开始 → 进行中 ⇄ 已暂停 → 已结束
    </p>

    <!-- ================= 按钮 ================= -->
    <div class="grid grid-cols-4 gap-1.5">
      <button
        v-for="button in ACTION_BUTTONS"
        :key="button.key"
        type="button"
        class="rounded-btn border px-1 py-1.5 text-[11px] transition-colors disabled:cursor-not-allowed disabled:opacity-35"
        :class="button.cls"
        :disabled="!isEnabled(button.key) || pendingAction !== null || directorStore.submitting"
        :title="titleOf(button)"
        @click="handleClick(button)"
      >
        {{ pendingAction === button.key ? '…' : button.label }}
      </button>
    </div>

    <!-- ================= 引擎状态（判断「真的在跑吗」） ================= -->
    <div class="mt-2.5 flex flex-col gap-1 rounded-btn border border-border bg-bg-secondary/60 px-2 py-1.5">
      <div class="flex items-center justify-between text-[10px]">
        <span class="text-text-secondary">行情引擎</span>
        <span :class="directorStore.running ? 'text-up' : 'text-text-disabled'">
          {{ directorStore.running ? '推进中' : '已停止' }}
          <template v-if="directorStore.engineMode">
            · Mode {{ directorStore.engineMode }}
          </template>
        </span>
      </div>
      <div class="flex items-center justify-between text-[10px]">
        <span class="text-text-secondary">累计 tick</span>
        <span class="num-mono text-text-disabled">{{ tickText }}</span>
      </div>
      <div class="flex items-center justify-between text-[10px]">
        <span class="text-text-secondary">在线连接</span>
        <span class="num-mono" :class="directorStore.onlineCount > 0 ? 'text-up' : 'text-text-disabled'">
          {{ directorStore.onlineCount }}
        </span>
      </div>
    </div>

    <!-- 提示：暂停/结束时行情停止，非 bug -->
    <p
      v-if="!directorStore.running && directorStore.status !== 'ended'"
      class="mt-1.5 text-[10px] leading-relaxed text-warning"
    >
      行情引擎未推进 —— 这是当前状态（{{ statusMeta.text }}）的正常表现，
      不是故障。
    </p>
  </section>
</template>
