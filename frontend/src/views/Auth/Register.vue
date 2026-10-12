<!--
  文件路径: frontend/src/views/Auth/Register.vue
  用途: 注册页。

  与登录页的差异（校验强度不同，原因很重要）
  ------------------------------------------------------------------
     注册的校验**必须与服务端一致**，否则玩家会经历
     「前端说没问题 → 提交 → 后端 422」这种最让人困惑的失败。
     因此这里逐条对齐 backend/app/schemas/auth.py：
       · username: 去首尾空格、非空、**不含空格**、长度 3~32（与 VARCHAR(32) 对齐）
       · password: 至少 6 位；UTF-8 编码后 **≤ 72 字节**（bcrypt 上限）
         —— 中文密码尤其要注意：一个汉字 3 字节，24 个汉字就会超限。
           只校验字符数会让 30 个汉字通过前端、然后在后端哈希阶段被拒。
       · 二次确认密码（后端没有这个字段，纯前端校验，防手滑）

  ★ 密码长度的「字节」校验是本页最容易被忽略的一点
     后端注释明确指出：只按字符数校验会放过去然后在哈希阶段抛异常 → 500。
     前端提前拦住，能把它变成一句清楚的提示。
-->

<script setup lang="ts">
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { describeAuthError, extractFieldErrors } from '@/api/auth'
import { DISCLAIMER_TEXT } from '@/utils/constants'
import { useSymbolStore, useUserStore } from '@/stores'
import type { RegisterRequest } from '@/types/api'

const router = useRouter()
const route = useRoute()
const userStore = useUserStore()
const symbolStore = useSymbolStore()

const formRef = ref<FormInstance>()

const form = reactive({
  username: '',
  password: '',
  confirmPassword: '',
  /** 邮箱可选（后端 max_length=128） */
  email: '',
})

const submitting = ref(false)

/** 后端 422 的字段级错误（展示在表单顶部的错误框里，见下方 handleSubmit） */
const serverErrors = ref<Record<string, string>>({})

/** 是否有字段级错误（决定要不要用 ElMessage，避免同一件事提示两遍） */
const hasServerErrors = computed(() => Object.keys(serverErrors.value).length > 0)

// ---------------------------------------------------------------------------
// 与后端对齐的常量（改后端时要同步）
// ---------------------------------------------------------------------------
const USERNAME_MIN = 3
const USERNAME_MAX = 32
const PASSWORD_MIN = 6
const PASSWORD_MAX = 64
/** bcrypt 只处理明文前 72 字节（core/security.BCRYPT_MAX_BYTES） */
const BCRYPT_MAX_BYTES = 72

// ---------------------------------------------------------------------------
// 校验规则（逐条对齐后端 schemas/auth.py）
// ---------------------------------------------------------------------------
const rules = reactive<FormRules<typeof form>>({
  username: [
    { required: true, message: '请输入用户名', trigger: 'blur' },
    {
      min: USERNAME_MIN,
      max: USERNAME_MAX,
      message: `用户名长度需在 ${USERNAME_MIN}~${USERNAME_MAX} 个字符之间`,
      trigger: 'blur',
    },
    {
      // 后端明确拒绝含空格的用户名（否则日志与邀请码容易看混）
      validator: (_rule, value: string, callback) => {
        if (value && value.trim() !== value) {
          callback(new Error('用户名首尾不能有空格'))
          return
        }
        if (value && /\s/.test(value)) {
          callback(new Error('用户名不能包含空格'))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
  password: [
    { required: true, message: '请输入密码', trigger: 'blur' },
    {
      min: PASSWORD_MIN,
      max: PASSWORD_MAX,
      message: `密码至少 ${PASSWORD_MIN} 位`,
      trigger: 'blur',
    },
    {
      // ★ 字节数校验：中文密码一个汉字 3 字节，24 个汉字就会超过 bcrypt 的 72 字节
      validator: (_rule, value: string, callback) => {
        if (value && new TextEncoder().encode(value).length > BCRYPT_MAX_BYTES) {
          callback(new Error(`密码过长（UTF-8 编码后不得超过 ${BCRYPT_MAX_BYTES} 字节）`))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
  confirmPassword: [
    { required: true, message: '请再次输入密码', trigger: 'blur' },
    {
      validator: (_rule, value: string, callback) => {
        if (value !== form.password) {
          callback(new Error('两次输入的密码不一致'))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
  email: [
    {
      // 邮箱可选：只有填了才校验格式
      validator: (_rule, value: string, callback) => {
        if (!value) {
          callback()
          return
        }
        // 不追求完美 RFC 正则：只要像邮箱即可，真正的有效性由「能否收到邮件」决定
        if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value)) {
          callback(new Error('邮箱格式不正确'))
          return
        }
        if (value.length > 128) {
          callback(new Error('邮箱过长'))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
})

// ---------------------------------------------------------------------------
// 跳转目标（与登录页同一套安全处理，见 Login.vue 的详细说明）
// ---------------------------------------------------------------------------
const redirectTarget = computed<string>(() => {
  const raw = route.query.redirect
  const value = Array.isArray(raw) ? raw[0] : raw
  if (typeof value !== 'string' || !value) return '/'
  if (!value.startsWith('/') || value.startsWith('//') || value.startsWith('/\\')) return '/'
  return value
})

/** 密码强度提示（纯展示，不阻断提交 —— 后端只要求 ≥ 6 位，前端不擅自加硬规则） */
const passwordHint = computed(() => {
  const value = form.password
  if (!value) return null

  const bytes = new TextEncoder().encode(value).length
  const hasLetter = /[a-zA-Z]/.test(value)
  const hasDigit = /\d/.test(value)
  const hasSymbol = /[^a-zA-Z0-9]/.test(value)
  const kinds = [hasLetter, hasDigit, hasSymbol].filter(Boolean).length

  if (value.length < PASSWORD_MIN) {
    return { text: `还需 ${PASSWORD_MIN - value.length} 位`, level: 'weak' as const }
  }
  if (kinds >= 3 && value.length >= 10) {
    return { text: `较强（${bytes} 字节）`, level: 'strong' as const }
  }
  if (kinds >= 2) {
    return { text: `一般（${bytes} 字节）`, level: 'medium' as const }
  }
  return { text: `偏弱（${bytes} 字节），建议混合字母与数字`, level: 'weak' as const }
})

// ---------------------------------------------------------------------------
// 提交
// ---------------------------------------------------------------------------
async function handleSubmit(): Promise<void> {
  if (!formRef.value) return

  const valid = await formRef.value.validate().catch(() => false)
  if (!valid) return

  submitting.value = true
  try {
    const payload: RegisterRequest = {
      username: form.username.trim(),
      password: form.password,
      // 邮箱为空时传 null（后端是 Optional），不要传空字符串 ——
      // 空串会被当成一个真实存在的空邮箱存进去
      email: form.email.trim() ? form.email.trim() : null,
    }

    const user = await userStore.register(payload)

    // 后端注册后**直接返回令牌**（文字版 11.1），因此注册成功即已登录
    ElMessage.success(`注册成功，欢迎 ${user.username ?? '玩家'}`)
    await router.replace(redirectTarget.value)
  } catch (error) {
    // 用户名占用 / 密码不合法等，后端 422 会带字段信息
    const fieldErrors = extractFieldErrors(error)
    if (Object.keys(fieldErrors).length > 0) {
      const firstField = Object.keys(fieldErrors)[0]
      formRef.value?.validateField(firstField).catch(() => undefined)
    }
    ElMessage.error(describeAuthError(error))
  } finally {
    submitting.value = false
  }
}

function handleEnter(): void {
  void handleSubmit()
}

function goLogin(): void {
  void router.push({ name: 'login', query: route.query })
}

/** 填一个随机用户名（校园场景下让大家快速开局，避免「名字被占用」反复试） */
function fillRandomUsername(): void {
  const adjectives = ['熬夜', '佛系', '上头', '冷静', '稳健', '梭哈']
  const nouns = ['韭菜', '庄家', '选手', '散户', '学霸', '赌狗']
  const pick = <T,>(arr: T[]): T => arr[Math.floor(Math.random() * arr.length)]
  form.username = `${pick(adjectives)}${pick(nouns)}${Math.floor(Math.random() * 900 + 100)}`
  // 手动触发一次校验，让「长度/空格」提示立即消失
  formRef.value?.validateField('username').catch(() => undefined)
}

onMounted(() => {
  void symbolStore.ensureLoaded()
})
</script>

<template>
  <div class="relative flex min-h-full items-center justify-center bg-bg-primary p-4">
    <div
      class="pointer-events-none absolute inset-0 opacity-[0.04]"
      style="
        background-image: linear-gradient(var(--border) 1px, transparent 1px),
          linear-gradient(90deg, var(--border) 1px, transparent 1px);
        background-size: 32px 32px;
      "
    />

    <div
      class="relative w-full max-w-lg overflow-hidden rounded-modal border border-border bg-bg-secondary shadow-high"
    >
      <!-- ---------- 头部 ---------- -->
      <div class="border-b border-border p-6">
        <div class="mb-1 flex items-center gap-2">
          <span class="text-xl">📊</span>
          <h1 class="text-title-md text-text-primary">注册新账号</h1>
        </div>
        <p class="text-caption text-text-secondary">
          初始资金 100,000 虚拟币 · 已有账号？
          <button
            type="button"
            class="text-accent underline-offset-2 hover:underline"
            @click="goLogin"
          >
            去登录
          </button>
        </p>
      </div>

      <!-- ---------- 表单 ---------- -->
      <div class="p-6">
        <el-form
          ref="formRef"
          :model="form"
          :rules="rules"
          label-position="top"
          :disabled="submitting"
          @submit.prevent="handleEnter"
        >
          <!-- 服务端字段级错误（422）：集中展示，包含后端给出的中文原因 -->
          <el-alert
            v-if="hasServerErrors"
            type="error"
            :closable="false"
            show-icon
            class="mb-4"
          >
            <template #title>注册失败，请修正以下内容</template>
            <ul class="mt-1 list-inside list-disc text-caption">
              <li v-for="(msg, field) in serverErrors" :key="field">{{ msg }}</li>
            </ul>
          </el-alert>

          <el-form-item prop="username">
            <template #label>
              <div class="flex w-full items-center justify-between">
                <span>用户名</span>
                <button
                  type="button"
                  class="text-[11px] text-accent hover:underline"
                  @click="fillRandomUsername"
                >
                  随机取一个
                </button>
              </div>
            </template>
            <el-input
              v-model="form.username"
              placeholder="3~32 个字符，不能含空格"
              autocomplete="username"
              clearable
            />
          </el-form-item>

          <el-form-item prop="password">
            <template #label>
              <div class="flex w-full items-center justify-between">
                <span>密码</span>
                <span
                  v-if="passwordHint"
                  class="text-[11px]"
                  :class="
                    passwordHint.level === 'strong'
                      ? 'text-down'
                      : passwordHint.level === 'medium'
                        ? 'text-warning'
                        : 'text-text-disabled'
                  "
                >
                  {{ passwordHint.text }}
                </span>
              </div>
            </template>
            <el-input
              v-model="form.password"
              type="password"
              placeholder="至少 6 位"
              autocomplete="new-password"
              show-password
            />
          </el-form-item>

          <el-form-item prop="confirmPassword">
            <template #label>确认密码</template>
            <el-input
              v-model="form.confirmPassword"
              type="password"
              placeholder="再次输入密码"
              autocomplete="new-password"
              show-password
              @keyup.enter="handleEnter"
            />
          </el-form-item>

          <el-form-item prop="email">
            <template #label>
              <span>邮箱 <span class="text-[11px] text-text-disabled">（可选）</span></span>
            </template>
            <el-input v-model="form.email" placeholder="用于找回账号，可留空" clearable />
          </el-form-item>

          <el-button
            type="primary"
            size="large"
            class="w-full"
            :loading="submitting"
            @click="handleSubmit"
          >
            {{ submitting ? '注册中…' : '注册并进入' }}
          </el-button>
        </el-form>

        <p class="mt-4 text-[11px] leading-relaxed text-text-disabled">
          注册即为同意：本系统为校园模拟盘，所有交易均为虚拟，不涉及真实资金，
          也不代表任何真实考试成绩。
        </p>

        <!--
          成为导演的申请入口（与登录页同一处缺口，两页都要有）。

          ★ 与登录页的**语义差别**，必须说清楚（否则申请人会白填一遍）：
            本页注册出来的是**普通玩家**账号（role=trading）。
            导演**不是**一个可以选的注册选项，而是一条独立的申请流程：
              · 页面上提交的用户名/密码 = “未来的导演账号”，当下不会创建；
              · 要等超级导演在后台审批通过，系统才开始建号；
              · 而且申请人 **不能**用已注册的用户名（后端会报“用户名已被占用”）——
                也就是说“把现有玩家号升级成导演”这条路**不存在**。
            所以下面那句写的是「另申请一个导演账号」，而不是“升级为导演”。
        -->
        <p class="mt-3 text-center text-[11px] text-text-disabled">
          想当导演？
          <router-link
            :to="{ name: 'director-apply' }"
            data-director-apply-entry="register"
            class="text-accent underline-offset-2 hover:underline"
          >
            另申请一个导演账号
          </router-link>
        </p>
      </div>

      <!-- ---------- 底部免责声明 ---------- -->
      <div class="border-t border-border bg-bg-tertiary px-4 py-2">
        <p class="text-center text-[11px] text-text-disabled">{{ DISCLAIMER_TEXT }}</p>
      </div>
    </div>
  </div>
</template>
