<!--
  文件路径: frontend/src/components/Director/ScriptPanel.vue
  用途: 剧本库 —— 一键加载剧情（保存/运行/中止/删除），拍摄效率工具。

  需求对照
  ------------------------------------------------------------------
   · 剧本列表：显示所有已保存剧本，每个有「运行」按钮        → 上半部分
   · 新建剧本：弹窗输入 name + description + steps           → 弹窗（JSON 编辑）
   · 执行时：进度条 + 当前第几步 + 「中止」按钮               → 运行区

  ★★ 四个关键设计决定

  1) **「运行」是异步的：返回的是“已启动”，不是“已跑完”**
     剧本里有 delay_s（几十秒量级）。后端用后台任务执行，接口立刻返回；
     进度靠 `GET /script/status` 轮询（2 秒一次）。
     ⚠️ 若把「已启动」显示成「已跑完」，导演会以为剧情演完了 —— 这是静默失效。

  2) **进度条走 `done_steps / total_steps`，不是 `current_step`**
     current_step 是“正在执行的那一步”，在它完成前把它算成已完成
     会让进度条先到 100% 再停一下（看起来像卡住）。后端两个字段都给，
     就是为了让前端能选对那个。

  3) **轮询只在运行时开**
     跑完/中止后立刻停（store 里 `scriptRunChannelId` 置空）。
     不停的话，控制台一开着就永远每 2 秒请求一次。

  4) **步骤用 JSON 编辑，但给「模板」按钮**
     可视化编辑器要为 4 种动作各做一套表单，而且改一个字段就要加一处 UI，
     很容易与后端校验漂移（后端才是白名单真源）。
     JSON 编辑 + 一键插入该动作的模板，能让导演不必记字段名，
     同时保持“写进去的就是要执行的”。
-->

<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { useDirectorStore } from '@/stores'
import type { DirectorScriptStep } from '@/api/director'

const directorStore = useDirectorStore()

// ===========================================================================
// 进度轮询
// ===========================================================================
/** 进度轮询间隔：剧本每步至少几百毫秒，2 秒足够且不吵 */
const SCRIPT_POLL_MS = 2_000
let pollTimer: ReturnType<typeof setInterval> | null = null

function startPolling(): void {
  if (pollTimer !== null) return
  pollTimer = setInterval(() => {
    void directorStore.pollScriptStatus()
  }, SCRIPT_POLL_MS)
}

function stopPolling(): void {
  if (pollTimer !== null) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

/** 只有当“正在跑”时才轮询 —— 停机条件写在一处，避免漏 */
watch(
  () => directorStore.scriptRunning,
  (running) => {
    if (running) startPolling()
    else stopPolling()
  },
)

onMounted(() => {
  void directorStore.fetchScripts()
  // ★ 显式开启轮询意图，再拉一次 ——
  //   若进入页面时剧本已经在跑（比如切了标签页回来），会继续轮询；
  //   若没在跑，那一次响应会把轮询关掉（不会持续请求）。
  directorStore.setScriptPolling(true)
  void directorStore.pollScriptStatus().then(() => {
    if (directorStore.scriptRunning) startPolling()
  })
})

onBeforeUnmount(() => {
  stopPolling()
  // ★ 停掉 store 里的轮询意图（否则别的页面/下一次挂载会继续拉）
  directorStore.setScriptPolling(false)
})

// ===========================================================================
// 运行状态展示
// ===========================================================================
const run = computed(() => directorStore.scriptRun)

/** 状态文案（含“跑完了但有失败步骤”这种情况 —— 不能只说“完成”） */
const runStatusText = computed(() => {
  const state = run.value
  if (!state) return ''
  const failed = state.results.filter((item) => !item.ok).length
  switch (state.status) {
    case 'running':
      return `运行中：第 ${state.current_step}/${state.total_steps} 步`
    case 'finished':
      return failed > 0
        ? `已完成（${state.total_steps} 步中有 ${failed} 步未生效）`
        : `已完成（共 ${state.total_steps} 步）`
    case 'aborted':
      return `已中止（完成 ${state.done_steps}/${state.total_steps} 步）`
    case 'failed':
      return `执行异常：${state.error ?? '未知错误'}`
    default:
      return state.status
  }
})

/** 状态对应的颜色语义（running=强调色 / finished=涨色 / aborted·failed=跌色） */
const runStatusClass = computed(() => {
  switch (run.value?.status) {
    case 'finished':
      return 'text-up'
    case 'aborted':
    case 'failed':
      return 'text-danger'
    default:
      return 'text-accent'
  }
})

/** 每步结果摘要（把 detail 里的 ok_action 之类翻成人话） */
function stepResultText(item: { step: number; action: string; ok: boolean }): string {
  return `${item.step}. ${ACTION_LABELS[item.action] ?? item.action}${item.ok ? '' : '（未生效）'}`
}

/** 动作 → 中文名（与后端 SCRIPT_ACTIONS 对应；只用于展示） */
const ACTION_LABELS: Record<string, string> = {
  set_price: '改价',
  trigger_event: '触发事件',
  broadcast_news: '广播新闻',
  force_liquidate: '强平玩家',
}

// ===========================================================================
// 新建 / 编辑剧本
// ===========================================================================
const editorVisible = ref(false)
const editorName = ref('')
const editorDesc = ref('')
/** JSON 文本（提交前解析 + 本地粗校验） */
const editorStepsText = ref('')
const editorError = ref('')
const submitting = ref(false)

/** 默认模板：一步广播新闻（最小可用剧本，避免空编辑器让人不知从何写起） */
const DEFAULT_STEPS = JSON.stringify(
  [{ delay_s: 0, action: 'broadcast_news', content: '剧情开始' }],
  null,
  2,
)

function openEditor(): void {
  editorName.value = ''
  editorDesc.value = ''
  editorStepsText.value = DEFAULT_STEPS
  editorError.value = ''
  editorVisible.value = true
}

function openEditorFor(script: { name: string; description: string; steps: DirectorScriptStep[] }): void {
  editorName.value = script.name
  editorDesc.value = script.description
  editorStepsText.value = JSON.stringify(script.steps, null, 2)
  editorError.value = ''
  editorVisible.value = true
}

/** 插入一个动作的模板（导演不必记字段名） */
const STEP_TEMPLATES: Array<{ label: string; step: Record<string, unknown> }> = [
  {
    label: '改价',
    step: { delay_s: 0, action: 'set_price', symbol: 'MAT', value: 6.5 },
  },
  {
    label: '触发事件',
    step: {
      delay_s: 3,
      action: 'trigger_event',
      event_type: 'monthly',
      symbols: ['MAT', 'PHY'],
      magnitude: -0.15,
    },
  },
  {
    label: '广播新闻',
    step: { delay_s: 0, action: 'broadcast_news', content: '这里写新闻内容' },
  },
  {
    label: '强平玩家',
    step: { delay_s: 2, action: 'force_liquidate', username: 'auto' },
  },
]

function insertTemplate(step: Record<string, unknown>): void {
  let steps: unknown[] = []
  try {
    const parsed = JSON.parse(editorStepsText.value)
    if (Array.isArray(parsed)) steps = parsed
  } catch {
    // 当前文本不是合法 JSON：不覆盖它，直接给一个只含该模板的新数组
    steps = []
  }
  steps.push(step)
  editorStepsText.value = JSON.stringify(steps, null, 2)
  editorError.value = ''
}

/**
 * 本地解析 + **粗校验**。
 *
 * ⚠️ 只做“值不值得发给后端”的判断（是不是 JSON、是不是数组、每步有没有 action）。
 *    **动作白名单与参数规则一律不在这里复述** —— 那是后端
 *    `services/director_script.normalize_steps` 的职责，前端再写一份
 *    就会变成“两套口径”（后端加了动作，前端仍拦着）。
 */
function parseSteps(): DirectorScriptStep[] | null {
  let parsed: unknown
  try {
    parsed = JSON.parse(editorStepsText.value)
  } catch (error) {
    editorError.value = `步骤不是合法的 JSON：${(error as Error).message}`
    return null
  }
  if (!Array.isArray(parsed) || parsed.length === 0) {
    editorError.value = '步骤必须是非空数组'
    return null
  }
  for (const [index, item] of parsed.entries()) {
    if (typeof item !== 'object' || item === null || Array.isArray(item)) {
      editorError.value = `第 ${index + 1} 步必须是对象`
      return null
    }
    if (!(item as { action?: unknown }).action) {
      editorError.value = `第 ${index + 1} 步缺少 action`
      return null
    }
  }
  editorError.value = ''
  return parsed as DirectorScriptStep[]
}

async function submitEditor(): Promise<void> {
  const name = editorName.value.trim()
  if (!name) {
    editorError.value = '剧本名不能为空'
    return
  }
  const steps = parseSteps()
  if (!steps) return

  submitting.value = true
  try {
    const result = await directorStore.saveScript(name, editorDesc.value.trim(), steps)
    if (!result) {
      editorError.value = directorStore.lastError ?? '保存失败'
      return
    }
    editorVisible.value = false
    ElMessage.success(result.message || '已保存')
  } finally {
    submitting.value = false
  }
}

// ===========================================================================
// 运行 / 中止 / 删除
// ===========================================================================
async function handleRun(name: string): Promise<void> {
  try {
    await ElMessageBox.confirm(
      `将按剧本「${name}」逐步改变行情（可能包含强平玩家）。\n\n` +
        '已执行过的步骤**不会回滚**，确认运行？',
      '确认运行剧本',
      { confirmButtonText: '运行', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  const result = await directorStore.runScript(name)
  if (!result) {
    ElMessage.error(directorStore.lastError ?? '启动失败')
    return
  }
  ElMessage.success(result.message || '已启动')
  if (directorStore.scriptRunning) startPolling()
}

async function handleAbort(): Promise<void> {
  const state = run.value
  if (!state) return
  try {
    await ElMessageBox.confirm(
      `中止剧本「${state.script_name}」？\n\n` +
        '★ 已执行过的步骤不会回滚（剧本是逐步施加，不是事务）。',
      '确认中止',
      { confirmButtonText: '中止', cancelButtonText: '继续跑', type: 'warning' },
    )
  } catch {
    return
  }
  await directorStore.abortScript()
  ElMessage.info('已请求中止（当前步的等待结束后生效）')
}

async function handleDelete(name: string): Promise<void> {
  try {
    await ElMessageBox.confirm(`删除剧本「${name}」？此操作不可撤销。`, '确认删除', {
      confirmButtonText: '删除',
      cancelButtonText: '取消',
      type: 'warning',
    })
  } catch {
    return
  }
  const result = await directorStore.removeScript(name)
  if (!result) {
    ElMessage.error(directorStore.lastError ?? '删除失败')
    return
  }
  // ★ deleted=false 是“本来就没有”，与“删失败”不是一回事（后端刻意这么设计）
  ElMessage.success(result.deleted ? '已删除' : '该剧本已不存在（可能已被删除）')
}

/** 正在运行的那个剧本名（用来禁用其它剧本的运行按钮） */
const runningName = computed(() => (directorStore.scriptRunning ? run.value?.script_name ?? null : null))

/** 格式化时长（秒 → 人话） */
function formatDuration(seconds: number): string {
  if (seconds <= 0) return '立即'
  if (seconds < 60) return `${Math.round(seconds)} 秒`
  return `${Math.floor(seconds / 60)} 分 ${Math.round(seconds % 60)} 秒`
}
</script>

<template>
  <section class="rounded-card border border-border bg-bg-primary p-3">
    <header class="mb-2 flex items-center justify-between">
      <h3 class="text-title-sm text-text-primary">剧本库</h3>
      <button
        type="button"
        class="rounded-btn border border-accent/50 px-2 py-0.5 text-[11px] text-accent transition-colors hover:bg-accent/10 disabled:opacity-40"
        :disabled="directorStore.submitting"
        data-script-new
        @click="openEditor"
      >
        + 新建剧本
      </button>
    </header>

    <!-- ================= 运行状态（仅在跑过之后显示） ================= -->
    <div v-if="run" class="mb-2 rounded-btn border border-border bg-bg-secondary p-2" data-script-run-state>
      <div class="flex items-center justify-between">
        <span class="text-caption text-text-primary">
          {{ run.script_name }}
        </span>
        <span class="text-[11px]" :class="runStatusClass" data-script-run-status>
          {{ runStatusText }}
        </span>
      </div>

      <!-- 进度条：宽度用内联 style（值来自 computed，不是硬编码颜色） -->
      <div class="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-bg-tertiary" data-script-progress-track>
        <div
          class="h-full rounded-full bg-accent transition-all"
          :style="{ width: directorStore.scriptProgress + '%' }"
          data-script-progress-bar
        />
      </div>

      <div class="mt-1.5 flex items-center justify-between">
        <span class="text-[10px] text-text-disabled">
          {{ directorStore.scriptProgress }}%
          <template v-if="run.current_action">
            · 正在：{{ ACTION_LABELS[run.current_action] ?? run.current_action }}
          </template>
        </span>
        <button
          v-if="directorStore.scriptRunning"
          type="button"
          class="rounded-btn border border-danger px-2 py-0.5 text-[11px] text-danger transition-colors hover:bg-danger/10"
          data-script-abort
          @click="handleAbort"
        >
          中止
        </button>
      </div>

      <!-- 每步结果（失败的步骤必须显眼：这是“剧情没演成”的唯一线索） -->
      <ul v-if="run.results.length > 0" class="mt-1.5 flex flex-col gap-0.5">
        <li
          v-for="item in run.results"
          :key="item.step"
          class="text-[10px] leading-tight"
          :class="item.ok ? 'text-text-disabled' : 'text-danger'"
        >
          {{ item.ok ? '✓' : '✗' }} {{ stepResultText(item) }}
        </li>
      </ul>
    </div>

    <!-- ================= 剧本列表 ================= -->
    <div v-if="directorStore.scripts.length === 0" class="rounded-btn border border-dashed border-border px-2 py-3 text-center">
      <p class="text-[11px] text-text-disabled">
        还没有剧本。点右上角「新建剧本」创建，
        或在后端跑 <code class="text-accent">python -m scripts.seed_scripts</code> 灌入预置剧本。
      </p>
    </div>

    <ul v-else class="flex flex-col gap-1" data-script-list>
      <li
        v-for="script in directorStore.scripts"
        :key="script.name"
        class="rounded-btn border border-border px-2 py-1.5 transition-colors hover:bg-bg-secondary"
        data-script-row
      >
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-1.5">
              <span class="truncate text-caption text-text-primary">{{ script.name }}</span>
              <span class="shrink-0 text-[10px] text-text-disabled">
                {{ script.step_count }} 步 · {{ formatDuration(script.total_delay_s) }}
              </span>
            </div>
            <p v-if="script.description" class="mt-0.5 truncate text-[10px] text-text-secondary">
              {{ script.description }}
            </p>
          </div>
          <div class="flex shrink-0 items-center gap-1">
            <button
              type="button"
              class="rounded-btn border border-accent/50 px-2 py-0.5 text-[10px] text-accent transition-colors hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
              :disabled="directorStore.scriptRunning || directorStore.submitting"
              :title="runningName ? `正在运行「${runningName}」，请先中止` : '按步骤执行这个剧本'"
              data-script-run
              @click="handleRun(script.name)"
            >
              运行
            </button>
            <button
              type="button"
              class="rounded-btn border border-border px-2 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
              title="编辑（保存时同名覆盖）"
              data-script-edit
              @click="openEditorFor(script)"
            >
              编辑
            </button>
            <button
              type="button"
              class="rounded-btn border border-danger px-2 py-0.5 text-[10px] text-danger transition-colors hover:bg-danger/10"
              data-script-delete
              @click="handleDelete(script.name)"
            >
              删除
            </button>
          </div>
        </div>
      </li>
    </ul>

    <p class="mt-2 text-[10px] leading-relaxed text-text-disabled">
      剧本会**逐步**改变行情（改价 / 事件 / 新闻 / 强平），已执行的部分不会回滚。
      同一频道同时只能跑一个剧本。
    </p>

    <!-- ================= 新建 / 编辑弹窗 ================= -->
    <div
      v-if="editorVisible"
      class="fixed inset-0 z-[1000] flex items-center justify-center bg-black/50 p-4"
      data-script-editor
      @click.self="editorVisible = false"
    >
      <div class="flex max-h-full w-full max-w-lg flex-col rounded-card border border-border bg-bg-primary p-3">
        <h3 class="mb-2 text-title-sm text-text-primary">
          {{ editorName ? '编辑剧本' : '新建剧本' }}
        </h3>

        <label class="text-caption text-text-secondary">剧本名（同名则覆盖）</label>
        <input
          v-model="editorName"
          type="text"
          maxlength="40"
          class="mb-2 mt-0.5 w-full rounded-btn border border-border bg-bg-secondary px-2 py-1 text-caption text-text-primary outline-none focus:border-accent/60"
          data-script-name
          placeholder="例如：朋友爆仓转学"
        />

        <label class="text-caption text-text-secondary">说明（选填）</label>
        <input
          v-model="editorDesc"
          type="text"
          maxlength="200"
          class="mb-2 mt-0.5 w-full rounded-btn border border-border bg-bg-secondary px-2 py-1 text-caption text-text-primary outline-none focus:border-accent/60"
          data-script-desc
          placeholder="一句话说明这段剧情"
        />

        <div class="mb-1 flex items-center justify-between">
          <label class="text-caption text-text-secondary">步骤（JSON）</label>
          <div class="flex items-center gap-1">
            <button
              v-for="tmpl in STEP_TEMPLATES"
              :key="tmpl.label"
              type="button"
              class="rounded-btn border border-border px-1.5 py-0.5 text-[10px] text-text-secondary transition-colors hover:bg-bg-tertiary"
              :title="`追加一个「${tmpl.label}」步骤模板`"
              data-script-template
              @click="insertTemplate(tmpl.step)"
            >
              +{{ tmpl.label }}
            </button>
          </div>
        </div>

        <textarea
          v-model="editorStepsText"
          rows="10"
          spellcheck="false"
          class="w-full resize-y rounded-btn border border-border bg-bg-secondary p-2 font-mono text-[11px] leading-relaxed text-text-primary outline-none focus:border-accent/60"
          data-script-steps
        />

        <p v-if="editorError" class="mt-1 text-[11px] text-danger" data-script-error>
          {{ editorError }}
        </p>
        <p v-else class="mt-1 text-[10px] leading-relaxed text-text-disabled">
          支持的动作：改价 set_price / 触发事件 trigger_event /
          广播新闻 broadcast_news / 强平玩家 force_liquidate。
          每步用 <code class="text-accent">delay_s</code> 表示**本步执行前**等待多少秒。
          具体参数由后端校验（这里不做第二套规则）。
        </p>

        <div class="mt-3 flex items-center justify-end gap-2">
          <button
            type="button"
            class="rounded-btn border border-border px-3 py-1 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary"
            data-script-cancel
            @click="editorVisible = false"
          >
            取消
          </button>
          <button
            type="button"
            class="rounded-btn border border-accent/50 bg-accent/15 px-3 py-1 text-caption text-accent transition-colors hover:bg-accent/25 disabled:opacity-40"
            :disabled="submitting || !editorName.trim()"
            data-script-save
            @click="submitEditor"
          >
            保存
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
