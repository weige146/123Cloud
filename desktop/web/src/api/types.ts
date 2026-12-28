// 后端 API 类型定义
// 与 backend/app/main.py 中的 Pydantic 模型对齐

export interface Pan123Profile {
  uid?: number | null;
  nickname?: string;
  headImage?: string;
  passport?: string;
  mail?: string;
  spaceUsed?: number | null;
  spacePermanent?: number | null;
  spaceTemp?: number | null;
  spaceTempExpr?: string;
  vip?: number | null;
  directTraffic?: number | null;
  isHideUID?: boolean | null;
  httpsCount?: number | null;
}

export interface Pan123Session {
  backend: boolean;
  authenticated: boolean;
  user: string;
  updatedAt: string;
  profile: Pan123Profile | null;
  /** 授权已失效：refresh token 被 123 拒绝，需重新授权（头像等缓存链接会失效） */
  loginExpired?: boolean;
}

export interface Capabilities {
  submissionConfigured: boolean;
  pan115HelperConfigured?: boolean;
  transferConfigured?: boolean;
}

export interface AdminStatus {
  ok: boolean;
  capabilities: Capabilities;
  pan123: Pan123Session;
}

export interface Channel {
  id: string;
  title: string;
  chatId: string;
  role: "private" | "public_completed" | "public_updating" | string;
  enabled: boolean;
  isDefault?: boolean;
  allowedUserIds?: number[];
  cleanupOldPosts?: boolean;
  /** 直接推送：路由命中此频道时跳过草稿预览直接发布 */
  autoPush?: boolean;
  [key: string]: unknown;
}

export interface RuleCondition {
  linkType?: string[];
  mediaType?: string[];
  completion?: string[];
  releaseGroupState?: string[];
  /** 与「发布组白名单」比较：notIn = 有任一发布组不在白名单；in = 全部在白名单 */
  releaseGroupWhitelist?: string[];
  /** 自定义发布组名单（任一命中） */
  releaseGroups?: string[];
  quality?: string[];
  source?: string[];
  submitter?: string[];
  /** 数字数组 = 指定 ID 名单；"required" = 已匹配到 TMDB 即可 */
  tmdbId?: number[] | "required";
}

export interface RoutingRule {
  id: string;
  name: string;
  enabled: boolean;
  when: RuleCondition;
  channelId: string;
}

export interface Routing {
  version?: number;
  rules?: RoutingRule[];
  fallbackChannelId?: string;
  publicReleaseGroups?: string[];
  // v1 影子字段（后端读时迁移自动生成，只给旧消费者看）
  releaseGroupChannelId?: string;
  noReleaseGroupCompletedChannelId?: string;
  noReleaseGroupUpdatingChannelId?: string;
}

export interface RoutingSchemaField {
  key: string;
  label: string;
  kind: "multi" | "single" | "freeMulti" | "idList";
  values: { value: string; label: string }[];
}

export interface RoutingSchema {
  version: number;
  fields: RoutingSchemaField[];
  maxRules: number;
}

export interface RoutingSimulateFacts {
  linkType: string;
  mediaType: string;
  completion: string;
  releaseGroupState: string;
  releaseGroups: string[];
  quality: string[];
  source: string[];
  submitter: string;
  tmdbId: number;
}

export interface RoutingSimulateResult {
  url: string;
  provider: string;
  title?: string;
  inspection?: { title?: string; fileNames?: string[]; size?: string };
  channel?: { id: string; title: string } | null;
  decision?: { mode?: string; ruleId?: string; ruleName?: string; summary?: string };
  facts?: RoutingSimulateFacts;
  error?: string;
}

export interface AliasRule {
  id?: string;
  enabled: boolean;
  value: string;
  aliases: string[];
  order?: number;
  rank?: string;
  priority?: number;
}

export interface RecognitionRule {
  id: string;
  name: string;
  enabled: boolean;
  pattern: string;
  flags: string;
}

export interface SourceLabel {
  id?: string;
  name?: string;
  enabled: boolean;
  source: string;
  template: string;
  order?: number;
}

export interface RecognitionConfig {
  movieKeywords?: string[];
  tvKeywords?: string[];
  releaseGroups?: string[];
  excludeWords?: string[];
}

export interface DisplayConfig {
  sourceLabels?: SourceLabel[];
}

export interface RuleConfig {
  recognition?: RecognitionConfig;
  display?: DisplayConfig;
  quality?: AliasRule[];
  source?: AliasRule[];
  effect?: AliasRule[];
  webSource?: AliasRule[];
  videoCodec?: AliasRule[];
  audioCodec?: AliasRule[];
  edition?: AliasRule[];
}

export interface TelegramApi {
  apiId?: string;
  apiHash?: string;
  session?: string;
}

export interface TelegramAccount {
  userId?: number;
  username?: string;
  displayName?: string;
  phone?: string;
}

/** 第一步：发送验证码的结果。 */
export interface TelegramSessionStartResult {
  ok: boolean;
  loginId?: string;
  phone?: string;
  delivery?: string;
  expiresInSeconds?: number;
  message?: string;
}

/** 第二步：验证码换 Session 的结果；needPassword 时需要补两步验证密码再提交一次。 */
export interface TelegramSessionVerifyResult {
  ok: boolean;
  loginId?: string;
  needPassword?: boolean;
  session?: string;
  apiId?: string;
  apiHash?: string;
  account?: TelegramAccount | null;
  saved?: boolean;
  message?: string;
}

export interface Templates {
  shareName?: string;
  shareUrl?: string;
  caption?: string;
}

export interface Pan115HelperConfig {
  enabled?: boolean;
  pan115Cookie?: string;
  pan115Cookies?: string[];
  offlineTargetDirId?: string;
  trashPassword?: string;
  dailyRecycleCleanupEnabled?: boolean;
  dailyRecycleCleanupTime?: string;
  dailyRecycleCleanupTimeZone?: string;
  requestIntervalMs?: number;
}

export interface Pan123BrowseItem {
  fileId: number;
  name: string;
  size: number;
}

export interface Pan123BrowseResult {
  ok: boolean;
  parentId: number;
  directories: Pan123BrowseItem[];
  files: Pan123BrowseItem[];
}

export interface SubmissionConfig {
  botToken?: string;
  tmdbToken?: string;
  tmdbLanguage?: string;
  telegramApi?: TelegramApi;
  allowedUserIds?: number[];
  telegramAdminUserIds?: number[];
  channelOwnerUserIds?: number[];
  channels?: Channel[];
  routing?: Routing;
  ruleConfig?: RuleConfig;
  recognitionRules?: RecognitionRule[];
  templates?: Templates;
  pan115Helper?: Pan115HelperConfig;
  system?: Record<string, unknown>;
  updatedAt?: string;
}

export interface SubmissionStatus {
  ok: boolean;
  botConfigured: boolean;
  telegramApiConfigured: boolean;
  tmdbConfigured: boolean;
  allowedUserCount: number;
  channelCount: number;
  userChannelCount: number;
  draftCount: number;
  shareName: string;
  updatedAt: string;
}

export interface SubmissionDisplayPreviewSample {
  title?: string;
  year?: string;
  mediaType?: "movie" | "tv" | string;
  quality?: string;
  source?: string;
  resourceType?: string;
  webSource?: string;
  effect?: string;
  fps?: string;
  videoCodec?: string;
  audioCodec?: string;
  size?: string;
  releaseGroup?: string;
  seasonEpisode?: string;
  overview?: string;
  fileNames?: string[];
  shareUrl?: string;
  [key: string]: unknown;
}

export interface SubmissionDisplayPreview {
  caption: string;
  text?: string;
  resourceName: string;
  sourceLabel?: string;
  shareLink?: string;
  routeChannel?: string;
  resourceBlock?: string;
  overviewBlock?: string;
  [key: string]: unknown;
}

export interface SubmissionDraft {
  id: string;
  sourceLabel?: string;
  caption?: string;
  text?: string;
  sent?: boolean;
  linkCount?: number;
  channelTitle?: string;
  routeDecision?: { mode?: string; ruleId?: string; ruleName?: string; summary?: string };
  createdAt?: string;
}

export interface Pan115Device {
  id: string;
  label: string;
}

export interface Pan115HelperStatus {
  ok: boolean;
  enabled: boolean;
  message?: string;
  accountName?: string;
  userId?: string;
}

export interface TransferConfig {
  enabled: boolean;
  pan115Cookie: string;
  pan115Cookies: string[];
  targetDirId: string;
  localPath115: string;
  pan115TargetCid: string;
  /** 123 OAuth 授权中转服务地址（留空用社区官方 https://api.oplist.org） */
  pan123OauthApi: string;
  excludeSuffix: string;
  excludeCid: string;
  delete115AfterSuccess: boolean;
  concurrency: number;
  pauseEnabled: boolean;
  pauseTimeZone: string;
  pauseStartHour: number;
  pauseEndHour: number;
  downloadMinIntervalMs: number;
  downloadMaxAttempts: number;
  downloadRetryBaseMs: number;
  offlinePollMs: number;
  offlineMaxPolls: number;
  progressNotifyIntervalMs: number;
}

export interface TransferTaskFile {
  id: string;
  name: string;
  size?: number;
  sha1?: string | null;
  path?: string[];
  sourceType?: string;
  pickCode?: string;
  localFileId?: string;
  pan115Deleted?: boolean;
  pan115DeleteError?: string | null;
  status?: string;
  method?: string | null;
  pan123FileId?: string | number | null;
  pan115FileId?: string | null;
  offlineTaskId?: string | number | null;
  offlineStatus?: string | number | null;
  offlineStatusText?: string;
  offlineProgress?: number | null;
  error?: string | null;
  startedAt?: string;
  finishedAt?: string;
}

export interface TransferTaskLog {
  time?: string;
  level?: string;
  message?: string;
}

export interface TransferTask {
  id: string;
  kind?: string;
  source?: string;
  sourceText?: string;
  shareUrl?: string;
  shareCode?: string;
  receiveCode?: string | null;
  title?: string;
  remoteTaskId?: string | number | null;
  targetDirId?: string;
  sourceDirId?: string;
  shareOwnerUserId?: string | number | null;
  status: "queued" | "running" | "success" | "partial" | "failed" | string;
  totalFiles?: number;
  doneFiles?: number;
  files?: TransferTaskFile[];
  logs?: TransferTaskLog[];
  error?: string | null;
  createdAt?: string;
  updatedAt?: string;
  startedAt?: string;
  finishedAt?: string;
}

export interface TransferOfflineTask {
  id?: number | string;
  name?: string;
  status?: string | number;
  statusText?: string;
  progress?: number;
  size?: number;
  message?: string;
}

export interface AccountCooldown {
  name: string;
  remainingMinutes: number;
}


// ====== 臻影（zy4k.com）会员投稿 ======

export interface ZyConfig {
  points: number;
  extraNote: string;
  finished: boolean;
  semiAuto: boolean;
  cookie: string;
  updatedAt: string;
}

export interface ZySession {
  loggedIn: boolean;
  checkedAt: string;
  hasCookie: boolean;
}

export interface ZyConfigPayload {
  ok: boolean;
  config: ZyConfig;
  session: ZySession;
}

export interface ZyFilm {
  doubanId: string;
  tmdbId: string;
  source: string;
  title: string;
  year: string;
  kind: string;
  rating: string;
  votes: string;
  url: string;
  pic: string;
  inSite: boolean;
  inSiteId: number;
  auto: boolean;
  matchedAlias: string;
}

export interface ZyRejected {
  resolution: string[];
  channel: string[];
  sub_lang: string[];
  sub_type: string[];
}

export interface ZyDraft {
  shareUrl: string;
  code: string;
  size: string;
  keyword: string;
  tmdbId: string;
  kind: string;
  points: number;
  status: string;
  resolution: string[];
  channel: string[];
  subLang: string[];
  subType: string[];
  note: string;
  rejected?: ZyRejected;
}

export interface ZyPrepareResult {
  ok: boolean;
  /** blocked / failed / needLogin / choosing / ready */
  stage: string;
  draft: ZyDraft | null;
  warning: string;
  name: string;
  probeUrl: string;
  semiAuto: boolean;
  existingPostId: number;
  existingLink: string;
  candidates: ZyFilm[];
  picked: ZyFilm | null;
  guessApplied: boolean;
  needEmail: boolean;
  authNotice: string;
  loginMessage: string;
  blocked?: boolean;
  message?: string;
  needLogin?: boolean;
}

export interface ZySubmitResult {
  ok: boolean;
  result: {
    id: number;
    link: string;
    film: string;
    created: boolean;
    updated: boolean;
    reward: number;
    message: string;
  };
  session: ZySession;
}

export interface ZyBatchEntry {
  key: string;
  name: string;
  url: string;
  /** waiting / running / done / updated / failed / cancelled / skipped */
  status: string;
  stage: string;
  message: string;
  link: string;
}

export interface ZyBatchSummary {
  total: number;
  waiting: number;
  running: number;
  done: number;
  updated: number;
  failed: number;
  cancelled: number;
  skipped: number;
  finished: boolean;
}

export interface ZyBatchJob {
  id: string;
  running: boolean;
  finished: boolean;
  cancelRequested: boolean;
  notice: string;
  error: string;
  progressText: string;
  entries: ZyBatchEntry[];
  summary: ZyBatchSummary;
  createdAt: string;
}
