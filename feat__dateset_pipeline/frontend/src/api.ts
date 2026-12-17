export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public requestId: string,
    public details?: Record<string, unknown>,
  ) {
    super(message);
    this.name = "ApiError";
  }
}
let csrfToken: string | null = null;

/**
 * The preview gateway can serve this SPA under a path prefix it owns, while
 * the stock deployment serves it from the site root. The document directory
 * is the best guess for where that prefix ends; callers fall back to the site
 * root the first time a prefixed request does not reach the API.
 */
export function appBasePath(): string {
  const path = location.pathname.replace(/index\.html$/, "");
  return (path.endsWith("/") ? path : `${path}/`).replace(/\/+$/, "");
}

export const APP_BASE_PATH = appBasePath();
export const API_ROOT = `${APP_BASE_PATH}/api/s4/v1`;
export const API_ROOT_V2 = `${APP_BASE_PATH}/api/s4/v2`;

let basePath = APP_BASE_PATH;

export function apiRoot(version: "v1" | "v2" = "v1"): string {
  return `${basePath}/api/s4/${version}`;
}

export function apiUrl(path: string, version: "v1" | "v2" = "v1"): string {
  return `${apiRoot(version)}${path}`;
}

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

export async function api<T>(
  path: string,
  options: {
    method?: string;
    body?: unknown;
    headers?: HeadersInit;
    signal?: AbortSignal;
    version?: "v1" | "v2";
  } = {},
): Promise<T> {
  const method = options.method ?? "GET";
  const headers = new Headers(options.headers);
  headers.set("Accept", "application/json");
  if (options.body !== undefined)
    headers.set("Content-Type", "application/json");
  if (method !== "GET" && method !== "HEAD" && csrfToken)
    headers.set("X-CSRF-Token", csrfToken);
  let response: Response;
  const request = (base: string) =>
    fetch(`${base}/api/s4/${options.version === "v2" ? "v2" : "v1"}${path}`, {
      method,
      credentials: "include",
      headers,
      body:
        options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
      cache: "no-store",
    });
  try {
    response = await request(basePath);
    // A prefix that does not reach the API yields the host's HTML fallback.
    // Remember the working base once, then stay on it.
    if (basePath && !(response.headers.get("content-type") ?? "").includes("json")) {
      const retried = await request("");
      if ((retried.headers.get("content-type") ?? "").includes("json")) {
        basePath = "";
        response = retried;
      }
    }
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError")
      throw error;
    throw new ApiError(
      0,
      "NETWORK_ERROR",
      "无法连接服务，请检查网络与后端状态。",
      "",
    );
  }
  const text = await response.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      throw new ApiError(
        response.status,
        "INVALID_RESPONSE",
        "服务返回了无法识别的响应。",
        response.headers.get("X-Request-Id") ?? "",
      );
    }
  }
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/auth/"))
      window.dispatchEvent(new Event("s4-session-expired"));
    const error =
      data && typeof data === "object" ? (data as Record<string, unknown>) : {};
    throw new ApiError(
      response.status,
      String(error.error_code ?? "REQUEST_FAILED"),
      typeof error.message === "string"
        ? error.message
        : `请求未完成（${response.status}）`,
      String(error.request_id ?? response.headers.get("X-Request-Id") ?? ""),
      error.details &&
        typeof error.details === "object" &&
        !Array.isArray(error.details)
        ? (error.details as Record<string, unknown>)
        : error.validation_report && typeof error.validation_report === "object" && !Array.isArray(error.validation_report)
          ? { validation_report: error.validation_report }
          : undefined,
    );
  }
  return data as T;
}
