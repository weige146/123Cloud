<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { useGlobalState } from "@/composables/useGlobalState";
import { zyApi } from "@/api";
import { ApiError } from "@/api/client";
import type { ZyBatchJob, ZyConfig, ZyDraft, ZyFilm, ZyPrepareResult, ZySession, ZySubmitResult } from "@/api/types";
import PageHero from "@/components/PageHero.vue";
import GlassCard from "@/components/GlassCard.vue";
import FormGrid from "@/components/FormGrid.vue";
import FormField from "@/components/FormField.vue";

// 站点固定选项（与 zy_protocol.py 的枚举逐字一致，提交时后端还会再收敛一次）
const RESOLUTION_OPTIONS = ["480P", "720P", "1080P", "2K", "4K", "4K HDR", "4K DoVi", "8K"];
const RESOLUTION_FAMILY_4K = ["4K", "4K HDR", "4K DoVi"];
const CHANNEL_OPTIONS = [
  "蓝光原盘 / ISO",
  "蓝光原盘 / REMUX",
  "BDRip / BluRayEncode",
  "HDTV / HDTVRip",
  "WEB-DL / WEBRip",
];
const SUB_LANG_OPTIONS = ["生肉", "简中", "繁中", "简英双语", "繁英双语", "简日双语", "繁日双语", "简韩双语", "繁韩双语"];
const SUB_TYPE_OPTIONS = ["内嵌", "外挂", "内封"];
const TV_STATUS_OPTIONS = ["连载中", "已完结", "疑似失效"];
const EXTRA_NOTE_MAX = 120;
const MEMBER_URL = "https://www.zy4k.com/member/";

const { notifySuccess, notifyError, confirm } = useGlobalState();

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

// ====== 登录态与投稿设置 ======
const loading = ref(true);
const loadError = ref("");
const savingSettings = ref(false);
const refreshing = ref(false);
const showCookie = ref(false);
const cookieDraft = ref("");
const config = reactive({
  points: 2,
  extraNote: "",
  finished: false,
  semiAuto: true,
  cookie: "",
});
const session = reactive<ZySession>({ loggedIn: false, checkedAt: "", hasCookie: false });
const needEmail = ref(false);

function applyConfig(c: ZyConfig | undefined, s?: ZySession) {
  if (c) {
    config.points = Number(c.points ?? 2);
    config.extraNote = String(c.extraNote ?? "");
    config.finished = Boolean(c.finished);
    config.semiAuto = Boolean(c.semiAuto);
    config.cookie = String(c.cookie ?? "");
    cookieDraft.value = config.cookie;
  }
  if (s) applySession(s);
}

function applySession(s: ZySession | undefined) {
  if (!s) return;
  session.loggedIn = Boolean(s.loggedIn);
  session.checkedAt = String(s.checkedAt || "");
  session.hasCookie = Boolean(s.hasCookie);
}

async function loadZy() {
  loading.value = true;
  loadError.value = "";
  try {
    const data = await zyApi.getConfig();
    applyConfig(data.config, data.session);
  } catch (error) {
    loadError.value = `臻影配置读取失败：${errorText(error)}`;
  } finally {
    loading.value = false;
  }
}

/** 设置项保存按局部字段提交，避免未改动字段被空值覆盖。 */
async function patchSettings(patch: Partial<{ points: number; extraNote: string; finished: boolean; semiAuto: boolean }>) {
  savingSettings.value = true;
  try {
    const data = await zyApi.putConfig(patch);
    applyConfig(data.config, data.session);
  } catch (error) {
    notifyError(`投稿设置保存失败：${errorText(error)}`);
    await loadZy();
  } finally {
    savingSettings.value = false;
  }
}

function changePoints(delta: number) {
  const next = Math.min(10, Math.max(0, Number(config.points || 0) + delta));
  if (next === config.points) return;
  config.points = next;
  void patchSettings({ points: next });
}

function onToggleFinished(value: unknown) {
  config.finished = Boolean(value);
  void patchSettings({ finished: config.finished });
}

function onToggleSemiAuto(value: unknown) {
  config.semiAuto = Boolean(value);
  void patchSettings({ semiAuto: config.semiAuto });
}

function onExtraNoteBlur() {
  const next = String(config.extraNote || "").slice(0, EXTRA_NOTE_MAX);
  config.extraNote = next;
  if (next === lastSavedExtraNote) return;
  void patchSettings({ extraNote: next });
}

let lastSavedExtraNote = "";

async function verifyLogin() {
  const cookie = cookieDraft.value.trim();
  if (!cookie) {
    notifyError("请先在浏览器登录 zy4k.com，复制 Cookie 后粘贴到这里");
    return;
  }
  refreshing.value = true;
  loadError.value = "";
  try {
    const data = await zyApi.refreshSession(cookie);
    config.cookie = cookie;
    applySession(data.session);
    if (data.loggedIn) {
      needEmail.value = false;
      notifySuccess("臻影登录态验证成功");
    } else {
      notifyError(data.message || "登录凭证无效或已过期，请重新复制 Cookie");
    }
  } catch (error) {
    loadError.value = `验证登录失败：${errorText(error)}`;
    notifyError(loadError.value);
  } finally {
    refreshing.value = false;
  }
}

const sessionLabel = computed(() => {
  if (session.loggedIn) return "已登录";
  if (session.hasCookie) return "未验证 / 已过期";
  return "未配置 Cookie";
});
const sessionTone = computed(() => (session.loggedIn ? "success" : session.hasCookie ? "warn" : "muted"));

// ====== 单条投稿 ======
const singleUrl = ref("");
const singleCode = ref("");
const preparing = ref(false);
const prep = ref<ZyPrepareResult | null>(null);
const singleError = ref("");
const submitting = ref(false);
const submitResult = ref<ZySubmitResult["result"] | null>(null);
const pickedKey = ref("");

const form = reactive({
  shareUrl: "",
  code: "",
  size: "",
  keyword: "",
  tmdbId: "",
  kind: "movie",
  points: 2,
  status: "连载中",
  resolution: [] as string[],
  channel: [] as string[],
  subLang: [] as string[],
  subType: [] as string[],
  note: "",
});

function resetForm() {
  form.shareUrl = "";
  form.code = "";
  form.size = "";
  form.keyword = "";
  form.tmdbId = "";
  form.kind = "movie";
  form.points = config.points;
  form.status = "连载中";
  form.resolution = [];
  form.channel = [];
  form.subLang = [];
  form.subType = [];
  form.note = "";
}

function applyDraft(draft: ZyDraft) {
  form.shareUrl = String(draft.shareUrl || "");
  form.code = String(draft.code || "");
  form.size = String(draft.size || "");
  form.keyword = String(draft.keyword || "");
  form.tmdbId = String(draft.tmdbId || "");
  form.kind = draft.kind === "tv" ? "tv" : "movie";
  form.points = Math.min(10, Math.max(0, Number(draft.points ?? config.points ?? 2)));
  form.status = String(draft.status || (form.kind === "tv" ? "连载中" : "已完结"));
  form.resolution = [...(draft.resolution || [])];
  form.channel = (draft.channel || []).slice(0, 1);
  form.subLang = [...(draft.subLang || [])];
  form.subType = [...(draft.subType || [])];
  form.note = String(draft.note || "");
}

/** 候选项的稳定 key（以列表下标为准，避免同片名不同年份互相顶掉）。 */
function candidateKey(film: ZyFilm, index: number): string {
  return `${index}:${film.tmdbId || film.doubanId || ""}:${film.title || ""}:${film.year || ""}`;
}

const candidates = computed(() => prep.value?.candidates || []);
const pickedFilm = computed<ZyFilm | null>(() => {
  const list = candidates.value;
  const index = list.findIndex((film, i) => candidateKey(film, i) === pickedKey.value);
  if (index >= 0) return list[index];
  return prep.value?.picked || null;
});

const isTv = computed(() => form.kind === "tv");
const editPostId = computed(() => {
  const p = prep.value;
  if (!p) return 0;
  const probe = String(p.probeUrl || "").trim();
  if (!probe || form.shareUrl.trim() !== probe) return 0;
  return Number(p.existingPostId || 0);
});
const updatingExisting = computed(() => editPostId.value > 0);
const submitLabel = computed(() => (updatingExisting.value ? "更新原投稿" : "提交投稿"));

function resetSingle() {
  prep.value = null;
  singleError.value = "";
  submitResult.value = null;
  pickedKey.value = "";
  resetForm();
}

async function prepareSubmission() {
  const url = singleUrl.value.trim();
  if (!url) {
    notifyError("请先粘贴 123 网盘分享链接或整段分享文案");
    return;
  }
  preparing.value = true;
  singleError.value = "";
  submitResult.value = null;
  prep.value = null;
  pickedKey.value = "";
  try {
    const data = await zyApi.prepare(url, singleCode.value.trim());
    prep.value = data;
    if (data.needEmail) needEmail.value = true;
    if (data.stage === "needLogin") {
      applySession({ loggedIn: false, checkedAt: session.checkedAt, hasCookie: session.hasCookie });
    }
    if (data.draft) applyDraft(data.draft);
    if (data.picked) {
      const index = (data.candidates || []).findIndex(
        (film) => film.tmdbId === data.picked?.tmdbId && film.title === data.picked?.title && film.year === data.picked?.year,
      );
      pickedKey.value = index >= 0 ? candidateKey(data.candidates[index], index) : "";
    } else if ((data.candidates || []).length === 1) {
      pickedKey.value = candidateKey(data.candidates[0], 0);
    }
    // 自动模式：站点唯一匹配时直接提交；半自动或需要选片时等用户在表单里确认
    if (data.stage === "ready" && !data.semiAuto && data.picked) {
      await submitSingle();
    }
  } catch (error) {
    singleError.value = handleZyError(error, "准备投稿失败");
  } finally {
    preparing.value = false;
  }
}

function handleZyError(error: unknown, fallback: string): string {
  const message = errorText(error) || fallback;
  if (error instanceof ApiError) {
    if (error.code === "email_required") needEmail.value = true;
    if (error.code === "login_required" || error.code === "session_expired" || error.status === 401) {
      session.loggedIn = false;
      if (!message.includes("Cookie")) {
        notifyError("臻影登录已过期，请回到上方重新验证 Cookie");
      }
    }
  }
  notifyError(message);
  return message;
}

function toggleMulti(field: "subLang" | "subType", value: string) {
  const list = form[field];
  if (list.includes(value)) form[field] = list.filter((item) => item !== value);
  else form[field] = [...list, value];
}

/** 分辨率：4K 家族互斥（同一资源只留最具体的一档），其余档位普通多选。 */
function toggleResolution(value: string) {
  if (form.resolution.includes(value)) {
    form.resolution = form.resolution.filter((item) => item !== value);
    return;
  }
  if (RESOLUTION_FAMILY_4K.includes(value)) {
    form.resolution = form.resolution.filter((item) => !RESOLUTION_FAMILY_4K.includes(item)).concat([value]);
  } else {
    form.resolution = [...form.resolution, value];
  }
}

/** 来源单选：点已选中的项取消勾选。 */
function toggleChannel(value: string) {
  form.channel = form.channel[0] === value ? [] : [value];
}

function selectCandidate(key: string) {
  pickedKey.value = key;
}

async function submitSingle() {
  const p = prep.value;
  if (!p || !p.draft) return;
  const film = pickedFilm.value;
  if (!film) {
    notifyError("请先在候选影片里选择要投稿的影片");
    return;
  }
  if (!form.shareUrl.trim()) {
    notifyError("请填写分享链接");
    return;
  }
  submitting.value = true;
  singleError.value = "";
  try {
    const draft: ZyDraft = {
      shareUrl: form.shareUrl.trim(),
      code: form.code.trim(),
      size: form.size.trim(),
      keyword: p.draft.keyword || form.keyword,
      tmdbId: p.draft.tmdbId || form.tmdbId,
      kind: p.draft.kind === "tv" ? "tv" : "movie",
      points: Math.min(10, Math.max(0, Number(form.points || 0))),
      status: form.kind === "tv" ? form.status : "已完结",
      resolution: [...form.resolution],
      channel: [...form.channel],
      subLang: [...form.subLang],
      subType: [...form.subType],
      note: form.note,
    };
    const data = await zyApi.submit(draft, film, editPostId.value);
    submitResult.value = data.result;
    applySession(data.session);
    needEmail.value = false;
    notifySuccess(data.result.message || (data.result.updated ? "已更新原投稿" : "投稿成功"));
  } catch (error) {
    singleError.value = handleZyError(error, "提交投稿失败");
  } finally {
    submitting.value = false;
  }
}

// ====== 批量投稿 ======
const batchText = ref("");
const batchStarting = ref(false);
const batchError = ref("");
const job = ref<ZyBatchJob | null>(null);
let pollTimer: number | undefined;

function stopPolling() {
  if (pollTimer !== undefined) {
    window.clearTimeout(pollTimer);
    pollTimer = undefined;
  }
}

function schedulePoll(delay = 1000) {
  stopPolling();
  if (!job.value?.running) return;
  pollTimer = window.setTimeout(() => {
    void pollOnce();
  }, delay);
}

async function pollOnce() {
  const current = job.value;
  if (!current) return;
  try {
    const data = await zyApi.getBatch(current.id);
    job.value = data.job;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      batchError.value = "批量任务已过期，无法继续查看进度";
      job.value = null;
      stopPolling();
      return;
    }
    if (error instanceof ApiError && (error.code === "login_required" || error.code === "session_expired")) {
      session.loggedIn = false;
    }
    batchError.value = `进度刷新失败：${errorText(error)}`;
  }
  if (job.value?.running) schedulePoll();
  else stopPolling();
}

async function startBatch() {
  const text = batchText.value.trim();
  if (!text) {
    notifyError("请先粘贴要批量投稿的分享链接（每行一个，可带整段分享文案）");
    return;
  }
  if (job.value?.running) {
    notifyError("已有批量投稿任务在执行，请等待完成或先取消");
    return;
  }
  batchStarting.value = true;
  batchError.value = "";
  try {
    const data = await zyApi.startBatch(text);
    job.value = data.job;
    notifySuccess("批量投稿已开始");
    schedulePoll(600);
  } catch (error) {
    batchError.value = handleZyError(error, "批量投稿启动失败");
  } finally {
    batchStarting.value = false;
  }
}

async function cancelBatch() {
  const current = job.value;
  if (!current?.running) return;
  const ok = await confirm("取消批量投稿？未开始的项目不再发送，已提交的保留不撤回。", "取消批量投稿");
  if (!ok) return;
  try {
    const data = await zyApi.cancelBatch(current.id);
    job.value = data.job;
    notifySuccess("已取消未开始的项目");
    if (job.value?.running) schedulePoll(500);
  } catch (error) {
    notifyError(`取消失败：${errorText(error)}`);
  }
}

function entryTone(status: string): string {
  switch (status) {
    case "done":
    case "updated":
      return "success";
    case "failed":
      return "error";
    case "running":
      return "running";
    case "waiting":
      return "queued";
    case "cancelled":
    case "skipped":
    default:
      return "idle";
  }
}

function entryRowTone(status: string): string {
  if (status === "failed") return "error";
  if (status === "cancelled" || status === "skipped") return "dim";
  return "";
}

const batchRunning = computed(() => Boolean(job.value?.running));
const batchEntries = computed(() => job.value?.entries || []);

onMounted(async () => {
  await loadZy();
  lastSavedExtraNote = config.extraNote;
  resetForm();
  // 页面刷新后恢复最近一次批量任务
  try {
    const data = await zyApi.currentBatch();
    if (data.job) {
      job.value = data.job;
      if (data.job.running) schedulePoll(600);
    }
  } catch {
    // 无历史任务不影响页面使用
  }
});

onBeforeUnmount(() => {
  stopPolling();
});
</script>

<template>
  <div class="page fade-rise" data-group="dashboard">
    <PageHero
      group="dashboard"
      icon="mdi-upload"
      title="臻影投稿"
      desc="把 123 网盘分享链接投稿到臻影（zy4k.com）：单条半自动表单与批量投稿。"
    >
      <template #status>
        <span class="chip-status" :data-tone="sessionTone">
          <v-icon size="14">{{ session.loggedIn ? "mdi-check-circle" : "mdi-alert-circle" }}</v-icon>
          {{ sessionLabel }}
        </span>
        <span class="chip-status" data-tone="info">
          <v-icon size="14">mdi-send</v-icon>
          {{ config.semiAuto ? "半自动模式" : "自动模式" }}
        </span>
        <span class="chip-status" data-tone="neutral">
          <v-icon size="14">mdi-star</v-icon>
          默认 {{ config.points }} 积分
        </span>
      </template>
      <template #actions>
        <v-btn variant="text" :loading="loading" @click="loadZy">
          <v-icon start>mdi-refresh</v-icon>
          刷新配置
        </v-btn>
      </template>
    </PageHero>

    <div class="zy-banner zy-banner--info">
      <v-icon size="16">mdi-robot</v-icon>
      <span>
        验证登录后，也可直接在投稿机器人里发送 <strong>/zy4k 分享链接</strong>（可一次粘贴多条，唯一匹配自动投稿、已投稿自动更新）；本页仍可手动选片与批量投稿。
      </span>
    </div>

    <div v-if="loadError" class="zy-banner zy-banner--error">
      <v-icon size="16">mdi-alert-circle</v-icon>
      <span>{{ loadError }}</span>
    </div>

    <div v-if="needEmail" class="zy-banner zy-banner--warn">
      <v-icon size="16">mdi-alert</v-icon>
      <span>
        当前臻影账号绑定的是临时邮箱，站点要求先绑定真实邮箱后才能投稿。
        <a :href="MEMBER_URL" target="_blank" rel="noopener">前往会员中心绑定邮箱</a>
      </span>
    </div>

    <div class="section-grid">
      <GlassCard
        accent="group"
        icon="mdi-cookie"
        title="臻影账号"
        desc="在浏览器登录 zy4k.com 后复制整段 Cookie 粘贴到这里，用于校验登录态与提交投稿。"
        :hover="false"
      >
        <div class="zy-stack">
          <div class="zy-status-line">
            <span class="chip-status" :data-tone="sessionTone">{{ sessionLabel }}</span>
            <span v-if="session.checkedAt" class="muted zy-small">上次验证：{{ session.checkedAt }}</span>
            <span v-if="session.loggedIn && !session.checkedAt" class="muted zy-small">登录态有效</span>
          </div>
          <FormField
            label="登录 Cookie"
            hint="只需填 wordpress_logged_in_ 等登录 Cookie；Cookie 变更后旧登录态自动失效，需要重新验证。"
          >
            <v-textarea
              v-model="cookieDraft"
              :rows="3"
              :class="{ 'zy-secret': !showCookie }"
              placeholder="wordpress_logged_in_xxx=..."
              variant="outlined"
              density="compact"
              hide-details
              autocomplete="off"
              spellcheck="false"
            />
          </FormField>
          <div class="button-row">
            <v-btn color="primary" :loading="refreshing" prepend-icon="mdi-check" @click="verifyLogin">
              保存并验证登录
            </v-btn>
            <v-btn variant="text" :prepend-icon="showCookie ? 'mdi-eye-off-outline' : 'mdi-eye-outline'" @click="showCookie = !showCookie">
              {{ showCookie ? "隐藏 Cookie" : "显示 Cookie" }}
            </v-btn>
            <a class="zy-link" :href="MEMBER_URL" target="_blank" rel="noopener">
              <v-icon size="14">mdi-open-in-new</v-icon>
              会员中心
            </a>
          </div>
        </div>
      </GlassCard>

      <GlassCard
        accent="info"
        icon="mdi-cog-outline"
        title="投稿设置"
        desc="默认解锁积分、更新状态与提交模式；修改即保存。"
        :hover="false"
      >
        <FormGrid :cols="1" :gap="12">
          <FormField label="默认解锁积分" hint="0 = 免费，最多 10 分。">
            <div class="zy-stepper">
              <v-btn
                variant="tonal"
                size="small"
                density="compact"
                :disabled="savingSettings || config.points <= 0"
                aria-label="减少积分"
                @click="changePoints(-1)"
              >
                −
              </v-btn>
              <span class="zy-stepper-value">{{ config.points }}</span>
              <v-btn
                variant="tonal"
                size="small"
                density="compact"
                :disabled="savingSettings || config.points >= 10"
                aria-label="增加积分"
                @click="changePoints(1)"
              >
                <v-icon size="16">mdi-plus</v-icon>
              </v-btn>
            </div>
          </FormField>
          <div class="zy-switch-row">
            <div class="zy-switch-copy">
              <strong>剧集已完结</strong>
              <small>默认把剧集标为「已完结」，单条表单里仍可切换更新状态。</small>
            </div>
            <v-switch
              :model-value="config.finished"
              color="primary"
              density="compact"
              hide-details
              :disabled="savingSettings"
              @update:model-value="onToggleFinished"
            />
          </div>
          <div class="zy-switch-row">
            <div class="zy-switch-copy">
              <strong>半自动模式</strong>
              <small>开启后先展示可编辑表单再提交；关闭后唯一匹配时自动提交。</small>
            </div>
            <v-switch
              :model-value="config.semiAuto"
              color="primary"
              density="compact"
              hide-details
              :disabled="savingSettings"
              @update:model-value="onToggleSemiAuto"
            />
          </div>
          <FormField label="附加备注" :hint="`自动拼在每个投稿备注末尾，最多 ${EXTRA_NOTE_MAX} 字（${config.extraNote.length}/${EXTRA_NOTE_MAX}）。`">
            <v-textarea
              v-model="config.extraNote"
              :rows="2"
              :maxlength="EXTRA_NOTE_MAX"
              counter
              placeholder="选填，例如：感谢分享"
              variant="outlined"
              density="compact"
              hide-details
              @blur="onExtraNoteBlur"
            />
          </FormField>
        </FormGrid>
      </GlassCard>
    </div>

    <div class="zy-full">
      <GlassCard
        accent="group"
        icon="mdi-upload"
        title="单条投稿"
        desc="粘贴 123 网盘分享链接（或整段分享文案，自动就近取提取码），识别文件夹并匹配臻影影片。"
        :hover="false"
      >
        <div class="zy-stack">
          <FormGrid :cols="1" :gap="12">
            <FormField label="分享链接 / 分享文案">
              <v-textarea
                v-model="singleUrl"
                :rows="3"
                placeholder="https://www.123pan.com/s/xxxx 或整段分享文案（含提取码）"
                variant="outlined"
                density="compact"
                hide-details
                spellcheck="false"
              />
            </FormField>
          </FormGrid>
          <div class="zy-inline-row">
            <v-text-field
              v-model="singleCode"
              label="提取码（选填）"
              placeholder="链接里没带时填写"
              variant="outlined"
              density="compact"
              hide-details
              class="zy-code-input"
              autocomplete="off"
            />
            <v-btn color="primary" :loading="preparing" prepend-icon="mdi-magnify" @click="prepareSubmission">
              识别并匹配影片
            </v-btn>
            <v-btn v-if="prep || submitResult" variant="text" prepend-icon="mdi-close" @click="resetSingle">清空</v-btn>
          </div>

          <div v-if="singleError" class="zy-banner zy-banner--error">
            <v-icon size="16">mdi-alert-circle</v-icon>
            <span>{{ singleError }}</span>
          </div>

          <div v-if="prep && prep.stage === 'blocked'" class="zy-banner zy-banner--warn">
            <v-icon size="16">mdi-information-outline</v-icon>
            <span>{{ prep.message || "这条分享链接不能投稿" }}</span>
          </div>

          <div v-if="prep && prep.stage === 'failed'" class="zy-banner zy-banner--error">
            <v-icon size="16">mdi-alert-circle</v-icon>
            <span>{{ prep.message || "准备投稿失败" }}</span>
          </div>

          <div v-if="prep && prep.stage === 'needLogin'" class="zy-banner zy-banner--warn">
            <v-icon size="16">mdi-alert</v-icon>
            <span>
              {{ prep.authNotice || prep.loginMessage || "臻影登录已过期，请重新验证 Cookie" }}
              <template v-if="prep.authNotice">（请到上方重新验证登录 Cookie）</template>
            </span>
          </div>

          <template v-if="prep && prep.draft && (prep.stage === 'ready' || prep.stage === 'choosing')">
            <div v-if="prep.existingPostId > 0" class="zy-banner zy-banner--info">
              <v-icon size="16">mdi-information-outline</v-icon>
              <span>
                这条分享链接站内已有投稿（#{{ prep.existingPostId }}），提交将更新原投稿。
                <a v-if="prep.existingLink" :href="prep.existingLink" target="_blank" rel="noopener">查看原投稿</a>
              </span>
            </div>
            <div v-if="prep.warning" class="zy-banner zy-banner--warn">
              <v-icon size="16">mdi-alert</v-icon>
              <span>{{ prep.warning }}</span>
            </div>
            <div v-if="prep.guessApplied" class="zy-meta-line">
              <span class="chip-status" data-tone="info">已用站点识别校对表单</span>
            </div>

            <div class="zy-plan-head">
              <div class="zy-plan-title">
                <strong>{{ prep.name || form.keyword || "投稿草稿" }}</strong>
                <span class="chip-status" data-tone="neutral">{{ form.kind === "tv" ? "剧集" : "电影" }}</span>
                <span v-if="form.tmdbId" class="chip-status" data-tone="neutral">TMDB {{ form.tmdbId }}</span>
                <span v-if="prep.stage === 'choosing'" class="chip-status" data-tone="warn">需手动选择影片</span>
                <span v-else-if="prep.semiAuto" class="chip-status" data-tone="info">半自动 · 确认后提交</span>
              </div>
            </div>

            <div v-if="candidates.length > 1 || prep.stage === 'choosing'" class="zy-field-block">
              <span class="zy-block-label">候选影片</span>
              <div class="zy-candidate-list" role="radiogroup" aria-label="候选影片">
                <button
                  v-for="(film, index) in candidates"
                  :key="candidateKey(film, index)"
                  type="button"
                  role="radio"
                  :aria-checked="pickedKey === candidateKey(film, index)"
                  class="zy-candidate"
                  :class="{ active: pickedKey === candidateKey(film, index) }"
                  @click="selectCandidate(candidateKey(film, index))"
                >
                  <span class="zy-candidate-radio" aria-hidden="true" />
                  <span class="zy-candidate-main">
                    <strong>{{ film.title || "未命名影片" }}<template v-if="film.year">（{{ film.year }}）</template></strong>
                    <small>
                      {{ film.kind === "tv" ? "剧集" : "电影" }}
                      <template v-if="film.rating"> · 评分 {{ film.rating }}</template>
                      <template v-if="film.votes"> · {{ film.votes }} 人评分</template>
                      <template v-if="film.source === 'douban' || film.doubanId">{{ film.doubanId ? " · 豆瓣 " + film.doubanId : "" }}</template>
                    </small>
                    <span class="zy-candidate-tags">
                      <span v-if="film.inSite" class="zy-mini-tag zy-mini-tag--site">站内已有{{ film.inSiteId ? ` #${film.inSiteId}` : "" }}</span>
                      <span v-if="film.matchedAlias" class="zy-mini-tag">别名命中：{{ film.matchedAlias }}</span>
                      <span v-if="film.auto" class="zy-mini-tag zy-mini-tag--auto">自动匹配</span>
                    </span>
                  </span>
                </button>
              </div>
              <p v-if="!candidates.length" class="muted zy-small">站点没有返回候选影片，无法提交。</p>
            </div>

            <div v-if="submitting && !submitResult" class="zy-banner zy-banner--info">
              <v-icon size="16">mdi-information-outline</v-icon>
              <span>{{ config.semiAuto ? "正在提交投稿…" : "自动模式：站点唯一匹配，正在提交投稿…" }}</span>
            </div>

            <FormGrid :cols="2" :gap="14">
              <FormField label="分享链接">
                <v-text-field
                  v-model="form.shareUrl"
                  variant="outlined"
                  density="compact"
                  hide-details
                  spellcheck="false"
                />
              </FormField>
              <div class="zy-pair">
                <FormField label="提取码">
                  <v-text-field v-model="form.code" placeholder="选填" variant="outlined" density="compact" hide-details autocomplete="off" />
                </FormField>
                <FormField label="资源大小">
                  <v-text-field v-model="form.size" placeholder="如 87.2G" variant="outlined" density="compact" hide-details />
                </FormField>
              </div>
              <FormField label="解锁所需积分" hint="0 = 免费，最多 10 分。">
                <div class="zy-stepper">
                  <v-btn
                    variant="tonal"
                    size="small"
                    density="compact"
                    :disabled="form.points <= 0"
                    aria-label="减少积分"
                    @click="form.points = Math.max(0, form.points - 1)"
                  >
                    −
                  </v-btn>
                  <span class="zy-stepper-value">{{ form.points }}</span>
                  <v-btn
                    variant="tonal"
                    size="small"
                    density="compact"
                    :disabled="form.points >= 10"
                    aria-label="增加积分"
                    @click="form.points = Math.min(10, form.points + 1)"
                  >
                    <v-icon size="16">mdi-plus</v-icon>
                  </v-btn>
                </div>
              </FormField>
              <FormField v-if="isTv" label="更新状态" hint="仅剧集可设；电影提交时固定按已完结。">
                <div class="zy-chip-group">
                  <button
                    v-for="option in TV_STATUS_OPTIONS"
                    :key="option"
                    type="button"
                    class="zy-chip"
                    :class="{ active: form.status === option }"
                    @click="form.status = option"
                  >
                    {{ option }}
                  </button>
                </div>
              </FormField>

              <FormField label="分辨率" hint="可多选；4K / 4K HDR / 4K DoVi 互斥，只留最具体的一档。" :full="true">
                <div class="zy-chip-group">
                  <button
                    v-for="option in RESOLUTION_OPTIONS"
                    :key="option"
                    type="button"
                    class="zy-chip"
                    :class="{ active: form.resolution.includes(option) }"
                    @click="toggleResolution(option)"
                  >
                    {{ option }}
                  </button>
                </div>
              </FormField>
              <FormField label="来源" hint="站点表单为单选，再点一次可取消。" :full="true">
                <div class="zy-chip-group">
                  <button
                    v-for="option in CHANNEL_OPTIONS"
                    :key="option"
                    type="button"
                    class="zy-chip"
                    :class="{ active: form.channel.includes(option) }"
                    @click="toggleChannel(option)"
                  >
                    {{ option }}
                  </button>
                </div>
              </FormField>
              <FormField label="字幕语言" :full="true">
                <div class="zy-chip-group">
                  <button
                    v-for="option in SUB_LANG_OPTIONS"
                    :key="option"
                    type="button"
                    class="zy-chip"
                    :class="{ active: form.subLang.includes(option) }"
                    @click="toggleMulti('subLang', option)"
                  >
                    {{ option }}
                  </button>
                </div>
              </FormField>
              <FormField label="字幕种类" :full="true">
                <div class="zy-chip-group">
                  <button
                    v-for="option in SUB_TYPE_OPTIONS"
                    :key="option"
                    type="button"
                    class="zy-chip"
                    :class="{ active: form.subType.includes(option) }"
                    @click="toggleMulti('subType', option)"
                  >
                    {{ option }}
                  </button>
                </div>
              </FormField>
              <FormField label="备注" hint="资源说明、字幕与音轨情况，自动识别已预填，可继续改写。" :full="true">
                <v-textarea v-model="form.note" :rows="2" placeholder="资源说明、字幕情况" variant="outlined" density="compact" hide-details />
              </FormField>
            </FormGrid>

            <div class="zy-submit-row">
              <v-btn
                color="primary"
                :loading="submitting"
                :disabled="!pickedFilm"
                :prepend-icon="updatingExisting ? 'mdi-refresh' : 'mdi-send'"
                @click="submitSingle"
              >
                {{ submitLabel }}
              </v-btn>
              <span v-if="!pickedFilm && prep.stage === 'choosing'" class="muted zy-small">请先在上方选择一部影片</span>
              <span v-else-if="updatingExisting" class="muted zy-small">提交后会把这份表单当作原投稿的最新内容覆盖更新。</span>
            </div>

            <div v-if="submitResult" class="zy-result" :data-tone="submitResult.updated ? 'info' : 'success'">
              <div class="zy-result-head">
                <v-icon size="18">{{ submitResult.updated ? "mdi-refresh" : "mdi-check-circle" }}</v-icon>
                <strong>{{ submitResult.message || (submitResult.updated ? "已更新原投稿" : "投稿成功") }}</strong>
              </div>
              <div class="zy-result-grid">
                <div v-if="submitResult.film" class="zy-result-cell">
                  <small>影片</small>
                  <span>{{ submitResult.film }}</span>
                </div>
                <div v-if="submitResult.id" class="zy-result-cell">
                  <small>投稿 ID</small>
                  <span>#{{ submitResult.id }}</span>
                </div>
                <div v-if="submitResult.link" class="zy-result-cell">
                  <small>投稿链接</small>
                  <a :href="submitResult.link" target="_blank" rel="noopener">{{ submitResult.link }}</a>
                </div>
                <div v-if="submitResult.reward" class="zy-result-cell">
                  <small>获得积分</small>
                  <span>+{{ submitResult.reward }}</span>
                </div>
              </div>
              <div class="button-row">
                <v-btn variant="text" size="small" prepend-icon="mdi-refresh" @click="resetSingle">继续投稿下一条</v-btn>
              </div>
            </div>
          </template>
        </div>
      </GlassCard>
    </div>

    <div class="zy-full">
      <GlassCard
        accent="info"
        icon="mdi-send"
        title="批量投稿"
        desc="粘贴多条 123 分享链接或整段分享文案，按出现顺序并发 2 条自动投稿；同一链接站内已投过会自动更新原投稿。"
        :hover="false"
      >
        <div class="zy-stack">
          <FormField label="分享链接列表" hint="一行一个链接，也可以直接粘贴多段分享文案；一次最多 100 条。">
            <v-textarea
              v-model="batchText"
              :rows="4"
              placeholder="每行一个分享链接或整段分享文案&#10;https://www.123pan.com/s/xxxx 提取码：abcd"
              variant="outlined"
              density="compact"
              hide-details
              spellcheck="false"
              :disabled="batchRunning"
            />
          </FormField>
          <div class="button-row">
            <v-btn
              color="primary"
              :loading="batchStarting"
              :disabled="batchRunning"
              prepend-icon="mdi-play"
              @click="startBatch"
            >
              开始批量投稿
            </v-btn>
            <v-btn
              v-if="batchRunning"
              variant="tonal"
              color="error"
              prepend-icon="mdi-close"
              @click="cancelBatch"
            >
              取消未开始的项目
            </v-btn>
            <span v-if="batchRunning" class="muted zy-small">任务执行中，进度自动刷新。</span>
          </div>

          <div v-if="batchError" class="zy-banner zy-banner--error">
            <v-icon size="16">mdi-alert-circle</v-icon>
            <span>{{ batchError }}</span>
          </div>

          <template v-if="job">
            <div class="zy-batch-head">
              <div class="zy-batch-progress">
                <strong>{{ job.progressText || "批量任务" }}</strong>
                <span class="chip-status" :data-tone="job.running ? 'running' : job.summary?.failed ? 'error' : 'success'">
                  {{ job.running ? "进行中" : "已结束" }}
                </span>
              </div>
              <div v-if="job.summary" class="zy-batch-summary">
                <span>共 {{ job.summary.total }} 项</span>
                <span>投稿 {{ job.summary.done }}</span>
                <span>更新 {{ job.summary.updated }}</span>
                <span>失败 {{ job.summary.failed }}</span>
                <span>取消/跳过 {{ job.summary.cancelled + job.summary.skipped }}</span>
              </div>
            </div>
            <div v-if="job.notice" class="zy-banner zy-banner--warn">
              <v-icon size="16">mdi-alert</v-icon>
              <span>{{ job.notice }}</span>
            </div>
            <div v-if="job.error" class="zy-banner zy-banner--error">
              <v-icon size="16">mdi-alert-circle</v-icon>
              <span>{{ job.error }}</span>
            </div>

            <div class="zy-table-wrap">
              <table class="data-table zy-batch-table">
                <thead>
                  <tr>
                    <th style="width: 36px">#</th>
                    <th>资源 / 链接</th>
                    <th style="width: 128px">阶段</th>
                    <th>明细</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(entry, index) in batchEntries" :key="entry.key || index" :class="entryRowTone(entry.status)">
                    <td class="col-num">{{ index + 1 }}</td>
                    <td>
                      <div class="zy-entry-name">{{ entry.name || `分享链接 ${index + 1}` }}</div>
                      <div class="zy-entry-url">{{ entry.url }}</div>
                    </td>
                    <td>
                      <span class="chip-status" :data-tone="entryTone(entry.status)">{{ entry.stage || entry.status }}</span>
                    </td>
                    <td>
                      <div class="zy-entry-message">{{ entry.message || "—" }}</div>
                      <a v-if="entry.link" class="zy-link" :href="entry.link" target="_blank" rel="noopener">{{ entry.link }}</a>
                    </td>
                  </tr>
                </tbody>
              </table>
              <p v-if="!batchEntries.length" class="muted zy-small">任务没有条目。</p>
            </div>
          </template>
          <div v-else class="empty-state">
            <v-icon size="22">mdi-file-document-outline</v-icon>
            <span>还没有批量投稿任务，粘贴链接后点击「开始批量投稿」。</span>
          </div>
        </div>
      </GlassCard>
    </div>
  </div>
</template>

<style scoped>
.zy-full { grid-column: 1 / -1; min-width: 0; }
.zy-stack { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.zy-small { font-size: 11.5px; }
.zy-status-line { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.zy-inline-row { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.zy-code-input { max-width: 200px; min-width: 140px; flex: 1 1 140px; }
.zy-pair { display: flex; gap: 12px; min-width: 0; }
.zy-pair > * { flex: 1 1 0; min-width: 0; }

.zy-secret :deep(textarea) { -webkit-text-security: disc; text-security: disc; }

.zy-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--accent-2);
  font-size: 12px;
  text-decoration: none;
  word-break: break-all;
}
.zy-link:hover { text-decoration: underline; }

.zy-banner {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 9px 12px;
  border-radius: var(--radius-control);
  font-size: 12.5px;
  line-height: 1.55;
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: var(--text-secondary);
}
.zy-banner :deep(.v-icon) { flex: 0 0 auto; margin-top: 2px; }
.zy-banner a { color: var(--accent-2); margin-left: 4px; }
.zy-banner--error { border-color: rgba(251, 113, 133, 0.32); background: var(--error-soft); color: var(--error); }
.zy-banner--warn { border-color: rgba(251, 191, 36, 0.32); background: var(--warning-soft); color: var(--warning); }
.zy-banner--info { border-color: rgba(96, 165, 250, 0.3); background: var(--info-soft); color: var(--info); }

.zy-stepper { display: inline-flex; align-items: center; gap: 10px; }
.zy-stepper-value {
  min-width: 28px;
  text-align: center;
  font-family: var(--font-mono);
  font-size: 14px;
  font-weight: 650;
  color: var(--text-primary);
}

.zy-switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 12px;
  border-radius: var(--radius-control);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
}
.zy-switch-copy { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.zy-switch-copy strong { font-size: 12.5px; color: var(--text-primary); }
.zy-switch-copy small { font-size: 11.5px; color: var(--text-muted); line-height: 1.45; }

.zy-plan-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.zy-plan-title { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.zy-plan-title strong { font-size: 14px; color: var(--text-primary); word-break: break-all; }
.zy-meta-line { display: flex; flex-wrap: wrap; gap: 8px; }

.zy-field-block { display: flex; flex-direction: column; gap: 6px; }
.zy-block-label { font-size: 12px; font-weight: 500; color: var(--text-secondary); }

.zy-candidate-list { display: flex; flex-direction: column; gap: 8px; }
.zy-candidate {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  border-radius: var(--radius-control);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color var(--transition), background var(--transition), box-shadow var(--transition);
}
.zy-candidate:hover { border-color: var(--glass-border-1); background: var(--bg-hover); }
.zy-candidate.active {
  border-color: rgba(124, 92, 255, 0.5);
  background: linear-gradient(130deg, rgba(124, 92, 255, 0.16), rgba(76, 201, 240, 0.07));
  box-shadow: 0 0 0 3px rgba(124, 92, 255, 0.1), inset 0 1px 0 var(--glass-highlight);
}
.zy-candidate-radio {
  flex: 0 0 14px;
  width: 14px;
  height: 14px;
  margin-top: 3px;
  border-radius: 50%;
  border: 1.5px solid var(--border-strong);
  position: relative;
}
.zy-candidate.active .zy-candidate-radio { border-color: var(--accent); }
.zy-candidate.active .zy-candidate-radio::after {
  content: "";
  position: absolute;
  inset: 2.5px;
  border-radius: 50%;
  background: var(--accent);
}
.zy-candidate-main { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }
.zy-candidate-main strong { font-size: 13px; color: var(--text-primary); }
.zy-candidate-main small { font-size: 11.5px; color: var(--text-muted); }
.zy-candidate-tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
.zy-mini-tag {
  font-size: 10.5px;
  padding: 1px 7px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--glass-bg-3);
  color: var(--text-secondary);
}
.zy-mini-tag--site { color: var(--success); border-color: rgba(52, 211, 153, 0.3); background: var(--success-soft); }
.zy-mini-tag--auto { color: var(--info); border-color: rgba(96, 165, 250, 0.3); background: var(--info-soft); }

.zy-chip-group { display: flex; flex-wrap: wrap; gap: 7px; }
.zy-chip {
  padding: 5px 11px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
  color: var(--text-secondary);
  font: inherit;
  font-size: 12px;
  line-height: 1.3;
  cursor: pointer;
  transition: border-color var(--transition), background var(--transition), color var(--transition);
}
.zy-chip:hover { border-color: var(--glass-border-1); color: var(--text-primary); }
.zy-chip.active {
  color: #fff;
  border-color: transparent;
  background: var(--grad-accent);
  box-shadow: 0 3px 10px rgba(124, 92, 255, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.35);
}

.zy-submit-row { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }

.zy-result {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  border-radius: var(--radius-control);
  border: 1px solid var(--border);
  background: var(--surface-subtle);
}
.zy-result[data-tone="success"] { border-color: rgba(52, 211, 153, 0.32); background: var(--success-soft); }
.zy-result[data-tone="info"] { border-color: rgba(96, 165, 250, 0.3); background: var(--info-soft); }
.zy-result-head { display: flex; align-items: center; gap: 8px; font-size: 13px; color: var(--text-primary); }
.zy-result[data-tone="success"] .zy-result-head { color: var(--success); }
.zy-result[data-tone="info"] .zy-result-head { color: var(--info); }
.zy-result-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; }
.zy-result-cell { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.zy-result-cell small { font-size: 11px; color: var(--text-muted); }
.zy-result-cell span, .zy-result-cell a { font-size: 12.5px; color: var(--text-primary); word-break: break-all; }
.zy-result-cell a { color: var(--accent-2); text-decoration: none; }
.zy-result-cell a:hover { text-decoration: underline; }

.zy-batch-head { display: flex; flex-direction: column; gap: 6px; }
.zy-batch-progress { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.zy-batch-progress strong { font-size: 13px; color: var(--text-primary); }
.zy-batch-summary { display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: var(--text-muted); }
.zy-table-wrap { overflow-x: auto; }
.zy-batch-table td { vertical-align: top; }
.zy-entry-name { font-size: 12.5px; color: var(--text-primary); word-break: break-all; }
.zy-entry-url { font-size: 11px; color: var(--text-muted); word-break: break-all; margin-top: 2px; }
.zy-entry-message { font-size: 12px; color: var(--text-secondary); word-break: break-all; }
.zy-batch-table tr.dim td { opacity: 0.62; }
.zy-batch-table tr.error .zy-entry-message { color: var(--error); }

@media (max-width: 768px) {
  .zy-pair { flex-direction: column; }
  .zy-code-input { max-width: none; }
}
</style>