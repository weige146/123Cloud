<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useTheme } from "@/composables/useTheme";
import { useGlobalState } from "@/composables/useGlobalState";
import { adminApi } from "@/api";
import { displayName, formatBytes } from "@/utils/format";
import PageHero from "@/components/PageHero.vue";
import GlassCard from "@/components/GlassCard.vue";
import FormField from "@/components/FormField.vue";

interface DesktopInfo {
  isDesktop: boolean;
  platform: string;
  dataDir: string;
  port: number;
  fixedPort: number | null;
  versions: {
    app: string;
    electron: string;
  };
}

const { theme, setTheme } = useTheme();
const { state, notifySuccess, notifyError, confirm, loadStatus } = useGlobalState();

const desktopInfo = ref<DesktopInfo | null>(null);
const backendVersion = computed(() => (state.status ? "已连接" : "未连接"));

// ===== 123 网盘授权（OAuth，账号密码在 123 官方授权页输入） =====
const pan123 = computed(() => state.status?.pan123);
const pan123Authenticated = computed(() => Boolean(pan123.value?.authenticated));
const pan123LoginExpired = computed(() => Boolean(pan123.value?.loginExpired));
const pan123Profile = computed(() => pan123.value?.profile || null);
const pan123Name = computed(() => displayName(pan123Profile.value || null, pan123.value?.user || ""));
const pan123Space = computed(() => {
  const profile = pan123Profile.value;
  if (!profile) return "";
  const used = formatBytes(profile.spaceUsed);
  const total = formatBytes(profile.spacePermanent);
  if (used && total) return `${used} / ${total}`;
  return used || (total ? `总容量 ${total}` : "");
});

const authorizing = ref(false);
const unbinding = ref(false);
const browserAuthOpen = ref(false);
const authorizeUrl = ref("");
const authorizeNonce = ref("");
const callbackInput = ref("");
const finishing = ref(false);

interface OauthPopupResult {
  callbackUrl?: string;
  cancelled?: boolean;
  error?: string;
}

function desktopBridge() {
  return (window as unknown as {
    cloud123?: {
      openPan123Oauth?: (payload: { authorizeUrl: string; redirectUri: string }) => Promise<OauthPopupResult>;
      getInfo?: () => Promise<DesktopInfo>;
      openDataDir?: () => Promise<string>;
      getPortConfig?: () => Promise<{ port: number | null }>;
      setPortConfig?: (payload: { port: number | null }) => Promise<{ port: number | null }>;
      relaunchApp?: () => Promise<boolean>;
    };
  }).cloud123;
}

async function authorizePan123() {
  authorizing.value = true;
  try {
    const start = await adminApi.oauthStart();
    const bridge = desktopBridge();
    if (bridge?.openPan123Oauth) {
      // 桌面端：弹窗打开 123 官方授权页（账号密码在官方页输入），自动截获回调
      const result = await bridge.openPan123Oauth({ authorizeUrl: start.authorizeUrl, redirectUri: start.redirectUri });
      if (result?.cancelled) {
        notifyError("授权窗口已关闭，未完成授权");
        return;
      }
      if (!result?.callbackUrl) {
        notifyError(result?.error || "授权未完成，请重试");
        return;
      }
      await adminApi.oauthFinish(start.nonce, result.callbackUrl);
      notifySuccess("123 网盘授权成功");
      await loadStatus();
    } else {
      // 浏览器模式：新标签打开授权页，授权后把回调地址/刷新令牌粘贴回来
      authorizeUrl.value = start.authorizeUrl;
      authorizeNonce.value = start.nonce;
      callbackInput.value = "";
      browserAuthOpen.value = true;
    }
  } catch (error) {
    notifyError(`发起授权失败：${error instanceof Error ? error.message : String(error)}`);
  } finally {
    authorizing.value = false;
  }
}

async function finishBrowserAuth() {
  const value = callbackInput.value.trim();
  if (!value) {
    notifyError("请粘贴授权后的完整回调地址，或直接粘贴刷新令牌");
    return;
  }
  finishing.value = true;
  try {
    if (value.toLowerCase().startsWith("http")) {
      await adminApi.oauthFinish(authorizeNonce.value, value);
    } else {
      await adminApi.oauthImport(value);
    }
    browserAuthOpen.value = false;
    authorizeUrl.value = "";
    callbackInput.value = "";
    notifySuccess("123 网盘授权成功");
    await loadStatus();
  } catch (error) {
    notifyError(`授权失败：${error instanceof Error ? error.message : String(error)}`);
  } finally {
    finishing.value = false;
  }
}

async function unbindPan123() {
  const ok = await confirm("解除绑定后，投稿归属判断与他人分享的自动转存、123 相关搬运将不可用，确定解除吗？", "解除绑定 123 网盘");
  if (!ok) return;
  unbinding.value = true;
  try {
    await adminApi.logout();
    notifySuccess("已解除绑定");
    await loadStatus();
  } catch (error) {
    notifyError(`解除绑定失败：${error instanceof Error ? error.message : String(error)}`);
  } finally {
    unbinding.value = false;
  }
}

const themeOptions = [
  { value: "auto" as const, label: "跟随系统", icon: "mdi-theme-light-dark", desc: "与操作系统保持一致" },
  { value: "light" as const, label: "浅色", icon: "mdi-white-balance-sunny", desc: "明亮的冰玻璃" },
  { value: "dark" as const, label: "深色", icon: "mdi-moon-waning-crescent", desc: "深空极光玻璃" },
];

// ===== 服务端口 =====
const portMode = ref<"auto" | "fixed">("auto");
const fixedPortInput = ref("");
const savingPort = ref(false);

async function openDataDir() {
  const api = desktopApi();
  if (api?.openDataDir) await api.openDataDir();
}

function desktopApi() {
  return desktopBridge();
}

async function savePortConfig() {
  const api = desktopApi();
  if (!api?.setPortConfig) return;
  savingPort.value = true;
  try {
    const trimmed = fixedPortInput.value.trim();
    const port = portMode.value === "fixed" && trimmed ? Number(trimmed) : null;
    if (port !== null && (!Number.isInteger(port) || port < 1024 || port > 65535)) {
      notifyError("端口需为 1024–65535 的整数");
      return;
    }
    await api.setPortConfig({ port });
    notifySuccess(port ? `端口已固定为 ${port}，应用即将重启生效` : "已恢复自动分配端口，应用即将重启");
    // 端口在启动时绑定，保存后立即重启应用让配置马上生效
    setTimeout(() => { void api.relaunchApp?.(); }, 900);
  } catch (error) {
    notifyError(`保存失败：${error instanceof Error ? error.message : String(error)}`);
  } finally {
    savingPort.value = false;
  }
}

onMounted(async () => {
  const api = desktopApi();
  if (api?.getInfo) {
    try {
      desktopInfo.value = await api.getInfo();
      if (desktopInfo.value?.fixedPort) {
        portMode.value = "fixed";
        fixedPortInput.value = String(desktopInfo.value.fixedPort);
      }
    } catch {
      desktopInfo.value = null;
    }
  }
});
</script>

<template>
  <div class="page">
    <PageHero title="设置" desc="外观、服务端口、数据目录与应用信息。" icon="mdi-cog-outline" group="dashboard" />

    <div class="section-grid">
      <GlassCard title="外观" desc="液态玻璃支持浅色与深色两种质感。" icon="mdi-palette" :hover="false">
        <div class="theme-options">
          <button
            v-for="option in themeOptions"
            :key="option.value"
            type="button"
            class="theme-option-card"
            :class="{ active: theme.preference === option.value }"
            @click="setTheme(option.value)"
          >
            <span class="theme-option-icon"><v-icon :icon="option.icon" size="20" /></span>
            <span class="theme-option-copy">
              <strong>{{ option.label }}</strong>
              <small>{{ option.desc }}</small>
            </span>
            <v-icon v-if="theme.preference === option.value" icon="mdi-check-circle" size="20" class="theme-check" />
          </button>
        </div>
      </GlassCard>

      <GlassCard title="123 网盘" desc="授权登录后自动获取并刷新 OpenAPI token，转存搬运、投稿归属判断都走官方接口。" icon="mdi-link-variant" :hover="false">
        <div v-if="pan123Authenticated" class="pan-bind">
          <div class="pan-bind-info">
            <span class="pan-bind-avatar">
              <img v-if="pan123Profile?.headImage" :src="pan123Profile.headImage" alt="" />
              <v-icon v-else icon="mdi-account" size="20" />
            </span>
            <span class="pan-bind-copy">
              <strong>{{ pan123Name }}</strong>
              <small>{{ pan123Space || "账号已连接" }}</small>
            </span>
            <span v-if="pan123LoginExpired" class="pan-bind-badge expired">授权已失效</span>
            <span v-else class="pan-bind-badge">已授权</span>
          </div>
          <div class="pan-bind-actions">
            <v-btn variant="tonal" color="primary" size="small" prepend-icon="mdi-refresh" :loading="authorizing" @click="authorizePan123">
              {{ pan123LoginExpired ? "重新授权" : "重新授权" }}
            </v-btn>
            <v-btn variant="tonal" color="error" size="small" prepend-icon="mdi-link-variant-off" :loading="unbinding" @click="unbindPan123">
              解除绑定
            </v-btn>
          </div>
        </div>

        <div v-else class="pan-bind-form">
          <v-btn color="primary" :loading="authorizing" prepend-icon="mdi-shield-check-outline" @click="authorizePan123">
            授权登录 123 网盘
          </v-btn>
          <p class="muted" style="font-size: 11.5px; margin: 2px 0 0">
            点击后会打开 123 云盘官方授权页，在官方页面输入账号密码并同意授权即可；本应用只保存授权后的
            token，不经手你的密码，也无需申请开放平台密钥。
          </p>

          <template v-if="browserAuthOpen">
            <v-divider class="my-2" />
            <p class="muted" style="font-size: 12px; margin: 0">
              浏览器模式：在新标签打开
              <a :href="authorizeUrl" target="_blank" rel="noopener">123 官方授权页</a>
              ，完成授权后把跳转回来的完整地址（或工具页显示的刷新令牌）粘贴到下面。
            </p>
            <v-text-field
              v-model="callbackInput"
              label="回调地址 / 刷新令牌"
              placeholder="https://api.oplist.org/123cloud/callback?code=… 或刷新令牌"
              variant="outlined"
              density="comfortable"
              hide-details
            />
            <v-btn color="primary" :loading="finishing" prepend-icon="mdi-check" @click="finishBrowserAuth">完成授权</v-btn>
          </template>
        </div>
      </GlassCard>

      <GlassCard title="服务端口" desc="后端默认只监听本机并自动选择空闲端口。" icon="mdi-lan" :hover="false">
        <FormField label="当前端口">
          <code class="settings-path">{{ desktopInfo ? `${desktopInfo.port}${desktopInfo.fixedPort ? "（固定）" : "（自动分配）"}` : "仅桌面应用可用" }}</code>
        </FormField>
        <FormField hint="端口冲突或需要端口转发时，可固定为指定端口；保存后应用自动重启并生效。">
          <div class="port-row">
            <v-btn-toggle v-model="portMode" mandatory density="compact" class="port-toggle">
              <v-btn value="auto">自动</v-btn>
              <v-btn value="fixed">固定端口</v-btn>
            </v-btn-toggle>
            <v-text-field
              v-if="portMode === 'fixed'"
              v-model="fixedPortInput"
              type="number"
              density="compact"
              hide-details
              placeholder="1024–65535"
              class="port-input"
            />
            <v-btn
              variant="tonal"
              size="small"
              :loading="savingPort"
              prepend-icon="mdi-content-save"
              :disabled="!desktopInfo?.isDesktop"
              @click="savePortConfig"
            >
              保存
            </v-btn>
          </div>
        </FormField>
      </GlassCard>

      <GlassCard title="数据目录" desc="配置、会话与任务数据都保存在本地。" icon="mdi-database-outline" :hover="false">
        <FormField label="数据目录">
          <code class="settings-path">{{ desktopInfo?.dataDir || "浏览器模式：数据由后端 DATA_DIR 决定" }}</code>
        </FormField>
        <FormField hint="包含 cloud123.db 数据库与应用配置。">
          <v-btn
            v-if="desktopInfo?.isDesktop"
            variant="tonal"
            size="small"
            prepend-icon="mdi-folder-open-outline"
            @click="openDataDir"
          >
            打开数据文件夹
          </v-btn>
          <span v-else class="muted" style="font-size: 12px">桌面应用内可用一键打开</span>
        </FormField>
      </GlassCard>

      <GlassCard title="关于" desc="123Cloud — Telegram 投稿与 115 协作工作台。" icon="mdi-information-outline" :hover="false">
        <div class="kv-grid">
          <div class="kv-tile">
            <div class="kv-tile-label">应用版本</div>
            <div class="kv-tile-value">{{ desktopInfo?.versions?.app || "1.0.0（浏览器模式）" }}</div>
          </div>
          <div class="kv-tile">
            <div class="kv-tile-label">后端服务</div>
            <div class="kv-tile-value">{{ backendVersion }}</div>
          </div>
          <div class="kv-tile">
            <div class="kv-tile-label">运行平台</div>
            <div class="kv-tile-value">{{ desktopInfo?.platform || "browser" }}</div>
          </div>
        </div>
      </GlassCard>
    </div>
  </div>
</template>

<style scoped>
.theme-options { display: flex; flex-direction: column; gap: 10px; }

.theme-option-card {
  display: flex;
  align-items: center;
  gap: 13px;
  padding: 13px 14px;
  border-radius: var(--radius-control);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color var(--transition), background var(--transition), box-shadow var(--transition);
}
.theme-option-card:hover { border-color: var(--glass-border-1); background: var(--bg-hover); }
.theme-option-card.active {
  border-color: rgba(124, 92, 255, 0.5);
  background: linear-gradient(130deg, rgba(124, 92, 255, 0.18), rgba(76, 201, 240, 0.08));
  box-shadow: 0 0 0 3px rgba(124, 92, 255, 0.12), inset 0 1px 0 var(--glass-highlight);
}

.theme-option-icon {
  width: 36px; height: 36px;
  flex: 0 0 36px;
  border-radius: 11px;
  display: grid;
  place-items: center;
  background: var(--accent-soft);
  color: var(--accent-2);
}
.theme-option-card.active .theme-option-icon {
  background: var(--grad-accent);
  color: #fff;
  box-shadow: 0 6px 14px rgba(124, 92, 255, 0.3);
}

.theme-option-copy { flex: 1; display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.theme-option-copy strong { font-size: 13px; font-weight: 640; color: var(--text-primary); }
.theme-option-copy small { color: var(--text-muted); font-size: 11.5px; }
.theme-check { color: var(--accent-2); }

.settings-path {
  display: block;
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--text-secondary);
  background: var(--surface-subtle);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 9px 11px;
  word-break: break-all;
}

.pan-bind { display: flex; flex-direction: column; gap: 14px; }
.pan-bind-info {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 14px;
  border-radius: var(--radius-control);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
}
.pan-bind-avatar {
  width: 38px; height: 38px;
  flex: 0 0 38px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  overflow: hidden;
  background: var(--accent-soft);
  color: var(--accent-2);
}
.pan-bind-avatar img { width: 100%; height: 100%; object-fit: cover; }
.pan-bind-copy { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.pan-bind-copy strong {
  font-size: 13px; font-weight: 640; color: var(--text-primary);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.pan-bind-copy small { color: var(--text-muted); font-size: 11.5px; }
.pan-bind-badge {
  flex: 0 0 auto;
  font-size: 11px; font-weight: 600;
  color: var(--success, #2ecc71);
  background: rgba(46, 204, 113, 0.12);
  border: 1px solid rgba(46, 204, 113, 0.3);
  border-radius: var(--radius-pill);
  padding: 3px 10px;
}
.pan-bind-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.pan-bind-form { display: flex; flex-direction: column; gap: 12px; }
.pan-bind-badge.expired {
  color: var(--warning, #f39c12);
  background: rgba(243, 156, 18, 0.12);
  border-color: rgba(243, 156, 18, 0.35);
}

.port-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.port-toggle { background: var(--surface-subtle); border-radius: var(--radius-pill); }
.port-input { width: 150px; }

.update-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}
.update-copy { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.update-copy strong { font-size: 13px; font-weight: 640; color: var(--text-primary); }
.update-copy small { color: var(--text-muted); font-size: 11.5px; }
.update-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
</style>
