import { useRef, useState } from "react";
import { ApiError, api, type Me } from "../api";

// Форма входа. Один из пяти экранов, по которым проверяется критерий 30.8,
// и самый показательный: здесь и ошибка сервера, и введённые данные.
//
// Три правила, которые в ней выполняются:
//
// 1. **форма проходится с клавиатуры.** Разметка обычная — `label`, `input`,
//    `button type="submit"`. Ничего не перехвачено, поэтому Tab идёт по
//    полям, а Enter отправляет. Самодельные «кнопки» из `div` сюда не
//    попадают: их запрещает линтер доступности;
// 2. **ошибка стоит рядом с полем**, а не общим сообщением сверху. Какое поле
//    виновато, говорит сервер указателем `field` (ADR-0019), и сюда он
//    приходит разобранным;
// 3. **введённое не теряется.** Значения живут в состоянии и при отказе не
//    сбрасываются: человек поправляет пароль, а не вводит почту заново.

interface LoginFormProps {
  onDone: (me: Me) => void;
}

export function LoginForm({ onDone }: LoginFormProps) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState(false);
  const полеПочты = useRef<HTMLInputElement>(null);

  async function отправить(событие: React.FormEvent) {
    событие.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const ответ = await api.login(email, password);
      onDone(ответ.user);
    } catch (причина: unknown) {
      setError(
        причина instanceof ApiError
          ? причина
          : new ApiError(0, { code: "E_INTERNAL", message: "Вход недоступен" }),
      );
      // Возврат внимания на первое поле: человек, работающий с клавиатуры,
      // иначе остался бы на кнопке и не услышал бы, что произошло.
      полеПочты.current?.focus();
    } finally {
      setBusy(false);
    }
  }

  const полеОшибки = error?.fieldName;

  return (
    <main className="login">
      <form className="login__form" onSubmit={(e) => void отправить(e)}>
        <h1>Вход в рабочее место</h1>

        <label htmlFor="email">Электронная почта</label>
        <input
          id="email"
          ref={полеПочты}
          type="email"
          name="email"
          autoComplete="username"
          value={email}
          required
          onChange={(e) => {
            setEmail(e.target.value);
          }}
          aria-invalid={полеОшибки === "email"}
          aria-describedby={полеОшибки === "email" ? "email-error" : undefined}
        />
        {полеОшибки === "email" && (
          <p className="error" id="email-error" role="alert">
            {error?.message}
          </p>
        )}

        <label htmlFor="password">Пароль</label>
        <input
          id="password"
          type="password"
          name="password"
          autoComplete="current-password"
          value={password}
          required
          onChange={(e) => {
            setPassword(e.target.value);
          }}
          aria-invalid={полеОшибки === "password"}
          aria-describedby={
            полеОшибки === "password" ? "password-error" : undefined
          }
        />
        {полеОшибки === "password" && (
          <p className="error" id="password-error" role="alert">
            {error?.message}
          </p>
        )}

        <button className="button" type="submit" disabled={busy}>
          {busy ? "Проверяем…" : "Войти"}
        </button>

        {error !== null && полеОшибки === undefined && (
          // Отказ без указания поля: сервер намеренно не говорит, что именно
          // неверно — почта или пароль. По разнице ответов иначе выяснялось бы,
          // какие учётные записи существуют.
          <p className="error" role="alert">
            {error.message}
          </p>
        )}
      </form>
    </main>
  );
}
