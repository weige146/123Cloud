// 后端 API 客户端：封装 fetch + JSON 解析 + 错误处理
// 所有 endpoint 与 backend/app/main.py 中的路由一一对应

export class ApiError extends Error {
  status: number;
  detail: string;
  /** 结构化错误（如臻影投稿的 login_required / session_expired / email_required）携带的机器码 */
  code: string;
  constructor(message: string, status = 0, detail = "", code = "") {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.code = code;
  }
}

export async function readJson<T = unknown>(response: Response): Promise<T> {
  const text = await response.text();
  let data: unknown = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }
  const payload = data as { ok?: boolean; detail?: unknown; message?: string };
  const detail = payload.detail;
  let message = "";
  let code = "";
  if (typeof detail === "string") {
    message = detail;
  } else if (detail && typeof detail === "object") {
    // FastAPI 的 detail 也可能是对象：{ message, code }
    const record = detail as { message?: unknown; code?: unknown; detail?: unknown };
    if (typeof record.message === "string") message = record.message;
    if (typeof record.code === "string") code = record.code;
    if (!message && typeof record.detail === "string") message = record.detail;
  }
  if (!message && typeof payload.message === "string") message = payload.message;
  if (!response.ok || payload.ok === false) {
    throw new ApiError(message || `请求失败 (${response.status})`, response.status, message, code);
  }
  return data as T;
}

export async function apiGet<T = unknown>(url: string): Promise<T> {
  const response = await fetch(url, { cache: "no-store", headers: { accept: "application/json" } });
  return readJson<T>(response);
}

export async function apiJson<T = unknown>(url: string, method: "POST" | "PUT" | "DELETE", body?: unknown): Promise<T> {
  const init: RequestInit = {
    method,
    headers: { "content-type": "application/json", accept: "application/json" },
  };
  if (body !== undefined) init.body = JSON.stringify(body);
  const response = await fetch(url, init);
  return readJson<T>(response);
}

export const api = {
  get: apiGet,
  post: <T = unknown>(url: string, body?: unknown) => apiJson<T>(url, "POST", body),
  put: <T = unknown>(url: string, body?: unknown) => apiJson<T>(url, "PUT", body),
  delete: <T = unknown>(url: string) => apiJson<T>(url, "DELETE"),
};
