<!--
  文件路径: frontend/src/views/Auth/DirectorApply.vue
  用途: 申请成为导演（**公开页面，无需登录**）。

  为什么需要这个页面（它不在本轮清单里，但是必需的）
  ------------------------------------------------------------------
  P24 规则是「任何人可申请成为导演」，后端 `POST /api/admin/director/apply`
  也是**公开接口**（不需要令牌）。但此前**没有任何界面**能调它 ——
  也就是说这条规则在系统里**完全不可达**：只能靠 curl。
  审批端（超级导演后台）已经做好了，申请端却是空的，这条流程是断的。

  所以补了这个页面。它同时让 `api/admin.ts` 的 `applyDirector` 有了调用方
  （否则那个函数是死代码）。

  ★★ 四个关键设计决定

  1) **`requiresAuth: false`**（路由里配的）
     申请人此时**还没有账号** —— 账号要等审批通过才创建。
     页面提交的是「未来的账号名 + 密码」，因此不能要求登录。
     若加了 requiresAuth，守卫会把人跳到登录页，而他没有账号可登 —— 死循环。

  2) **必须明确告知「这不是立即生效」**
     用户的直觉是「填完就能当导演」。实际上要**等超级导演审批**。
     不说的话，申请人会以为提交失败、然后反复提交。
     因此按钮下方常驻一句「提交后需等待超级导演审批，审批通过才会创建账号」。

  3) **密码规则的提示要与后端一致，且说明「为什么后台看不到」**
     后端 `_check_password_bytes` 限制的是 **UTF-8 字节数 ≤ 72**（bcrypt 上限），
     而不是字符数。30 个中文字符 = 90 字节 → 会被拒。
     这个区别必须写出来，否则中文密码的用户会遇到「明明只有 20 个字却说太长」。
     另外要说明**密码是加密存储的**（bcrypt），超级导演在后台**看不到** ——
     否则申请人会担心「管理员能看见我的密码」。

  4) **不做用户名可用性预检**
     后端在**批准时**才创建账号，因此「用户名被占用」这个错误
     会出现在**审批时**而不是申请时（审批接口会返回冲突）。
     页面无法提前知道用户名是否可用 —— 这是流程决定的，不是缺陷。
     如实说明这一点，避免申请人反复试不同用户名。
-->

<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, reactive } from 'vue'
import { useRouter } from 'vue-router'

import { useAdminStore } from '@/stores'
import { DISCLAIMER_TEXT } from '@/utils/constants'

/** 密码 UTF-8 字节上限（与后端 BCRYPT_MAX_PASSWORD_BYTES 一致） */
const BCRYPT_MAX_PASSWORD_BYTES = 72

const router = useRouter()
const adminStore = useAdminStore()

const form = reactive({
  username: '',
  password: '',
  confirmPassword: '',
  reason: '',
})

/** 密码的 UTF-8 字节数（不能按字符数算，见文件头说明 3） */
const passwordBytes = computed(() => new TextEncoder().encode(form.password).length)

/** 即时校验（只做能确定判断的项；用户名占用与否要等审批，见说明 4） */
const formError = computed<string | null>(() => {
  const username = form.username.trim()
  if (!username) return '请输入用户名'
  if (/\s/.test(username)) return '用户名不能包含空格'
  if (username.length < 3 || username.length > 20) return '用户名长度需在 3~20 个字符之间'
  if (!form.password) return '请输入密码'
  if (form.password.length < 6) return '密码至少 6 位'
  if (passwordBytes.value > BCRYPT_MAX_PASSWORD_BYTES) {
    return `密码过长（UTF-8 编码后 ${passwordBytes.value} 字节，上限 ${BCRYPT_MAX_PASSWORD_BYTES} 字节）`
  }
  if (form.password !== form.confirmPassword) return '两次输入的密码不一致'
  return null
})

/** 提交成功后是否显示成功态（提交后表单不能再改 —— 申请已进审批队列） */
async function handleSubmit(): Promise<void> {
  if (formError.value) {
    ElMessage.warning(formError.value)
    return
  }

  const ok = await adminStore.applyAsDirector({
    username: form.username.trim(),
    password: form.password,
    reason: form.reason.trim() || undefined,
  })

  if (!ok) {
    ElMessage.error(adminStore.lastError ?? '提交失败，请稍后重试')
    return
  }

  ElMessage.success('申请已提交，等待超级导演审批')
  // 提交后清掉密码（不再需要留在内存里）
  form.password = ''
  form.confirmPassword = ''
  await router.push({ name: 'home' })
}
</script>

<template>
  <div class="flex h-full items-center justify-center overflow-y-auto p-6">
    <div class="w-full max-w-md rounded-card border border-border bg-bg-secondary p-6 shadow-mid">
      <!-- ================= 标题 ================= -->
      <header class="mb-5 text-center">
        <div class="mb-1 text-title-lg">🎬</div>
        <h1 class="text-title-md text-text-primary">申请成为导演</h1>
        <p class="mt-1 text-caption leading-relaxed text-text-secondary">
          导演可以创建自己的频道（Mode B / C），
          <br />
          控制行情、触发事件、管理玩家。
        </p>
      </header>

      <!-- ================= 表单 ================= -->
      <div class="flex flex-col gap-2.5">
        <!-- 用户名 -->
        <div class="flex flex-col gap-1">
          <label class="text-caption text-text-secondary" for="apply-username">用户名</label>
          <input
            id="apply-username"
            v-model="form.username"
            type="text"
            autocomplete="username"
            maxlength="20"
            placeholder="3~20 个字符，不含空格"
            class="rounded-input border border-border bg-bg-primary px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
            :disabled="adminStore.submitting"
          />
        </div>

        <!-- 密码 -->
        <div class="flex flex-col gap-1">
          <label class="text-caption text-text-secondary" for="apply-password">密码</label>
          <input
            id="apply-password"
            v-model="form.password"
            type="password"
            autocomplete="new-password"
            placeholder="至少 6 位"
            class="rounded-input border border-border bg-bg-primary px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
            :disabled="adminStore.submitting"
          />
          <!-- 字节数提示（见文件头说明 3） -->
          <span
            class="text-[10px]"
            :class="passwordBytes > BCRYPT_MAX_PASSWORD_BYTES ? 'text-danger' : 'text-text-disabled'"
          >
            UTF-8 编码 <span class="num-mono">{{ passwordBytes }}</span> /
            {{ BCRYPT_MAX_PASSWORD_BYTES }} 字节
            <template v-if="passwordBytes > BCRYPT_MAX_PASSWORD_BYTES">（过长）</template>
          </span>
        </div>

        <!-- 确认密码 -->
        <div class="flex flex-col gap-1">
          <label class="text-caption text-text-secondary" for="apply-confirm">确认密码</label>
          <input
            id="apply-confirm"
            v-model="form.confirmPassword"
            type="password"
            autocomplete="new-password"
            placeholder="再输一次"
            class="rounded-input border border-border bg-bg-primary px-2.5 py-2 text-body text-text-primary outline-none focus:border-accent"
            :disabled="adminStore.submitting"
            @keyup.enter="handleSubmit"
          />
        </div>

        <!-- 申请理由 -->
        <div class="flex flex-col gap-1">
          <label class="text-caption text-text-secondary" for="apply-reason">
            申请理由
            <span class="text-text-disabled">（可选，但建议填 —— 超级导演据此判断）</span>
          </label>
          <textarea
            id="apply-reason"
            v-model="form.reason"
            rows="3"
            maxlength="512"
            placeholder="例如：我是高一(3)班的班长，想给班里做一个模拟盘"
            class="w-full resize-none rounded-input border border-border bg-bg-primary px-2.5 py-2 text-body leading-relaxed text-text-primary outline-none focus:border-accent"
            :disabled="adminStore.submitting"
          />
          <span class="self-end text-[10px] text-text-disabled">{{ form.reason.length }} / 512</span>
        </div>
      </div>

      <!-- ================= 错误 ================= -->
      <p
        v-if="formError"
        class="mt-3 rounded-btn border border-border bg-bg-primary/50 px-2.5 py-1.5 text-[11px] text-text-secondary"
      >
        {{ formError }}
      </p>

      <!-- ================= 提交 ================= -->
      <button
        type="button"
        class="mt-4 w-full rounded-btn bg-accent py-2.5 text-body font-medium text-white transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="!!formError || adminStore.submitting"
        @click="handleSubmit"
      >
        {{ adminStore.submitting ? '提交中…' : '提交申请' }}
      </button>

      <!-- ================= 关键说明 ================= -->
      <div class="mt-4 flex flex-col gap-1.5 rounded-btn border border-border bg-bg-primary/50 px-3 py-2">
        <p class="text-[10px] leading-relaxed text-text-secondary">
          ⏳ <b>提交后需等待超级导演审批</b> —— 审批通过才会真正创建账号。
          在审批之前，这个用户名和密码还不能用来登录。
        </p>
        <p class="text-[10px] leading-relaxed text-text-disabled">
          🔒 密码会以 bcrypt 加密存储，超级导演在后台<b>看不到</b>你的密码
          （后台界面里根本没有这个字段）。
        </p>
        <p class="text-[10px] leading-relaxed text-text-disabled">
          📝 用户名是否已被占用，要等审批时才会发现 ——
          因为账号是在批准那一刻创建的。若被占用，申请会被拒绝并说明原因。
        </p>
      </div>

      <!-- ================= 返回 ================= -->
      <button
        type="button"
        class="mt-3 w-full rounded-btn border border-border py-2 text-caption text-text-secondary transition-colors hover:bg-bg-tertiary hover:text-text-primary"
        @click="router.push({ name: 'home' })"
      >
        返回交易大厅
      </button>

      <!--
        ================= 免责声明 =================
        ★ 为什么这个页面**必须**自己带一份（与 Login / Register 同样的理由）：
          本页是 blank 布局（无顶栏/页脚），而页脚的 DisclaimerBar 只存在于
          default 布局。因此不在这里写一份，它就没有免责声明了。

        ⚠️ 这是一个**公开页**（不需要登录）—— 意味着它很可能是
           「一个访客看到的第一屏」，也正是需求里说的「片头」。
           片头没有免责声明属于合规缺失，不能靠「反正页脚有」自圆其说。

        文案取自 constants.DISCLAIMER_TEXT（单一真源，不得改动）。
      -->
      <div class="mt-4 border-t border-border pt-3">
        <p class="text-center text-[11px] leading-relaxed text-text-disabled">
          {{ DISCLAIMER_TEXT }}
        </p>
      </div>
    </div>
  </div>
</template>
