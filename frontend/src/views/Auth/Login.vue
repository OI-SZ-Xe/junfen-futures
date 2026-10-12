<!--
  文件路径: frontend/src/views/Auth/Login.vue
  用途: 登录页。

  设计说明
  ------------------------------------------------------------------
   · 使用 layout='blank'（见 router/routes.ts）：全屏、无顶栏与页脚，专注登录。
     但**免责声明仍要显示**（项目硬性要求：片头片尾都要有，登录页相当于片头）。
   · 主题自适应：全部用 CSS 变量 / 语义 token（bg-secondary / text-primary / border），
     所以深色浅色都正确；Element Plus 的输入框颜色由 .dark 类自动跟随
     （ThemeStore 会同时设置 data-theme 与 .dark）。
   · 错误提示：优先显示在**表单字段下方**（后端 422 会给出具体字段），
     其余错误用 ElMessage 提示。不用 alert（会阻塞渲染）。
   · 登录成功后跳转到 ?redirect= 指定的页面（守卫在拦下未登录访问时会带上它），
     这样「点开 /game/trade → 被拦 → 登录 → 回到 /game/trade」的体验是连贯的。

  ★ 关于 redirect 参数的安全处理（重要）
     直接 router.push(redirect) 会让攻击者构造
     /login?redirect=https://evil.com 把登录后的用户带去外站（开放重定向）。
     因此只接受**站内绝对路径**（以单个 '/' 开头且不是 '//'），其余一律回首页。
-->

<script setup lang="ts">
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { describeAuthError, extractFieldErrors } from '@/api/auth'
import { DISCLAIMER_TEXT } from '@/utils/constants'
import { useSymbolStore, useUserStore } from '@/stores'

const router = useRouter()
const route = useRoute()
const userStore = useUserStore()
const symbolStore = useSymbolStore()

const formRef = ref<FormInstance>()

const form = reactive({
  username: '',
  password: '',
})

/** 提交中（防重复点击；也用于按钮 loading） */
const submitting = ref(false)

/**
 * 后端返回的字段级错误（422）。
 *
 * 为什么要有这个：后端 422 的 detail 里带「哪个字段错了 + 中文原因」
 * （如「用户名长度需在 3~32 个字符之间」）。
 * 把具体原因完整展示出来，比只飘一句「填写内容不合法」有用得多。
 */
const serverErrors = ref<Record<string, string>>({})

/** 是否有字段级错误（决定要不要用 ElMessage，避免同一件事提示两遍） */
const hasServerErrors = computed(() => Object.keys(serverErrors.value).length > 0)

// ---------------------------------------------------------------------------
// 校验规则
// ---------------------------------------------------------------------------
/**
 * ⚠️ 登录时的校验**刻意比注册宽松**：
 *   与后端 schemas/auth.py 的 LoginRequest 一致 —— 登录不校验用户名长度，
 *   否则「长度不符」会返回 422，等于把「这个用户名是否存在」的结构信息
 *   泄露给攻击者（后端注释里明确说明「长度不符也应该正常返回用户名或密码错误」）。
 *   前端保持同一策略：只要求非空。
 */
const rules = reactive<FormRules<typeof form>>({
  username: [{ required: true, message: '请输入用户名', trigger: 'blur' }],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }],
})

// ---------------------------------------------------------------------------
// 跳转目标
// ---------------------------------------------------------------------------
/**
 * 解析 ?redirect= 参数，只允许站内路径。
 *
 * 拒绝的情况：绝对 URL（http://...）、协议相对（//evil.com）、
 * javascript: / data: 之类的伪协议 —— 这些都可能被用来做开放重定向或 XSS。
 */
const redirectTarget = computed<string>(() => {
  const raw = route.query.redirect
  const value = Array.isArray(raw) ? raw[0] : raw
  if (typeof value !== 'string' || !value) {
    return '/'
  }
  // 必须以单个 '/' 开头，且不能是 '//'（协议相对）或 '/\'
  if (!value.startsWith('/') || value.startsWith('//') || value.startsWith('/\\')) {
    return '/'
  }
  return value
})

// ---------------------------------------------------------------------------
// 提交
// ---------------------------------------------------------------------------
async function handleSubmit(): Promise<void> {
  // ★ 防双提交：登录按钮点击、表单 submit、输入框回车都可能触发本函数，
  //   而 validate() 是异步的，两次调用会**都通过**校验并发出两个请求
  //   （后端会两次签发令牌，界面上也会弹两条提示）。
  if (submitting.value) return
  if (!formRef.value) return

  // 每次提交先清掉上一次的服务端错误，避免旧错误留在界面上误导玩家
  serverErrors.value = {}

  // 先跑前端校验；不通过则不请求
  const valid = await formRef.value.validate().catch(() => false)
  if (!valid) return

  submitting.value = true
  try {
    const user = await userStore.login({
      username: form.username.trim(),
      password: form.password,
    })

    ElMessage.success(`欢迎回来，${user.username ?? '玩家'}`)

    // 登录成功后跳转（replace 而不是 push：避免用户按返回键又回到登录页）
    await router.replace(redirectTarget.value)
  } catch (error) {
    const fieldErrors = extractFieldErrors(error)
    if (Object.keys(fieldErrors).length > 0) {
      // 字段级错误：展示在表单上方的错误框里（不用 ElMessage，避免重复打扰）
      serverErrors.value = fieldErrors
    } else {
      ElMessage.error(describeAuthError(error))
    }
  } finally {
    submitting.value = false
  }
}

/** 回车直接提交（登录页最常见操作，值得支持） */
function handleEnter(): void {
  void handleSubmit()
}

/** 去注册（带上 redirect，注册成功后也能回到原本要去的页面） */
function goRegister(): void {
  void router.push({ name: 'register', query: route.query })
}

// ---------------------------------------------------------------------------
// 初始化
// ---------------------------------------------------------------------------
onMounted(() => {
  // 品种表在登录页就要用（右侧品种速览），且它是公开接口，
  // 未登录也能拉 —— 这正是后端把它做成公开接口的原因。
  void symbolStore.ensureLoaded()
})
</script>

<template>
  <div class="relative flex min-h-full items-center justify-center bg-bg-primary p-4">
    <!-- 背景装饰：极淡的网格，营造交易终端质感（UI 文档 1.1「专业感优先」） -->
    <div
      class="pointer-events-none absolute inset-0 opacity-[0.04]"
      style="
        background-image: linear-gradient(var(--border) 1px, transparent 1px),
          linear-gradient(90deg, var(--border) 1px, transparent 1px);
        background-size: 32px 32px;
      "
    />

    <!-- ================= 卡片 ================= -->
    <div
      class="relative w-full max-w-4xl overflow-hidden rounded-modal border border-border bg-bg-secondary shadow-high"
    >
      <div class="grid md:grid-cols-2">
        <!-- ---------- 左：品牌与品种速览 ---------- -->
        <div class="hidden flex-col justify-between p-8 md:flex">
          <div>
            <div class="mb-2 flex items-center gap-2">
              <span class="text-2xl">📊</span>
              <h1 class="text-title-lg text-text-primary">均分期货</h1>
            </div>
            <p class="text-body text-text-secondary">
              以各科平均分为标的物的模拟期货交易系统
            </p>

            <!-- 品种速览：用真实接口数据（证明品种表已加载成功） -->
            <div class="mt-6">
              <div class="mb-2 flex items-center gap-2 text-caption text-text-secondary">
                <span>品种</span>
                <span class="rounded-tag bg-bg-tertiary px-1.5 py-0.5 num-mono">
                  {{ symbolStore.total }}
                </span>
              </div>
              <div class="grid grid-cols-2 gap-x-4 gap-y-1">
                <div
                  v-for="item in symbolStore.items"
                  :key="item.code"
                  class="flex items-center justify-between text-caption"
                >
                  <span class="text-text-secondary">{{ item.name }}</span>
                  <span class="num-mono text-text-primary">{{ item.initial.toFixed(2) }}</span>
                </div>
              </div>
              <p v-if="symbolStore.isFallback" class="mt-2 text-[11px] text-warning">
                ⚠️ 品种表当前为本地兜底数据（未能连上后端）
              </p>
            </div>
          </div>

          <p class="mt-6 text-[11px] leading-relaxed text-text-disabled">
            八个科目价格 = 均分 ÷ 10；三个班级现货吃分红。<br />
            杠杆 0~1000 倍，爆仓线保证金率 0.5%。
          </p>
        </div>

        <!-- ---------- 右：登录表单 ---------- -->
        <div class="border-border p-6 md:border-l md:p-8">
          <h2 class="mb-1 text-title-md text-text-primary">登录</h2>
          <p class="mb-6 text-caption text-text-secondary">
            没有账号？
            <button
              type="button"
              class="text-accent underline-offset-2 hover:underline"
              @click="goRegister"
            >
              立即注册
            </button>
          </p>

          <el-form
            ref="formRef"
            :model="form"
            :rules="rules"
            label-position="top"
            :disabled="submitting"
            @submit.prevent="handleEnter"
          >
            <!-- 服务端字段级错误（422）：
                 放在表单顶部而不是每个字段下方，是因为 Element Plus 的
                 el-form-item 没有「外部注入错误」的公开 API，
                 硬塞需要自定义 rule 技巧（得不偿失）；这里集中展示已足够清楚。 -->
            <el-alert
              v-if="hasServerErrors"
              type="error"
              :closable="false"
              show-icon
              class="mb-4"
            >
              <template #title>提交失败，请修正以下内容</template>
              <ul class="mt-1 list-inside list-disc text-caption">
                <li v-for="(msg, field) in serverErrors" :key="field">{{ msg }}</li>
              </ul>
            </el-alert>

            <el-form-item label="用户名" prop="username">
              <el-input
                v-model="form.username"
                placeholder="请输入用户名"
                autocomplete="username"
                clearable
                size="large"
              />
            </el-form-item>

            <el-form-item label="密码" prop="password">
              <el-input
                v-model="form.password"
                type="password"
                placeholder="请输入密码"
                autocomplete="current-password"
                show-password
                size="large"
                @keyup.enter="handleEnter"
              />
            </el-form-item>

            <el-button
              type="primary"
              size="large"
              class="w-full"
              :loading="submitting"
              @click="handleSubmit"
            >
              {{ submitting ? '登录中…' : '登录' }}
            </el-button>
          </el-form>

          <p class="mt-4 text-[11px] text-text-disabled">
            登录即表示你已了解：所有交易均为模拟，不涉及任何真实资金。
          </p>

          <!--
            成为导演的申请入口。

            ★★ 为什么必须有这个链接（这是一处**真实的功能缺口**，不是装饰）：
              后端 `POST /api/admin/director/apply`（公开接口）、
              页面 `views/Auth/DirectorApply.vue`、路由 `/director/apply` **三者齐备**，
              但全站**没有任何链接指向它** —— 也就是说「任何人可申请成为导演」
              这条规则在界面里完全不可达，只能靠手输网址。
              属于本项目记录过的「数据在写、只缺出口」(S2) 一类缺口。

            ★ 为什么用 router-link 而不是 button + router.push：
              链接会渲染出真实 href（可中键新标签打开、可复制、无障碍识别），
              而按钮只能点击。

            ★ 为什么用**路由名**而不是路径字面量：
              `:to="{ name: 'director-apply' }"` 让跳转目标只有路由表一个真源；
              哪天路径从 /director/apply 改掉，这里不会静默失效。

            ★ 为什么放在登录页底部：
              申请人**此刻还没有账号**（账号要等超级导演审批通过才创建），
              所以这个入口既能在登录页、也能在注册页出现 —— 两处都要有，
              否则「还没注册的人」与「已有账号的人」各有一半概率找不到它。
          -->
          <p class="mt-3 text-center text-[11px] text-text-disabled">
            想当导演？
            <router-link
              :to="{ name: 'director-apply' }"
              data-director-apply-entry="login"
              class="text-accent underline-offset-2 hover:underline"
            >
              申请入口
            </router-link>
          </p>
        </div>
      </div>

      <!-- ---------- 底部免责声明（项目硬性要求） ---------- -->
      <div class="border-t border-border bg-bg-tertiary px-4 py-2">
        <p class="text-center text-[11px] text-text-disabled">{{ DISCLAIMER_TEXT }}</p>
      </div>
    </div>
  </div>
</template>
