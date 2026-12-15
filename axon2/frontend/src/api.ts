// Единственная точка обращения к серверу.
//
// Почему не вызывать `fetch` из компонентов: формат ошибки задан контрактом К-10,
// и разбирать его в каждом месте значит однажды разобрать иначе. Здесь он
// разбирается один раз, и наружу выходит `ApiError` с кодом, сообщением и
// указателем на поле — тем самым, по которому ошибку ставят рядом с полем
// (критерий 30.8, ADR-0019).
//
// Сессия живёт в cookie, выставленной сервером, и во фронтенде не хранится
// нигде: ни в `localStorage`, ни в памяти. Поэтому запросы идут с
// `credentials: "same-origin"`, а токен сессии коду страницы недоступен.

export interface ApiErrorBody {
  code: string;
  message: string;
  field?: string;
  target?: string;
  details?: Record<string, unknown>;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  /** Указатель JSON Pointer на поле, из-за которого отказ, например `/text`. */
  readonly field: string | undefined;
  /** Подробности по полям: `{ text: ["Сообщение длиннее 8000 символов"] }`. */
  readonly details: Record<string, unknown>;

  constructor(status: number, body: ApiErrorBody) {
    super(body.message);
    this.name = "ApiError";
    this.status = status;
    this.code = body.code;
    this.field = body.field;
    this.details = body.details ?? {};
  }

  /**
   * Что показать человеку.
   *
   * Общее сообщение кода («Проверьте правильность заполнения») ничего не
   * объясняет: ни что не так, ни что делать. Сервер при этом присылает
   * конкретную причину в подробностях — её и показываем, когда она есть.
   * Найдено показом 16.12.2026: клиент, превысивший предел длины, видел общую
   * фразу вместо «Сообщение длиннее 8000 символов».
   */
  get humanMessage(): string {
    const поле = this.fieldName;
    const своё = поле === undefined ? undefined : первая(this.details[поле]);
    if (своё !== undefined) return своё;
    for (const значение of Object.values(this.details)) {
      const строка = первая(значение);
      if (строка !== undefined) return строка;
    }
    return this.message;
  }

  /** Имя поля без указателя: `/text` → `text`. */
  get fieldName(): string | undefined {
    return this.field?.replace(/^\//, "");
  }
}

/**
 * Первая строка подробности, если она там есть.
 *
 * Сервер кладёт в подробности либо строку, либо список строк (так их отдаёт
 * проверка полей). Всё прочее — не текст для человека, и показывать его нельзя.
 */
function первая(значение: unknown): string | undefined {
  const кандидат = Array.isArray(значение) ? (значение as unknown[])[0] : значение;
  return typeof кандидат === "string" && кандидат.trim() !== ""
    ? кандидат
    : undefined;
}

const UNSAFE = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function csrfToken(): string {
  // Django кладёт токен в обычную cookie — она не `HttpOnly` именно для того,
  // чтобы страница могла вернуть его заголовком. Секретом является cookie
  // сессии, и она скриптам недоступна.
  const match = /(?:^|;\s*)csrftoken=([^;]+)/.exec(document.cookie);
  return match?.[1] ?? "";
}

async function parseError(response: Response): Promise<ApiError> {
  let body: ApiErrorBody = {
    code: "E_INTERNAL",
    message: `Ошибка ${String(response.status)}`,
  };
  try {
    const parsed: unknown = await response.json();
    if (parsed && typeof parsed === "object" && "error" in parsed) {
      body = (parsed as { error: ApiErrorBody }).error;
    }
  } catch {
    // Тело не разобралось — остаётся общее сообщение выше. Молчать нельзя,
    // но и падать на разборе тела ошибки незачем: код ответа уже известен.
  }
  return new ApiError(response.status, body);
}

export async function request<T>(
  path: string,
  options: { method?: string; body?: unknown } = {},
): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = {};
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (UNSAFE.has(method)) headers["X-CSRFToken"] = csrfToken();

  const response = await fetch(path, {
    method,
    headers,
    credentials: "same-origin",
    ...(options.body === undefined ? {} : { body: JSON.stringify(options.body) }),
  });

  if (!response.ok) throw await parseError(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

// ─────────────────────────── типы ответов ───────────────────────────

export interface Me {
  id: string;
  email: string;
  role: "admin" | "staff" | "client";
  organization: string;
}

export interface RequestListItem {
  aggregate_id: string;
  number: number;
  status: string;
  assignee_id: string | null;
  dialog_id: string | null;
  fields: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface DialogListItem {
  aggregate_id: string;
  client_id: string | null;
  channel: string;
  assigned_to_human: string | null;
  handoff_reason: string | null;
  message_count: number;
  created_at: string;
  updated_at: string;
}

export interface Page<T> {
  results: T[];
  next: string | null;
  previous: string | null;
}

export interface RequestCard extends RequestListItem {
  profile_version_id: string | null;
  locked_fields: string[];
  version: number;
  /** Куда статус может перейти отсюда. Считает сервер — см. cards.py. */
  available_transitions: string[];
  history: {
    from: string | null;
    to: string | null;
    at: string | null;
    version: number;
  }[];
}

export interface DialogCard extends DialogListItem {
  profile_version_id: string | null;
  closed: boolean;
  version: number;
  /** Заявки, рождённые этим разговором. Пусто, пока заявки нет. */
  requests: { aggregate_id: string; number: number | null; status: string }[];
}

export interface Message {
  message_id: string | null;
  version: number;
  author: string;
  text: string | null;
  at: string | null;
}

// ─────────────────────────── действия ───────────────────────────


// ─────────────────────────── мастер настройки ───────────────────────────

/** Документ профиля. Структура задана схемой сервера (К-1): здесь он
 *  непрозрачный, и это нарочно — вторая копия правил на фронтенде означала бы,
 *  что правила расходятся молча (ADR-0019). */
export type ProfilePayload = Record<string, unknown>;

export interface Draft {
  id: string;
  revision: number;
  payload: ProfilePayload;
  updated_at: string;
}

export interface Violation {
  code: string;
  /** Путь к месту в документе: по нему мастер подсвечивает контрол. */
  path: string;
  message: string;
  class: string;
}

export interface StagePreview {
  code: string;
  title: string;
  fields: string[];
  operations: string[];
  reachable: boolean;
}

export interface PreviewReport {
  stages: StagePreview[];
  unreachable_stages: string[];
  orphan_fields: string[];
  missing_capabilities: string[];
  services: string[];
  currency: string;
  timezone: string;
  field_count: number;
  pii_field_count: number;
}

export interface Version {
  id: string;
  number: number;
  status: string;
  checksum: string;
  note: string;
  created_at: string;
}

export interface SandboxTicket {
  snapshot_id: string;
  draft_revision: number;
  expires_at: string;
}

export const api = {
  me: () => request<Me>("/api/auth/me"),
  login: (email: string, password: string) =>
    request<{ user: Me }>("/api/auth/login", {
      method: "POST",
      body: { email, password },
    }),
  logout: () => request<void>("/api/auth/logout", { method: "POST" }),

  requests: (status?: string) =>
    request<Page<RequestListItem>>(
      `/api/requests?limit=25${status ? `&status=${encodeURIComponent(status)}` : ""}`,
    ),
  requestCard: (id: string) => request<RequestCard>(`/api/requests/${id}`),
  changeStatus: (id: string, to: string) =>
    request<{ status: string; version: number }>(`/api/requests/${id}/status`, {
      method: "POST",
      body: { to },
    }),

  dialogs: () => request<Page<DialogListItem>>("/api/dialogs?limit=25"),
  dialogCard: (id: string) => request<DialogCard>(`/api/dialogs/${id}`),
  dialogMessages: (id: string) =>
    request<{ items: Message[]; next_after: number | null }>(
      `/api/dialogs/${id}/messages?limit=200`,
    ),
  release: (id: string) =>
    request<{ assigned_to_human: string | null; version: number }>(
      `/api/dialogs/${id}/release`,
      { method: "POST" },
    ),
  takeover: (id: string) =>
    request<{ assigned_to_human: string; version: number }>(
      `/api/dialogs/${id}/takeover`,
      { method: "POST" },
    ),
  staffMessage: (id: string, text: string) =>
    request<{ message_id: string; version: number }>(
      `/api/dialogs/${id}/staff-messages`,
      { method: "POST", body: { text } },
    ),

  openChat: (widgetKey: string, sandboxSnapshot?: string) =>
    request<{
      dialog_id: string;
      version: number;
      sandbox?: boolean;
      expires_at?: string;
      /** Как организация называется для клиента (К-1, `meta.name`). */
      organization_name?: string;
    }>("/api/chat/session", {
      method: "POST",
      body:
        sandboxSnapshot === undefined || sandboxSnapshot === ""
          ? { widget_key: widgetKey }
          : { widget_key: widgetKey, sandbox_snapshot_id: sandboxSnapshot },
    }),
  chatMessages: () =>
    request<{ items: Message[]; version: number }>("/api/chat/messages"),
  sendChatMessage: (text: string) =>
    // Ответ 202, а не 201: сообщение принято, ответ на него придёт каналом.
    // `turn_id` нужен индикации ожидания — по нему она связывается с
    // уведомлениями `assistant.working` и `assistant.timeout` (К-4.1).
    request<{ message_id: string; turn_id: string | null; version: number }>("/api/chat/messages", {
      method: "POST",
      body: { text },
    }),

  // ─────────────────────── мастер настройки ───────────────────────

  profileSchema: () => request<Record<string, unknown>>("/api/profile/schema"),
  draft: () => request<{ draft: Draft | null }>("/api/profile/draft"),
  saveDraft: (payload: ProfilePayload, expectedRevision: number | null) =>
    request<{ draft: Draft }>("/api/profile/draft", {
      method: "PUT",
      body:
        expectedRevision === null
          ? { payload }
          : { payload, expected_revision: expectedRevision },
    }),
  previewProfile: (payload?: ProfilePayload) =>
    request<{
      preview: PreviewReport;
      publishable: boolean;
      violations: Violation[];
    }>("/api/profile/preview", {
      method: "POST",
      body: payload === undefined ? {} : { payload },
    }),
  publishProfile: (note: string) =>
    request<Version>("/api/profile/publish", { method: "POST", body: { note } }),
  versions: () => request<{ items: Version[] }>("/api/profile/versions"),
  rollback: (number: number) =>
    request<Version>("/api/profile/rollback", { method: "POST", body: { number } }),
  sandbox: () => request<SandboxTicket>("/api/profile/sandbox", { method: "POST" }),
};
